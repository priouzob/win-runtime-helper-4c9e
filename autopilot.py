# Chess Assistant Pro - autopilot.py
from __future__ import annotations

import ctypes
import json
import logging
import math
import random
import re
import sys
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from uuid import uuid4

import chess
import requests

from board_reader import BoardSnapshot, ChessComReader, _find_cdp_port_owning_dir, close_cdp_browser
from config import AppConfig, EngineMode
from engines import UnifiedEngineService, apply_process_cpu_profile
from game_tracker import (
    GameTracker,
    aggregate_caps_accuracy,
    build_inspect_member_profile_js,
    fetch_chesscom_account_badge,
    fetch_chesscom_web_member_stats,
    is_chesscom_member_closed_html,
)
from stealth import compute_human_delay
from winrate_control import plan_game_strength

AUTOPILOT_CDP_PORT = 9231

TIME_CONTROL_META: dict[str, dict] = {
    "10": {"category": "rapid", "api_key": "chess_rapid", "label": "10 min", "matches": ["10 min", "10"]},
    "15|10": {"category": "rapid", "api_key": "chess_rapid", "label": "15 | 10", "matches": ["15 | 10", "15|10", "15 min | 10"]},
    "30": {"category": "rapid", "api_key": "chess_rapid", "label": "30 min", "matches": ["30 min", "30"]},
    "3": {"category": "blitz", "api_key": "chess_blitz", "label": "3 min", "matches": ["3 min", "3"]},
    "3|2": {
        "category": "blitz",
        "api_key": "chess_blitz",
        "label": "3 | 2",
        "matches": ["3 | 2", "3|2", "3 min | 2", "3 min | 2 s", "3 min | 2 sec", "3 | 2 s", "3 | 2 sec", "3+2", "3 + 2", "3 min + 2", "3 min + 2 s"],
    },
    "5": {"category": "blitz", "api_key": "chess_blitz", "label": "5 min", "matches": ["5 min", "5"]},
    "1": {"category": "bullet", "api_key": "chess_bullet", "label": "1 min", "matches": ["1 min", "1"]},
    "1|1": {
        "category": "bullet",
        "api_key": "chess_bullet",
        "label": "1 | 1",
        "matches": ["1 | 1", "1|1", "1 min | 1", "1 min | 1 s", "1 | 1 s", "1 | 1 sec"],
    },
    "2|1": {
        "category": "bullet",
        "api_key": "chess_bullet",
        "label": "2 | 1",
        "matches": ["2 | 1", "2|1", "2 min | 1", "2 min | 1 s", "2 | 1 s", "2 | 1 sec"],
    },
}


def normalize_time_control(raw_text: str) -> str:
    """Normalize a Chess.com lobby cadence label (e.g. '10 min', '15 | 10', '2 min | 1') into a canonical key."""
    cleaned = re.sub(r"\s+", " ", str(raw_text or "").lower().replace("|", " | ").replace("+", " | ")).strip()
    cleaned = re.sub(r"(\d+)\s*min\s*\|\s*(\d+)\s*(?:sec|s)?", r"\1 | \2", cleaned)
    cleaned = re.sub(r"(\d+\s*\|\s*\d+)\s*(?:sec|s)\b", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    ordered = sorted(TIME_CONTROL_META.items(), key=lambda kv: (0 if "|" in kv[0] else 1, -len(kv[1]["label"])))
    for tc_key, meta in ordered:
        lbl = meta["label"].lower()
        if "|" in tc_key:
            inc_pat = re.escape(lbl).replace(r"\ \|\ ", r"\s*\|\s*")
            if re.search(rf"(?<!\d){inc_pat}(?!\d)", cleaned):
                return tc_key
        else:
            if re.search(rf"(?<!\d){re.escape(lbl)}(?!\w)", cleaned):
                return tc_key
            base_num = tc_key.strip()
            if re.fullmatch(rf"{re.escape(base_num)}(?:\s*\([^)]*\))?", cleaned):
                return tc_key
    return ""


def has_search_collision(
    ap_tc: str,
    manual_state: Optional[dict | list[dict]],
    now_mono: Optional[float] = None,
) -> tuple[bool, str]:
    """
    Determine whether Autopilot should hold/cancel matchmaking to prevent self-matching
    against the user's manual browser (:9229) or any other running Autopilot account.
    Ignores completely different time controls when cadence is confidently known.
    """
    if not manual_state:
        return False, ""
    states = manual_state if isinstance(manual_state, list) else [manual_state]
    now = time.monotonic() if now_mono is None else float(now_mono)
    for st in states:
        if not st or not st.get("connected"):
            continue
        updated_at = float(st.get("updated_at") or 0.0)
        if updated_at <= 0.0 or (now - updated_at) > 5.0:
            continue

        searching = bool(st.get("searching"))
        search_ended_at = float(st.get("search_ended_at") or 0.0)
        in_cooldown = (not searching) and search_ended_at > 0.0 and (now - search_ended_at) < 5.5
        if not searching and not in_cooldown:
            continue

        m_tc = normalize_time_control(str(st.get("selected_time") or ""))
        if m_tc and m_tc != ap_tc:
            continue

        who = str(st.get("username") or "").strip() or "autre compte"
        if searching:
            return True, f"{who} cherche ({m_tc or ap_tc})"
        return True, f"sécurité post-recherche ({who})"
    return False, ""


HIGH_ELO_PROTECTION_THRESHOLD = 2000


def is_high_elo_target(target_elo: int) -> bool:
    """Return True when the goal targets anti-ban climb protection (all 2000+ market tiers)."""
    return int(target_elo or 0) >= HIGH_ELO_PROTECTION_THRESHOLD


def effective_autopilot_winrate(target_winrate: int, target_elo: int, *, in_calibration: bool = False) -> int:
    """
    Balanced anti-ban climb pacing (95% for 2000-2200, 92% for 2300, 90% for 2400+)
    to avoid robotic 100% / 2450-ELO sweeps without trapping accounts in 3-5 loss streaks.
    Keeps Bullet/Rapid 1-game placement at 100%.
    """
    if in_calibration:
        return 100
    raw = int(target_winrate or 100)
    tgt = int(target_elo or 0)
    if tgt >= 2350 and raw > 90:
        return 90
    if tgt >= 2250 and raw > 92:
        return 92
    if is_high_elo_target(tgt) and raw > 95:
        return 95
    return max(70, min(100, raw))


def high_elo_ceiling(goal_elo: int, opponent_elo: Optional[int], current_rating: Optional[int]) -> int:
    """Keep UCI strength progressive around opponent/current rating with enough headroom to recover from losses."""
    anchor = max(int(opponent_elo or 1500), int(current_rating or 0))
    if int(goal_elo or 0) >= 2250:
        goal_cap = max(1200, min(2540, int(goal_elo or 2400) + 120))
        human_cap = max(1650, min(2540, anchor + 290))
    else:
        goal_cap = max(1200, min(2560, int(goal_elo or 2200) + 150))
        human_cap = max(1700, min(2560, anchor + 340))
    return min(goal_cap, human_cap)


def high_elo_stint_game_limit(
    target_elo: int,
    current_rating: Optional[int],
    *,
    pool_backup_count: int = 0,
) -> Optional[int]:
    """
    Play bounded game stints before rotating accounts in the Pool:
    - With >= 8 waiting backup accounts (large pool): 1 game/stint (>=1850 or 2300+), else 2 games.
    - Otherwise: 3 games for 2000-2200, 1-2 games for 2300/2400+.
    """
    if not is_high_elo_target(target_elo):
        return None
    backups = max(0, int(pool_backup_count or 0))
    if backups >= 8:
        if int(target_elo or 0) >= 2250 or (isinstance(current_rating, int) and current_rating >= 1850):
            return 1
        return 2
    if int(target_elo or 0) < 2250:
        return 3
    if isinstance(current_rating, int) and current_rating >= 1950:
        return 1
    return 2


def high_elo_rotation_cooldown_sec(
    current_rating: Optional[int],
    rng: Any = None,
    *,
    target_elo: Optional[int] = None,
    pool_backup_count: int = 0,
) -> int:
    """
    Compute a natural spaced break duration (seconds) between Pool stints:
    - When >= 8 waiting backups exist: full 10-15 min (or 13-19 min for 2300/2400) break without slowing slots.
    - When 1..7 waiting backups exist (thin pool): scale down proportionally so pauses accelerate smoothly.
    - When 0 is passed explicitly (legacy/standalone default): preserve standard base tier bounds.
    """
    r = rng if rng is not None else random
    backups = max(0, int(pool_backup_count or 0))
    is_2300_plus = target_elo is not None and int(target_elo or 0) >= 2250
    is_high_cur = isinstance(current_rating, int) and current_rating >= 2050
    if backups >= 8:
        if is_2300_plus or is_high_cur:
            return int(r.uniform(780, 1140))
        return int(r.uniform(600, 900))
    if 1 <= backups < 8:
        scale = max(0.20, float(backups) / 8.0)
        lo, hi = (480.0, 780.0) if (is_2300_plus or is_high_cur) else (240.0, 420.0)
        return max(60, int(r.uniform(lo * scale, hi * scale)))
    if target_elo is not None and int(target_elo or 0) < 2250:
        return int(r.uniform(210, 360))
    if is_high_cur:
        return int(r.uniform(720, 1140))
    return int(r.uniform(480, 720))


@dataclass
class AutopilotState:
    running: bool = False
    status: str = "Inactif"
    phase: str = "idle"  # idle, launching, lobby, searching, playing, pause, rotated, done, error
    profile_id: str = "default"
    username: str = ""
    headless: bool = True
    time_control: str = "10"
    category: str = "rapid"
    start_rating: Optional[int] = None
    current_rating: Optional[int] = None
    target_elo: int = 2000
    target_winrate: int = 100
    winrate_observed_pct: Optional[float] = None
    winrate_sample_size: int = 0
    winrate_baseline_elo: Optional[int] = None
    winrate_limited: bool = False
    games_played: int = 0
    max_games: int = 15
    wins: int = 0
    draws: int = 0
    losses: int = 0
    current_ply: int = 0
    current_eval_text: str = "—"
    current_move_text: str = "—"
    current_source_text: str = "En attente d'une partie"
    last_message: str = ""
    stop_after_game: bool = False
    calibration_stage: str = ""  # "", "bullet", "rapid", "verifying"
    verified_ratings: dict[str, int] = field(default_factory=dict)
    rotation_cooldown_sec: int = 0
    opening_loss_immediate_sell: bool = False
    calibration_band_mode: bool = False
    band_min: int = 1400
    band_max: int = 1600

    def to_dict(self) -> dict:
        return asdict(self)


def fetch_chesscom_category_rating(username: str, api_key: str) -> Optional[int]:
    """Fetch current live Chess.com rating for `chess_rapid` / `chess_blitz` / `chess_bullet`."""
    uname = (username or "").strip().lower()
    if not uname:
        return None
    cat_map = {
        "chess_blitz": "blitz",
        "chess_bullet": "bullet",
        "chess_rapid": "rapid",
    }
    cat = cat_map.get(str(api_key or "").strip().lower(), "")
    web_gc: Optional[int] = None
    if cat:
        try:
            web_st = fetch_chesscom_web_member_stats(uname, timeout=3.0)
            if isinstance(web_st, dict) and web_st.get("ok"):
                web_gc = int((web_st.get("game_counts") or {}).get(cat) or 0)
                wr = (web_st.get("ratings") or {}).get(cat)
                if web_gc > 0 and isinstance(wr, int) and wr > 0:
                    return int(wr)
        except Exception:
            pass
    try:
        r = requests.get(
            f"https://api.chess.com/pub/player/{uname}/stats",
            headers={"User-Agent": "ChessAssistantPro/1.0 (personal stats)"},
            timeout=5.0,
        )
        if not r.ok:
            return None
        data = r.json() or {}
        sec = data.get(api_key)
        if isinstance(sec, dict):
            rec = sec.get("record")
            if isinstance(rec, dict) and any(k in rec for k in ("win", "loss", "draw")):
                pub_gc = max(0, int(rec.get("win") or 0) + int(rec.get("loss") or 0) + int(rec.get("draw") or 0))
                if pub_gc == 0:
                    return None
            elif web_gc == 0:
                return None
            last = sec.get("last")
            if isinstance(last, dict) and isinstance(last.get("rating"), (int, float)):
                return int(last["rating"])
    except Exception:
        pass
    return None


def build_chesscom_login_js(login: str, password: str, auto_submit: bool = True) -> str:
    """Build safe Chess.com /login autofill (+ optional submit) script (never touches CAPTCHAs or 2FA)."""
    cred_json = json.dumps({"login": str(login or "").strip(), "password": str(password or ""), "autoSubmit": bool(auto_submit)})
    return f"""
(() => {{
  const creds = {cred_json};
  const url = (window.location.href || '').toLowerCase();
  const bodyTxt = String((document.body && document.body.innerText) || '').toLowerCase();
  if (
    creds.autoSubmit && (
      url.includes('/login_check') ||
      bodyTxt.includes('verify you are human') ||
      bodyTxt.includes('vérifier que vous êtes humain') ||
      bodyTxt.includes('vérifiez que vous êtes humain') ||
      bodyTxt.includes('vérification de sécurité en cours') ||
      bodyTxt.includes('security verification') ||
      bodyTxt.includes('checking if the site connection is secure') ||
      document.querySelector('iframe[src*="captcha"], iframe[src*="turnstile"], iframe[src*="arkose"], .g-recaptcha, .h-captcha, #challenge-stage')
    )
  ) {{
    return {{ ok: false, state: 'captcha' }};
  }}
  if (
    bodyTxt.includes('two-factor') ||
    bodyTxt.includes('verification code') ||
    bodyTxt.includes('authentification à deux facteurs')
  ) {{
    return {{ ok: false, state: 'two_factor' }};
  }}
  const errEls = Array.from(document.querySelectorAll('[role="alert"], .authentication-login-error, .error-message, .toaster-component, .alert-banner-component, [class*="error"]'));
  const errTxt = (errEls.map(e => e.textContent || '').join(' ') || '').toLowerCase();
  const isPledge = errTxt.includes('jouez équitablement') || errTxt.includes('play fair');
  if (
    errTxt.includes('account has been closed') ||
    errTxt.includes('compte a été fermé') ||
    errTxt.includes('this account has been suspended') ||
    errTxt.includes('compte a été suspendu') ||
    errTxt.includes('account has been disabled') ||
    errTxt.includes('compte a été désactivé') ||
    errTxt.includes('account is restricted') ||
    errTxt.includes('compte restreint') ||
    errTxt.includes('account is locked') ||
    errTxt.includes('compte verrouillé') ||
    errTxt.includes('closed: fair play') ||
    ((errTxt.includes('violated our') || errTxt.includes('community policy') || (errTxt.includes('fair play') && !isPledge))) ||
    bodyTxt.includes('your account has been closed') ||
    bodyTxt.includes('this account has been closed') ||
    bodyTxt.includes('ce compte a été fermé')
  ) {{
    return {{ ok: false, state: 'banned' }};
  }}
  if (
    bodyTxt.includes('incorrect username') ||
    bodyTxt.includes('wrong password') ||
    bodyTxt.includes('invalid username') ||
    bodyTxt.includes('nom d\\'utilisateur ou mot de passe')
  ) {{
    return {{ ok: false, state: 'bad_credentials' }};
  }}
  const setVal = (el, val) => {{
    if (!el || !val) return false;
    try {{ el.focus(); }} catch {{}}
    const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
    if (desc && desc.set) desc.set.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    return true;
  }};
  const uList = Array.from(document.querySelectorAll('#login-username, #username, input[name="_username"], input[name="username"], input[autocomplete="username"], input[autocomplete="email"], input[type="email"], input[placeholder*="email" i], input[placeholder*="utilisateur" i]'));
  const pList = Array.from(document.querySelectorAll('#login-password, #password, input[name="_password"], input[autocomplete="current-password"], input[type="password"]'));
  if (!uList.length || !pList.length) {{
    return {{ ok: false, state: url.includes('/login') ? 'waiting_form' : 'not_on_login' }};
  }}
  const rememberCb = document.querySelector('#_remember_me, input[name="_remember_me"]');
  if (rememberCb && !rememberCb.checked) rememberCb.click();
  uList.forEach((el) => {{ if (el.value !== creds.login) setVal(el, creds.login); }});
  pList.forEach((el) => {{ if (el.value !== creds.password) setVal(el, creds.password); }});
  const pOk = pList.some((el) => (el.value || '').length === creds.password.length);
  if (!pOk) {{
    return {{ ok: false, state: 'waiting_form' }};
  }}
  let submitBtn = document.querySelector('#login, button[name="login"], button[data-cy*="login" i], button[type="submit"]');
  if (!submitBtn) {{
    for (const b of document.querySelectorAll('button')) {{
      const bt = (b.innerText || '').trim().toLowerCase();
      if (bt === 'log in' || bt === 'se connecter' || bt === 'connexion') {{ submitBtn = b; break; }}
    }}
  }}
  if (creds.autoSubmit && submitBtn && !submitBtn.disabled && submitBtn.getAttribute('aria-disabled') !== 'true') {{
    submitBtn.click();
    return {{ ok: true, state: 'submitted' }};
  }}
  return {{ ok: true, state: 'filled' }};
}})()
"""


def build_inspect_lobby_js(target_label: str, matches: list[str]) -> str:
    """Build read-only Chess.com lobby/game/modal DOM inspection script."""
    targets_json = json.dumps([m.lower().strip() for m in matches])
    label_json = json.dumps(target_label.lower().strip())
    return f"""
(() => {{
  const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase().replace(/[’`]/g, "'");
  const normTime = (s) => norm(s)
    .replace(/(\\d+)\\s*min\\s*[|+]\\s*(\\d+)\\s*(?:sec|s)?/g, '$1 | $2')
    .replace(/\\s*[|+]\\s*/g, ' | ')
    .replace(/(\\d+\\s*\\|\\s*\\d+)\\s*(?:sec|s)\\b/g, '$1')
    .replace(/\\s+/g, ' ')
    .trim();
  const rectOf = (el) => {{
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (!r || r.width < 12 || r.height < 12) return null;
    const st = window.getComputedStyle(el);
    if (st && (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05)) return null;
    return {{ x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height }};
  }};
  const url = window.location.href || '';
  const urlLow = url.toLowerCase();
  const isAnalysisPage = urlLow.includes('/analysis') || urlLow.includes('/review');
  const isLiveGameOrLobbyUrl = !isAnalysisPage && (/\\/game\\/|\\/live#|\\/play\\/online/i.test(urlLow));
  const hasGameUrl = !isAnalysisPage && /\\/game\\/|\\/live#/i.test(urlLow);
  const bodyTxt = norm((document.body && document.body.innerText) ? document.body.innerText : '');

  // Strict safety check: trigger ONLY on visibly rendered CAPTCHA widgets (ignore 0x0 background frames like aframe)
  const isVisibleCaptchaEl = (sel) => {{
    for (const el of document.querySelectorAll(sel)) {{
      const r = el.getBoundingClientRect();
      if (!r || r.width < 25 || r.height < 25) continue;
      const st = window.getComputedStyle(el);
      if (st && st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity || '1') > 0.05) {{
        return true;
      }}
    }}
    return false;
  }};
  const hasCaptcha = isVisibleCaptchaEl(
    'iframe[src*="captcha"], iframe[src*="turnstile"], iframe[src*="arkose"], iframe[src*="hcaptcha"], .g-recaptcha, .h-captcha, #challenge-stage'
  ) || (
    urlLow.includes('/login_check') ||
    bodyTxt.includes('verify you are human') ||
    bodyTxt.includes('vérifier que vous êtes humain') ||
    bodyTxt.includes('vérifiez que vous êtes humain') ||
    bodyTxt.includes('vérification de sécurité en cours') ||
    bodyTxt.includes('security verification') ||
    bodyTxt.includes('checking if the site connection is secure')
  );

  const alertEls = Array.from(document.querySelectorAll('[role="alert"], .toaster-component, .modal-content, .alert-banner-component'));
  const alertTxt = norm(alertEls.map(e => e.textContent || '').join(' '));
  const isFairPlayPledge = (
    alertTxt.includes('jouez équitablement') ||
    alertTxt.includes('play fair') ||
    bodyTxt.includes('jouez équitablement') ||
    bodyTxt.includes('play fair')
  );
  const hasBanBanner = (
    urlLow.includes('/closed') ||
    urlLow.includes('/suspended') ||
    urlLow.includes('/disabled') ||
    alertTxt.includes('temporarily suspended') ||
    alertTxt.includes('suspendu temporairement') ||
    alertTxt.includes('community policy') ||
    alertTxt.includes('community guidelines') ||
    alertTxt.includes('account has been closed') ||
    alertTxt.includes('compte a été fermé') ||
    alertTxt.includes('has been disabled') ||
    alertTxt.includes('a été désactivé') ||
    alertTxt.includes('account is locked') ||
    alertTxt.includes('compte verrouillé') ||
    alertTxt.includes('account is restricted') ||
    alertTxt.includes('compte restreint') ||
    alertTxt.includes('closed: fair play') ||
    bodyTxt.includes('your account has been closed') ||
    bodyTxt.includes('ce compte a été fermé') ||
    bodyTxt.includes('this account has been closed') ||
    bodyTxt.includes("this member's account has been closed") ||
    bodyTxt.includes('account has been suspended') ||
    bodyTxt.includes('compte a été suspendu') ||
    bodyTxt.includes('account has been disabled') ||
    bodyTxt.includes('compte a été désactivé') ||
    bodyTxt.includes('closed: fair play') ||
    ((alertTxt.includes('fair play') || bodyTxt.includes('violated our fair play') || alertTxt.includes('violated our')) && !isFairPlayPledge)
  );

  let username = '';
  try {{
    if (window.context && window.context.user && window.context.user.username) {{
      username = String(window.context.user.username).trim();
    }}
  }} catch {{}}
  if (!username) {{
    const uEl = document.querySelector('#sb [data-user-activity], .nav-user-header .user-username-component, [data-test-element="user-popover-username"], .home-user-info .user-username-component, a.nav-link-component[href*="/member/"]');
    if (uEl) {{
      const ds = uEl.getAttribute('data-username');
      if (ds) username = ds.trim();
      else {{
        const hr = uEl.getAttribute('href') || '';
        const m = hr.match(/\\/member\\/([^/?#]+)/i);
        if (m) username = m[1].trim();
      }}
    }}
  }}

  let loginBtn = document.querySelector('a[href*="/login"], button[data-cy="login"], .login-link, [data-cy="sign-in"]');
  if (!loginBtn && !username) {{
    for (const el of document.querySelectorAll('#sb a, #sb button, nav a, nav button')) {{
      const t = norm(el.innerText || '');
      if (t === 'log in' || t === 'se connecter') {{ loginBtn = el; break; }}
    }}
  }}
  const needsLogin = (
    urlLow.includes('/login') ||
    urlLow.includes('/register') ||
    (!username && !!rectOf(loginBtn) && !urlLow.includes('/game/'))
  );

  // Detect board & game over modal
  let hasLiveBoard = false;
  for (const b of document.querySelectorAll('wc-chess-board, chess-board, #board-single, .board')) {{
    if (!rectOf(b)) continue;
    const rt = b.shadowRoot || b;
    let wk = 0, bk = 0;
    for (const p of rt.querySelectorAll('.piece')) {{
      if (p.classList.contains('wk')) wk++;
      else if (p.classList.contains('bk')) bk++;
    }}
    if (wk === 1 && bk === 1) {{ hasLiveBoard = true; break; }}
  }}

  const modalEl = document.querySelector(
    '.modal-game-over-component, .game-over-modal-content, .game-over-modal-container, .board-modal-container, [data-cy="game-over-modal"], [class*="game-over-modal"]'
  );
  const modalRect = rectOf(modalEl);
  const hasActiveTurnClock = !!document.querySelector('.clock-player-turn');
  const hasLiveGameControls = !!document.querySelector(
    '[data-cy="abort-button"], [data-cy="resign-button"], [data-cy="draw-button"], .resign-button-component, .abort-button-component, .live-game-buttons-component'
  );
  const resultBannerEl = document.querySelector(
    'wc-simple-move-list .result-message, wc-simple-move-list .result, .move-list-wrapper .result-message, .move-list-wrapper .result, .vertical-move-list-component .result, [data-cy="move-list-result"], .game-result, .game-over-header-component, .modal-game-over-header-component, .game-over-review-button'
  );
  const resultBannerTxt = norm(resultBannerEl ? (resultBannerEl.textContent || '') : '');
  const hasResultBanner = !!(resultBannerEl && rectOf(resultBannerEl) && (
    resultBannerTxt.includes('1-0') ||
    resultBannerTxt.includes('0-1') ||
    resultBannerTxt.includes('1/2') ||
    resultBannerTxt.includes('½') ||
    resultBannerTxt.includes('won') ||
    resultBannerTxt.includes('lost') ||
    resultBannerTxt.includes('draw') ||
    resultBannerTxt.includes('aborted') ||
    resultBannerTxt.includes('gagn') ||
    resultBannerTxt.includes('perd') ||
    resultBannerTxt.includes('nulle') ||
    resultBannerTxt.includes('annul') ||
    resultBannerTxt.includes('review') ||
    resultBannerTxt.includes('bilan')
  ));
  let gameOver = {{ visible: false, resultText: '', isAborted: false, newGameBtnRect: null, newGameBtnText: '' }};
  if ((modalEl && modalRect) || (hasGameUrl && hasResultBanner && !hasActiveTurnClock && !hasLiveGameControls)) {{
    const srcEl = (modalEl && modalRect) ? modalEl : (resultBannerEl || document.body);
    const mTxt = norm((srcEl && srcEl.textContent) || resultBannerTxt || '');
    const isAborted = mTxt.includes('aborted') || mTxt.includes('annul');
    let newBtn = null;
    for (const btn of (srcEl ? srcEl.querySelectorAll('button, a') : [])) {{
      const t = norm(btn.textContent);
      const cy = norm(btn.getAttribute('data-cy'));
      if (cy.includes('new-game') || t.includes('nouvelle') || t.includes('new ') || t === 'jouer' || t === 'play') {{
        const r = rectOf(btn);
        if (r) {{ newBtn = {{ rect: r, text: t }}; break; }}
      }}
    }}
    gameOver = {{
      visible: true,
      resultText: (mTxt || resultBannerTxt).slice(0, 180),
      isAborted,
      newGameBtnRect: newBtn ? newBtn.rect : null,
      newGameBtnText: newBtn ? newBtn.text : '',
    }};
  }}

  // Lobby controls & search status evaluated BEFORE inGame so decorative /play/online preview board never masquerades as a live game
  const targetList = {targets_json};
  const targetLabel = {label_json};
  let timeBtn = null;
  let timeSelectorRect = null;
  let selectedTimeText = '';
  if (!hasGameUrl) {{
    const timeCandidates = Array.from(document.querySelectorAll(
      '[data-cy="new-game-time-selector-button"], button.selector-button-button, .time-selector-button-component button, button.cc-dropdown-button-component, button[class*="cc-dropdown-button"]'
    ));
    let fallbackTimeBtn = null;
    let fallbackTimeRect = null;
    for (const btn of timeCandidates) {{
      const r = rectOf(btn);
      if (!r || r.w < 60) continue;
      const t = norm(btn.textContent);
      if (t.includes('plus de cadences') || t.includes('more time controls')) continue;
      const isNamed = btn.matches('[data-cy="new-game-time-selector-button"], button.selector-button-button, .time-selector-button-component button');
      if (isNamed || /\\d/.test(t) || t.includes('min') || t.includes('|') || t.includes('+')) {{
        timeBtn = btn;
        timeSelectorRect = r;
        selectedTimeText = t;
        break;
      }}
      if (!fallbackTimeBtn && !t.includes('standard') && !t.includes('chess960')) {{
        fallbackTimeBtn = btn;
        fallbackTimeRect = r;
      }}
    }}
    if (!timeBtn && fallbackTimeBtn) {{
      timeBtn = fallbackTimeBtn;
      timeSelectorRect = fallbackTimeRect;
      selectedTimeText = norm(fallbackTimeBtn.textContent);
    }}
  }}

  // Match dropdown time control buttons if menu is expanded
  let timeOptionRect = null;
  let moreOptionsRect = null;
  if (!hasGameUrl) {{
    const optCandidates = Array.from(document.querySelectorAll(
      '.time-selector-category-component button, .time-selector-button-component, button.time-selector-button-button, [data-cy*="time-selector"] button, .select-time-button, .selector-item button, button[class*="cc-dropdown-button"], [role="option"], [role="menuitem"], button'
    ));
    for (const btn of optCandidates) {{
      if (btn === timeBtn) continue;
      const t = normTime(btn.textContent);
      if (!t || t.length > 42) continue;
      if (
        t === targetLabel ||
        targetList.includes(t) ||
        targetList.includes(t.replace(/\\s+/g, '')) ||
        (targetLabel.endsWith('min') && t.startsWith(targetLabel + ' '))
      ) {{
        const r = rectOf(btn);
        if (r && r.w >= 45 && (!timeSelectorRect || Math.abs(r.y - timeSelectorRect.y) > 12)) {{
          timeOptionRect = r;
          break;
        }}
      }}
      if (!moreOptionsRect && (t.includes('plus de cadences') || t.includes('more time controls') || t === 'plus' || t === 'more')) {{
        const r = rectOf(btn);
        if (r) moreOptionsRect = r;
      }}
    }}
  }}

  // Primary Play / Search / Cancel / Abort buttons
  let playBtnRect = null;
  let cancelBtnRect = null;
  let abortBtnRect = null;
  let isSearching = false;
  const searchCancelBtn = document.querySelector(
    '[data-cy="new-game-index-cancel"], button.cancel-seeking-button, button[class*="cancel-seeking"]'
  );
  const scRect = rectOf(searchCancelBtn);
  if (scRect) {{
    isSearching = true;
    cancelBtnRect = scRect;
  }} else if (!hasGameUrl && !gameOver.visible) {{
    for (const btn of document.querySelectorAll('button, a')) {{
      const t = norm(btn.textContent);
      const cy = norm(btn.getAttribute('data-cy'));
      if (cy === 'new-game-index-cancel' || t === 'annuler' || t === 'cancel' || t === 'annuler la recherche') {{
        const r = rectOf(btn);
        if (r && (bodyTxt.includes('recherche') || bodyTxt.includes('seeking') || bodyTxt.includes('waiting') || bodyTxt.includes('en attente'))) {{
          isSearching = true;
          cancelBtnRect = r;
          break;
        }}
      }}
    }}
  }}

  if (!isSearching && !hasGameUrl && !gameOver.visible) {{
    const playSelectorGroups = [
      '[data-cy="new-game-index-play"], .new-game-index-play button',
      'button.cc-button-primary, button[class*="cc-button-primary"], .play-action-button, button[data-cy*="play"]',
      'button',
    ];
    for (const sel of playSelectorGroups) {{
      for (const btn of document.querySelectorAll(sel)) {{
        if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
        const t = norm(btn.textContent);
        const cy = norm(btn.getAttribute('data-cy'));
        const isPlayText = (
          cy === 'new-game-index-play' ||
          t === 'commencer la partie' ||
          t === 'start game' ||
          t === 'jouer' ||
          t === 'play' ||
          t === 'démarrer' ||
          t === 'lancer la partie'
        );
        if (!isPlayText) continue;
        const r = rectOf(btn);
        if (r && (cy === 'new-game-index-play' || (btn.tagName === 'BUTTON' && r.w >= 90 && r.h >= 28))) {{
          playBtnRect = r;
          break;
        }}
      }}
      if (playBtnRect) break;
    }}
  }}

  const hasLobbyPlayUi = !hasGameUrl && !!(playBtnRect || timeSelectorRect || timeOptionRect || isSearching);
  const inGame = isLiveGameOrLobbyUrl && hasLiveBoard && !gameOver.visible && (
    hasGameUrl || (!hasLobbyPlayUi && (hasActiveTurnClock || hasLiveGameControls))
  );

  if (inGame) {{
    for (const btn of document.querySelectorAll('[data-cy="abort-button"], button, a')) {{
      const t = norm(btn.textContent);
      const cy = norm(btn.getAttribute('data-cy'));
      if (cy === 'abort-button' || t === 'abort' || t === 'annuler la partie' || (t === 'annuler' && !isSearching)) {{
        const r = rectOf(btn);
        if (r) {{ abortBtnRect = r; break; }}
      }}
    }}
  }}

  // Harmless promo / onboarding / Fair Play pledge modal button (never closes captcha or game-over modal)
  let dismissBtnRect = null;
  if (!hasCaptcha && !gameOver.visible && !hasBanBanner) {{
    const closeEl = document.querySelector(
      '.trial-modal-component [aria-label="Close"], .trial-modal-component [aria-label="Fermer"], ' +
      '.modal-upgrade-component [aria-label="Close"], .modal-upgrade-component [aria-label="Fermer"], ' +
      '.ui_outside-close-icon, ' +
      '[role="dialog"] [aria-label*="close" i], [role="dialog"] [aria-label*="fermer" i], ' +
      '[class*="modal"] [aria-label*="close" i], [class*="modal"] [aria-label*="fermer" i], ' +
      '[role="dialog"] [data-cy*="close" i], [class*="modal"] [data-cy*="close" i], ' +
      '[role="dialog"] button[class*="close" i], [class*="modal"] button[class*="close" i], ' +
      '[role="dialog"] [class*="close-icon" i], [class*="modal"] [class*="close-icon" i]'
    );
    dismissBtnRect = rectOf(closeEl);
    if (!dismissBtnRect) {{
      const pledgeTexts = new Set(["j'accepte", 'jaccepte', 'i agree']);
      const modalAcceptTexts = new Set(["j'accepte", 'jaccepte', 'i agree', 'agree', 'accept', 'compris', 'got it']);
      const scanButtons = (root) => Array.from(root.querySelectorAll('button, a, [role="button"], [class*="close" i]'));
      const modalContainers = Array.from(document.querySelectorAll('[role="dialog"], [class*="modal"]'));
      for (const mc of modalContainers) {{
        const mr = rectOf(mc);
        if (!mr || mr.w < 140 || mr.h < 100) continue;
        const mTxt = norm(mc.textContent || '');
        if (!mTxt || mTxt.includes('suspended') || mTxt.includes('suspendu')) continue;
        for (const btn of scanButtons(mc)) {{
          const bt = norm(btn.textContent);
          const aria = norm(btn.getAttribute('aria-label') || '');
          const cls = norm(String(btn.className || ''));
          const br = rectOf(btn);
          if (!br) continue;
          if (
            modalAcceptTexts.has(bt)
            || aria.includes('close')
            || aria.includes('fermer')
            || (cls.includes('close') && br.w <= 64 && br.h <= 64)
            || ((bt === '×' || bt === '✕' || bt === 'x') && br.w <= 56 && br.h <= 56)
          ) {{
            dismissBtnRect = br;
            break;
          }}
        }}
        if (dismissBtnRect) break;
      }}
      if (!dismissBtnRect) {{
        const allRoots = [document];
        for (const el of document.querySelectorAll('*')) {{
          if (el.shadowRoot) allRoots.push(el.shadowRoot);
        }}
        for (const rt of allRoots) {{
          for (const btn of scanButtons(rt)) {{
            const bt = norm(btn.textContent);
            if (pledgeTexts.has(bt) || ((bodyTxt.includes('jouez équitablement') || bodyTxt.includes('play fair')) && modalAcceptTexts.has(bt))) {{
              const br = rectOf(btn);
              if (br) {{ dismissBtnRect = br; break; }}
            }}
          }}
          if (dismissBtnRect) break;
        }}
      }}
    }}
  }}
  if (dismissBtnRect) {{
    playBtnRect = null;
    timeOptionRect = null;
  }}

  const hasHttpError = (
    bodyTxt.includes('421 misdirected request') ||
    bodyTxt.includes('502 bad gateway') ||
    bodyTxt.includes('503 service unavailable') ||
    bodyTxt.includes('504 gateway') ||
    (!hasCaptcha && bodyTxt.includes('cloudflare') && bodyTxt.length < 220 && !playBtnRect && !timeSelectorRect && !hasLiveBoard)
  );

  return {{
    url,
    hasCaptcha,
    hasBanBanner,
    hasHttpError,
    username,
    needsLogin,
    hasLiveBoard,
    hasActiveTurnClock,
    hasLiveGameControls,
    hasResultBanner,
    inGame,
    gameOver,
    selectedTimeText,
    timeSelectorRect,
    timeOptionRect,
    moreOptionsRect,
    playBtnRect,
    cancelBtnRect,
    abortBtnRect,
    isSearching,
    dismissBtnRect,
  }};
}})()
"""


@dataclass
class _GameWatchdog:
    missing_since: Optional[float] = None
    turn_key: str = ""
    turn_deadline: float = 0.0
    max_turn_sec: float = 20.0

    def missing(self, now: float) -> bool:
        if self.missing_since is None:
            self.missing_since = now
        return now - self.missing_since >= 12.0

    def observe(self, key: str, our_turn: bool, clock: Optional[float], now: float) -> bool:
        self.missing_since = None
        if not our_turn:
            self.turn_key = ""
            return False
        if key != self.turn_key:
            self.turn_key = key
            budget = self.max_turn_sec if clock is None else min(self.max_turn_sec, max(3.0, clock * 0.25))
            self.turn_deadline = now + budget
        return now >= self.turn_deadline


@dataclass
class _LobbyRetry:
    attempts: int = 0
    refreshes: int = 0
    ready_at: float = 0.0

    def next_action(self, now: float) -> str:
        if now < self.ready_at:
            return "wait"
        if self.attempts >= 3:
            self.attempts = 0
            if self.refreshes >= 2:
                self.refreshes = 0
                self.ready_at = now + 60.0
                return "backoff"
            self.refreshes += 1
            self.ready_at = now + 3.0
            return "refresh"
        self.attempts += 1
        self.ready_at = now + 5.0
        return "click"


class _PowerRequestReasonContext(ctypes.Structure):
    _fields_ = [
        ("Version", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("SimpleReasonString", ctypes.c_wchar_p),
    ]


class _ExecutionStateGuard:
    """Keep Windows CPU/network awake while bots/app run (without blocking monitor sleep)."""

    _ES_CONTINUOUS = 0x80000000
    _ES_SYSTEM_REQUIRED = 0x00000001
    _POWER_REQUEST_SYSTEM_REQUIRED = 1
    _POWER_REQUEST_EXECUTION_REQUIRED = 3

    def __init__(self, reason: str = "") -> None:
        self._reason = str(reason or "").strip()
        self._handle: int | None = None
        self._active = False

    def _ensure_power_request(self) -> None:
        if sys.platform != "win32" or not self._reason or self._handle:
            return
        try:
            k32 = ctypes.windll.kernel32
            k32.PowerCreateRequest.restype = ctypes.c_void_p
            ctx = _PowerRequestReasonContext(0, 1, self._reason)
            handle = k32.PowerCreateRequest(ctypes.byref(ctx))
            if not handle or int(handle) == -1:
                return
            k32.PowerSetRequest(ctypes.c_void_p(handle), self._POWER_REQUEST_SYSTEM_REQUIRED)
            try:
                k32.PowerSetRequest(ctypes.c_void_p(handle), self._POWER_REQUEST_EXECUTION_REQUIRED)
            except Exception:
                pass
            self._handle = int(handle)
        except Exception:
            self._handle = None

    def _clear_power_request(self) -> None:
        handle = self._handle
        self._handle = None
        if sys.platform != "win32" or not handle:
            return
        try:
            k32 = ctypes.windll.kernel32
            h = ctypes.c_void_p(handle)
            for req_type in (self._POWER_REQUEST_EXECUTION_REQUIRED, self._POWER_REQUEST_SYSTEM_REQUIRED):
                try:
                    k32.PowerClearRequest(h, req_type)
                except Exception:
                    pass
            k32.CloseHandle(h)
        except Exception:
            pass

    @property
    def active(self) -> bool:
        return bool(self._active)

    def acquire(self) -> None:
        if sys.platform == "win32":
            self._ensure_power_request()
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(self._ES_CONTINUOUS | self._ES_SYSTEM_REQUIRED)
            except Exception:
                pass
        self._active = True

    def refresh(self) -> None:
        if self._active:
            self.acquire()

    def release(self) -> None:
        self._clear_power_request()
        if sys.platform == "win32":
            try:
                ctypes.windll.kernel32.SetThreadExecutionState(self._ES_CONTINUOUS)
            except Exception:
                pass
        self._active = False

    def set_active(self, active: bool) -> None:
        if active:
            self.acquire()
        elif self._active or self._handle:
            self.release()

    def __enter__(self) -> "_ExecutionStateGuard":
        self.acquire()
        return self

    def __exit__(self, *_args) -> None:
        self.release()


def _remaining_human_delay_after_engine(
    target_delay_sec: float,
    engine_elapsed_sec: float,
    deadline_remaining_sec: float,
    reserve_sec: float,
) -> float:
    """Subtract engine think duration from the target human delay so total move latency stays consistent."""
    rem_human = max(0.0, float(target_delay_sec) - max(0.0, float(engine_elapsed_sec)))
    max_safe = max(0.0, float(deadline_remaining_sec) - float(reserve_sec))
    return min(rem_human, max_safe)


class AutopilotWorker:
    """
    Isolated autonomous Chess.com player worker using its own CDP port (:9231),
    UnifiedEngineService, and humanized CDP Bézier mouse input.
    Supports both headless (--headless=new stealth) and visible window modes.
    """

    MAX_CDP_RECOVERY_FAILURES = 4
    MAX_DOM_UNAVAILABLE_SEC = 45.0
    MAX_MANUAL_GUARD_WAIT_SEC = 90.0

    def __init__(
        self,
        base_dir: Path,
        cfg: AppConfig,
        profile_entry: dict[str, str],
        on_state: Callable[[AutopilotState], None],
        on_log: Callable[[str, str], None],
        on_game_finished: Optional[Callable[[dict], None]] = None,
        get_manual_guard: Optional[Callable[[], dict | list[dict]]] = None,
        known_usernames: Optional[set[str]] = None,
        cdp_port: int = AUTOPILOT_CDP_PORT,
        credentials_provider: Optional[Callable[[], Optional[dict[str, str]]]] = None,
        on_ban_detected: Optional[Callable[[str], None]] = None,
        max_relogin_attempts: Optional[int] = None,
        can_rotate_in_pool: Optional[Callable[[], bool]] = None,
        next_tier_resolver: Optional[Callable[[int, int], Optional[int]]] = None,
        pool_backup_count_provider: Optional[Callable[[], int]] = None,
        proxy_server: str = "",
        should_yield_slot: Optional[Callable[[], bool]] = None,
        calibration_band_mode: bool = False,
        band_min: int = 1400,
        band_max: int = 1600,
    ) -> None:
        self.base_dir = base_dir
        self.cfg = cfg
        self.profile_entry = dict(profile_entry)
        self.on_state = on_state
        self.on_log = on_log
        self.on_game_finished = on_game_finished
        self.get_manual_guard = get_manual_guard
        self.known_usernames = {str(u).strip().lower() for u in (known_usernames or set()) if str(u).strip()}
        self.cdp_port = int(cdp_port)
        self.credentials_provider = credentials_provider
        self.on_ban_detected = on_ban_detected
        self.can_rotate_in_pool = can_rotate_in_pool
        self.next_tier_resolver = next_tier_resolver
        self.pool_backup_count_provider = pool_backup_count_provider
        # Proxies are reserved for account creation. Live games always use the local IP.
        self.proxy_server = ""
        self.should_yield_slot = should_yield_slot
        self._calibration_band_mode: bool = bool(calibration_band_mode)
        self._band_min: int = int(band_min)
        self._band_max: int = int(band_max)
        if self._band_min > self._band_max:
            self._band_min, self._band_max = self._band_max, self._band_min
        if max_relogin_attempts is None:
            self.max_relogin_attempts = max(0, int(getattr(cfg, "autopilot_max_relogin_attempts", 3) or 0))
        else:
            self.max_relogin_attempts = max(0, int(max_relogin_attempts))
        self._relogin_attempts = 0
        self._relogin_backoff_sec = (4.0, 10.0, 22.0)
        self._last_white_opening = ""
        self._last_black_opening = ""
        self._last_api_rating: Optional[int] = None
        self._live_board_rating: Optional[int] = None

        self.stop_event = threading.Event()
        self.stop_after_game_event = threading.Event()
        self.reader = ChessComReader()
        self.engines = UnifiedEngineService()
        self.tracker = GameTracker(
            history_dir=base_dir / "history",
            play_mode="autopilot",
            profile_id=profile_entry.get("id", "default"),
            username=profile_entry.get("username", ""),
        )

        tc = cfg.autopilot_time_control if cfg.autopilot_time_control in TIME_CONTROL_META else "10"
        meta = TIME_CONTROL_META[tc]
        self.state = AutopilotState(
            running=True,
            status="Démarrage...",
            phase="launching",
            profile_id=profile_entry.get("id", "default"),
            username=profile_entry.get("username", ""),
            headless=bool(cfg.autopilot_headless),
            time_control=tc,
            category=meta["category"],
            target_elo=int(cfg.autopilot_target_elo),
            target_winrate=int(cfg.autopilot_target_winrate),
            max_games=int(cfg.autopilot_max_games),
            calibration_band_mode=bool(self._calibration_band_mode),
            band_min=int(self._band_min),
            band_max=int(self._band_max),
        )
        self._thread: Optional[threading.Thread] = None
        self._recent_delays: list[float] = []
        self._game_winrate_roll: int = random.randint(0, 99)
        self._active_cdp_port: int = self.cdp_port
        self._profile_dir: Path = (self.base_dir / self.profile_entry.get("dir", "browser_profile")).resolve()
        self._last_search_ended_at: float = 0.0
        self._last_dom_ok_at: float = 0.0
        self._is_reconnecting: bool = False
        self._cdp_cleaned_up: bool = False
        self._recoveries = 0
        self._recovery_position_key = ""
        self._last_snapshot: Optional[BoardSnapshot] = None
        self._last_dom: dict = {}
        self._events = deque(maxlen=40)
        self._primary_tc: str = tc
        self._primary_category: str = meta["category"]
        self._primary_target_elo: int = int(cfg.autopilot_target_elo)
        self._calibration_queue: deque[str] = deque()
        self._calibration_stage: str = ""
        self._calibration_checked: bool = False
        self._stage_games_played: int = 0
        self._stint_games_played: int = 0
        self._stage_attempts: int = 0
        self._stage_ratings: dict[str, int] = {}
        self._primary_completed_rating: Optional[int] = None
        self._initial_category_games: int = 0
        self._opening_loss_capped: bool = False
        self._opening_loss_immediate_sell: bool = False
        self._ap_cfg: Optional[AppConfig] = None
        self._get_winrate_plan()

    def set_primary_target_elo(self, target_elo: int) -> None:
        """Safely update the active primary goal ELO and recalibrate strength ceiling."""
        tgt = max(800, int(target_elo))
        self._primary_target_elo = tgt
        self.state.target_elo = tgt
        if self.cfg is not None:
            self.cfg.autopilot_target_elo = tgt
        in_calib = bool(getattr(self, "_calibration_stage", ""))
        eff_wr = effective_autopilot_winrate(self.state.target_winrate, tgt, in_calibration=in_calib)
        ap_cfg = getattr(self, "_ap_cfg", None)
        if ap_cfg is not None:
            ap_cfg.target_winrate = eff_wr
            if not in_calib:
                ap_cfg.custom_elo = max(1200, min(2600, tgt + (250 if eff_wr == 100 else 150)))
        self._get_winrate_plan()

    def _maybe_cap_target_on_opening_loss(
        self,
        current_rating: Optional[int],
        *,
        initial_category_games: Optional[int] = None,
    ) -> bool:
        """Stop climbing and trigger immediate $0.08 sale (1200+/1300+ bundle) when a fresh account loses its very first game."""
        if getattr(self, "_calibration_band_mode", False):
            return False
        if not bool(getattr(self.cfg, "autopilot_sell_on_opening_loss", True)):
            return False
        if getattr(self, "_calibration_stage", "") or self._opening_loss_capped:
            return False
        if int(getattr(self, "_primary_target_elo", self.state.target_elo) or 0) < 1600:
            return False
        lost_first_in_session = (
            int(getattr(self, "_initial_category_games", 0) or 0) == 0
            and self.state.games_played == 1
            and self.state.losses == 1
            and self.state.wins == 0
            and self.state.draws == 0
            and (current_rating is None or int(current_rating) < 1600)
        )
        lost_first_before_session = (
            initial_category_games is not None
            and initial_category_games <= 1
            and isinstance(current_rating, int)
            and 0 < current_rating < 1490
        )
        if not (lost_first_in_session or lost_first_before_session):
            return False
        sell_elo = (
            max(600, min(1599, int(current_rating)))
            if (isinstance(current_rating, int) and current_rating > 0)
            else 1350
        )
        self._opening_loss_capped = True
        self._opening_loss_immediate_sell = True
        self.state.opening_loss_immediate_sell = True
        self.set_primary_target_elo(sell_elo)
        self._log(
            f"Défaite sur la toute 1re partie — mise en vente immédiate à l'ELO actuel (~{sell_elo} ELO · $0.08, annonce groupée).",
            "warn",
        )
        self._emit_state()
        return True

    def _maybe_upgrade_near_bracket_target(self, current_rating: Optional[int]) -> Optional[int]:
        """Raise primary target ELO live when a post-game rating jump lands close to the next tier."""
        if getattr(self, "_calibration_stage", "") or getattr(self, "_opening_loss_capped", False):
            return None
        if not isinstance(current_rating, int) or current_rating < 2000:
            return None
        resolver = getattr(self, "next_tier_resolver", None)
        if not callable(resolver):
            return None
        cur_target = int(getattr(self, "_primary_target_elo", 2000) or 2000)
        try:
            new_tgt = resolver(int(current_rating), cur_target)
        except Exception:
            return None
        if not isinstance(new_tgt, int) or new_tgt <= max(int(current_rating), cur_target):
            return None
        self.set_primary_target_elo(new_tgt)
        self._log(
            f"Saut ELO proche du palier supérieur ({current_rating} ELO) — objectif relevé automatiquement à {new_tgt} ELO !",
            "ok",
        )
        if hasattr(self, "_emit_state"):
            self._emit_state()
        return int(new_tgt)

    def _write_incident(self, reason: str, action: str) -> None:
        snapshot = self._last_snapshot
        position = None
        if snapshot:
            raw_fen = (
                f"{snapshot.fen_placement} {'w' if snapshot.turn else 'b'} "
                f"{snapshot.castling_fen or '-'} {self.tracker.ep_square or '-'} 0 1"
            )
            try:
                status = int(chess.Board(raw_fen).status())
            except ValueError:
                status = None
            position = {
                "fen": raw_fen, "status": status, "source": snapshot.position_source,
                "ply": snapshot.ply_count, "san_tail": snapshot.san_moves[-10:],
                "my_clock_sec": snapshot.my_clock_sec,
                "opp_clock_sec": snapshot.opp_clock_sec,
            }
        record = {
            "timestamp_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
            "my_username": self.state.username,
            "profile_id": self.state.profile_id,
            "cdp_port": self._active_cdp_port,
            "game_url": self.tracker.last_game_url,
            "ply": self.state.current_ply,
            "reason": reason,
            "action": action,
            "recovery_attempt": self._recoveries,
            "position": position,
            "reader": self.reader.last_diagnostics if isinstance(self.reader.last_diagnostics, dict) else {},
            "dom": {key: self._last_dom.get(key) for key in
                    ("inGame", "isSearching", "needsLogin", "hasCaptcha", "hasBanBanner")},
            "recent_events": list(self._events),
        }
        try:
            folder = self.base_dir / "history" / "incidents"
            folder.mkdir(parents=True, exist_ok=True)
            self.tracker._write_archive_json(folder / f"incident_{uuid4().hex}.json", record)
        except OSError:
            logging.exception("Sauvegarde du diagnostic impossible")

    def _stop_on_game_fault(self, reason: str) -> None:
        self.state.phase = "error"
        self.state.status = f"Session arrêtée : {reason}"
        self.state.current_source_text = "Intervention requise avant une nouvelle session"
        self._write_incident(reason, "stop")
        self.tracker.archive_current_game()
        self._log(f"{self.state.username} · port {self._active_cdp_port} · {reason}", "error")

    def _js_click_at_point(self, x_val: float, y_val: float) -> bool:
        """Fallback DOM click at (x, y) when synthetic CDP mouse clicks fail or miss."""
        js = (
            "(() => {"
            f" const el = document.elementFromPoint({x_val:.2f}, {y_val:.2f});"
            " if (!el) return false;"
            " const btn = el.closest('button, a, [role=\"button\"], [data-cy]') || el;"
            " if (typeof btn.click === 'function') { btn.click(); return true; }"
            " return false;"
            "})()"
        )
        return bool(self.reader.evaluate_js(js))

    def _click_dom_rect(self, rect: dict, *, js_fallback: bool = False) -> bool:
        """Scroll target element into viewport if clipped (headless safety) before human CDP click."""
        if not isinstance(rect, dict):
            return False
        raw_x, raw_y = rect.get("x"), rect.get("y")
        if not isinstance(raw_x, (int, float)) or not isinstance(raw_y, (int, float)):
            return False
        x_val, y_val = float(raw_x), float(raw_y)
        if not (math.isfinite(x_val) and math.isfinite(y_val)) or x_val < 0 or y_val < 0:
            return False
        w_val, h_val = rect.get("w"), rect.get("h")
        jitter = 4
        if isinstance(w_val, (int, float)) and isinstance(h_val, (int, float)):
            if float(w_val) <= 0 or float(h_val) <= 0:
                return False
            jitter = min(4, max(1, int(min(float(w_val), float(h_val)) * 0.2)))
        if self.reader.scroll_y_into_viewport(y_val):
            self._wait(0.25)
            return False
        clicked = bool(self.reader.human_cdp_click((x_val, y_val), jitter_px=jitter, cancel_event=self.stop_event))
        if (not clicked or js_fallback) and self.reader.is_connected():
            if self._js_click_at_point(x_val, y_val):
                return True
        return clicked

    def _cleanup_frozen_cdp(self, cdp_port: int) -> None:
        """Close reader and terminate any hung Chrome instance on `cdp_port` so the slot is freed."""
        self._cdp_cleaned_up = True
        try:
            self.reader.close()
        except Exception:
            pass
        try:
            close_cdp_browser(f"http://127.0.0.1:{int(cdp_port)}", timeout=2.0)
        except Exception:
            pass

    def _ensure_cdp_or_relaunch(self, target_url: str) -> bool:
        """Attach to running Chrome CDP, probe JS responsiveness, or relaunch headless Chrome cleanly."""
        cdp_url = f"http://127.0.0.1:{self._active_cdp_port}"
        attached = False
        try:
            self.reader.attach_cdp(cdp_url)
            attached = True
        except Exception:
            attached = False
        if attached:
            probe = self.reader.evaluate_js("1", timeout=1.5)
            if probe is not None and probe is not False:
                return True
            if not self.state.headless:
                return False
            self._log("Chrome sans fenêtre figé (JS inactif) — relance propre sur le profil...", "info")
        else:
            if not self.state.headless:
                return False
            self._log("Chrome sans fenêtre injoignable — relance propre sur le profil...", "info")
        try:
            self.reader.close()
            close_cdp_browser(cdp_url, timeout=3.0)
            self.reader.launch_stealth_browser(
                url=target_url or "https://www.chess.com/play/online",
                profile_dir=self._profile_dir,
                headless=self.state.headless,
                cdp_port=self._active_cdp_port,
                bring_front=False,
                proxy_server=self.proxy_server,
            )
            self._cdp_cleaned_up = False
            self._wait(1.8)
            return self.reader.is_connected()
        except Exception:
            logging.exception("Relance Chrome sans fenêtre échouée")
            return False

    def _recover_game(self, reason: str, watchdog: _GameWatchdog) -> bool:
        if self.stop_event.is_set():
            return False
        if self._recoveries >= 3:
            self._stop_on_game_fault(f"{reason} — trois récupérations ont échoué")
            return False
        self._recoveries += 1
        if not self._recovery_position_key and self._last_snapshot:
            snapshot = self._last_snapshot
            self._recovery_position_key = (
                f"{snapshot.game_url.split('?')[0]}|{snapshot.fen_placement}|{snapshot.turn}"
            )
        self._write_incident(reason, "reconnect")
        self.state.phase = "recovering"
        self.state.status = f"Récupération de la partie ({self._recoveries}/3)..."
        self._log(f"Récupération CDP ({self._recoveries}/3) : {reason}", "info")
        self.tracker.ep_square = None
        self.reader._san_desync_count = 0
        self.reader._miss_count = 0
        try:
            game_url = (self._last_snapshot.game_url if self._last_snapshot and self._last_snapshot.game_url else "https://www.chess.com/play/online")
            attached = self._ensure_cdp_or_relaunch(game_url)
            if attached and not self.state.headless:
                self.reader.send_cdp("Page.bringToFront", timeout=1.0)
            if attached and self._recoveries >= 2 and self._last_snapshot and self._last_snapshot.game_url:
                self._log("Actualisation de la page de partie suite à désynchronisation DOM...", "info")
                self.reader.navigate(self._last_snapshot.game_url)
                self._wait(1.6)
        except Exception:
            logging.exception("Reconnexion de la partie impossible")
        watchdog.missing_since = None
        watchdog.turn_key = ""
        watchdog.turn_deadline = 0.0
        return True

    def _notify_ban(self, reason: str = "chesscom_banner") -> None:
        if self.on_ban_detected is not None:
            try:
                self.on_ban_detected(reason)
            except Exception:
                pass

    def _check_post_game_ban(self, wdl_fr: str) -> bool:
        """Stop immediately after defeat or every few finished games if Chess.com closed the account."""
        should_probe = (wdl_fr == "Défaite") or (self.state.games_played > 0 and self.state.games_played % 4 == 0)
        if not should_probe:
            return False
        if self._check_chesscom_account_closed():
            self._notify_ban("chesscom_closed")
            self.state.phase = "error"
            self.state.status = "Compte banni / fermé détecté"
            self._log("Compte fermé/banni détecté après la partie — arrêt automatique.", "error")
            return True
        return False

    def _check_chesscom_account_closed(self, username: str = "") -> bool:
        """Check Chess.com public API + /member/<user> web page (never called during live play)."""
        uname = str(username or self.state.username or "").strip().lower()
        if not uname:
            return False
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ChessAssistantPro/1.0"}
        try:
            r = requests.get(
                f"https://api.chess.com/pub/player/{uname}",
                headers=headers,
                timeout=4,
            )
            if r.status_code in (403, 410):
                return True
            if r.ok:
                st = str((r.json() or {}).get("status") or "").lower()
                if any(tok in st for tok in ("closed", "ban", "suspend", "disabled")):
                    return True
        except Exception:
            pass
        try:
            w = requests.get(
                f"https://www.chess.com/member/{uname}",
                headers=headers,
                timeout=4,
                allow_redirects=True,
            )
            if w.status_code in (403, 410):
                return True
            if w.ok:
                closed, _ = is_chesscom_member_closed_html(getattr(w, "url", ""), getattr(w, "text", ""))
                if closed:
                    return True
        except Exception:
            pass
        return False

    def _attempt_auto_relogin(self, inspect_js: str) -> str:
        """
        Attempt bounded automatic Chess.com login using stored credentials when disconnected.
        Returns 'logged_in', 'captcha', 'banned', or 'failed'. Never bypasses CAPTCHA/2FA.
        """
        if self.stop_event.is_set():
            return "failed"
        if self._check_chesscom_account_closed():
            self._notify_ban("chesscom_closed")
            self._log("Compte fermé/banni confirmé sur Chess.com — arrêt et passage au suivant.", "error")
            return "banned"
        if self.max_relogin_attempts <= 0:
            return "failed"
        creds = None
        if self.credentials_provider is not None:
            try:
                creds = self.credentials_provider()
            except Exception:
                creds = None
        login_id = ""
        login_pw = ""
        if isinstance(creds, dict):
            login_id = str(
                creds.get("chess_login")
                or creds.get("chess_email")
                or creds.get("email")
                or creds.get("chess_username")
                or creds.get("username")
                or ""
            ).strip()
            login_pw = str(creds.get("chess_password") or creds.get("email_password") or creds.get("mail_password") or "")
        if not login_id or not login_pw:
            self._log(
                "Session déconnectée et identifiants absents du coffre/réserve — reconnexion manuelle requise.",
                "warn",
            )
            return "failed"

        login_js = build_chesscom_login_js(login_id, login_pw)
        while not self.stop_event.is_set() and self._relogin_attempts < self.max_relogin_attempts:
            if self._check_chesscom_account_closed():
                self._notify_ban("chesscom_closed")
                self._log("Compte fermé/banni confirmé sur Chess.com — arrêt et passage au suivant.", "error")
                return "banned"
            self._relogin_attempts += 1
            backoff = self._relogin_backoff_sec[min(self._relogin_attempts - 1, len(self._relogin_backoff_sec) - 1)]
            self.state.phase = "relogin"
            self.state.status = f"Reconnexion auto ({self._relogin_attempts}/{self.max_relogin_attempts})..."
            self._emit_state()
            self._log(
                f"Session déconnectée détectée — tentative de reconnexion auto ({self._relogin_attempts}/{self.max_relogin_attempts})...",
                "info",
            )
            wait_sec = min(backoff, 2.5) if self._relogin_attempts == 1 else backoff
            if self._wait(wait_sec):
                return "failed"

            try:
                self.reader.navigate("https://www.chess.com/login")
            except Exception:
                if not self._ensure_cdp_or_relaunch("https://www.chess.com/login"):
                    continue

            if self._wait(2.2):
                return "failed"

            submitted = False
            deadline = time.monotonic() + 18.0
            while not self.stop_event.is_set() and time.monotonic() < deadline:
                dom = self.reader.evaluate_js(inspect_js)
                if isinstance(dom, dict):
                    if dom.get("hasCaptcha"):
                        return "captcha"
                    if dom.get("hasBanBanner"):
                        self._notify_ban("chesscom_banner_relogin")
                        self._log("Bannière de fermeture/suspension détectée à la connexion — arrêt immédiat.", "error")
                        return "banned"
                    uname = str(dom.get("username") or "").strip()
                    if uname:
                        if self.state.username and uname.casefold() != self.state.username.casefold():
                            self._log(
                                f"Reconnexion annulée : pseudo connecté ({uname}) différent du profil ({self.state.username}).",
                                "error",
                            )
                            return "failed"
                        self.state.username = uname
                        try:
                            self.reader.persist_session_cookies()
                        except Exception:
                            pass
                        self._relogin_attempts = 0
                        self._log(f"Reconnexion automatique réussie pour @{uname} !", "ok")
                        if "/play/online" not in str(dom.get("url") or "").lower():
                            self.reader.navigate("https://www.chess.com/play/online")
                            self._wait(1.6)
                        return "logged_in"

                if not submitted:
                    lres = self.reader.evaluate_js(login_js)
                    if isinstance(lres, dict):
                        st = str(lres.get("state") or "")
                        if st == "captcha":
                            return "captcha"
                        if st == "banned":
                            self._notify_ban("chesscom_login_banned")
                            self._log("Compte fermé/suspendu signalé sur /login — arrêt immédiat.", "error")
                            return "banned"
                        if st == "two_factor":
                            self._log("Double authentification (2FA) demandée sur Chess.com — intervention manuelle requise.", "warn")
                            return "failed"
                        if st == "bad_credentials":
                            if self._check_chesscom_account_closed():
                                self._notify_ban("chesscom_closed")
                                self._log("Compte fermé/banni détecté après refus de connexion — arrêt immédiat.", "error")
                                return "banned"
                            self._log("Identifiants Chess.com refusés (mot de passe incorrect).", "error")
                            return "failed"
                        if st == "submitted":
                            submitted = True
                if self._wait(0.9):
                    return "failed"
        if not self.stop_event.is_set() and self._check_chesscom_account_closed():
            self._notify_ban("chesscom_closed")
            self._log("Compte fermé/banni confirmé après déconnexion — arrêt et passage au suivant.", "error")
            return "banned"
        return "failed"

    def get_guard_snapshot(self) -> dict:
        """Thread-safe matchmaking guard state for cross-account anti self-match."""
        tc_lbl = TIME_CONTROL_META.get(self.state.time_control, {}).get("label", self.state.time_control)
        now = time.monotonic()
        dom_fresh = self._last_dom_ok_at <= 0.0 or (now - self._last_dom_ok_at) <= 12.0
        alive = bool(self.state.running and dom_fresh and not self._is_reconnecting)
        return {
            "connected": alive,
            "searching": bool(alive and self.state.phase == "searching"),
            "in_game": bool(self.state.running and dom_fresh and self.state.phase in ("playing", "recovering")),
            "selected_time": tc_lbl,
            "username": self.state.username,
            "search_ended_at": self._last_search_ended_at,
            "updated_at": self._last_dom_ok_at if self._last_dom_ok_at > 0.0 else now,
        }

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run_loop, name="AutopilotWorker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def request_stop_after_game(self) -> None:
        """Let the current live game finish cleanly, then stop without starting a new game."""
        self.stop_after_game_event.set()
        self.state.stop_after_game = True
        self._log("Arrêt programmé après la partie en cours (le bot finit sa partie puis s'arrête).", "warn")
        self._emit_state()

    def join(self, timeout: float = 4.0) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _emit_state(self) -> None:
        try:
            self.on_state(AutopilotState(**self.state.to_dict()))
        except Exception:
            pass

    def _log(self, msg: str, kind: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        self.state.last_message = msg
        self._events.append({"time": ts, "message": msg})
        logging.info("Autopilot [%s:%s] %s", self.state.username or self.state.profile_id, self._active_cdp_port, msg)
        try:
            self.on_log(line, kind)
        except Exception:
            pass
        self._emit_state()

    def _wait(self, sec: float) -> bool:
        """Sleep up to `sec` seconds; return True if interrupted by stop_event."""
        return self.stop_event.wait(timeout=max(0.0, sec))

    def _wait_clear_of_manual_search(self) -> bool:
        """Pause cleanly while manual browser is searching in an overlapping pool; return False if stopped."""
        started_at = time.monotonic()
        warned = False
        while not self.stop_event.is_set():
            guard_state = self.get_manual_guard() if (self.get_manual_guard and self._active_cdp_port != 9229) else None
            c_hit, c_reason = has_search_collision(self.state.time_control, guard_state)
            if not c_hit:
                return True
            if (time.monotonic() - started_at) >= self.MAX_MANUAL_GUARD_WAIT_SEC:
                if not warned:
                    self._log(f"Attente garde-fou manuel dépassée ({int(self.MAX_MANUAL_GUARD_WAIT_SEC)}s) — reprise.", "warn")
                    warned = True
                return True
            self.state.status = f"Attente fin recherche compte manuel ({c_reason})..."
            self._emit_state()
            if self._wait(1.0):
                return False
        return False

    def _sync_tracker_ctx(self, bot_elo: int) -> None:
        self.tracker.set_engine_context(
            "elo_custom",
            bot_elo,
            False,
            self.cfg.autopilot_stealth_preset,
        )

    def _refresh_official_rating(
        self,
        tc_meta: dict,
        fallback_rating: Optional[int] = None,
        force_web_stats: bool = False,
    ) -> Optional[int]:
        if isinstance(fallback_rating, int) and fallback_rating > 0:
            self._live_board_rating = fallback_rating
        live_r = getattr(self, "_live_board_rating", None)
        last_api = getattr(self, "_last_api_rating", None)
        cat = str(tc_meta.get("category") or self.state.category or "blitz")
        if self.state.username:
            r = None
            web_zero_games = False
            if force_web_stats:
                try:
                    wb = fetch_chesscom_account_badge(self.state.username, timeout=3.0, include_web_stats=True) or {}
                    wr = (wb.get("ratings") or {}).get(cat)
                    gc_val = (wb.get("game_counts") or {}).get(cat)
                    has_games = True if gc_val is None else int(gc_val) > 0
                    if wb.get("profile_verified") and gc_val is not None and int(gc_val) <= 0:
                        web_zero_games = True
                    if isinstance(wr, int) and wr > 0 and has_games:
                        r = wr
                except Exception:
                    r = None
            if r is None and not web_zero_games:
                r = fetch_chesscom_category_rating(self.state.username, tc_meta["api_key"])
            if r is not None:
                # Chess.com's public /stats API lags up to ~15 min behind live games.
                # If we have a fresher live rating from the board and the API still returns
                # the exact same stale number as before, keep the fresher live rating.
                if live_r is not None and last_api is not None and r == last_api and live_r != r:
                    chosen = live_r
                else:
                    self._last_api_rating = r
                    chosen = r
                self.state.current_rating = chosen
                self._stage_ratings[cat] = int(chosen)
                if self.state.start_rating is None and not self._calibration_stage:
                    self.state.start_rating = chosen
                return chosen
            if web_zero_games and self._calibration_stage:
                return self.state.current_rating
        if live_r is not None:
            self.state.current_rating = live_r
            if not self._calibration_stage:
                self._stage_ratings[cat] = int(live_r)
            if self.state.start_rating is None and not self._calibration_stage:
                self.state.start_rating = live_r
        return self.state.current_rating

    def _finalize_completed_game_rating(
        self,
        tc_meta: dict,
        *,
        wdl_fr: str,
        fallback_rating: Optional[int],
        wait_for_sync: bool = False,
    ) -> bool:
        """
        Sync live rating after a finished game, retry once on stale W/L cache,
        log outcome, and return True if post-game ban requires stopping.
        """
        prev_r = self.state.current_rating
        if wait_for_sync and not self.stop_event.is_set():
            # Give Chess.com ~1.6-2.4s to commit the post-game ELO delta to /callback/member/stats
            self._wait(random.uniform(1.6, 2.4))
        new_r = self._refresh_official_rating(
            tc_meta,
            fallback_rating=fallback_rating,
            force_web_stats=bool(self._calibration_stage),
        )
        if (
            wdl_fr in ("Victoire", "Défaite")
            and isinstance(prev_r, int)
            and new_r == prev_r
            and not self.stop_event.is_set()
        ):
            if not self._wait(1.2):
                retry_r = self._refresh_official_rating(
                    tc_meta,
                    fallback_rating=fallback_rating,
                    force_web_stats=bool(self._calibration_stage),
                )
                if isinstance(retry_r, int) and retry_r > 0:
                    new_r = retry_r
        if self.state.headless:
            self.reader.persist_session_cookies()
        self._log(
            f"Partie #{self.state.games_played} : {wdl_fr} · "
            f"ELO : {new_r if new_r is not None else '?'} · "
            f"Session : {self.state.wins}V/{self.state.draws}N/{self.state.losses}D",
            "ok" if wdl_fr == "Victoire" else "info",
        )
        return bool(self._check_post_game_ban(wdl_fr))

    def _pick_varied_white_opening(self) -> str:
        """Rotate sound human first moves across games to avoid repetitive 1-move account signatures."""
        pool = [("e4", 0.44), ("d4", 0.30), ("c4", 0.13), ("Nf3", 0.13)]
        choices = [m for (m, _) in pool if m != self._last_white_opening] or [m for (m, _) in pool]
        weights = [w for (m, w) in pool if m in choices]
        picked = random.choices(choices, weights=weights, k=1)[0]
        self._last_white_opening = picked
        return picked

    def _configure_game_strength(self, cfg: AppConfig, snap: BoardSnapshot) -> None:
        plan = self._get_winrate_plan(snap.opp_rating)
        cfg.custom_elo = plan["winrate_baseline_elo"]
        cfg.target_winrate = int(plan.get("target_winrate") or self.state.target_winrate)
        if str(self.cfg.opening_repertoire_white or "e4").strip().lower() in ("auto", "e4", ""):
            cfg.opening_repertoire_white = self._pick_varied_white_opening()
        else:
            cfg.opening_repertoire_white = self.cfg.opening_repertoire_white
        cfg.opening_repertoire_black = self.cfg.opening_repertoire_black or "auto"
        cfg.gaming_mode_enabled = bool(getattr(self.cfg, "gaming_mode_enabled", False))
        self._sync_tracker_ctx(cfg.custom_elo)
        self.tracker._cfg_context.update(plan)
        self.tracker.profile_username = self.state.username
        in_calib = bool(getattr(self, "_calibration_stage", ""))
        eff_target = int(plan.get("target_winrate") or (100 if in_calib else self.state.target_winrate))
        observed = plan["winrate_observed_pct"]
        actual = f"{observed:.1f}%" if observed is not None else "en cours de calibration"
        calib_tag = (
            f" (bande {self._band_min}-{self._band_max})" if getattr(self, "_calibration_band_mode", False) else (
                " (calibration 100%)" if in_calib else (
                    f" (anti-ban {self._primary_target_elo})" if (not in_calib and is_high_elo_target(self._primary_target_elo)) else ""
                )
            )
        )
        self._log(
            f"Objectif {eff_target}%{calib_tag} · observé {actual} "
            f"sur {plan['winrate_sample_size']} parties terminées · "
            f"niveau de départ {cfg.custom_elo} ELO"
        )

    def _maybe_override_calibration_band_move(self, board: chess.Board, res) -> Optional[str]:
        """When calibrating ~1500 and rated well above the band, pick natural weak moves so Stockfish Skill Level 0 doesn't accidentally win."""
        if not getattr(self, "_calibration_band_mode", False):
            return None
        b_min = int(getattr(self, "_band_min", 1400))
        b_max = int(getattr(self, "_band_max", 1600))
        mid = (b_min + b_max) // 2
        cur = self.state.current_rating
        if not isinstance(cur, int) or cur < mid + 60:
            return None
        if board.ply() < 10:
            return None
        legal = list(board.legal_moves)
        if len(legal) <= 1:
            return None
        best_uci = res.candidates[0].uci if getattr(res, "candidates", None) else res.selected_move
        eval_cp = getattr(res, "true_eval_cp", None)
        opp_color = not board.turn
        non_best = [m for m in legal if m.uci() != best_uci]
        quiet = [m for m in non_best if not board.is_capture(m) and not board.gives_check(m)]
        # When even or ahead, allow a piece blunder onto an attacked square so the game actually flips toward 1400-1600.
        if eval_cp is None or eval_cp > -200:
            piece_hangs = [
                m for m in quiet
                if board.piece_type_at(m.from_square) in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN)
                and board.is_attacked_by(opp_color, m.to_square)
            ]
            if piece_hangs:
                return random.choice(piece_hangs).uci()
            any_hangs = [m for m in quiet if board.is_attacked_by(opp_color, m.to_square)]
            if any_hangs:
                return random.choice(any_hangs).uci()
        # Otherwise pick the weakest evaluated candidate or a quiet non-best legal move so the opponent converts cleanly.
        cands = [c for c in (getattr(res, "candidates", None) or []) if c.eval_cp is not None]
        if len(cands) >= 2:
            worst = min(cands, key=lambda c: c.eval_cp)
            if worst.uci != best_uci:
                return worst.uci
        if quiet:
            return random.choice(quiet).uci()
        return random.choice(non_best).uci() if non_best else None

    def _get_winrate_plan(self, opponent_rating: Optional[int] = None) -> dict:
        opponent_elo = opponent_rating or self.state.current_rating or 1500
        if getattr(self, "_calibration_band_mode", False):
            b_min = int(getattr(self, "_band_min", 1400))
            b_max = int(getattr(self, "_band_max", 1600))
            mid = (b_min + b_max) // 2
            cur = self.state.current_rating if (isinstance(self.state.current_rating, int) and self.state.current_rating > 0) else mid
            opp = int(opponent_elo or mid)
            # Note: engines.py maps <1320 to Stockfish Skill Level 0..4 and >=1320 to UCI_Elo (which beats ~1700-1850 Chess.com Blitz).
            # Never scale downward strength with `opp - 350`, otherwise a rising account plays stronger UCI_Elo and keeps climbing.
            if cur >= mid + 60:
                elo = 800   # Skill Level 0 — real loss steering back into 1400-1600
                twr = 5
            elif cur >= mid + 25:
                elo = 920   # Skill Level 0 — gentle drop toward 1500
                twr = 15
            elif cur <= mid - 60:
                elo = min(2100, max(1500, opp + 250))
                twr = 100
            elif cur <= mid - 25:
                elo = min(1900, max(1350, opp + 120))
                twr = 85
            elif self.state.wins > self.state.losses:
                elo = 920   # Skill Level 0 — balance wins down
                twr = 25
            elif self.state.losses > self.state.wins:
                elo = min(1900, max(1350, opp + 120))
                twr = 80
            else:
                elo = 1100  # Skill Level 2 — closer to human ~1500 Blitz parity than UCI_Elo 1500
                twr = 50
            played = int(self.state.games_played or 0)
            obs_pct = round(100.0 * int(self.state.wins or 0) / played, 1) if played > 0 else None
            plan = {
                "winrate_observed_pct": obs_pct,
                "winrate_sample_size": played,
                "winrate_baseline_elo": int(elo),
                "winrate_limited": False,
                "target_winrate": int(twr),
            }
            self.state.winrate_observed_pct = plan["winrate_observed_pct"]
            self.state.winrate_sample_size = plan["winrate_sample_size"]
            self.state.winrate_baseline_elo = plan["winrate_baseline_elo"]
            self.state.winrate_limited = False
            return plan

        history = self.tracker._load_persistent_history()
        in_calib = bool(getattr(self, "_calibration_stage", ""))
        goal_ref = getattr(self, "_primary_target_elo", self.state.target_elo) or self.state.target_elo
        eff_target = effective_autopilot_winrate(self.state.target_winrate, goal_ref, in_calibration=in_calib)
        elo_pad = 150 if eff_target != 100 else 250
        if in_calib:
            # Placement opponents usually start around ~1500 (~2050-2200 UCI edge),
            # but scale up to 2400 when matched against a 2050-2200+ opponent (e.g. Bullet 2|1).
            cal_ceiling = max(2050, min(2400, int(opponent_elo or 1500) + 350))
        elif is_high_elo_target(goal_ref):
            cal_ceiling = high_elo_ceiling(goal_ref, opponent_elo, self.state.current_rating)
        else:
            cal_ceiling = max(1200, min(2600, int(goal_ref) + elo_pad))
        plan = plan_game_strength(
            history,
            username=self.state.username,
            profile_id=self.state.profile_id,
            time_control=self.state.time_control,
            target=eff_target,
            opponent_elo=opponent_elo,
            ceiling=cal_ceiling,
        )
        self.state.winrate_observed_pct = plan["winrate_observed_pct"]
        self.state.winrate_sample_size = plan["winrate_sample_size"]
        self.state.winrate_baseline_elo = plan["winrate_baseline_elo"]
        self.state.winrate_limited = plan["winrate_limited"]
        return plan

    def _check_remaining_calibration_stages(self) -> list[str]:
        """Inspect Chess.com profile stats to determine missing Bullet (2|1) and Rapid (10 min) placement games."""
        uname = str(self.state.username or "").strip()
        if not uname:
            return []
        badge: dict = {}
        try:
            badge = fetch_chesscom_account_badge(uname, timeout=4.0, include_web_stats=True) or {}
        except Exception:
            badge = {}
        game_counts = (badge.get("game_counts") or {}) if isinstance(badge, dict) else {}
        ratings = (badge.get("ratings") or {}) if isinstance(badge, dict) else {}
        if not badge.get("profile_verified") and not game_counts and not ratings:
            # Fail safe on brand-new / offline profile: run any placement stage not yet played this session
            return [m for m in ("bullet", "rapid") if m not in self._stage_ratings]
        pending: list[str] = []
        if int(game_counts.get("bullet") or 0) <= 0 and "bullet" not in self._stage_ratings:
            pending.append("bullet")
        else:
            br = ratings.get("bullet")
            if isinstance(br, int) and br > 0:
                self._stage_ratings["bullet"] = br
        if int(game_counts.get("rapid") or 0) <= 0 and "rapid" not in self._stage_ratings:
            pending.append("rapid")
        else:
            rr = ratings.get("rapid")
            if isinstance(rr, int) and rr > 0:
                self._stage_ratings["rapid"] = rr
        return pending

    def _verify_profile_ratings_before_done(self) -> dict[str, int]:
        """
        Navigate Chrome to /member/<username> (if connected) and query live Chess.com profile stats
        to capture exact Blitz, Bullet, and Rapid ratings before closing Chrome.
        """
        uname = str(self.state.username or "").strip()
        self.state.calibration_stage = "verifying"
        self.state.status = "Vérification précise des rangs sur le profil Chess.com..."
        self._emit_state()

        verified: dict[str, int] = {
            k: int(v)
            for k, v in self._stage_ratings.items()
            if isinstance(v, int) and v > 0
        }
        if self._primary_completed_rating and self._primary_category == "blitz":
            verified.setdefault("blitz", int(self._primary_completed_rating))

        if uname and not self.stop_event.is_set() and self.reader.is_connected():
            try:
                self.reader.navigate(f"https://www.chess.com/member/{uname}")
                dom_js = build_inspect_member_profile_js(uname)
                for wait_step in (1.6, 1.4):
                    if self._wait(wait_step):
                        break
                    res = self.reader.evaluate_js(dom_js, timeout=2.5)
                    if isinstance(res, dict) and res.get("ok") and not res.get("wrong_profile"):
                        d_ratings = res.get("ratings") or {}
                        for cat in ("blitz", "bullet", "rapid"):
                            rv = d_ratings.get(cat)
                            if isinstance(rv, int) and rv > 0:
                                verified[cat] = rv
                        if "blitz" in verified and "bullet" in verified and "rapid" in verified:
                            break
            except Exception:
                pass

        if uname and not self.stop_event.is_set():
            try:
                web_badge = fetch_chesscom_account_badge(uname, timeout=4.0, include_web_stats=True) or {}
                w_ratings = web_badge.get("ratings") or {}
                w_counts = web_badge.get("game_counts") or {}
                profile_ok = bool(web_badge.get("profile_verified"))
                for cat in ("blitz", "bullet", "rapid"):
                    rv = w_ratings.get(cat)
                    gc = int(w_counts.get(cat) or 0)
                    if isinstance(rv, int) and rv > 0 and gc > 0:
                        verified[cat] = rv
                    elif profile_ok and gc <= 0:
                        verified.pop(cat, None)
            except Exception:
                pass

        self.state.verified_ratings = dict(verified)
        self.state.time_control = self._primary_tc
        self.state.category = self._primary_category
        self.state.calibration_stage = ""
        blitz_r = verified.get("blitz") or self._primary_completed_rating
        if isinstance(blitz_r, int) and blitz_r > 0:
            self.state.current_rating = blitz_r

        b_str = str(verified.get("blitz") or "?")
        bu_str = str(verified.get("bullet") or "Unrated")
        r_str = str(verified.get("rapid") or "Unrated")
        self._log(
            f"Vérif profil Chess.com OK : Blitz {b_str} · Bullet {bu_str} · Rapide {r_str}",
            "ok",
        )
        return verified

    def _enter_next_calibration_stage(self, stage: str) -> None:
        self._calibration_stage = stage
        self._stage_games_played = 0
        self._stage_attempts = 0
        self._last_api_rating = None
        self._live_board_rating = None
        next_tc = "2|1" if stage == "bullet" else "10"
        next_meta = TIME_CONTROL_META[next_tc]
        self.state.time_control = next_tc
        self.state.category = next_meta["category"]
        self.state.calibration_stage = stage
        self.state.current_rating = None
        if stage == "bullet":
            self.state.status = "Calibration Bullet (2 | 1 — 1 partie)..."
            self._log("Blitz terminé -> lancement 1 partie Bullet (2 | 1)...", "info")
        else:
            self.state.status = "Calibration Rapide (10 min vitesse Blitz — 1 partie)..."
            self._log("Bullet terminé -> lancement 1 partie Rapide (10 min vitesse Blitz)...", "info")
        self._emit_state()

    def _advance_after_goal_or_stage_end(
        self,
        current_rating: Optional[int],
        *,
        allow_max_games_stop: bool = True,
    ) -> str:
        """
        Decide next stage (`switched`, `done`, `stop_after_game`, or `continue`) cleanly across
        Blitz grinding and post-Blitz Bullet (2|1) + Rapid (10 min) placement games.
        """
        if not self._calibration_stage:
            if getattr(self, "_calibration_band_mode", False):
                if self.stop_after_game_event.is_set():
                    self.state.phase = "idle"
                    self.state.status = "Arrêté après la partie"
                    self._log("Partie terminée — arrêt de la calibration comme demandé.", "ok")
                    return "stop_after_game"
                if self.state.games_played >= self.state.max_games:
                    if current_rating is not None:
                        self._primary_completed_rating = int(current_rating)
                        self._stage_ratings[self._primary_category] = int(current_rating)
                    self._verify_profile_ratings_before_done()
                    self.state.phase = "done"
                    final_r = self.state.current_rating or current_rating or ((self._band_min + self._band_max) // 2)
                    self.state.status = (
                        f"Calibration ~{(self._band_min + self._band_max) // 2} terminée "
                        f"({self.state.games_played}/{self.state.max_games} parties · {final_r} ELO)"
                    )
                    self._log(
                        f"CALIBRATION TERMINÉE : {self.state.games_played}/{self.state.max_games} parties · "
                        f"ELO final {final_r} (bande cible {self._band_min}-{self._band_max}, sans vente auto).",
                        "ok",
                    )
                    return "done"
                return "continue"
            if getattr(self, "_opening_loss_immediate_sell", False):
                if current_rating is not None:
                    self._primary_completed_rating = int(current_rating)
                    self._stage_ratings[self._primary_category] = int(current_rating)
                self._verify_profile_ratings_before_done()
                self.state.opening_loss_immediate_sell = True
                self.state.phase = "done"
                final_r = self.state.current_rating or current_rating or self._primary_target_elo
                self.state.status = f"Défaite 1re partie -> mise en vente directe ({final_r} ELO · $0.08)"
                self._log(
                    f"VENTE DIRECTE (défaite partie 1) : compte prêt à {final_r} ELO ($0.08, groupé 1200+/1300+) sans montée supplémentaire.",
                    "warn",
                )
                return "done"
            if (
                current_rating is not None
                and current_rating >= self._primary_target_elo
                and not self.stop_after_game_event.is_set()
            ):
                AutopilotWorker._maybe_upgrade_near_bracket_target(self, current_rating)
            if current_rating is not None and current_rating >= self._primary_target_elo:
                self._primary_completed_rating = int(current_rating)
                self._stage_ratings[self._primary_category] = int(current_rating)
                if self.stop_after_game_event.is_set():
                    self.state.phase = "idle"
                    self.state.status = "Arrêté après la partie"
                    self._log("Partie terminée — arrêt de l'Autopilot comme demandé.", "ok")
                    return "stop_after_game"
                if self._primary_category == "blitz" and bool(getattr(self.cfg, "autopilot_calibrate_bullet_rapid", True)):
                    if not self._calibration_checked:
                        self._calibration_checked = True
                        self._calibration_queue = deque(self._check_remaining_calibration_stages())
                    if self._calibration_queue:
                        nxt = self._calibration_queue.popleft()
                        self._enter_next_calibration_stage(nxt)
                        return "switched"
                self._verify_profile_ratings_before_done()
                self.state.phase = "done"
                final_r = self.state.current_rating or current_rating
                self.state.status = f"Objectif atteint : {final_r} ELO !"
                self._log(f"OBJECTIF ATTEINT : {final_r} >= {self._primary_target_elo} ELO !", "ok")
                return "done"
            if allow_max_games_stop and self.state.games_played >= self.state.max_games:
                self.state.phase = "max_games"
                self.state.status = (
                    f"Limite {self.state.games_played}/{self.state.max_games} parties "
                    f"— objectif {self._primary_target_elo} ELO non atteint"
                )
                self._log(
                    f"Limite de session atteinte ({self.state.games_played}/{self.state.max_games} parties) "
                    f"sous l'objectif {self._primary_target_elo} — arrêt sans mise en vente.",
                    "warn",
                )
                return "stop_after_game"
            if self.stop_after_game_event.is_set():
                self.state.phase = "idle"
                self.state.status = "Arrêté après la partie"
                self._log("Partie terminée — arrêt de l'Autopilot comme demandé.", "ok")
                return "stop_after_game"
            if (
                allow_max_games_stop
                and callable(getattr(self, "should_yield_slot", None))
                and self.should_yield_slot()
            ):
                self.state.phase = "idle"
                self.state.status = "En pause (Mode Gaming ≤ 2 actifs)"
                self._log("Mode Gaming actif : slot libéré proprement après la partie en cours.", "info")
                return "stop_after_game"
            backup_n = 0
            if callable(getattr(self, "pool_backup_count_provider", None)):
                try:
                    backup_n = max(0, int(self.pool_backup_count_provider() or 0))
                except Exception:
                    backup_n = 0
            stint_limit = high_elo_stint_game_limit(
                self._primary_target_elo,
                current_rating,
                pool_backup_count=backup_n,
            )
            if (
                allow_max_games_stop
                and stint_limit is not None
                and self._stint_games_played >= stint_limit
                and bool(getattr(self.cfg, "autopilot_queue_enabled", False))
                and callable(getattr(self, "can_rotate_in_pool", None))
                and self.can_rotate_in_pool()
            ):
                cd_sec = high_elo_rotation_cooldown_sec(
                    current_rating,
                    target_elo=self._primary_target_elo,
                    pool_backup_count=backup_n,
                )
                self.state.rotation_cooldown_sec = cd_sec
                self.state.phase = "rotated"
                cd_min = max(1, round(cd_sec / 60))
                self.state.status = f"Pause rotation anti-ban ({cd_min}m)"
                self._log(
                    f"Pause espacée ({cd_min} min) après {self._stint_games_played} partie(s) — "
                    "libération du slot vers un autre compte en file !",
                    "info",
                )
                return "rotated"
            return "continue"

        # Currently inside "bullet" or "rapid" calibration stage
        stage_done = (self._stage_games_played >= 1) or (self._stage_attempts >= 4)
        if not stage_done:
            if self.stop_after_game_event.is_set():
                self.state.time_control = self._primary_tc
                self.state.category = self._primary_category
                self.state.calibration_stage = ""
                if self._primary_completed_rating:
                    self.state.current_rating = self._primary_completed_rating
                self.state.phase = "idle"
                self.state.status = "Arrêté après la partie"
                self._log("Partie terminée — arrêt de l'Autopilot comme demandé.", "ok")
                return "stop_after_game"
            return "continue"

        if self.stop_after_game_event.is_set():
            self.state.time_control = self._primary_tc
            self.state.category = self._primary_category
            self.state.calibration_stage = ""
            if self._primary_completed_rating:
                self.state.current_rating = self._primary_completed_rating
            self.state.phase = "idle"
            self.state.status = "Arrêté après la partie"
            self._log("Partie terminée — arrêt de l'Autopilot comme demandé.", "ok")
            return "stop_after_game"

        if self._calibration_queue:
            nxt = self._calibration_queue.popleft()
            self._enter_next_calibration_stage(nxt)
            return "switched"

        self._verify_profile_ratings_before_done()
        self.state.phase = "done"
        final_r = self.state.current_rating or self._primary_completed_rating or self._primary_target_elo
        self.state.status = f"Objectif + calibration Bullet/Rapide terminés ({final_r} ELO) !"
        self._log(
            f"CALIBRATION COMPLÈTE : Blitz {final_r} · Bullet {self.state.verified_ratings.get('bullet', '?')} · Rapide {self.state.verified_ratings.get('rapid', '?')}",
            "ok",
        )
        return "done"

    def _resolve_my_color(self, snap: BoardSnapshot) -> chess.Color:
        if snap.my_color_hint is not None:
            return snap.my_color_hint
        u_low = (self.state.username or "").strip().lower()
        if u_low:
            if snap.my_username and snap.my_username.lower() == u_low:
                return chess.BLACK if snap.flipped else chess.WHITE
            if snap.opp_username and snap.opp_username.lower() == u_low:
                return chess.WHITE if snap.flipped else chess.BLACK
        return chess.BLACK if snap.flipped else chess.WHITE

    def _record_game_outcome(self, snap: Optional[BoardSnapshot], modal_txt: str, my_color: chess.Color) -> str:
        if self.tracker.my_moves_played < 1 and not self.tracker._extract_gid(self.tracker.last_game_url):
            return "Terminée"
        res_code = snap.game_result if (snap and snap.game_result) else ""
        if not res_code:
            txt = (modal_txt or "").lower()
            if "1/2" in txt or "draw" in txt or "nulle" in txt or "pat" in txt or "stalemate" in txt:
                res_code = "1/2-1/2"
            elif "vous avez gagn" in txt or "you won" in txt or "victoire" in txt:
                res_code = "0-1" if my_color == chess.BLACK else "1-0"
            elif "vous avez perd" in txt or "you lost" in txt or "défaite" in txt:
                res_code = "1-0" if my_color == chess.BLACK else "0-1"
            elif "les blancs gagnent" in txt or "white won" in txt or "1-0" in txt:
                res_code = "1-0"
            elif "les noirs gagnent" in txt or "black won" in txt or "0-1" in txt:
                res_code = "0-1"

        self.tracker.set_game_result(res_code, my_color=my_color)
        if res_code == "1/2-1/2":
            self.state.draws += 1
            wdl_fr = "Nulle"
        elif (res_code == "1-0" and my_color == chess.WHITE) or (res_code == "0-1" and my_color == chess.BLACK):
            self.state.wins += 1
            wdl_fr = "Victoire"
        elif res_code in ("1-0", "0-1"):
            self.state.losses += 1
            wdl_fr = "Défaite"
        else:
            wdl_fr = "Terminée"
        self.state.games_played += 1
        if not self._calibration_stage:
            self._stint_games_played += 1

        if self.tracker.archive_current_game() and self.on_game_finished and self.tracker.session_games:
            try:
                self.on_game_finished(dict(self.tracker.session_games[-1]))
            except Exception:
                pass
        fallback_r = (
            snap.my_rating
            if (snap is not None and isinstance(getattr(snap, "my_rating", None), int) and snap.my_rating > 0)
            else self.state.current_rating
        )
        self._maybe_cap_target_on_opening_loss(fallback_r)
        self._get_winrate_plan()
        return wdl_fr

    def _run_loop(self) -> None:
        tc_meta = TIME_CONTROL_META[self.state.time_control]
        prof_dir = (self.base_dir / self.profile_entry.get("dir", "browser_profile")).resolve()
        inspect_js = build_inspect_lobby_js(tc_meta["label"], tc_meta["matches"])

        # A single UCI strength setting, calibrated from completed results.
        eff_init_wr = effective_autopilot_winrate(self.state.target_winrate, self.state.target_elo, in_calibration=False)
        elo_pad = 250 if eff_init_wr == 100 else 150
        ap_cfg = AppConfig(
            mode=EngineMode.ELO_CUSTOM,
            custom_elo=max(1200, min(2600, self.state.target_elo + elo_pad)),
            stockfish_depth=self.cfg.stockfish_depth,
            threads=self.cfg.threads,
            hash_mb=self.cfg.hash_mb,
            maia_hybrid=False,
            humanize_moves=True,
            result_based_strength=True,
            target_winrate=eff_init_wr,
            adaptive_timing=True,
            stealth_preset=self.cfg.autopilot_stealth_preset,
            opening_repertoire_white=self.cfg.opening_repertoire_white,
            opening_repertoire_black=self.cfg.opening_repertoire_black,
            lc0_weights=self.cfg.lc0_weights,
            show_threats=False,
            gaming_mode_enabled=bool(getattr(self.cfg, "gaming_mode_enabled", False)),
        )
        self._ap_cfg = ap_cfg
        self._sync_tracker_ctx(ap_cfg.custom_elo)

        target_cdp_port = self.cdp_port
        if not self.state.headless and _find_cdp_port_owning_dir(prof_dir) == 9229:
            target_cdp_port = 9229
        self._active_cdp_port = target_cdp_port
        self._profile_dir = prof_dir
        sleep_guard = _ExecutionStateGuard()
        sleep_guard.acquire()
        browser_launched = False
        had_captcha = False
        self._cdp_cleaned_up = False
        self._last_dom_ok_at = 0.0
        self._is_reconnecting = False
        try:
            mode_str = "Sans fenêtre (arrière-plan)" if self.state.headless else "Fenêtre visible"
            self._log(f"Lancement Chrome [{mode_str}] · {self.profile_entry.get('label', 'Compte')} ({tc_meta['label']})...")
            owning_port = _find_cdp_port_owning_dir(prof_dir)
            if owning_port is not None:
                # Drop any leftover creation Chrome so play cannot reuse a proxy session.
                close_cdp_browser(f"http://127.0.0.1:{int(owning_port)}")
                if self._wait(0.25):
                    return
            self.reader.launch_stealth_browser(
                url="https://www.chess.com/play/online",
                profile_dir=prof_dir,
                headless=self.state.headless,
                cdp_port=target_cdp_port,
                bring_front=not self.state.headless,
                proxy_server=self.proxy_server,
            )
            if bool(getattr(self.cfg, "gaming_mode_enabled", False)):
                b_pid = int(getattr(self.reader, "_browser_pid", 0) or 0)
                if b_pid > 0:
                    apply_process_cpu_profile(b_pid, gaming_mode=True)
                self.engines.apply_live_gaming_mode(True, normal_threads=int(getattr(self.cfg, "threads", 2) or 2))
            browser_launched = True
            if self._wait(2.5):
                return

            # Wait for session hydration & detect username (trigger fast auto-relogin if clearly logged out)
            login_wait_deadline = time.monotonic() + (14.0 if self.state.headless else 8.0)
            needs_login_streak = 0
            saw_needs_login = False
            detected_logged_in = False
            while not self.stop_event.is_set():
                dom = self.reader.evaluate_js(inspect_js)
                if isinstance(dom, dict):
                    if dom.get("hasCaptcha"):
                        had_captcha = True
                        self.state.phase = "error"
                        self.state.status = "Vérification humaine / CAPTCHA détectée — arrêt"
                        self._log("CAPTCHA détecté : ouvre le profil en fenêtre visible pour valider manuellement.", "error")
                        return
                    if dom.get("hasBanBanner"):
                        self._notify_ban("chesscom_banner")
                        self.state.phase = "error"
                        self.state.status = "Alerte modération Chess.com — arrêt immédiat"
                        self._log("Bannière de restriction/suspension détectée sur le compte : arrêt immédiat.", "error")
                        return
                    uname = (dom.get("username") or "").strip()
                    if uname:
                        if self.state.username and uname.casefold() != self.state.username.casefold():
                            self._stop_on_game_fault("Le navigateur est connecté à un autre compte")
                            return
                        self.state.username = uname
                        self.reader.persist_session_cookies()
                        detected_logged_in = True
                        break
                    if dom.get("needsLogin"):
                        saw_needs_login = True
                        needs_login_streak += 1
                    else:
                        needs_login_streak = 0
                    if needs_login_streak >= 3 or (saw_needs_login and time.monotonic() > login_wait_deadline):
                        relog = self._attempt_auto_relogin(inspect_js)
                        if relog == "logged_in":
                            detected_logged_in = True
                            break
                        if relog == "captcha":
                            had_captcha = True
                            self.state.phase = "error"
                            self.state.status = "CAPTCHA détecté à la connexion — arrêt"
                            self._log("CAPTCHA détecté lors de la reconnexion : valide-le en mode fenêtre visible.", "error")
                            return
                        if relog == "banned":
                            self.state.phase = "error"
                            self.state.status = "Compte banni / suspendu détecté"
                            return
                        self.state.phase = "error"
                        self.state.status = "Compte non connecté sur Chess.com"
                        self._log("Reconnexion auto impossible ou identifiants manquants. Clique sur « Ouvrir le profil (Connexion) », connecte-toi puis relance.", "error")
                        return
                if time.monotonic() > login_wait_deadline:
                    if not detected_logged_in:
                        relog = self._attempt_auto_relogin(inspect_js)
                        if relog == "logged_in":
                            detected_logged_in = True
                            break
                        if relog == "captcha":
                            had_captcha = True
                            self.state.phase = "error"
                            self.state.status = "CAPTCHA détecté à la connexion — arrêt"
                            return
                        if relog == "banned":
                            self.state.phase = "error"
                            self.state.status = "Compte banni / suspendu détecté"
                            return
                        self.state.phase = "error"
                        self.state.status = "Compte non connecté sur Chess.com"
                        self._log("Compte non connecté sur Chess.com — impossible de lancer la partie.", "error")
                        return
                    break
                if self._wait(0.8):
                    return

            if self._check_chesscom_account_closed():
                self._notify_ban("chesscom_closed")
                self.state.phase = "error"
                self.state.status = "Compte banni / fermé détecté"
                self._log("Compte fermé/banni confirmé sur Chess.com — arrêt immédiat.", "error")
                return

            cur_r = self._refresh_official_rating(tc_meta)
            try:
                uname_init = str(self.state.username or "").strip()
                if uname_init:
                    init_badge = fetch_chesscom_account_badge(uname_init, timeout=3.0) or {}
                    init_gc = init_badge.get("game_counts") if isinstance(init_badge, dict) else {}
                    if isinstance(init_gc, dict) and self._primary_category in init_gc:
                        self._initial_category_games = int(init_gc.get(self._primary_category) or 0)
                    elif isinstance(cur_r, int) and 0 < cur_r < 1490:
                        self._initial_category_games = 1
            except Exception:
                pass
            if self._maybe_cap_target_on_opening_loss(cur_r, initial_category_games=self._initial_category_games):
                if self._advance_after_goal_or_stage_end(cur_r, allow_max_games_stop=False) == "done":
                    return
            if getattr(self, "_calibration_band_mode", False):
                wr_note = f"bande {self._band_min}-{self._band_max}"
            else:
                init_eff_wr = effective_autopilot_winrate(self.state.target_winrate, self.state.target_elo, in_calibration=False)
                wr_note = f"{init_eff_wr}% WR auto anti-ban" if init_eff_wr != self.state.target_winrate else f"{self.state.target_winrate}% WR"
            self._log(
                f"Connecté : {self.state.username or 'inconnu'} · "
                f"ELO {tc_meta['category']} actuel : {cur_r if cur_r is not None else '?'} · "
                f"Objectif : {self.state.target_elo} ELO ({wr_note})"
            )

            last_played_fen_key = ""
            last_logged_analysis_fen_key = ""
            last_played_at = 0.0
            last_played_retries = 0
            last_passive_ply = -1
            last_game_url = ""
            last_my_color = chess.WHITE
            last_snap: Optional[BoardSnapshot] = None
            prev_eval_cp: Optional[int] = None
            game_started_recorded = False
            search_started_at: Optional[float] = None
            lobby_retry_clicks = 0
            lobby_backoff_hits = 0
            long_search_hits = 0
            dom_none_streak = 0
            dom_none_since: Optional[float] = None
            cdp_recover_failures = 0
            time_option_clicked_at = 0.0
            more_options_clicked_at = 0.0
            collision_logged = False
            collision_started_at = 0.0
            timing_cat = "blitz" if self._calibration_stage == "rapid" else tc_meta["category"]
            watchdog = _GameWatchdog(max_turn_sec=16.0 if timing_cat == "bullet" else (20.0 if timing_cat == "blitz" else 30.0))
            lobby_retry = _LobbyRetry()

            def _apply_stage_switch() -> None:
                nonlocal tc_meta, inspect_js, timing_cat, watchdog, lobby_retry
                nonlocal game_started_recorded, last_played_fen_key, last_logged_analysis_fen_key
                nonlocal last_game_url, prev_eval_cp, search_started_at, time_option_clicked_at
                nonlocal more_options_clicked_at, lobby_retry_clicks, lobby_backoff_hits, long_search_hits
                tc_meta = TIME_CONTROL_META[self.state.time_control]
                inspect_js = build_inspect_lobby_js(tc_meta["label"], tc_meta["matches"])
                timing_cat = "blitz" if self._calibration_stage == "rapid" else tc_meta["category"]
                watchdog = _GameWatchdog(max_turn_sec=16.0 if timing_cat == "bullet" else (20.0 if timing_cat == "blitz" else 30.0))
                lobby_retry = _LobbyRetry()
                eff_sw_wr = effective_autopilot_winrate(
                    self.state.target_winrate,
                    self._primary_target_elo,
                    in_calibration=bool(self._calibration_stage),
                )
                ap_cfg.target_winrate = eff_sw_wr
                ap_cfg.custom_elo = 2050 if self._calibration_stage else max(1200, min(2600, self._primary_target_elo + (250 if eff_sw_wr == 100 else 150)))
                game_started_recorded = False
                last_played_fen_key = ""
                last_logged_analysis_fen_key = ""
                last_game_url = ""
                prev_eval_cp = None
                search_started_at = None
                time_option_clicked_at = 0.0
                more_options_clicked_at = 0.0
                lobby_retry_clicks = 0
                lobby_backoff_hits = 0
                long_search_hits = 0
                lobby_stuck_since = None
                lobby_stuck_reloads = 0
                self.tracker.reset()

            lobby_stuck_since: Optional[float] = None
            lobby_stuck_reloads: int = 0
            init_act = self._advance_after_goal_or_stage_end(cur_r, allow_max_games_stop=False)
            if init_act in ("done", "stop_after_game"):
                return
            if init_act == "switched":
                _apply_stage_switch()
                self.reader.navigate("https://www.chess.com/play/online")
                if self._wait(1.8):
                    return

            while not self.stop_event.is_set():
                guard_state = (self.get_manual_guard() if (self.get_manual_guard and target_cdp_port != 9229) else None)
                g_list = guard_state if isinstance(guard_state, list) else ([guard_state] if isinstance(guard_state, dict) else [])
                for gs in g_list:
                    if isinstance(gs, dict) and gs.get("username"):
                        self.known_usernames.add(str(gs["username"]).strip().lower())

                dom = self.reader.evaluate_js(inspect_js)
                if not isinstance(dom, dict):
                    now_mono = time.monotonic()
                    if dom_none_since is None:
                        dom_none_since = now_mono
                    if game_started_recorded and watchdog.missing(now_mono):
                        if not self._recover_game("Connexion ou lecture de l’échiquier indisponible depuis 12 s", watchdog):
                            return
                    dom_none_streak += 1
                    if dom_none_streak >= 2 or not self.reader.is_connected():
                        self._is_reconnecting = True
                        if self.state.phase == "searching":
                            self.state.phase = "recovering"
                        if dom_none_streak >= 4 and self.state.headless:
                            dom_none_streak = 0
                            if not self._ensure_cdp_or_relaunch(last_game_url or "https://www.chess.com/play/online"):
                                cdp_recover_failures += 1
                        else:
                            self._log("Reconnexion Chrome CDP...")
                            try:
                                self.reader.attach_cdp(f"http://127.0.0.1:{target_cdp_port}")
                            except Exception:
                                pass
                            if dom_none_streak >= 4 and not self.reader.is_connected():
                                dom_none_streak = 0
                                cdp_recover_failures += 1
                    elapsed_none = time.monotonic() - dom_none_since
                    if cdp_recover_failures >= self.MAX_CDP_RECOVERY_FAILURES or elapsed_none >= self.MAX_DOM_UNAVAILABLE_SEC:
                        self._cleanup_frozen_cdp(target_cdp_port)
                        self.state.phase = "error"
                        self.state.status = "Navigateur bloqué / injoignable — slot libéré"
                        self._write_incident(
                            f"Chrome CDP injoignable ({int(elapsed_none)}s, {cdp_recover_failures} échecs) — libération du slot Pool",
                            "cdp_timeout",
                        )
                        self._log(
                            f"Navigateur bloqué/injoignable depuis {int(elapsed_none)}s ({cdp_recover_failures} échecs) — arrêt pour libérer le slot.",
                            "error",
                        )
                        return
                    if self._wait(0.8):
                        break
                    continue
                dom_none_streak = 0
                dom_none_since = None
                cdp_recover_failures = 0
                self._is_reconnecting = False
                self._last_dom_ok_at = time.monotonic()
                self._last_dom = dom
                detected_username = str(dom.get("username") or "").strip()
                if detected_username and self.state.username and detected_username.casefold() != self.state.username.casefold():
                    self._stop_on_game_fault("Le compte du navigateur a changé pendant la session")
                    return

                if dom.get("hasCaptcha"):
                    had_captcha = True
                    self.state.phase = "error"
                    self.state.status = "CAPTCHA détecté — arrêt de sécurité"
                    self._log("CAPTCHA détecté sur Chess.com — arrêt immédiat (résous manuellement en mode visible).", "error")
                    return
                if dom.get("hasBanBanner"):
                    self._notify_ban("chesscom_banner")
                    self.state.phase = "error"
                    self.state.status = "Alerte modération Chess.com — arrêt"
                    self._log("Alerte modération / Fair Play détectée — arrêt immédiat.", "error")
                    return
                if dom.get("hasHttpError") and not dom.get("inGame") and not game_started_recorded:
                    lobby_stuck_reloads += 1
                    if lobby_stuck_reloads >= 3:
                        self._cleanup_frozen_cdp(target_cdp_port)
                        self.state.phase = "error"
                        self.state.status = "Page Chess.com en erreur (421/HTTP) — slot libéré"
                        self._log("Page Chess.com en erreur HTTP/Cloudflare (421) après 3 relances — libération du slot Pool.", "warn")
                        return
                    self._log(f"Page Chess.com en erreur HTTP/Cloudflare (tentative {lobby_stuck_reloads}/3) — relance propre...", "warn")
                    if lobby_stuck_reloads >= 2 and self.state.headless:
                        self._ensure_cdp_or_relaunch("https://www.chess.com/play/online")
                    else:
                        self.reader.navigate("https://www.chess.com/play/online")
                    lobby_stuck_since = None
                    if self._wait(2.5):
                        break
                    continue
                if dom.get("needsLogin"):
                    relog = self._attempt_auto_relogin(inspect_js)
                    if relog == "logged_in":
                        dom_none_streak = 0
                        self.state.phase = "lobby"
                        continue
                    if relog == "captcha":
                        had_captcha = True
                        self.state.phase = "error"
                        self.state.status = "CAPTCHA détecté — arrêt de sécurité"
                        self._log("CAPTCHA détecté pendant la reconnexion — valide manuellement en fenêtre visible.", "error")
                        return
                    if relog == "banned":
                        self.state.phase = "error"
                        self.state.status = "Compte banni / suspendu"
                        return
                    self.state.phase = "error"
                    self.state.status = "Session expirée / déconnectée"
                    self._log("Compte déconnecté et reconnexion auto épuisée. Reconnecte-le via « Ouvrir le profil (Connexion) ».", "error")
                    return
                if dom.get("dismissBtnRect") and not dom.get("inGame") and not game_started_recorded:
                    dr = dom["dismissBtnRect"]
                    self.state.status = "Validation fenêtre Chess.com..."
                    self._log("Validation automatique de la fenêtre Chess.com...")
                    if not self._click_dom_rect(dr):
                        continue
                    if self._wait(0.8):
                        break
                    continue

                if dom.get("username") and not self.state.username:
                    self.state.username = dom["username"]
                    self._refresh_official_rating(tc_meta)

                game_over = dom.get("gameOver") or {}

                # 1) Active live game loop
                if dom.get("inGame"):
                    search_started_at = None
                    lobby_retry_clicks = 0
                    lobby_backoff_hits = 0
                    long_search_hits = 0
                    self.state.phase = "playing"
                    snap = self.reader.read_snapshot("auto")
                    if snap is None:
                        if watchdog.missing(time.monotonic()):
                            if not self._recover_game("Échiquier illisible depuis 12 s", watchdog):
                                return
                        if self._wait(0.2):
                            break
                        continue

                    cur_url = (snap.game_url or "").split("?")[0]
                    # Reject decorative /play/online preview boards or already-finished games (no simulated moves!)
                    has_game_url = ("/game/" in cur_url.lower()) or ("/live#" in cur_url.lower())
                    if snap.game_result:
                        if game_started_recorded:
                            is_zero_move_abort = (
                                str(snap.game_result or "").upper() == "ABORTED"
                                or (self.tracker.my_moves_played < 1 and len(getattr(snap, "moves", ()) or ()) < 2)
                            )
                            if is_zero_move_abort:
                                if self._calibration_stage:
                                    self._stage_attempts += 1
                                self._log("Partie annulée (aucun coup) — relance de la recherche...", "info")
                                self.tracker.reset()
                            else:
                                wdl_fr = self._record_game_outcome(snap, "", last_my_color) or "Terminée"
                                if self._calibration_stage and wdl_fr in ("Victoire", "Défaite", "Nulle") and (
                                    self.tracker.my_moves_played >= 1 or len(getattr(snap, "moves", ()) or ()) >= 2
                                ):
                                    self._stage_games_played += 1
                                elif self._calibration_stage:
                                    self._stage_attempts += 1
                                if self._finalize_completed_game_rating(
                                    tc_meta,
                                    wdl_fr=wdl_fr,
                                    fallback_rating=snap.my_rating,
                                    wait_for_sync=(wdl_fr != "Terminée"),
                                ):
                                    return
                                self.tracker.reset()
                            game_started_recorded = False
                            last_played_fen_key = ""
                            last_logged_analysis_fen_key = ""
                            prev_eval_cp = None
                            act = self._advance_after_goal_or_stage_end(self.state.current_rating)
                            if act in ("done", "stop_after_game", "rotated"):
                                return
                            if act == "switched":
                                _apply_stage_switch()
                                self.reader.navigate("https://www.chess.com/play/online")
                                if self._wait(2.0):
                                    break
                                continue
                            if is_zero_move_abort:
                                self.reader.navigate("https://www.chess.com/play/online")
                                search_started_at = None
                                if self._wait(1.6):
                                    break
                                continue
                        else:
                            self.tracker.reset()
                            if self.stop_after_game_event.is_set():
                                self.state.phase = "idle"
                                self.state.status = "Arrêté après la partie"
                                self._log("Partie terminée — arrêt de l'Autopilot comme demandé.", "ok")
                                return
                        self.state.phase = "pause"
                        self.state.current_eval_text = "—"
                        self.state.current_move_text = "—"
                        self.state.current_source_text = "En attente d'une partie"
                        self.reader.navigate("https://www.chess.com/play/online")
                        if self._wait(1.6):
                            break
                        continue

                    if not game_started_recorded and not has_game_url and not dom.get("hasActiveTurnClock") and not dom.get("hasLiveGameControls") and not dom.get("abortBtnRect") and snap.ply_count <= 0:
                        self.state.phase = "lobby"
                        self.state.current_move_text = "Lobby"
                        if self._wait(0.4):
                            break
                        continue

                    same_game_url = bool(cur_url and last_game_url and cur_url == last_game_url and "/game/" in cur_url)
                    is_new_game = bool(
                        (cur_url and last_game_url and cur_url != last_game_url and "/game/" in cur_url)
                        or (
                            not same_game_url
                            and game_started_recorded
                            and snap.ply_count <= 2
                            and snap.ply_count < self.tracker.last_hist_ply
                        )
                    )
                    if is_new_game or not game_started_recorded:
                        if is_new_game or self.tracker.game_history:
                            self.tracker.reset()
                        # Strength now follows completed results rather than
                        # randomly allocating a percentage of easier games.
                        self._game_winrate_roll = 100
                        self._recent_delays.clear()
                        last_played_fen_key = ""
                        last_logged_analysis_fen_key = ""
                        last_played_at = 0.0
                        last_played_retries = 0
                        last_passive_ply = -1
                        prev_eval_cp = None
                        game_started_recorded = True
                        self.state.current_eval_text = "0.00"
                        self.state.current_move_text = "—"
                        self.state.current_source_text = "Analyse prête..."
                        self.tracker.ep_square = None
                        self.tracker.castling_mask = {"K": True, "Q": True, "k": True, "q": True}
                        self.tracker.ply_eval_cache.clear()
                        my_color = self._resolve_my_color(snap)
                        opp_txt = f"{snap.opp_username or 'Adversaire'} ({snap.opp_rating or '?'})"
                        self.state.status = f"Partie #{self.state.games_played + 1} · vs {opp_txt}"
                        self._log(f"Partie #{self.state.games_played + 1} commencée vs {opp_txt} [{tc_meta['label']}]")
                        if snap.my_rating:
                            self.state.current_rating = snap.my_rating
                            self._live_board_rating = snap.my_rating
                            if self.state.start_rating is None:
                                self.state.start_rating = snap.my_rating
                        self._configure_game_strength(ap_cfg, snap)
                        self.tracker.register_game_start(snap, my_color)
                        self._recoveries = 0
                        self._recovery_position_key = ""
                        lobby_retry = _LobbyRetry()
                        watchdog = _GameWatchdog(max_turn_sec=watchdog.max_turn_sec)

                    if cur_url:
                        last_game_url = cur_url
                    self._last_snapshot = snap
                    last_snap = snap
                    my_color = self._resolve_my_color(snap)
                    last_my_color = my_color
                    self.state.current_ply = snap.ply_count

                    board = snap.to_board(ep_square=self.tracker.ep_square)
                    if not self.tracker.castling_mask["K"]:
                        board.castling_rights &= ~chess.BB_H1
                    if not self.tracker.castling_mask["Q"]:
                        board.castling_rights &= ~chess.BB_A1
                    if not self.tracker.castling_mask["k"]:
                        board.castling_rights &= ~chess.BB_H8
                    if not self.tracker.castling_mask["q"]:
                        board.castling_rights &= ~chess.BB_A8

                    if not board.is_valid() or board.legal_moves.count() == 0:
                        is_natural_end = board.is_valid() and (
                            board.is_checkmate() or board.is_stalemate() or board.is_insufficient_material()
                        )
                        if not is_natural_end and watchdog.missing(time.monotonic()):
                            if not self._recover_game("Position invalide ou fin de partie non confirmée depuis 12 s", watchdog):
                                return
                        if self._wait(0.25):
                            break
                        continue

                    our_turn = snap.turn == my_color
                    progress_key = f"{cur_url}|{snap.fen_placement}|{snap.turn}"
                    if self._recoveries and progress_key != self._recovery_position_key:
                        self._log("Échiquier resynchronisé : la partie a progressé après reconnexion.")
                        self._recoveries = 0
                        self._recovery_position_key = ""
                    if watchdog.observe(progress_key, our_turn, snap.my_clock_sec, time.monotonic()):
                        last_played_fen_key = ""
                        last_played_retries = 0
                        if not self._recover_game("Aucun coup confirmé dans le temps imparti sur notre tour", watchdog):
                            return
                        continue
                    # Layer 2 Anti Self-Match: if matched against another own account at ply <= 2, immediately abort!
                    own_lower = (self.state.username or "").strip().lower()
                    other_own = {u for u in self.known_usernames if u and u != own_lower}
                    if snap.opp_username and snap.opp_username.strip().lower() in other_own and snap.ply_count <= 2:
                        self._log(f"AUTO-MATCH DÉTECTÉ contre {snap.opp_username} : annulation immédiate avant jeu !", "error")
                        ab_rect = dom.get("abortBtnRect")
                        if ab_rect and isinstance(ab_rect.get("x"), (int, float)):
                            self.reader.human_cdp_click((ab_rect["x"], ab_rect["y"]), cancel_event=self.stop_event)
                        self.tracker.reset()
                        game_started_recorded = False
                        if self._wait(8.0):
                            break
                        continue

                    fen_key = f"{snap.fen_placement}_{snap.ply_count}_{'w' if snap.turn == chess.WHITE else 'b'}"
                    retry_wait = 1.15 if (snap.my_clock_sec is not None and snap.my_clock_sec <= 20.0) else 2.2
                    if our_turn and fen_key == last_played_fen_key and (time.monotonic() - last_played_at) >= retry_wait:
                        last_played_fen_key = ""
                        last_played_retries += 1
                        if last_played_retries >= 3:
                            last_played_fen_key = ""
                            last_played_retries = 0
                            if not self._recover_game("Trois tentatives de coup sans confirmation", watchdog):
                                return
                            continue
                        self._log("Coup non validé sur l'échiquier — nouvelle tentative en clic direct...")
                    elif our_turn and fen_key != last_played_fen_key:
                        last_played_retries = 0

                    if our_turn and fen_key != last_played_fen_key:
                        self.state.current_move_text = f"Analyse #{snap.ply_count + 1}..."
                        self.state.current_source_text = "Calcul Stockfish en cours..."
                        self.state.status = f"Partie #{self.state.games_played + 1} · Analyse coup #{snap.ply_count + 1}..."
                        self._emit_state()

                        opp_accs_snap = list(self.tracker.opp_move_accs)
                        opp_acc_live = aggregate_caps_accuracy(opp_accs_snap) if opp_accs_snap else None
                        opp_rating_live = snap.opp_rating or self.tracker.last_opp_rating
                        my_rating_live = snap.my_rating or self.state.current_rating or self.tracker.last_my_rating
                        ap_cfg.gaming_mode_enabled = bool(getattr(self.cfg, "gaming_mode_enabled", False))
                        think_started_at = time.monotonic()
                        res = self.engines.analyze(
                            board,
                            ap_cfg,
                            clock_sec=snap.my_clock_sec,
                            my_eval_cp=self.tracker.prev_my_cp,
                            opp_acc=opp_acc_live,
                            opp_rating=opp_rating_live,
                            opp_moves_count=len(opp_accs_snap),
                            our_turn=True,
                            my_rating=my_rating_live,
                            game_roll=self._game_winrate_roll,
                        )
                        if time.monotonic() >= watchdog.turn_deadline:
                            if not self._recover_game("Calcul du coup trop long pour le temps disponible", watchdog):
                                return
                            continue
                        if res is None:
                            if self._wait(0.25):
                                break
                            continue
                        if getattr(self, "_calibration_band_mode", False):
                            override_uci = self._maybe_override_calibration_band_move(board, res)
                            if override_uci:
                                res.selected_move = override_uci
                        self.tracker.update_from_snapshot(snap, res, my_color, log_moves=True)
                        gap = 50
                        if len(res.candidates) >= 2 and res.candidates[0].eval_cp is not None and res.candidates[1].eval_cp is not None:
                            gap = abs(res.candidates[0].eval_cp - res.candidates[1].eval_cp)
                        cur_w_cp = (res.true_eval_cp or 0) * (1 if snap.turn == chess.WHITE else -1)
                        surprise = bool(
                            prev_eval_cp is not None and (abs(cur_w_cp - prev_eval_cp) >= 120 or board.is_check())
                        )
                        prev_eval_cp = cur_w_cp

                        if res.true_eval_mate is not None:
                            eval_txt = f"#{res.true_eval_mate}"
                        elif res.true_eval_cp is not None:
                            eval_txt = f"{res.true_eval_cp / 100.0:+.2f}"
                        else:
                            eval_txt = "0.00"
                        self.state.current_eval_text = eval_txt
                        sel_san = next(
                            (c.san for c in res.candidates if c.uci == res.selected_move and c.san),
                            res.selected_move or "—",
                        )

                        timing_cat = "blitz" if self._calibration_stage == "rapid" else tc_meta["category"]
                        timing = compute_human_delay(
                            board,
                            gap,
                            adaptive=True,
                            remaining_sec=snap.my_clock_sec,
                            preset=self.cfg.autopilot_stealth_preset,
                            opponent_surprise=surprise,
                            recent_delays=self._recent_delays,
                            time_control_cat=timing_cat,
                            opp_remaining_sec=snap.opp_clock_sec,
                        )
                        engine_elapsed_sec = max(0.0, time.monotonic() - think_started_at)
                        reserve = 4.0 if (watchdog.turn_deadline - time.monotonic()) > 6.5 else 2.0
                        timing.delay_sec = _remaining_human_delay_after_engine(
                            timing.delay_sec,
                            engine_elapsed_sec,
                            watchdog.turn_deadline - time.monotonic(),
                            reserve,
                        )
                        if bool(getattr(self.cfg, "gaming_mode_enabled", False)):
                            clk_cap = 0.85 if (snap.my_clock_sec is not None and snap.my_clock_sec <= 35.0) else 1.85
                            if timing.delay_sec > clk_cap:
                                timing.delay_sec = clk_cap
                        elo_tag = f"~{res.effective_elo} ELO" if res.effective_elo else "ELO adapt."
                        src_name = res.source_label or "Stockfish"
                        self.state.current_move_text = f"{sel_san} ({eval_txt})"
                        self.state.current_source_text = f"{src_name} · {elo_tag} · Délai {timing.delay_sec:.1f}s"
                        self.state.status = f"Analyse : {sel_san} ({eval_txt}) · attente {timing.delay_sec:.1f}s"
                        if fen_key != last_logged_analysis_fen_key:
                            last_logged_analysis_fen_key = fen_key
                            self._log(f"Analyse #{snap.ply_count + 1} : {sel_san} ({eval_txt}) · {elo_tag} · {timing.delay_sec:.1f}s")
                        else:
                            self._emit_state()
                        is_bullet = timing_cat == "bullet"
                        if snap.my_clock_sec is not None and snap.my_clock_sec <= 5.0:
                            ptr_speed = 0.22
                        elif snap.my_clock_sec is not None and snap.my_clock_sec <= 12.0:
                            ptr_speed = 0.30
                        elif snap.my_clock_sec is not None and snap.my_clock_sec <= 25.0:
                            ptr_speed = 0.38 if is_bullet else 0.48
                        elif is_bullet:
                            ptr_speed = 0.48
                        elif timing_cat == "blitz":
                            ptr_speed = 0.72
                        else:
                            ptr_speed = 1.0

                        if timing.delay_sec > 0:
                            self._recent_delays.append(timing.delay_sec)
                            if len(self._recent_delays) > 6:
                                self._recent_delays.pop(0)
                            if self._wait(timing.delay_sec):
                                break

                        # Re-verify DOM & live game status AFTER human delay so a game that ended mid-think never triggers phantom clicks
                        confirm_dom = self.reader.evaluate_js(inspect_js)
                        if isinstance(confirm_dom, dict) and (not confirm_dom.get("inGame") or (confirm_dom.get("gameOver") or {}).get("visible")):
                            continue
                        confirm = self.reader.read_snapshot("auto")
                        if confirm is None:
                            for _ in range(2):
                                if self._wait(0.06):
                                    break
                                confirm = self.reader.read_snapshot("auto")
                                if confirm is not None:
                                    break
                        if (
                            confirm is None
                            or confirm.game_result
                            or confirm.fen_placement != snap.fen_placement
                            or confirm.turn != snap.turn
                        ):
                            continue
                        if time.monotonic() >= watchdog.turn_deadline:
                            if not self._recover_game("Délai de confirmation du coup dépassé", watchdog):
                                return
                            continue
                        if len(res.selected_move) >= 4:
                            src_sq = chess.parse_square(res.selected_move[:2])
                            dst_sq = chess.parse_square(res.selected_move[2:4])
                            if self.reader.ensure_board_in_viewport():
                                scrolled = self.reader.read_snapshot("auto")
                                if scrolled is not None and scrolled.fen_placement == confirm.fen_placement:
                                    confirm = scrolled
                            vr = confirm.viewport_rect or confirm.screen_rect
                            sq_w = max(40.0, float(vr[2]) / 8.0) if vr else 75.0
                            eff_drag_ratio = 0.0 if last_played_retries >= 1 else max(0.45 if ptr_speed <= 0.35 else 0.28, self.cfg.drag_move_ratio)
                            ok = self.reader.human_cdp_move(
                                confirm.viewport_square_center_xy(src_sq),
                                confirm.viewport_square_center_xy(dst_sq),
                                jitter_px=self.cfg.auto_move_jitter_px,
                                drag_ratio=eff_drag_ratio,
                                square_w=sq_w,
                                cancel_event=self.stop_event,
                                speed_mult=ptr_speed,
                            )
                            if ok:
                                last_played_fen_key = fen_key
                                last_played_at = time.monotonic()
                                self._emit_state()
                                if len(res.selected_move) == 5:
                                    promo_wait = random.uniform(0.06, 0.11) if ptr_speed <= 0.40 else random.uniform(0.14, 0.24)
                                    if self._wait(promo_wait):
                                        break
                                    if not self.reader.cdp_click_promotion_piece(res.selected_move[4], my_color == chess.WHITE):
                                        if self.reader.has_promotion_popup():
                                            promo_ch = res.selected_move[4].lower()
                                            offset_sq = {"q": 0, "n": 1, "r": 2, "b": 3}.get(promo_ch, 0)
                                            f_idx = chess.square_file(dst_sq)
                                            r_idx = chess.square_rank(dst_sq)
                                            target_r = max(0, min(7, (r_idx - offset_sq) if r_idx == 7 else (r_idx + offset_sq)))
                                            self.reader.human_cdp_click(
                                                confirm.viewport_square_center_xy(chess.square(f_idx, target_r)),
                                                jitter_px=4,
                                                cancel_event=self.stop_event,
                                                speed_mult=ptr_speed,
                                            )
                    elif not our_turn:
                        # Passive eval/move tracking on opponent's turn too (only when ply advances)
                        if snap.ply_count != last_passive_ply:
                            last_passive_ply = snap.ply_count
                            self.tracker.update_from_snapshot(snap, None, my_color, log_moves=True)
                            self.state.status = f"Partie #{self.state.games_played + 1} · Tour adverse (#{snap.ply_count})"
                            self.state.current_source_text = "Tour de l'adversaire..."
                            self._emit_state()
                            timing_cat = "blitz" if self._calibration_stage == "rapid" else tc_meta["category"]
                            if timing_cat != "bullet" and snap.viewport_rect and random.random() < 0.16:
                                self.reader.human_cdp_idle_glance(snap.viewport_rect, cancel_event=self.stop_event)

                    if not our_turn and game_started_recorded:
                        timing_cat = "blitz" if self._calibration_stage == "rapid" else tc_meta["category"]
                        urgent = (
                            timing_cat == "bullet"
                            or (snap.my_clock_sec is not None and snap.my_clock_sec <= 18.0)
                            or (snap.opp_clock_sec is not None and snap.opp_clock_sec <= 18.0)
                        )
                        opp_wait = 0.22 if urgent else (0.65 if timing_cat == "rapid" else 0.45)
                        if self._wait(opp_wait):
                            break
                        continue
                    if self._wait(0.22):
                        break
                    continue

                # 2) Game over modal handling
                if game_over.get("visible") and game_started_recorded:
                    self.state.phase = "pause"
                    if self._wait(random.uniform(1.8, 3.2)):
                        break
                    final_snap = self.reader.read_snapshot("auto") or last_snap
                    is_aborted_modal = bool(game_over.get("isAborted")) or (
                        self.tracker.my_moves_played < 1
                        and (not final_snap or len(getattr(final_snap, "moves", ()) or ()) < 2)
                    )
                    if is_aborted_modal:
                        if self._calibration_stage:
                            self._stage_attempts += 1
                        self._log("Partie annulée (aucun coup) — relance après courte pause.")
                        self.tracker.reset()
                    else:
                        wdl_fr = self._record_game_outcome(final_snap, game_over.get("resultText", ""), last_my_color) or "Terminée"
                        if self._calibration_stage and wdl_fr in ("Victoire", "Défaite", "Nulle") and (
                            self.tracker.my_moves_played >= 1 or len(getattr(final_snap, "moves", ()) or ()) >= 2
                        ):
                            self._stage_games_played += 1
                        elif self._calibration_stage:
                            self._stage_attempts += 1
                        if self._finalize_completed_game_rating(
                            tc_meta,
                            wdl_fr=wdl_fr,
                            fallback_rating=(final_snap.my_rating if final_snap else None),
                            wait_for_sync=False,
                        ):
                            return
                    game_started_recorded = False
                    last_played_fen_key = ""
                    prev_eval_cp = None
                    self.state.current_eval_text = "—"
                    self.state.current_move_text = "—"
                    self.state.current_source_text = "Pause inter-parties..."

                    act = self._advance_after_goal_or_stage_end(self.state.current_rating)
                    if act in ("done", "stop_after_game", "rotated"):
                        return
                    if act == "switched":
                        _apply_stage_switch()
                        self.reader.navigate("https://www.chess.com/play/online")
                        if self._wait(2.0):
                            break
                        continue

                    # Human pause between games; never stall a Pool worker when no backup rotation is pending
                    is_pool = bool(getattr(self.cfg, "autopilot_queue_enabled", False))
                    stint_cap = None if is_pool else high_elo_stint_game_limit(self._primary_target_elo, self.state.current_rating)
                    if stint_cap is not None and not self._calibration_stage and self._stint_games_played >= stint_cap:
                        pause_sec = random.uniform(65.0, 120.0)
                        self._stint_games_played = 0
                    elif self.state.games_played > 0 and self.state.games_played % random.choice((5, 6, 7)) == 0:
                        pause_sec = random.uniform(22.0, 44.0) if is_pool else random.uniform(42.0, 82.0)
                    else:
                        pause_sec = random.uniform(5.0, 11.5) if is_pool else random.uniform(7.0, 16.5)
                    self.state.status = f"Pause humaine ({int(round(pause_sec))}s)..."
                    self._log(f"Pause naturelle de {int(round(pause_sec))}s avant la prochaine partie...")
                    if self._wait(pause_sec):
                        break

                    if not self._wait_clear_of_manual_search():
                        break

                    # Re-check official rating after the inter-game pause in case Chess.com API lagged at checkmate
                    post_r = self._refresh_official_rating(tc_meta)
                    post_act = self._advance_after_goal_or_stage_end(post_r, allow_max_games_stop=False)
                    if post_act in ("done", "stop_after_game"):
                        return
                    if post_act == "switched":
                        _apply_stage_switch()
                        self.reader.navigate("https://www.chess.com/play/online")
                        if self._wait(2.0):
                            break
                        continue

                    # Navigate cleanly to /play/online so shifting ads/Bilan buttons in game-over modal can never hijack the session
                    self.reader.navigate("https://www.chess.com/play/online")
                    search_started_at = None
                    if self._wait(1.8):
                        break
                    continue

                if game_over.get("visible") and not game_started_recorded:
                    if not self._wait_clear_of_manual_search():
                        break

                    self.reader.navigate("https://www.chess.com/play/online")
                    if self._wait(1.6):
                        break
                    continue

                if game_started_recorded:
                    # Board disappeared without a visible modal (aborted / navigated back to lobby / review)
                    terminal = self.reader.read_snapshot("auto")
                    if terminal is not None and terminal.game_result:
                        last_snap = terminal
                    elif not (last_snap and last_snap.game_result):
                        if watchdog.missing(time.monotonic()):
                            if not self._recover_game("Échiquier disparu sans résultat confirmé depuis 12 s", watchdog):
                                return
                        if self._wait(0.3):
                            break
                        continue
                    if self.tracker.my_moves_played >= 1:
                        if self._calibration_stage:
                            self._stage_games_played += 1
                        wdl_fr = self._record_game_outcome(last_snap, "", last_my_color)
                        new_r = self._refresh_official_rating(tc_meta, force_web_stats=bool(self._calibration_stage))
                        self._log(
                            f"Partie #{self.state.games_played} : {wdl_fr} · "
                            f"ELO : {new_r if new_r is not None else '?'} · "
                            f"Session : {self.state.wins}V/{self.state.draws}N/{self.state.losses}D",
                            "ok" if wdl_fr == "Victoire" else "info",
                        )
                        if self._check_post_game_ban(wdl_fr):
                            return
                    else:
                        if self._calibration_stage:
                            self._stage_attempts += 1
                        self.tracker.reset()
                    game_started_recorded = False
                    last_played_fen_key = ""
                    prev_eval_cp = None
                    self.state.current_eval_text = "—"
                    self.state.current_move_text = "—"
                    self.state.current_source_text = "En attente d'une partie"
                    act = self._advance_after_goal_or_stage_end(self.state.current_rating)
                    if act in ("done", "stop_after_game", "rotated"):
                        return
                    if act == "switched":
                        _apply_stage_switch()
                        self.reader.navigate("https://www.chess.com/play/online")
                        if self._wait(2.0):
                            break
                        continue

                # 3) Searching for opponent
                if dom.get("isSearching"):
                    if self.stop_after_game_event.is_set():
                        c_rect = dom.get("cancelBtnRect")
                        if c_rect and isinstance(c_rect.get("x"), (int, float)):
                            self.reader.human_cdp_click((c_rect["x"], c_rect["y"]), cancel_event=self.stop_event)
                        self.state.phase = "idle"
                        self.state.status = "Arrêté avant nouvelle partie"
                        self._log("Recherche annulée — Autopilot arrêté comme demandé.", "ok")
                        return
                    lobby_retry = _LobbyRetry()
                    self.state.current_move_text = "Recherche..."
                    self.state.current_source_text = f"Cadence {tc_meta['label']}"
                    c_hit, c_reason = has_search_collision(self.state.time_control, guard_state)
                    if c_hit:
                        self.state.phase = "lobby"
                        self.state.status = f"Annulation recherche : {c_reason}"
                        self._log(f"Anti auto-match : recherche annulée ({c_reason}) !", "info")
                        c_rect = dom.get("cancelBtnRect")
                        if c_rect and isinstance(c_rect.get("x"), (int, float)):
                            self.reader.human_cdp_click((c_rect["x"], c_rect["y"]), cancel_event=self.stop_event)
                        else:
                            self.reader.navigate("https://www.chess.com/play/online")
                        search_started_at = None
                        collision_logged = True
                        if self._wait(1.4):
                            break
                        continue

                    self.state.phase = "searching"
                    self.state.status = f"Recherche d'adversaire ({tc_meta['label']})..."
                    self._emit_state()
                    search_wait_cap = 35.0 if self._calibration_stage == "bullet" else 55.0
                    if search_started_at is None:
                        search_started_at = time.monotonic()
                    elif (time.monotonic() - search_started_at) > search_wait_cap:
                        long_search_hits += 1
                        if dom.get("cancelBtnRect"):
                            try:
                                self._click_dom_rect(dom["cancelBtnRect"], js_fallback=True)
                                self._wait(0.7)
                            except Exception:
                                pass
                        if self._check_chesscom_account_closed():
                            self._notify_ban("chesscom_closed")
                            self.state.phase = "error"
                            self.state.status = "Compte banni / fermé — passage au suivant"
                            self._log("Compte fermé/banni détecté pendant la recherche — arrêt et rotation.", "error")
                            return
                        if self._calibration_stage == "bullet":
                            if self.state.time_control == "2|1" and long_search_hits >= 2:
                                self.state.time_control = "1|1"
                                _apply_stage_switch()
                                self.state.status = "Calibration Bullet (1 | 1 — repli auto)..."
                                self._log("Aucun adversaire en Bullet 2 | 1 -> repli sur Bullet 1 | 1...", "info")
                                self.reader.navigate("https://www.chess.com/play/online")
                                if self._wait(2.5):
                                    break
                                continue
                            if self.state.time_control == "1|1" and long_search_hits >= 1:
                                self.state.time_control = "1"
                                _apply_stage_switch()
                                self.state.status = "Calibration Bullet (1 min — repli auto)..."
                                self._log("Aucun adversaire en Bullet 1 | 1 -> repli sur Bullet 1 min...", "info")
                                self.reader.navigate("https://www.chess.com/play/online")
                                if self._wait(2.5):
                                    break
                                continue
                        if long_search_hits >= 3:
                            if self._calibration_stage:
                                self._log(
                                    f"Aucun adversaire trouvé en calibration {self._calibration_stage} — passage à l'étape suivante.",
                                    "warn",
                                )
                                self._stage_attempts = max(self._stage_attempts, 4)
                                cal_act = self._advance_after_goal_or_stage_end(None)
                                if cal_act in ("done", "stop_after_game", "rotated"):
                                    return
                                if cal_act == "switched":
                                    _apply_stage_switch()
                                    self.reader.navigate("https://www.chess.com/play/online")
                                    if self._wait(2.2):
                                        break
                                    continue
                            self.state.phase = "error"
                            self.state.status = "Recherche bloquée — passage au compte suivant"
                            self._log(f"Recherche bloquée après 3 tentatives (>{int(search_wait_cap)}s) — libération du slot Pool.", "warn")
                            return
                        self._log(f"Recherche longue (>{int(search_wait_cap)}s) — annulation et actualisation du lobby /play/online...")
                        search_started_at = None
                        time_option_clicked_at = 0.0
                        self.reader.navigate("https://www.chess.com/play/online")
                        if self._wait(2.8):
                            break
                        continue
                    if self._wait(0.8):
                        break
                    continue

                # 4) Lobby: select time control & click Play
                if self.stop_after_game_event.is_set():
                    self.state.phase = "idle"
                    self.state.status = "Arrêté après la partie"
                    self._log("Autopilot arrêté proprement avant de relancer une partie.", "ok")
                    return
                cur_url = (dom.get("url") or "").lower()
                if "/play/online" not in cur_url and ("/game/" not in cur_url or "/analysis" in cur_url or "/review" in cur_url):
                    self.state.phase = "lobby"
                    self.state.status = "Navigation vers /play/online..."
                    self.reader.navigate("https://www.chess.com/play/online")
                    if self._wait(2.5):
                        break
                    continue

                self.state.phase = "lobby"
                self.state.current_move_text = "Lobby"
                self.state.current_source_text = f"Objectif cadence : {tc_meta['label']}"
                sel_time_norm = normalize_time_control(dom.get("selectedTimeText") or "")
                time_matches = (sel_time_norm == self.state.time_control)

                if not time_matches:
                    if dom.get("timeOptionRect"):
                        lobby_stuck_since = None
                        lobby_stuck_reloads = 0
                        tr = dom["timeOptionRect"]
                        if not self._click_dom_rect(tr):
                            continue
                        time_option_clicked_at = time.monotonic()
                        if self._wait(0.9):
                            break
                        continue
                    if dom.get("moreOptionsRect") and (time.monotonic() - time_option_clicked_at) < 4.5 and (time.monotonic() - more_options_clicked_at) > 2.5:
                        lobby_stuck_since = None
                        lobby_stuck_reloads = 0
                        mr = dom["moreOptionsRect"]
                        if not self._click_dom_rect(mr):
                            continue
                        more_options_clicked_at = time.monotonic()
                        if self._wait(0.7):
                            break
                        continue
                    if dom.get("timeSelectorRect") and (time.monotonic() - time_option_clicked_at) > 1.5:
                        lobby_stuck_since = None
                        lobby_stuck_reloads = 0
                        sr = dom["timeSelectorRect"]
                        self.state.status = f"Sélection cadence {tc_meta['label']}..."
                        if not self._click_dom_rect(sr):
                            continue
                        time_option_clicked_at = time.monotonic()
                        if self._wait(0.9):
                            break
                        continue
                    if (time.monotonic() - time_option_clicked_at) < 4.5:
                        if self._wait(0.5):
                            break
                        continue
                    # Recover if /play/online rendered blank or dead without any lobby controls
                    if not dom.get("playBtnRect"):
                        now_stuck = time.monotonic()
                        if lobby_stuck_since is None:
                            lobby_stuck_since = now_stuck
                        elif (now_stuck - lobby_stuck_since) >= 10.0:
                            lobby_stuck_reloads += 1
                            lobby_stuck_since = now_stuck
                            if lobby_stuck_reloads >= 3:
                                self._cleanup_frozen_cdp(target_cdp_port)
                                self.state.phase = "error"
                                self.state.status = "Lobby Chess.com figé / vide — slot libéré"
                                self._log("Lobby Chess.com sans bouton ni cadence après 3 rechargements — libération du slot Pool.", "warn")
                                return
                            self._log(f"Lobby Chess.com inactif ({lobby_stuck_reloads}/3) — rechargement...", "info")
                            if lobby_stuck_reloads >= 2 and self.state.headless:
                                self._ensure_cdp_or_relaunch("https://www.chess.com/play/online")
                            else:
                                self.reader.navigate("https://www.chess.com/play/online")
                            if self._wait(2.5):
                                break
                            continue
                    # Never click Play while the lobby still shows a different time control
                    if self._wait(0.6):
                        break
                    continue

                lobby_stuck_since = None
                lobby_stuck_reloads = 0

                if dom.get("playBtnRect"):
                    c_hit, c_reason = has_search_collision(self.state.time_control, guard_state)
                    if c_hit:
                        if collision_started_at <= 0.0:
                            collision_started_at = time.monotonic()
                        if (time.monotonic() - collision_started_at) < self.MAX_MANUAL_GUARD_WAIT_SEC:
                            self.state.status = f"Pause anti auto-match : {c_reason}"
                            if not collision_logged:
                                self._log(f"Anti auto-match : mise en attente ({c_reason})...", "info")
                                collision_logged = True
                            self._emit_state()
                            if self._wait(1.0):
                                break
                            continue
                        self._log(f"Attente garde-fou lobby dépassée ({int(self.MAX_MANUAL_GUARD_WAIT_SEC)}s) — reprise.", "warn")
                    collision_started_at = 0.0
                    if collision_logged:
                        collision_logged = False
                        stagger = random.uniform(2.0, 4.5)
                        if self._wait(stagger):
                            break
                    retry_action = lobby_retry.next_action(time.monotonic())
                    if retry_action == "refresh":
                        fresh_dom = self.reader.evaluate_js(inspect_js)
                        if not isinstance(fresh_dom, dict) or fresh_dom.get("inGame") or fresh_dom.get("isSearching"):
                            continue
                        self._log("Aucune recherche confirmée après trois clics — retour au lobby.")
                        self.reader.navigate("https://www.chess.com/play/online")
                        continue
                    if retry_action in ("wait", "backoff"):
                        if retry_action == "backoff":
                            lobby_backoff_hits += 1
                            if self._check_chesscom_account_closed():
                                self._notify_ban("chesscom_closed")
                                self.state.phase = "error"
                                self.state.status = "Compte banni / fermé — passage au suivant"
                                self._log("Compte banni/fermé détecté dans le lobby — arrêt immédiat et rotation.", "error")
                                return
                            if lobby_backoff_hits >= 2:
                                if self._calibration_stage:
                                    self._log(
                                        f"Matchmaking {self._calibration_stage} indisponible après 2 pauses — passage à l'étape suivante.",
                                        "warn",
                                    )
                                    self._stage_attempts = max(self._stage_attempts, 4)
                                    cal_act = self._advance_after_goal_or_stage_end(None)
                                    if cal_act in ("done", "stop_after_game", "rotated"):
                                        return
                                    if cal_act == "switched":
                                        _apply_stage_switch()
                                        self.reader.navigate("https://www.chess.com/play/online")
                                        if self._wait(2.2):
                                            break
                                        continue
                                self.state.phase = "error"
                                self.state.status = "Lobby bloqué — passage au compte suivant"
                                self._log("Matchmaking impossible après 2 pauses — arrêt pour libérer le slot Pool.", "warn")
                                return
                            self.state.status = "Recherche non confirmée — pause de 60 s"
                            self._write_incident("Le bouton Jouer ne confirme aucune recherche", "lobby_backoff")
                            self._log("Recherche non confirmée — nouvelle tentative dans 60 s.", "info")
                        if self._wait(0.5):
                            break
                        continue
                    pr = dom["playBtnRect"]
                    fresh_dom = self.reader.evaluate_js(inspect_js)
                    if not isinstance(fresh_dom, dict) or fresh_dom.get("inGame") or fresh_dom.get("isSearching"):
                        continue
                    pr = fresh_dom.get("playBtnRect")
                    if not pr:
                        continue
                    live_r = self._refresh_official_rating(tc_meta)
                    if not self._calibration_stage:
                        pre_act = self._advance_after_goal_or_stage_end(live_r, allow_max_games_stop=False)
                        if pre_act in ("done", "stop_after_game", "rotated"):
                            return
                        if pre_act == "switched":
                            _apply_stage_switch()
                            self.reader.navigate("https://www.chess.com/play/online")
                            if self._wait(2.0):
                                break
                            continue
                    else:
                        if self._stage_games_played >= 1:
                            cal_act = self._advance_after_goal_or_stage_end(live_r, allow_max_games_stop=False)
                            if cal_act in ("done", "stop_after_game", "rotated"):
                                return
                            if cal_act == "switched":
                                _apply_stage_switch()
                                self.reader.navigate("https://www.chess.com/play/online")
                                if self._wait(2.0):
                                    break
                                continue
                        elif self.state.username:
                            try:
                                wst = fetch_chesscom_web_member_stats(self.state.username, timeout=2.5)
                                if isinstance(wst, dict) and wst.get("ok") and int((wst.get("game_counts") or {}).get(self._calibration_stage) or 0) >= 1:
                                    self._stage_games_played = 1
                                    wr_val = (wst.get("ratings") or {}).get(self._calibration_stage)
                                    if isinstance(wr_val, int) and wr_val > 0:
                                        self._stage_ratings[self._calibration_stage] = int(wr_val)
                                    cal_act = self._advance_after_goal_or_stage_end(wr_val, allow_max_games_stop=False)
                                    if cal_act in ("done", "stop_after_game", "rotated"):
                                        return
                                    if cal_act == "switched":
                                        _apply_stage_switch()
                                        self.reader.navigate("https://www.chess.com/play/online")
                                        if self._wait(2.0):
                                            break
                                        continue
                            except Exception:
                                pass
                    self.state.status = f"Lancement partie {tc_meta['label']}..."
                    self._log(f"Clic sur Jouer ({tc_meta['label']})...")
                    if not self._click_dom_rect(pr, js_fallback=(lobby_retry.attempts >= 2)):
                        continue
                    search_started_at = time.monotonic()
                    lobby_retry_clicks = 0
                    if self._wait(1.4):
                        break
                    continue

                lobby_retry_clicks += 1
                if lobby_retry_clicks == 6:
                    self._log(
                        f"Lobby en attente (cadence={dom.get('selectedTimeText') or '?'}, "
                        f"play={bool(dom.get('playBtnRect'))})..."
                    )
                if lobby_retry_clicks > 12:
                    lobby_retry_clicks = 0
                    self._log("Actualisation du lobby /play/online...")
                    self.reader.navigate("https://www.chess.com/play/online")
                if self._wait(0.9):
                    break

        except Exception as exc:
            logging.exception("Autopilot fatal error")
            self._stop_on_game_fault(f"Erreur Autopilot : {exc}")
        finally:
            sleep_guard.release()
            if self._calibration_stage and self.state.phase != "done":
                self.state.time_control = self._primary_tc
                self.state.category = self._primary_category
                self.state.calibration_stage = ""
                if self._primary_completed_rating:
                    self.state.current_rating = self._primary_completed_rating
            self.state.running = False
            if self.state.phase not in ("done", "error", "rotated", "max_games"):
                self.state.phase = "idle"
                self.state.status = "Arrêté"
            self._emit_state()
            try:
                self.engines.close()
            except Exception:
                pass
            try:
                self.reader.close()
            except Exception:
                pass
            if self.state.headless and browser_launched and not self._cdp_cleaned_up:
                close_cdp_browser(f"http://127.0.0.1:{target_cdp_port}")
