"""Domain tracker for game state reconstruction, objective CAPS accuracy, and PGN export."""
from __future__ import annotations

import io
import json
import logging
import math
import os
import re
import subprocess
import threading
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from typing import Optional

import chess
import chess.engine
import chess.pgn
import requests

from board_reader import BoardSnapshot
from engines import EngineResult
from openings import OpeningInfo, identify_opening


def describe_eval_fr(my_cp: int, my_mate: Optional[int]) -> tuple[str, str, str]:
    """Return (plain_french_meaning, verdict_badge, css_class) from the player's perspective."""
    if my_mate is not None:
        if my_mate > 0:
            return f"Mat forcé en {abs(my_mate)} coup(s)", f"Mat en {abs(my_mate)} pour toi", "good"
        return f"Mat adverse en {abs(my_mate)} coup(s)", f"Danger mat en {abs(my_mate)}", "bad"

    abs_cp = abs(my_cp)
    if abs_cp < 10:
        return "Équilibre strict", "Équilibre", ""
    ahead = my_cp > 0
    side_txt = "d'avance" if ahead else "de retard"
    cls = "good" if ahead else "bad"
    if abs_cp < 35:
        lbl = "Micro-avantage" if ahead else "Micro-retard"
        return f"{lbl} ({my_cp / 100.0:+.2f})", lbl, cls
    if abs_cp < 95:
        lbl = "Léger avantage" if ahead else "Léger retard"
        return f"{lbl} ({my_cp / 100.0:+.2f})", lbl if ahead else "Légèrement derrière", cls
    if abs_cp < 240:
        pions = round(abs_cp / 100.0, 1)
        return f"~{pions} pion(s) {side_txt}", "Tu as l'avantage" if ahead else "En retard", cls
    if abs_cp < 420:
        return f"~1 pièce mineure (Fou/Cavalier) {side_txt}", "Tu domines" if ahead else "Pièce de retard", cls
    if abs_cp < 700:
        return f"~1 Tour {side_txt}", "Gros avantage" if ahead else "Tour de retard", cls
    return f"~1 Dame ou plus {side_txt}", "Victoire proche" if ahead else "Position critique", cls


def win_probability(cp_pov: int) -> float:
    """Lichess/CAPS win probability [0..100] from centipawns."""
    clamped = max(-2500, min(2500, cp_pov))
    return 50.0 + 50.0 * (2.0 / (1.0 + math.exp(-0.00368208 * clamped)) - 1.0)


def move_accuracy_pct(mover_cp_before: int, mover_cp_after: int) -> tuple[float, float]:
    """Return (win_chance_loss_pct, objective_move_accuracy_pct)."""
    w_before = win_probability(mover_cp_before)
    w_after = win_probability(mover_cp_after)
    win_loss = max(0.0, w_before - w_after)
    acc = 103.1668 * math.exp(-0.04354 * win_loss) - 3.1669
    return win_loss, max(0.0, min(100.0, acc))


def grade_move_objective(
    win_loss: float,
    loss_cp: int,
    played_uci: str,
    best_uci: Optional[str],
) -> tuple[float, str, str]:
    """Strict /10 grade: 10.0/10 is awarded ONLY for the exact #1 full-strength move."""
    if best_uci and played_uci == best_uci:
        return 10.0, "Meilleur coup", "q-best"
    if win_loss <= 1.2 and loss_cp <= 20:
        score = round(9.7 - (win_loss / 1.2) * 0.7, 1)
        return score, "Excellent", "q-best"
    if win_loss <= 4.0 and loss_cp <= 55:
        score = round(8.9 - (min(1.0, win_loss / 4.0)) * 1.4, 1)
        return score, "Bon coup", "q-good"
    if win_loss <= 9.5:
        score = round(7.4 - ((win_loss - 4.0) / 5.5) * 2.4, 1)
        return score, "Imprécision", "q-inacc"
    if win_loss <= 18.0:
        score = round(4.9 - ((win_loss - 9.5) / 8.5) * 2.4, 1)
        return score, "Erreur", "q-mistake"
    score = max(0.5, round(2.4 - min(1.9, (win_loss - 18.0) / 22.0), 1))
    return score, "Gaffe", "q-blunder"


_PIECE_NAMES_FR = {
    chess.PAWN: "Pion",
    chess.KNIGHT: "Cavalier",
    chess.BISHOP: "Fou",
    chess.ROOK: "Tour",
    chess.QUEEN: "Dame",
    chess.KING: "Roi",
}
_PIECE_VAL = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 0,
}
_CENTER_SQUARES = {chess.E4, chess.D4, chess.E5, chess.D5}


def detect_game_phase(board: chess.Board) -> str:
    """Classify board into Ouverture / Milieu de jeu / Finale based on non-pawn material."""
    non_pawn = 0
    queens = 0
    for pt in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        cnt = len(board.pieces(pt, chess.WHITE)) + len(board.pieces(pt, chess.BLACK))
        non_pawn += cnt * _PIECE_VAL[pt]
        if pt == chess.QUEEN:
            queens = cnt
    if board.ply() <= 14 and non_pawn >= 54:
        return "Ouverture"
    if non_pawn <= 22 or (queens == 0 and non_pawn <= 28):
        return "Finale"
    return "Milieu de jeu"


def material_delta_fr(board: chess.Board, my_color: chess.Color) -> str:
    """Return net material count badge relative to my_color (e.g. '+3 pts' or '=')."""
    w_score = sum(len(board.pieces(pt, chess.WHITE)) * val for pt, val in _PIECE_VAL.items())
    b_score = sum(len(board.pieces(pt, chess.BLACK)) * val for pt, val in _PIECE_VAL.items())
    diff = (w_score - b_score) if my_color == chess.WHITE else (b_score - w_score)
    if diff == 0:
        return "Matériel ="
    return f"Matériel {diff:+d}"


def explain_move_fr(board: chess.Board, move_uci: str, mate: Optional[int] = None) -> str:
    """Instant tactical/positional French rationale for a recommended move."""
    if not move_uci or len(move_uci) < 4:
        return ""
    try:
        mv = chess.Move.from_uci(move_uci)
        if mv not in board.legal_moves:
            return ""
    except ValueError:
        return ""

    if mate is not None and mate > 0:
        return "Mat forcé en 1 coup !" if mate == 1 else f"Réseau de mat (M{mate})"

    tags: list[str] = []
    if board.is_castling(mv):
        return "Roque · mise à l'abri du Roi"
    if mv.promotion:
        promo_name = _PIECE_NAMES_FR.get(mv.promotion, "Pièce")
        tags.append(f"Promotion {promo_name}")
    if board.is_en_passant(mv):
        tags.append("Prise en passant")
    elif board.is_capture(mv):
        victim = board.piece_at(mv.to_square)
        v_name = _PIECE_NAMES_FR.get(victim.piece_type, "Pièce") if victim else "Pièce"
        tags.append(f"Capture {v_name}")
    if board.gives_check(mv):
        tags.append("Échec au Roi")

    if tags:
        return " · ".join(tags)

    piece = board.piece_at(mv.from_square)
    if mv.to_square in _CENTER_SQUARES:
        return "Contrôle du centre"
    if piece and piece.piece_type in (chess.KNIGHT, chess.BISHOP):
        home_rank = 0 if piece.color == chess.WHITE else 7
        if chess.square_rank(mv.from_square) == home_rank:
            return "Développement actif"
    if piece and piece.piece_type == chess.ROOK:
        f_idx = chess.square_file(mv.to_square)
        has_own_pawn = any(
            board.piece_at(chess.square(f_idx, r)) == chess.Piece(chess.PAWN, board.turn)
            for r in range(8)
        )
        return "Colonne ouverte" if not has_own_pawn else "Activation de Tour"
    if piece and piece.piece_type == chess.PAWN and chess.square_rank(mv.to_square) in (5, 2):
        return "Gain d'espace"
    return "Coup positionnel optimal"


def _fmt_eval(cp_val: Optional[int], mate_val: Optional[int], flip_sign: int) -> tuple[str, int, Optional[int]]:
    if mate_val is not None:
        m = mate_val * flip_sign
        return (f"+M{abs(m)}" if m > 0 else f"-M{abs(m)}"), (10000 if m > 0 else -10000), m
    if cp_val is not None:
        v = cp_val * flip_sign
        return f"{v / 100.0:+.2f}", v, None
    return "—", 0, None


def estimate_playing_elo(accuracy_pct: Optional[float], avg_acpl: Optional[float] = None) -> Optional[int]:
    """Estimate realistic playing Elo [450..2900] blending CAPS accuracy and ACPL."""
    if accuracy_pct is None:
        return None
    norm = max(0.0, min(1.0, (accuracy_pct - 42.0) / 58.0))
    acc_elo = 450.0 + 2450.0 * (norm ** 1.35)
    if avg_acpl is not None and avg_acpl > 15.0:
        acpl_cap = max(550.0, 2520.0 - 25.0 * avg_acpl)
        if acc_elo > acpl_cap:
            acc_elo = 0.35 * acc_elo + 0.65 * acpl_cap
    return int(round(max(450.0, min(2900.0, acc_elo))))


def aggregate_caps_accuracy(accs: list[float]) -> Optional[float]:
    """CAPS-style accuracy aggregation balancing consistency with tactical mistakes."""
    if not accs:
        return None
    n = len(accs)
    arith = sum(accs) / n
    rms_loss = math.sqrt(sum((100.0 - a) ** 2 for a in accs) / n)
    rms_acc = max(0.0, 100.0 - rms_loss)
    return round(max(0.0, min(100.0, 0.60 * arith + 0.40 * rms_acc)), 1)


_CHESSCOM_MEMBER_CLOSED_RE = re.compile(
    r"closed\s*:\s*(?:fair\s*play|abuse|inactivity)|"
    r"staff_mod_account/blocked\.lottie|"
    r"this\s+(?:member'?s?\s+)?account\s+has\s+been\s+(?:closed|suspended|disabled)|"
    r"(?:ce|votre)\s+compte\s+a\s+été\s+(?:fermé|suspendu|désactivé)|"
    r"violated\s+our\s+fair\s+play",
    re.I,
)


def is_chesscom_member_closed_html(final_url: str, html_text: str) -> tuple[bool, str]:
    """Detect Chess.com member closure banners/redirects even when the public JSON API lags on 'basic'."""
    url_low = str(final_url or "").lower()
    if any(seg in url_low for seg in ("/closed", "/suspended", "/disabled")):
        return True, "closed:redirect"
    if not isinstance(html_text, str) or not html_text:
        return False, ""
    m = _CHESSCOM_MEMBER_CLOSED_RE.search(html_text)
    if not m:
        return False, ""
    matched = m.group(0).lower()
    if "fair play" in matched or "blocked.lottie" in matched:
        return True, "closed:fair_play"
    if "suspend" in matched:
        return True, "closed:suspended"
    return True, "closed:web"


def check_chesscom_member_closed_web(username: str, timeout: float = 3.5) -> tuple[bool, str]:
    """Query public /member/<username> page to catch closures before api.chess.com/pub updates."""
    uname = (username or "").strip().lower()
    if not uname:
        return False, ""
    try:
        resp = requests.get(
            f"https://www.chess.com/member/{uname}",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ChessAssistantPro/1.0"},
            timeout=timeout,
            allow_redirects=True,
        )
        if resp.status_code in (403, 410):
            return True, f"closed:http_{resp.status_code}"
        if resp.ok:
            return is_chesscom_member_closed_html(getattr(resp, "url", ""), getattr(resp, "text", ""))
    except Exception:
        pass
    return False, ""


def fetch_chesscom_web_member_stats(username: str, timeout: float = 4.0) -> dict:
    """
    Query Chess.com's live `/callback/member/stats/<username>` endpoint (the exact live data rendered
    on https://www.chess.com/member/<username>), returning exact mode ratings and played game counts.
    """
    uname = (username or "").strip().lower()
    if not uname:
        return {"ok": False, "ratings": {}, "game_counts": {}}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ChessAssistantPro/1.0",
        "Accept": "application/json, text/plain, */*",
    }
    key_map = {
        "lightning": "blitz",
        "blitz": "blitz",
        "bullet": "bullet",
        "rapid": "rapid",
    }
    try:
        resp = requests.get(
            f"https://www.chess.com/callback/member/stats/{uname}",
            headers=headers,
            timeout=timeout,
        )
        if not resp.ok:
            return {"ok": False, "status_code": resp.status_code, "ratings": {}, "game_counts": {}}
        data = resp.json() or {}
        stats_list = data.get("stats") if isinstance(data, dict) else None
        if not isinstance(stats_list, list):
            return {"ok": False, "ratings": {}, "game_counts": {}}
        ratings: dict[str, Optional[int]] = {"blitz": None, "bullet": None, "rapid": None}
        game_counts: dict[str, int] = {"blitz": 0, "bullet": 0, "rapid": 0}
        for item in stats_list:
            if not isinstance(item, dict):
                continue
            cat = key_map.get(str(item.get("key") or "").strip().lower())
            if not cat:
                continue
            st = item.get("stats")
            if not isinstance(st, dict):
                continue
            gc_raw = st.get("total_game_count")
            if isinstance(gc_raw, (int, float)):
                gc = max(0, int(gc_raw))
            elif any(isinstance(st.get(k), (int, float)) for k in ("total_win_count", "total_loss_count", "total_draw_count")):
                gc = max(
                    0,
                    int(st.get("total_win_count") or 0)
                    + int(st.get("total_loss_count") or 0)
                    + int(st.get("total_draw_count") or 0),
                )
            else:
                gc = -1
            r_raw = st.get("rating")
            if gc == 0:
                game_counts[cat] = 0
                ratings[cat] = None
            elif isinstance(r_raw, (int, float)) and int(r_raw) > 0:
                ratings[cat] = int(r_raw)
                game_counts[cat] = gc if gc > 0 else 1
        return {"ok": True, "ratings": ratings, "game_counts": game_counts}
    except Exception:
        return {"ok": False, "ratings": {}, "game_counts": {}}


def build_inspect_member_profile_js(username: str) -> str:
    """Build synchronous Chrome JS script to read displayed Blitz/Bullet/Rapid ratings from chess.com/member/<username>."""
    u_json = json.dumps(str(username or "").strip().lower())
    return f"""
(() => {{
  const uname = {u_json};
  const out = {{ ok: false, url: window.location.href || '', ratings: {{}} }};
  const mapHref = [
    ['blitz', 'a[href*="/stats/live/blitz"], [data-cy*="blitz" i]'],
    ['bullet', 'a[href*="/stats/live/bullet"], [data-cy*="bullet" i]'],
    ['rapid', 'a[href*="/stats/live/rapid"], [data-cy*="rapid" i]'],
  ];
  for (const [cat, sel] of mapHref) {{
    for (const el of document.querySelectorAll(sel)) {{
      const txt = String(el.innerText || el.textContent || '');
      if (!txt || /unrated|non classé/i.test(txt)) continue;
      const ratingEl = el.querySelector('[class*="rating"], strong, .stat-section-user-rating');
      const ratingTxt = ratingEl ? String(ratingEl.innerText || ratingEl.textContent || '') : txt;
      const nums = ((ratingTxt || txt).match(/\\b(\\d{{3,4}})\\b/g) || [])
        .map((n) => parseInt(n, 10))
        .filter((n) => n >= 200 && n <= 3800);
      if (nums.length) {{
        out.ratings[cat] = nums[0];
        out.ok = true;
        break;
      }}
    }}
  }}
  if (uname && !String(window.location.href || '').toLowerCase().includes(uname)) {{
    out.wrong_profile = true;
  }}
  return out;
}})()
"""


def fetch_chesscom_account_badge(username: str, timeout: float = 4.0, include_web_stats: bool = False) -> dict:
    """
    Query Chess.com for one account's ban status, exact mode ratings (B=Blitz, Bu=Bullet, R=Rapide),
    and game counts, reconciling /pub/stats with /member/<username> web backend when requested.
    """
    uname = (username or "").strip().lower()
    if not uname:
        return {"username": "", "banned": False, "status": "", "ratings": {}, "modes": [], "game_counts": {}}

    headers = {"User-Agent": "ChessAssistantPro/1.0 (local-desktop-client)"}
    banned = False
    status_str = ""
    last_online = 0
    profile_url = f"https://www.chess.com/member/{uname}"
    api_checked = False
    try:
        prof_resp = requests.get(f"https://api.chess.com/pub/player/{uname}", headers=headers, timeout=timeout)
        if prof_resp.status_code in (404, 410):
            return {
                "username": uname,
                "banned": False,
                "status": "not_found",
                "last_online": 0,
                "profile_url": profile_url,
                "ratings": {},
                "modes": [],
                "game_counts": {},
            }
        if prof_resp.ok:
            api_checked = True
            prof = prof_resp.json() or {}
            status_str = str(prof.get("status") or "").strip()
            last_online = int(prof.get("last_online") or 0)
            if prof.get("url"):
                profile_url = str(prof["url"])
            if any(tok in status_str.lower() for tok in ("closed", "ban", "suspend", "disabled")):
                banned = True
    except Exception:
        pass

    ratings: dict[str, Optional[int]] = {"blitz": None, "bullet": None, "rapid": None}
    game_counts: dict[str, int] = {"blitz": 0, "bullet": 0, "rapid": 0}
    stats_dates: dict[str, int] = {}
    modes: list[dict] = []
    pub_stats_ok = False
    if not banned:
        try:
            st_resp = requests.get(f"https://api.chess.com/pub/player/{uname}/stats", headers=headers, timeout=timeout)
            if st_resp.status_code in (403, 410):
                banned = True
            elif st_resp.ok:
                pub_stats_ok = True
                st = st_resp.json() or {}
                for api_key, short_key, code, label in (
                    ("chess_blitz", "blitz", "B", "Blitz"),
                    ("chess_bullet", "bullet", "Bu", "Bullet"),
                    ("chess_rapid", "rapid", "R", "Rapide"),
                ):
                    cat_obj = st.get(api_key) or {}
                    rec = cat_obj.get("record")
                    has_rec = isinstance(rec, dict) and any(k in rec for k in ("win", "loss", "draw"))
                    gc = (
                        max(0, int(rec.get("win") or 0) + int(rec.get("loss") or 0) + int(rec.get("draw") or 0))
                        if has_rec
                        else -1
                    )
                    last_obj = cat_obj.get("last") or {}
                    if gc == 0:
                        game_counts[short_key] = 0
                        continue
                    if isinstance(last_obj.get("rating"), int):
                        r_val = last_obj["rating"]
                        ratings[short_key] = r_val
                        game_counts[short_key] = gc if gc > 0 else 1
                        modes.append({"code": code, "label": label, "rating": r_val})
                        if isinstance(last_obj.get("date"), (int, float)):
                            stats_dates[short_key] = int(last_obj["date"])
        except Exception:
            pass
        if not banned and api_checked:
            web_closed, web_reason = check_chesscom_member_closed_web(uname, timeout=min(timeout, 3.5))
            if web_closed:
                banned = True
                status_str = web_reason

    out: dict = {
        "username": uname,
        "banned": banned,
        "status": status_str,
        "last_online": last_online,
        "profile_url": profile_url,
        "ratings": ratings,
        "modes": modes,
        "game_counts": game_counts,
    }
    if stats_dates:
        out["stats_dates"] = stats_dates

    if include_web_stats and not banned:
        if stats_dates:
            out = enrich_badge_with_latest_game(uname, out, timeout=min(timeout, 2.5)) or out
        web_st = fetch_chesscom_web_member_stats(uname, timeout=min(timeout, 4.0))
        if web_st.get("ok"):
            out["profile_verified"] = True
            w_ratings = web_st.get("ratings") or {}
            w_counts = web_st.get("game_counts") or {}
            cur_ratings = dict(out.get("ratings") or {})
            cur_counts = dict(out.get("game_counts") or {})
            for short_key in ("blitz", "bullet", "rapid"):
                w_gc = int(w_counts.get(short_key) or 0)
                p_gc = int(cur_counts.get(short_key) or 0)
                w_r = w_ratings.get(short_key)
                if w_gc == 0 and p_gc == 0:
                    cur_counts[short_key] = 0
                    cur_ratings[short_key] = None
                elif isinstance(w_r, int) and w_r > 0 and (cur_ratings.get(short_key) is None or w_gc >= p_gc):
                    cur_ratings[short_key] = w_r
                    cur_counts[short_key] = max(p_gc, w_gc)
            out["ratings"] = cur_ratings
            out["game_counts"] = cur_counts
            out["modes"] = [
                {"code": m_code, "label": m_lbl, "rating": int(cur_ratings[m_key])}
                for m_key, m_code, m_lbl in (("blitz", "B", "Blitz"), ("bullet", "Bu", "Bullet"), ("rapid", "R", "Rapide"))
                if isinstance(cur_ratings.get(m_key), int) and cur_ratings[m_key] > 0
            ]
        elif pub_stats_ok:
            out["profile_verified"] = True
    return out


def enrich_badge_with_latest_game(username: str, badge: Optional[dict], timeout: float = 2.5) -> dict:
    """
    Reconcile /stats badge ratings against the most recent archived game when /stats CDN lags.
    Only overrides a category rating if an archived rated game has end_time strictly newer than /stats last.date.
    """
    if not isinstance(badge, dict):
        return {}
    uname = str(username or badge.get("username") or "").strip().lower()
    stats_dates = badge.get("stats_dates")
    if not uname or badge.get("banned") or not isinstance(stats_dates, dict) or not stats_dates:
        return badge

    headers = {"User-Agent": "ChessAssistantPro/1.0 (local-desktop-client)"}
    try:
        arch_resp = requests.get(f"https://api.chess.com/pub/player/{uname}/games/archives", headers=headers, timeout=timeout)
        if not arch_resp.ok:
            return badge
        archives = (arch_resp.json() or {}).get("archives") or []
        if not archives:
            return badge
        last_url = str(archives[-1] or "").strip()
        if not last_url:
            return badge
        games_resp = requests.get(last_url, headers=headers, timeout=timeout)
        if not games_resp.ok:
            return badge
        games = (games_resp.json() or {}).get("games") or []
        if not isinstance(games, list) or not games:
            return badge
    except Exception:
        return badge

    latest_by_tc: dict[str, tuple[int, int]] = {}
    scanned = 0
    for g in reversed(games):
        scanned += 1
        if scanned > 60:
            break
        if not isinstance(g, dict):
            continue
        if g.get("rated") is False:
            continue
        rules = str(g.get("rules") or "chess").lower()
        if rules != "chess":
            continue
        tc = str(g.get("time_class") or "").lower()
        if tc not in ("blitz", "bullet", "rapid"):
            continue
        end_ts = int(g.get("end_time") or 0)
        rating_val: Optional[int] = None
        for side_key in ("white", "black"):
            side = g.get(side_key)
            if isinstance(side, dict) and str(side.get("username") or "").strip().lower() == uname:
                rv = side.get("rating")
                if isinstance(rv, int) and rv > 0:
                    rating_val = rv
                break
        if rating_val is None:
            continue
        prev = latest_by_tc.get(tc)
        if prev is None or end_ts > prev[0]:
            latest_by_tc[tc] = (end_ts, rating_val)
        if len(latest_by_tc) >= 3:
            break

    if not latest_by_tc:
        return badge

    out = dict(badge)
    ratings = dict(out.get("ratings") or {})
    modes = [dict(m) for m in (out.get("modes") or []) if isinstance(m, dict)]
    cat_meta = {"blitz": ("B", "Blitz"), "bullet": ("Bu", "Bullet"), "rapid": ("R", "Rapide")}
    changed = False
    for tc, (end_ts, g_rating) in latest_by_tc.items():
        st_ts = int(stats_dates.get(tc) or 0)
        if end_ts > st_ts and g_rating > 0 and ratings.get(tc) != g_rating:
            ratings[tc] = g_rating
            stats_dates_copy = dict(out.get("stats_dates") or {})
            stats_dates_copy[tc] = end_ts
            out["stats_dates"] = stats_dates_copy
            code, label = cat_meta[tc]
            found_m = False
            for m in modes:
                if str(m.get("code") or "").lower() == code.lower() or str(m.get("label") or "").lower() == label.lower():
                    m["rating"] = g_rating
                    found_m = True
            if not found_m:
                modes.append({"code": code, "label": label, "rating": g_rating})
            changed = True
    if changed:
        out["ratings"] = ratings
        out["modes"] = modes
    return out


def fetch_chesscom_official_profile(username: str, timeout: float = 5.0) -> dict:
    """
    Read-only query to Chess.com Published-Data API (/stats and /games/archives)
    for official ratings and official Game Review CAPS accuracies (where reviewed).
    """
    uname = (username or "").strip().lower()
    if not uname:
        return {"ok": False, "username": "", "error": "Pseudo Chess.com manquant."}

    headers = {"User-Agent": "ChessAssistantPro/1.0 (local-desktop-client)"}
    ratings: dict[str, Optional[int]] = {"rapid": None, "blitz": None, "bullet": None}
    try:
        st_resp = requests.get(f"https://api.chess.com/pub/player/{uname}/stats", headers=headers, timeout=timeout)
        if st_resp.status_code == 404:
            return {"ok": False, "username": uname, "error": f"Joueur « {uname} » introuvable sur Chess.com."}
        st_resp.raise_for_status()
        st = st_resp.json()
        for api_key, short_key in (("chess_rapid", "rapid"), ("chess_blitz", "blitz"), ("chess_bullet", "bullet")):
            last_obj = (st.get(api_key) or {}).get("last") or {}
            if isinstance(last_obj.get("rating"), int):
                ratings[short_key] = last_obj["rating"]
    except Exception as exc:
        return {"ok": False, "username": uname, "error": f"Erreur API Chess.com : {exc}"}

    reviewed_games: list[dict] = []
    try:
        arch_resp = requests.get(f"https://api.chess.com/pub/player/{uname}/games/archives", headers=headers, timeout=timeout)
        if arch_resp.ok:
            archives = (arch_resp.json() or {}).get("archives") or []
            for arch_url in reversed(archives[-2:]):
                g_resp = requests.get(arch_url, headers=headers, timeout=timeout)
                if not g_resp.ok:
                    continue
                games = (g_resp.json() or {}).get("games") or []
                for g in reversed(games):
                    accs = g.get("accuracies")
                    if not isinstance(accs, dict):
                        continue
                    w_info = g.get("white") or {}
                    b_info = g.get("black") or {}
                    w_user = str(w_info.get("username") or "").lower()
                    b_user = str(b_info.get("username") or "").lower()
                    if uname == w_user:
                        my_side, opp_side = w_info, b_info
                        my_acc, opp_acc = accs.get("white"), accs.get("black")
                    elif uname == b_user:
                        my_side, opp_side = b_info, w_info
                        my_acc, opp_acc = accs.get("black"), accs.get("white")
                    else:
                        continue
                    if my_acc is None:
                        continue
                    res_code = str(my_side.get("result") or "")
                    wdl = "V" if res_code == "win" else ("D" if res_code in ("checkmated", "timeout", "resigned", "lose", "abandoned") else "N")
                    end_ts = g.get("end_time") or 0
                    dt_str = datetime.fromtimestamp(end_ts).strftime("%d/%m %H:%M") if end_ts else ""
                    reviewed_games.append({
                        "date": dt_str,
                        "time_class": str(g.get("time_class") or ""),
                        "my_acc": round(float(my_acc), 1),
                        "opp_acc": round(float(opp_acc), 1) if opp_acc is not None else None,
                        "my_rating": my_side.get("rating"),
                        "opp_rating": opp_side.get("rating"),
                        "wdl": wdl,
                        "url": str(g.get("url") or ""),
                    })
                    if len(reviewed_games) >= 12:
                        break
                if len(reviewed_games) >= 12:
                    break
    except Exception:
        pass

    caps_vals = [rg["my_acc"] for rg in reviewed_games]
    caps_avg = round(sum(caps_vals) / len(caps_vals), 1) if caps_vals else None
    return {
        "ok": True,
        "username": uname,
        "ratings": ratings,
        "caps_avg": caps_avg,
        "caps_count": len(caps_vals),
        "reviewed_games": reviewed_games[:6],
        "error": "",
    }


class GameTracker:
    """Maintains move-by-move eval history, CAPS/ACPL accuracy, persistent history, and PGN export."""

    _HISTORY_LIMIT = 100
    _ARCHIVE_LOCK = threading.RLock()

    def __init__(self, history_dir: Optional[Path] = None, *, play_mode: str = "unknown",
                 profile_id: str = "", username: str = "") -> None:
        self._history_file: Optional[Path] = (history_dir / "session_history.json") if history_dir else None
        self._games_dir: Optional[Path] = (history_dir / "games") if history_dir else None
        self._history_lock = self._ARCHIVE_LOCK
        self.play_mode = play_mode
        self.profile_id = profile_id
        self.profile_username = username
        self.last_my_username = ""
        self.last_play_mode = ""
        self.last_profile_id = ""
        self.game_history: list[dict] = []
        self.my_move_accs: list[float] = []
        self.opp_move_accs: list[float] = []
        self.my_notes: list[float] = []
        self.my_cpls: list[int] = []
        self.ply_eval_cache: dict[int, tuple[int, Optional[int], Optional[str]]] = {}
        self.prev_board: Optional[chess.Board] = None
        self.prev_my_cp: Optional[int] = None
        self.prev_best_uci: Optional[str] = None
        self.ep_square: Optional[str] = None
        self.castling_mask: dict[str, bool] = {"K": True, "Q": True, "k": True, "q": True}
        self.last_hist_ply: int = 0
        self.last_logged_ply: int = -1
        self.last_san_moves: list[str] = []
        self.last_game_result: str = ""
        self.last_my_color: chess.Color = chess.WHITE
        self.last_my_rating: Optional[int] = None
        self.last_opp_rating: Optional[int] = None
        self.last_opp_username: str = ""
        self.last_is_bot_game: bool = False
        self.last_game_url: str = ""
        self.opening: Optional[OpeningInfo] = None
        self._archived_current: bool = False
        self._cfg_context: dict = {}
        self.session_games: list[dict] = self._load_persistent_history()

    @property
    def my_moves_played(self) -> int:
        """Number of moves played by our side in the current tracked game."""
        return sum(1 for m in self.game_history if m.get("is_mine"))

    def set_game_result(self, result_code: str, my_color: Optional[chess.Color] = None) -> None:
        """Record terminal game outcome and side color prior to archiving."""
        if result_code:
            self.last_game_result = result_code
        if my_color is not None:
            self.last_my_color = my_color

    def set_engine_context(self, mode: str, custom_elo: int, maia_hybrid: bool, stealth_preset: str) -> None:
        """Record active engine/ELO settings so saved games track exact ELO used."""
        self._cfg_context = {
            "configured_mode": mode,
            "configured_elo": custom_elo if mode == "elo_custom" else (1500 if mode == "elo_1500" else (2000 if mode == "elo_2000" else None)),
            "maia_hybrid": bool(maia_hybrid),
            "stealth_preset": str(stealth_preset),
        }

    def _load_persistent_history(self) -> list[dict]:
        with self._history_lock:
            rows = []
            if self._history_file and self._history_file.is_file():
                try:
                    raw = json.loads(self._history_file.read_text(encoding="utf-8"))
                    if isinstance(raw, list):
                        rows = [row for row in raw if isinstance(row, dict)]
                except (OSError, ValueError):
                    logging.warning("Index historique illisible, récupération depuis les parties")
            if self._games_dir and self._games_dir.is_dir():
                indexed = {row.get("game_file") for row in rows}
                files = sorted(self._games_dir.glob("game_*.json"), reverse=True)
                for path in files[:self._HISTORY_LIMIT]:
                    relative = f"games/{path.name}"
                    if relative in indexed:
                        continue
                    try:
                        record = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(record, dict):
                            rows.append(self._history_row(record, relative))
                    except (OSError, ValueError):
                        logging.warning("Archive de partie illisible : %s", path)
                rows.sort(key=lambda row: row.get("game_file") or "")
            return rows[-self._HISTORY_LIMIT :]

    @staticmethod
    def _history_row(record: dict, relative: str) -> dict:
        return {**{k: v for k, v in record.items() if k not in {"moves", "pgn"}}, "game_file": relative}

    def register_game_start(self, snap: BoardSnapshot, my_color: chess.Color) -> None:
        """Persist the game identity before the first move or evaluation."""
        gid = self._extract_gid(snap.game_url)
        if not gid or not self._history_file:
            return
        self.last_game_url = snap.game_url
        self.last_my_username = snap.my_username or self.profile_username
        self.last_my_color = my_color
        self.last_my_rating, self.last_opp_rating = snap.my_rating, snap.opp_rating
        self.last_opp_username = snap.opp_username
        self.last_is_bot_game = snap.is_bot_game
        self.last_profile_id, self.last_play_mode = self.profile_id, self.play_mode
        profile = re.sub(r"[^a-zA-Z0-9_-]", "", self.profile_id) or "unknown"
        folder = self._history_file.parent / "pending"
        path = folder / f"game_{gid}_{profile}.json"
        record = {
            "schema_version": 2, "timestamp_iso": datetime.now().astimezone().isoformat(),
            "my_username": self.last_my_username, "profile_id": self.profile_id,
            "play_mode": self.play_mode, "my_color": "white" if my_color else "black",
            "game_url": snap.game_url, "my_rating": snap.my_rating,
            "opp_rating": snap.opp_rating, "opp_username": snap.opp_username,
            "is_bot_game": snap.is_bot_game, **self._cfg_context,
        }
        with self._history_lock:
            folder.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                self._write_archive_json(path, record)

    def pending_games(self) -> list[tuple[Path, dict]]:
        if not self._history_file:
            return []
        records = []
        for path in (self._history_file.parent / "pending").glob("game_*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(record, dict):
                    records.append((path, record))
            except (OSError, ValueError):
                logging.warning("Enregistrement de début de partie illisible : %s", path)
        return records

    def _recover_registered_games(self, cc_by_id: dict, username: str) -> int:
        recovered = 0
        if not self._games_dir:
            return 0
        for path, pending in self.pending_games():
            if str(pending.get("my_username") or "").casefold() != username:
                continue
            official = cc_by_id.get(self._extract_gid(pending.get("game_url", "")))
            if not official:
                continue
            outcome = self._official_outcome_for_user(official, username)
            if not outcome:
                continue
            try:
                game = chess.pgn.read_game(io.StringIO(official.get("pgn") or ""))
                if game is None or game.errors:
                    continue
                board, moves = game.board(), []
                for move in game.mainline_moves():
                    mine = board.turn == (outcome["my_color"] == "white")
                    moves.append({
                        "ply": len(moves) + 1, "san": board.san(move),
                        "uci": move.uci(), "is_mine": mine, "eval_str": "—",
                        "note_10": None, "cpl": None, "q_text": "Non évalué",
                        "quality_label": "Non évalué", "quality_cls": "q-good",
                    })
                    board.push(move)
                gid = self._extract_gid(pending["game_url"])
                existing = next((row for row in self.session_games
                                 if self._extract_gid(row.get("game_url", "")) == gid
                                 and str(row.get("my_username") or "").casefold() == username), None)
                if existing and existing.get("game_file") and existing.get("wdl") == outcome["wdl"]:
                    saved_path = self._games_dir / Path(existing["game_file"]).name
                    try:
                        saved = json.loads(saved_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        saved = {}
                    if ([move.get("uci") for move in saved.get("moves", [])] == [move["uci"] for move in moves]
                            and saved.get("my_color") == outcome["my_color"]
                            and saved.get("result_code") == outcome["result_code"]):
                        path.unlink(missing_ok=True)
                        continue
                now = datetime.now().astimezone()
                ended = (datetime.fromtimestamp(official["end_time"]).astimezone()
                         if isinstance(official.get("end_time"), (int, float)) else now)
                record = {
                    **pending, **outcome, "date": ended.strftime("%d/%m %H:%M"),
                    "ended_at_iso": ended.isoformat(timespec="seconds"),
                    "pgn": official["pgn"], "pgn_source": "chesscom_official",
                    "moves": moves, "ply_count": len(moves),
                    "my_moves_played": sum(move["is_mine"] for move in moves),
                    "accuracy_pct": None, "opp_accuracy_pct": None,
                    "accuracy_source": None, "accuracy_evaluated_moves": 0,
                    "avg_acpl": None, "estimated_elo": None,
                    "recovered_from_start_record": True,
                }
                name = (Path(existing["game_file"]).name if existing and existing.get("game_file")
                        else f"game_{ended:%Y%m%d_%H%M%S_%f}_{uuid4().hex}.json")
                self._games_dir.mkdir(parents=True, exist_ok=True)
                self._write_archive_json(self._games_dir / name, record)
                if existing:
                    self.session_games.remove(existing)
                self.session_games.append(self._history_row(record, f"games/{name}"))
                self._save_persistent_history()
                path.unlink(missing_ok=True)
                recovered += 1
            except (OSError, ValueError, KeyError):
                logging.exception("Récupération de partie impossible : %s", path)
        return recovered

    @staticmethod
    def _write_archive_json(path: Path, value: object) -> None:
        tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as stream:
                json.dump(value, stream, indent=2, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    def _save_persistent_history(self) -> None:
        if not self._history_file:
            return
        with self._history_lock:
            try:
                self._history_file.parent.mkdir(parents=True, exist_ok=True)
                self._write_archive_json(self._history_file, self.session_games[-self._HISTORY_LIMIT :])
            except OSError:
                logging.exception("Impossible de sauvegarder l’index de l’historique")

    @staticmethod
    def _extract_gid(game_url: str) -> Optional[str]:
        m = re.search(r"/game/(?:live/)?(\d+)", str(game_url or ""))
        return m.group(1) if m else None

    @staticmethod
    def _official_outcome_for_user(cc_game: dict, uname_lower: str) -> Optional[dict]:
        w_info = cc_game.get("white") or {}
        b_info = cc_game.get("black") or {}
        w_user = str(w_info.get("username") or "").lower()
        b_user = str(b_info.get("username") or "").lower()
        if uname_lower == w_user:
            actual_col = "white"
            me, opp = w_info, b_info
        elif uname_lower == b_user:
            actual_col = "black"
            me, opp = b_info, w_info
        else:
            return None
        res_str = str(me.get("result") or "")
        if res_str == "win":
            wdl = "V"
            res_code = "1-0" if actual_col == "white" else "0-1"
        elif res_str in ("agreed", "repetition", "stalemate", "insufficient", "50move", "timevsinsufficient"):
            wdl = "N"
            res_code = "1/2-1/2"
        elif opp.get("result") == "win":
            wdl = "D"
            res_code = "0-1" if actual_col == "white" else "1-0"
        else:
            return None
        return {
            "my_color": actual_col,
            "wdl": wdl,
            "result_code": res_code,
            "official_reason": res_str,
            "my_rating": me.get("rating") if isinstance(me.get("rating"), int) else None,
            "opp_rating": opp.get("rating") if isinstance(opp.get("rating"), int) else None,
        }

    def reconcile_with_chesscom(self, username: str, timeout: float = 6.0) -> int:
        """
        Reconcile local saved games & session_history against Chess.com's official API
        for unfinished/unknown ('?') results or flipped colors. Returns count updated.
        """
        uname = (username or "").strip().lower()
        if not uname:
            return 0
        headers = {"User-Agent": "ChessAssistantPro/1.0 (local-desktop-client)"}
        cc_by_id: dict[str, dict] = {}
        try:
            arch_resp = requests.get(f"https://api.chess.com/pub/player/{uname}/games/archives", headers=headers, timeout=timeout)
            if not arch_resp.ok:
                return 0
            archives = (arch_resp.json() or {}).get("archives") or []
            for arch_url in reversed(archives[-2:]):
                g_resp = requests.get(arch_url, headers=headers, timeout=timeout)
                if not g_resp.ok:
                    continue
                for g in (g_resp.json() or {}).get("games") or []:
                    gid = self._extract_gid(str(g.get("url") or ""))
                    if gid:
                        cc_by_id[gid] = g
        except Exception:
            return 0

        if not cc_by_id:
            return 0

        updated = 0
        with self._history_lock:
            self.session_games = self._load_persistent_history()
            file_outcomes: dict[str, dict] = {}
            if self._games_dir and self._games_dir.is_dir():
                for gf in sorted(self._games_dir.glob("game_*.json")):
                    try:
                        rec = json.loads(gf.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    gid = self._extract_gid(rec.get("game_url", ""))
                    if not gid or gid not in cc_by_id:
                        continue
                    if rec.get("my_username") and rec["my_username"].casefold() != uname:
                        continue
                    off = self._official_outcome_for_user(cc_by_id[gid], uname)
                    if not off:
                        continue
                    file_outcomes[gid] = off
                    changed = False
                    if rec.get("wdl") != off["wdl"]:
                        rec["wdl"] = off["wdl"]
                        changed = True
                    if rec.get("result_code") != off["result_code"]:
                        rec["result_code"] = off["result_code"]
                        pgn = rec.get("pgn")
                        if isinstance(pgn, str) and pgn:
                            pgn = re.sub(r'(?m)^\[Result "[^"]*"\]', f'[Result "{off["result_code"]}"]', pgn)
                            rec["pgn"] = re.sub(r'(?<=\s)(?:1-0|0-1|1/2-1/2|\*)(?=\s*\Z)', off["result_code"], pgn)
                        changed = True
                    if rec.get("official_reason") != off["official_reason"]:
                        rec["official_reason"] = off["official_reason"]
                        changed = True
                    if rec.get("my_color") in ("white", "black") and rec.get("my_color") != off["my_color"]:
                        rec["my_color"] = off["my_color"]
                        for m in rec.get("moves") or []:
                            m["is_mine"] = not bool(m.get("is_mine"))
                            if isinstance(m.get("my_cp"), int):
                                m["my_cp"] = -m["my_cp"]
                        changed = True
                    if off["my_rating"] and not rec.get("my_rating"):
                        rec["my_rating"] = off["my_rating"]
                        changed = True
                    if off["opp_rating"] and not rec.get("opp_rating"):
                        rec["opp_rating"] = off["opp_rating"]
                        changed = True
                    if changed:
                        try:
                            self._write_archive_json(gf, rec)
                            updated += 1
                        except Exception:
                            pass

            hist_changed = False
            for entry in self.session_games:
                gid = self._extract_gid(entry.get("game_url", ""))
                if not gid or gid not in cc_by_id:
                    continue
                if entry.get("my_username") and entry["my_username"].casefold() != uname:
                    continue
                off = file_outcomes.get(gid) or self._official_outcome_for_user(cc_by_id[gid], uname)
                if not off:
                    continue
                if entry.get("wdl") != off["wdl"]:
                    entry["wdl"] = off["wdl"]
                    hist_changed = True
                for key in ("result_code", "official_reason"):
                    if entry.get(key) != off[key]:
                        entry[key] = off[key]
                        hist_changed = True
                if off["my_rating"] and not entry.get("my_rating"):
                    entry["my_rating"] = off["my_rating"]
                    hist_changed = True
                if off["opp_rating"] and not entry.get("opp_rating"):
                    entry["opp_rating"] = off["opp_rating"]
                    hist_changed = True
            if hist_changed:
                self._save_persistent_history()
                if updated == 0:
                    updated = 1
            updated += self._recover_registered_games(cc_by_id, uname)
        return updated

    @staticmethod
    def _resolve_wdl(result_str: str, my_color: chess.Color) -> str:
        if result_str == "1/2-1/2":
            return "N"
        if result_str == "1-0":
            return "V" if my_color == chess.WHITE else "D"
        if result_str == "0-1":
            return "V" if my_color == chess.BLACK else "D"
        return "?"

    def archive_current_game(self) -> bool:
        with self._history_lock:
            return self._archive_current_game_locked()

    def _archive_current_game_locked(self) -> bool:
        if self._archived_current or not self.my_moves_played:
            return False
        if self._history_file:
            self.session_games = self._load_persistent_history()
        res_code = self.last_game_result
        if not res_code and self.prev_board is not None:
            outcome = self.prev_board.outcome()
            if outcome is not None:
                res_code = outcome.result()
        wdl = self._resolve_wdl(res_code, self.last_my_color)
        # Guard against DOM ply flicker re-archiving the exact same Chess.com game URL
        cur_url_clean = (self.last_game_url or "").split("?")[0]
        username = self.last_my_username or self.profile_username
        profile = self.last_profile_id or self.profile_id
        mode = self.last_play_mode or self.play_mode
        last_entry = next((entry for entry in reversed(self.session_games)
                           if cur_url_clean and (entry.get("game_url") or "").split("?")[0] == cur_url_clean
                           and entry.get("my_username") == (username or None)
                           and entry.get("play_mode", "unknown") == mode), None)
        if last_entry and (last_entry.get("wdl") != "?" or
                           (last_entry.get("ply_count") or 0) >= len(self.game_history)):
            if last_entry.get("wdl") == "?" and wdl != "?":
                self._upgrade_archive_result(last_entry, res_code)
            self._archived_current = True
            return False
        acc = aggregate_caps_accuracy(self.my_move_accs)
        opp_acc = aggregate_caps_accuracy(self.opp_move_accs)
        acpl = round(sum(self.my_cpls) / len(self.my_cpls), 1) if self.my_cpls else None
        est_elo = estimate_playing_elo(acc, acpl) if len(self.my_move_accs) >= 3 else None
        now = datetime.now()
        identity = {
            "schema_version": 2,
            "my_username": username or None,
            "profile_id": profile or None,
            "play_mode": mode,
            "accuracy_evaluated_moves": len(self.my_move_accs),
            "my_moves_played": self.my_moves_played,
            "accuracy_source": "live" if acc is not None else None,
        }

        game_file_rel = ""
        if self._games_dir is not None:
            try:
                self._games_dir.mkdir(parents=True, exist_ok=True)
                old_file = last_entry.get("game_file") if last_entry else None
                fname = Path(old_file).name if old_file else f"game_{now:%Y%m%d_%H%M%S_%f}_{uuid4().hex}.json"
                target = self._games_dir / fname
                full_record = {
                    "date": now.strftime("%d/%m %H:%M"),
                    "timestamp_iso": now.astimezone().isoformat(timespec="seconds"),
                    **identity,
                    "my_color": "white" if self.last_my_color == chess.WHITE else "black",
                    "ply_count": len(self.game_history),
                    "accuracy_pct": acc,
                    "opp_accuracy_pct": opp_acc,
                    "avg_acpl": acpl,
                    "estimated_elo": est_elo,
                    "wdl": wdl,
                    "result_code": res_code or "*",
                    "opening": self.opening.label if self.opening else "Ouverture non identifiée",
                    **self._cfg_context,
                    "opponent_type": "bot" if self.last_is_bot_game else "human",
                    "is_bot_game": self.last_is_bot_game,
                    "opp_username": self.last_opp_username,
                    "my_rating": self.last_my_rating,
                    "opp_rating": self.last_opp_rating,
                    "game_url": self.last_game_url,
                    "pgn": self.export_pgn(self.last_my_color),
                    "moves": list(self.game_history),
                }
                self._write_archive_json(target, full_record)
                game_file_rel = f"games/{fname}"
            except OSError:
                logging.exception("Impossible de sauvegarder le détail de la partie")
                return False

        with self._history_lock:
            if last_entry:
                self.session_games.remove(last_entry)
            self.session_games.append(
                {
                    "date": now.strftime("%d/%m %H:%M"),
                    **identity,
                    "ply_count": len(self.game_history),
                    "accuracy_pct": acc,
                    "opp_accuracy_pct": opp_acc,
                    "avg_acpl": acpl,
                    "estimated_elo": est_elo,
                    "wdl": wdl,
                    "result_code": res_code or "*",
                    "opening": self.opening.label if self.opening else "Ouverture non identifiée",
                    "configured_mode": self._cfg_context.get("configured_mode", ""),
                    "configured_elo": self._cfg_context.get("configured_elo"),
                    **{key: self._cfg_context[key] for key in (
                        "time_control", "target_winrate", "winrate_control_version",
                        "winrate_offset", "winrate_baseline_elo", "winrate_observed_pct",
                        "winrate_sample_size", "winrate_limited",
                    ) if key in self._cfg_context},
                    "opponent_type": "bot" if self.last_is_bot_game else "human",
                    "is_bot_game": self.last_is_bot_game,
                    "opp_username": self.last_opp_username,
                    "my_rating": self.last_my_rating,
                    "opp_rating": self.last_opp_rating,
                    "game_url": self.last_game_url,
                    "game_file": game_file_rel,
                }
            )
            self.session_games = self.session_games[-self._HISTORY_LIMIT :]
            self._archived_current = True
            self._save_persistent_history()
        return True

    def _upgrade_archive_result(self, entry: dict, result_code: str) -> None:
        resolved_wdl = self._resolve_wdl(result_code, self.last_my_color)
        relative = entry.get("game_file")
        if relative and self._games_dir:
            path = self._games_dir / Path(relative).name
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                record.update(wdl=resolved_wdl, result_code=result_code)
                self._write_archive_json(path, record)
            except (OSError, ValueError):
                logging.exception("Impossible de mettre à jour le résultat archivé")
                return
        entry["wdl"] = resolved_wdl
        entry["result_code"] = result_code
        self._save_persistent_history()

    def complete_archive_accuracy(self, stockfish_path: Path) -> int:
        """Score finished PGNs with incomplete evaluations, without using the live engine."""
        if not self._games_dir or not stockfish_path.is_file():
            return 0
        rows = self._load_persistent_history()
        pending = [row for row in rows
                   if row.get("schema_version") == 2 and row.get("wdl") in {"V", "N", "D"}
                   and row.get("game_file")
                   and row["accuracy_evaluated_moves"] < row["my_moves_played"]]
        if not pending:
            return 0
        updated = 0
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with chess.engine.SimpleEngine.popen_uci(str(stockfish_path), timeout=5, creationflags=flags) as engine:
            engine.configure({"Threads": 1, "Hash": 16})
            for entry in pending:
                path = self._games_dir / Path(entry["game_file"]).name
                try:
                    with self._history_lock:
                        original = json.loads(path.read_text(encoding="utf-8"))
                    game = chess.pgn.read_game(io.StringIO(original["pgn"]))
                    if game is None or game.errors:
                        continue
                    board = game.board()
                    scores = {chess.WHITE: [], chess.BLACK: []}
                    my_color = original["my_color"] == "white"
                    my_losses = []
                    limit = chess.engine.Limit(nodes=12000)
                    before = engine.analyse(board, limit, game=game)["score"].white().score(mate_score=10000)
                    for move in game.mainline_moves():
                        color = board.turn
                        board.push(move)
                        outcome = board.outcome()
                        if outcome and outcome.winner is None:
                            after = 0
                        elif outcome:
                            after = 10000 if outcome.winner == chess.WHITE else -10000
                        else:
                            after = engine.analyse(board, limit, game=game)["score"].white().score(mate_score=10000)
                        sign = 1 if color == chess.WHITE else -1
                        scores[color].append(move_accuracy_pct(before * sign, after * sign)[1])
                        if color == my_color:
                            my_losses.append(max(0, (before - after) * sign))
                        before = after
                    if not my_losses or len(my_losses) < original["my_moves_played"]:
                        continue
                    result = {
                        "accuracy_pct": aggregate_caps_accuracy(scores[my_color]),
                        "opp_accuracy_pct": aggregate_caps_accuracy(scores[not my_color]),
                        "accuracy_evaluated_moves": len(my_losses),
                        "avg_acpl": round(sum(my_losses) / len(my_losses), 1),
                        "accuracy_source": "stockfish_postgame",
                    }
                    result["estimated_elo"] = (
                        estimate_playing_elo(result["accuracy_pct"], result["avg_acpl"])
                        if len(my_losses) >= 3 else None
                    )
                    with self._history_lock:
                        current = json.loads(path.read_text(encoding="utf-8"))
                        if current.get("pgn") != original["pgn"]:
                            continue
                        current.update(result)
                        self._write_archive_json(path, current)
                        rows = self._load_persistent_history()
                        for row in rows:
                            if row.get("game_file") == entry["game_file"]:
                                row.update(result)
                        self._write_archive_json(self._history_file, rows)
                        updated += 1
                except (OSError, ValueError):
                    logging.exception("Analyse après partie impossible : %s", path)
        return updated

    def reset(self) -> None:
        self.archive_current_game()
        self.game_history.clear()
        self.my_move_accs.clear()
        self.opp_move_accs.clear()
        self.my_notes.clear()
        self.my_cpls.clear()
        self.ply_eval_cache.clear()
        self.prev_board = None
        self.prev_my_cp = None
        self.prev_best_uci = None
        self.ep_square = None
        self.castling_mask = {"K": True, "Q": True, "k": True, "q": True}
        self.last_hist_ply = 0
        self.last_logged_ply = -1
        self.last_san_moves = []
        self.last_game_result = ""
        self.last_my_rating = None
        self.last_my_username = ""
        self.last_play_mode = ""
        self.last_profile_id = ""
        self.last_opp_rating = None
        self.last_opp_username = ""
        self.last_is_bot_game = False
        self.last_game_url = ""
        self.opening = None
        self._archived_current = False

    @staticmethod
    def _grade_pair(
        mover_before: int,
        mover_after: int,
        played_uci: str,
        best_uci: Optional[str],
    ) -> tuple[Optional[float], str, str, str, str, Optional[float], Optional[int]]:
        """Score a move transition; returns (note_10, q_text, q_cls, q_label, delta_str, acc_pct, cpl)."""
        if mover_before <= -9000 and mover_after <= -9000:
            return None, "Position perdue", "q-opp", "Position perdue", "Δ 0.00", None, None
        loss = max(0, mover_before - mover_after)
        delta_mover_cp = mover_after - mover_before
        win_loss, move_acc = move_accuracy_pct(mover_before, mover_after)
        note_10, q_text, q_cls = grade_move_objective(win_loss, loss, played_uci, best_uci)
        return note_10, q_text, q_cls, f"{note_10:.1f}/10 · {q_text}", f"Δ {delta_mover_cp / 100.0:+.2f}", move_acc, min(500, loss)

    def update_from_snapshot(
        self,
        snap: BoardSnapshot,
        res: Optional[EngineResult],
        my_color: chess.Color,
        log_moves: bool = True,
    ) -> dict:
        flip_sign = -1 if snap.turn != my_color else 1
        cur_ply_idx = len(snap.san_moves) if snap.san_moves else snap.ply_count
        if res is not None:
            top_cp = (
                res.true_eval_cp
                if res.true_eval_cp is not None
                else (res.candidates[0].eval_cp if res.candidates else 0)
            )
            top_mate = (
                res.true_eval_mate
                if res.true_eval_mate is not None
                else (res.candidates[0].mate if res.candidates else None)
            )
            cur_best_uci = res.true_best_uci or (res.candidates[0].uci if res.candidates else res.selected_move)
        else:
            cached_ev = self.ply_eval_cache.get(cur_ply_idx)
            if cached_ev is not None:
                c_w_cp, c_w_mate, c_uci = cached_ev
                turn_sign = 1 if snap.turn == chess.WHITE else -1
                top_cp = (c_w_cp * turn_sign) if c_w_cp is not None else None
                top_mate = (c_w_mate * turn_sign) if c_w_mate is not None else None
                cur_best_uci = c_uci or ""
            else:
                top_cp = None
                top_mate = None
                cur_best_uci = ""
        my_eval_str, my_cp, my_mate = _fmt_eval(top_cp, top_mate, flip_sign)
        meaning_txt, _, verdict_cls = describe_eval_fr(my_cp, my_mate)

        # Cache White-POV eval for exact current ply
        if res is not None and (top_cp is not None or top_mate is not None):
            raw_cp = top_cp if top_cp is not None else (10000 if (top_mate or 0) > 0 else -10000)
            cur_w_cp = raw_cp if snap.turn == chess.WHITE else -raw_cp
            cur_w_mate = (top_mate if snap.turn == chess.WHITE else -top_mate) if top_mate is not None else None
            self.ply_eval_cache[cur_ply_idx] = (cur_w_cp, cur_w_mate, cur_best_uci)

        # Reset history ONLY when a genuinely new game starts (ignore -1/-2 ply DOM flicker on post-game modals)
        cur_board = snap.to_board(ep_square=self.ep_square)
        cur_u = (getattr(snap, "game_url", "") or "").split("?")[0]
        prev_u = (self.last_game_url or "").split("?")[0]
        distinct_url = bool(cur_u and prev_u and cur_u != prev_u and "/game/" in cur_u and "/game/" in prev_u)
        if distinct_url or (snap.ply_count < self.last_hist_ply and snap.ply_count <= 4 and self.last_hist_ply >= 6):
            self.reset()
        elif snap.ply_count < self.last_hist_ply:
            if getattr(snap, "game_result", ""):
                self.last_game_result = snap.game_result
                if not self._archived_current:
                    self.archive_current_game()
            return self.build_payload(snap, my_color, my_eval_str, meaning_txt, verdict_cls)
        self.last_hist_ply = snap.ply_count
        self.last_my_color = my_color
        if snap.my_username:
            self.last_my_username = snap.my_username
        if not self.last_profile_id:
            self.last_profile_id = self.profile_id
        if self.last_play_mode and self.last_play_mode != self.play_mode:
            self.last_play_mode = "mixed"
        else:
            self.last_play_mode = self.play_mode
        if getattr(snap, "game_result", ""):
            self.last_game_result = snap.game_result
        if getattr(snap, "my_rating", None) is not None:
            self.last_my_rating = snap.my_rating
        if getattr(snap, "opp_rating", None) is not None:
            self.last_opp_rating = snap.opp_rating
        if getattr(snap, "opp_username", ""):
            self.last_opp_username = snap.opp_username
        if getattr(snap, "is_bot_game", False):
            self.last_is_bot_game = True
        if getattr(snap, "game_url", ""):
            self.last_game_url = snap.game_url

        # Update castling rights conservatively
        if cur_board.piece_at(chess.E1) != chess.Piece(chess.KING, chess.WHITE):
            self.castling_mask["K"] = self.castling_mask["Q"] = False
        if cur_board.piece_at(chess.H1) != chess.Piece(chess.ROOK, chess.WHITE):
            self.castling_mask["K"] = False
        if cur_board.piece_at(chess.A1) != chess.Piece(chess.ROOK, chess.WHITE):
            self.castling_mask["Q"] = False
        if cur_board.piece_at(chess.E8) != chess.Piece(chess.KING, chess.BLACK):
            self.castling_mask["k"] = self.castling_mask["q"] = False
        if cur_board.piece_at(chess.H8) != chess.Piece(chess.ROOK, chess.BLACK):
            self.castling_mask["k"] = False
        if cur_board.piece_at(chess.A8) != chess.Piece(chess.ROOK, chess.BLACK):
            self.castling_mask["q"] = False

        if snap.san_moves:
            self.last_san_moves = list(snap.san_moves)
            self.opening = identify_opening(self.last_san_moves)
            self._rebuild_from_san(snap.san_moves, my_color, log_moves=log_moves)
        elif self.prev_board is not None and self.prev_board.board_fen() != cur_board.board_fen():
            self._append_diff_move(snap, cur_board, my_color, my_eval_str, my_cp, meaning_txt, log_moves=log_moves)
            self.opening = identify_opening([m["san"] for m in self.game_history])

        self.prev_board = cur_board
        if top_cp is not None or top_mate is not None:
            self.prev_my_cp = my_cp
        if cur_best_uci:
            self.prev_best_uci = cur_best_uci

        if not self._archived_current and (self.last_game_result or cur_board.is_game_over()):
            self.archive_current_game()
        elif self._archived_current and self.last_game_result and self.session_games:
            # Upgrade an immediately-archived '?' entry if game-over banner appeared 1 frame later
            resolved_wdl = self._resolve_wdl(self.last_game_result, self.last_my_color)
            if resolved_wdl != "?":
                cur_u_clean = (self.last_game_url or "").split("?")[0]
                with self._history_lock:
                    if self._history_file:
                        self.session_games = self._load_persistent_history()
                    tail = next((row for row in reversed(self.session_games)
                                 if cur_u_clean and (row.get("game_url") or "").split("?")[0] == cur_u_clean
                                 and row.get("my_username") == (self.last_my_username or self.profile_username or None)
                                 and row.get("play_mode") == (self.last_play_mode or self.play_mode)), None)
                    if tail and tail.get("wdl") == "?":
                        self._upgrade_archive_result(tail, self.last_game_result)

        return self.build_payload(snap, my_color, my_eval_str, meaning_txt, verdict_cls)

    def _rebuild_from_san(self, san_moves: list[str], my_color: chess.Color, log_moves: bool) -> None:
        try:
            rb = chess.Board()
            rebuilt_history = []
            my_accs: list[float] = []
            opp_accs: list[float] = []
            my_notes: list[float] = []
            my_cpls: list[int] = []
            for ply_k, san_k in enumerate(san_moves, 1):
                ev_before = self.ply_eval_cache.get(ply_k - 1)
                best_san = ""
                if ev_before is not None and ev_before[2]:
                    try:
                        bmv = chess.Move.from_uci(ev_before[2])
                        if bmv in rb.legal_moves:
                            best_san = rb.san(bmv)
                    except Exception:
                        best_san = ""
                mv_k = rb.push_san(san_k)
                was_mine = ((ply_k % 2 == 1) and my_color == chess.WHITE) or ((ply_k % 2 == 0) and my_color == chess.BLACK)
                ev_after = self.ply_eval_cache.get(ply_k)

                if ev_after is not None:
                    w_cp_a, w_mate_a, _ = ev_after
                    my_cp_a = w_cp_a if my_color == chess.WHITE else -w_cp_a
                    my_mate_a = (w_mate_a if my_color == chess.WHITE else -w_mate_a) if w_mate_a is not None else None
                    eval_str_k = (
                        (f"+M{abs(my_mate_a)}" if my_mate_a > 0 else f"-M{abs(my_mate_a)}")
                        if my_mate_a is not None
                        else f"{my_cp_a / 100.0:+.2f}"
                    )
                    meaning_k, _, _ = describe_eval_fr(my_cp_a, my_mate_a)
                else:
                    my_cp_a = 0
                    eval_str_k = "—"
                    meaning_k = "Calcul..."

                if ev_after is not None and ev_before is not None:
                    w_cp_b, _, best_b = ev_before
                    my_cp_b = w_cp_b if my_color == chess.WHITE else -w_cp_b
                    mover_before = my_cp_b if was_mine else -my_cp_b
                    mover_after = my_cp_a if was_mine else -my_cp_a
                    note_10, q_text, q_cls, q_label, delta_str, move_acc, cpl_val = self._grade_pair(
                        mover_before, mover_after, mv_k.uci(), best_b
                    )
                    if move_acc is not None:
                        if was_mine:
                            my_accs.append(move_acc)
                            if note_10 is not None:
                                my_notes.append(note_10)
                            if cpl_val is not None:
                                my_cpls.append(cpl_val)
                        else:
                            opp_accs.append(move_acc)
                else:
                    note_10 = None
                    cpl_val = None
                    q_text = "Ouverture" if ply_k == 1 and ev_after is not None else "Calcul..."
                    q_label = q_text
                    q_cls = "q-good" if was_mine else "q-opp"
                    delta_str = "Δ 0.00"

                rebuilt_history.append(
                    {
                        "ply": ply_k,
                        "is_mine": was_mine,
                        "san": san_k,
                        "uci": mv_k.uci(),
                        "best_san": best_san if (best_san and best_san != san_k) else "",
                        "eval_str": eval_str_k,
                        "my_cp": my_cp_a,
                        "delta_str": delta_str,
                        "cpl": cpl_val,
                        "note_10": note_10,
                        "q_text": q_text,
                        "meaning": meaning_k,
                        "quality_label": q_label,
                        "quality_cls": q_cls,
                    }
                )

            self.game_history = rebuilt_history
            self.ep_square = chess.square_name(rb.ep_square) if rb.ep_square is not None else None
            self.my_move_accs = my_accs
            self.opp_move_accs = opp_accs
            self.my_notes = my_notes
            self.my_cpls = my_cpls
            if log_moves and rebuilt_history:
                last_h = rebuilt_history[-1]
                if last_h["ply"] != self.last_logged_ply:
                    self.last_logged_ply = last_h["ply"]
                    logging.info(
                        "[Coup #%s · %s] %s -> %s (%s) | %s",
                        last_h["ply"],
                        "Moi" if last_h["is_mine"] else "Adv",
                        last_h["san"],
                        last_h["quality_label"],
                        last_h["delta_str"],
                        last_h["eval_str"],
                    )
        except Exception:
            pass

    def _append_diff_move(
        self,
        snap: BoardSnapshot,
        cur_board: chess.Board,
        my_color: chess.Color,
        my_eval_str: str,
        my_cp: int,
        meaning_txt: str,
        log_moves: bool,
    ) -> None:
        if self.prev_board is None:
            return
        played_mv = None
        played_san = "?"
        for mv in self.prev_board.legal_moves:
            tmp = self.prev_board.copy(stack=False)
            tmp.push(mv)
            if tmp.board_fen() == cur_board.board_fen():
                played_mv = mv
                played_san = self.prev_board.san(mv)
                self.ep_square = chess.square_name(tmp.ep_square) if tmp.ep_square is not None else None
                cur_board.ep_square = tmp.ep_square
                break
        if played_mv is None:
            self.ep_square = None
            return

        was_mine = self.prev_board.turn == my_color
        if self.prev_my_cp is not None:
            mover_before = self.prev_my_cp if was_mine else -self.prev_my_cp
            mover_after = my_cp if was_mine else -my_cp
            note_10, q_text, q_cls, q_label, delta_str, move_acc, cpl_val = self._grade_pair(
                mover_before, mover_after, played_mv.uci(), self.prev_best_uci
            )
            if move_acc is not None:
                if was_mine:
                    self.my_move_accs.append(move_acc)
                    if note_10 is not None:
                        self.my_notes.append(note_10)
                    if cpl_val is not None:
                        self.my_cpls.append(cpl_val)
                else:
                    self.opp_move_accs.append(move_acc)
        else:
            note_10 = None
            q_text = "Ouverture"
            q_label = "Ouverture"
            q_cls = "q-good" if was_mine else "q-opp"
            delta_str = "Δ 0.00"

        self.game_history.append(
            {
                "ply": snap.ply_count,
                "is_mine": was_mine,
                "san": played_san,
                "uci": played_mv.uci(),
                "eval_str": my_eval_str,
                "my_cp": my_cp,
                "delta_str": delta_str,
                "note_10": note_10,
                "q_text": q_text,
                "meaning": meaning_txt,
                "quality_label": q_label,
                "quality_cls": q_cls,
            }
        )
        if log_moves:
            logging.info(
                "[Coup #%s · %s] %s -> %s (%s) | %s",
                snap.ply_count,
                "Moi" if was_mine else "Adv",
                played_san,
                q_label,
                delta_str,
                my_eval_str,
            )

    def get_session_summary(self, *, recent_limit: int = 25,
                            current_accuracy: Optional[float] = None) -> dict:
        with self._history_lock:
            snapshot = [dict(game) for game in self.session_games]
        human_games = [game for game in snapshot
                       if not (game.get("is_bot_game") or game.get("opponent_type") == "bot")]
        accuracy = [game["accuracy_pct"] for game in human_games if game.get("accuracy_pct") is not None]
        if current_accuracy is not None:
            accuracy.append(current_accuracy)
        return {
            "session_games_count": len(human_games) + int(current_accuracy is not None),
            "session_avg_acc": round(sum(accuracy) / len(accuracy), 1) if accuracy else None,
            "session_wdl": {key: sum(game.get("wdl") == code for game in human_games)
                            for key, code in (("w", "V"), ("d", "N"), ("l", "D"))},
            "recent_games": list(reversed(snapshot[-recent_limit:])),
        }

    def build_payload(
        self,
        snap: BoardSnapshot,
        my_color: chess.Color,
        my_eval_str: str,
        meaning_txt: str,
        verdict_cls: str,
    ) -> dict:
        my_moves_count = sum(1 for m in self.game_history if m["is_mine"])
        acc_pct = aggregate_caps_accuracy(self.my_move_accs)
        opp_acc_pct = aggregate_caps_accuracy(self.opp_move_accs)
        avg_note_10 = round(sum(self.my_notes) / len(self.my_notes), 1) if self.my_notes else None

        breakdown = {"best": 0, "good": 0, "inacc": 0, "err": 0}
        for m in self.game_history:
            if not m["is_mine"]:
                continue
            qt = m.get("q_text", "")
            if qt in ("Meilleur coup", "Excellent"):
                breakdown["best"] += 1
            elif qt == "Bon coup":
                breakdown["good"] += 1
            elif qt == "Imprécision":
                breakdown["inacc"] += 1
            elif qt in ("Erreur", "Gaffe"):
                breakdown["err"] += 1

        if acc_pct is None:
            verdict_global = "En attente des premiers coups"
        elif acc_pct >= 88:
            verdict_global = "Très haute précision"
        elif acc_pct >= 76:
            verdict_global = "Partie solide"
        elif acc_pct >= 62:
            verdict_global = "Partie disputée"
        else:
            verdict_global = "Jeu imprécis"

        last_my_cp = self.game_history[-1]["my_cp"] if self.game_history else 0
        win_chance_pct = round(win_probability(last_my_cp), 1)
        avg_acpl = round(sum(self.my_cpls) / len(self.my_cpls), 1) if self.my_cpls else None
        estimated_elo = estimate_playing_elo(acc_pct, avg_acpl) if len(self.my_move_accs) >= 3 else None

        current_accuracy = (
            acc_pct if not self._archived_current and not self.last_is_bot_game
            and len(self.my_move_accs) >= 3 else None
        )

        my_elo_tag = f" ({self.last_my_rating})" if self.last_my_rating else ""
        opp_desc = ""
        if self.last_is_bot_game:
            bot_name = self.last_opp_username or "Bot"
            bot_elo = f" ({self.last_opp_rating})" if self.last_opp_rating else ""
            opp_desc = f" · vs {bot_name}{bot_elo} [BOT]"
        elif self.last_opp_username or self.last_opp_rating:
            h_name = self.last_opp_username or "Adversaire"
            h_elo = f" ({self.last_opp_rating})" if self.last_opp_rating else ""
            opp_desc = f" · vs {h_name}{h_elo}"

        return {
            "side_label": f"Tu joues les {'Blancs' if my_color == chess.WHITE else 'Noirs'}{my_elo_tag} · coup #{snap.ply_count}{opp_desc}",
            "opponent_type": "bot" if self.last_is_bot_game else "human",
            "is_bot_game": self.last_is_bot_game,
            "opp_username": self.last_opp_username,
            "my_rating": self.last_my_rating,
            "opp_rating": self.last_opp_rating,
            "game_url": self.last_game_url,
            "opening_eco": self.opening.eco if self.opening else "",
            "opening_name": self.opening.name if self.opening else "",
            "opening_label": self.opening.label if self.opening else "Ouverture non identifiée",
            "win_chance_pct": win_chance_pct,
            "avg_acpl": avg_acpl,
            "estimated_elo": estimated_elo,
            **self.get_session_summary(recent_limit=10, current_accuracy=current_accuracy),
            "my_clock_str": getattr(snap, "my_clock_str", "") or "",
            "opp_clock_str": getattr(snap, "opp_clock_str", "") or "",
            "current_meaning": meaning_txt,
            "current_class": verdict_cls,
            "current_eval_str": my_eval_str,
            "my_moves_count": my_moves_count,
            "accuracy_pct": acc_pct,
            "opp_accuracy_pct": opp_acc_pct,
            "avg_note_10": avg_note_10,
            "verdict_global": verdict_global,
            "breakdown": breakdown,
            "history": self.game_history,
        }

    def export_pgn(self, my_color: chess.Color) -> str:
        """Build a standard annotated PGN string from tracked moves & cached evals."""
        game = chess.pgn.Game()
        game.headers["Event"] = "Chess.com Live Analysis"
        game.headers["Site"] = "Chess.com"
        game.headers["Date"] = datetime.now().strftime("%Y.%m.%d")
        mine = self.last_my_username or self.profile_username or "Moi"
        opponent = self.last_opp_username or "Adversaire"
        game.headers["White"], game.headers["Black"] = (mine, opponent) if my_color else (opponent, mine)
        if self.opening:
            game.headers["ECO"] = self.opening.eco
            game.headers["Opening"] = self.opening.name

        san_seq = self.last_san_moves if self.last_san_moves else [m["san"] for m in self.game_history if m.get("san")]
        node = game
        board = chess.Board()
        for ply_k, san_txt in enumerate(san_seq, 1):
            try:
                mv = board.parse_san(san_txt)
            except ValueError:
                break
            board.push(mv)
            node = node.add_variation(mv)
            if ply_k - 1 < len(self.game_history):
                h = self.game_history[ply_k - 1]
                note = h.get("quality_label")
                ev = h.get("eval_str")
                if note and ev and note != "Calcul...":
                    node.comment = f"[{note}] ({ev})"

        outcome = board.outcome()
        game.headers["Result"] = self.last_game_result or (outcome.result() if outcome is not None else "*")

        exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=True)
        pgn_text = game.accept(exporter)
        return pgn_text.strip() + "\n"
