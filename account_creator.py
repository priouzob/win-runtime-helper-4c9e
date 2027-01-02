# Chess Assistant Pro - account_creator.py
"""Modular Chess.com account creation runner bound to EmailReserveStore & SellerVault."""
from __future__ import annotations

import logging
import json
import secrets
import socket
import string
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from board_reader import ChessComReader, _find_cdp_port_owning_dir, close_cdp_browser
from email_reserve import (
    QUEUE_BANNED,
    STATUS_CREATED,
    STATUS_DELIVERED,
    STATUS_REFUND_DELIVERED,
    STATUS_REFUND_RESERVE,
    EmailReserveStore,
    infer_mail_provider_url,
    normalize_email,
)
from mail_providers import get_provider_spec, resolve_mail_provider_info


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class AccountCreationConfig:
    cooldown_sec: float = 1.0
    reuse_email_password: bool = False


_ADJ = (
    "Swift", "Silent", "Calm", "Sharp", "Clever", "Bright", "Brave", "Solid",
    "Grand", "Keen", "Rapid", "Noble", "Cool", "Pure", "Quick", "Crisp",
)
_NOUN = (
    "Knight", "Bishop", "Rook", "Pawn", "Gambit", "Tempo", "Fork", "Castle",
    "Pin", "Line", "Check", "Move", "Square", "File", "Diagonal", "Endgame",
)


def generate_chess_username(prefix: str = "") -> str:
    """Generate a realistic Chess.com-compliant alphanumeric username (6-18 chars)."""
    clean_pre = "".join(ch for ch in str(prefix or "") if ch.isalnum())[:8]
    if clean_pre and len(clean_pre) >= 4:
        suffix = "".join(secrets.choice(string.digits) for _ in range(4))
        return f"{clean_pre}{suffix}"[:18]
    adj = secrets.choice(_ADJ)
    noun = secrets.choice(_NOUN)
    num = secrets.randbelow(9000) + 1000
    return f"{adj}{noun}{num}"[:18]


def generate_available_chess_username(
    prefix: str = "",
    exclude: Optional[set[str]] = None,
    max_attempts: int = 6,
) -> str:
    """Pick a fresh username not yet registered on Chess.com's public player API."""
    seen = {str(u or "").strip().lower() for u in (exclude or set()) if str(u or "").strip()}
    last_cand = ""
    for _ in range(max(1, int(max_attempts))):
        cand = ""
        for _ in range(8):
            trial = generate_chess_username(prefix)
            if trial.lower() not in seen:
                cand = trial
                break
        if not cand:
            cand = generate_chess_username(prefix)
        last_cand = cand
        seen.add(cand.lower())
        exists = _check_chesscom_username_exists(cand)
        if exists is False or exists is None:
            return cand
    return last_cand or generate_chess_username(prefix)


_INVALID_CHESS_USERNAMES = frozenset({
    "opponent",
    "adversaire",
    "player",
    "joueur",
    "guest",
    "invité",
    "invite",
    "anonymous",
    "anonyme",
    "computer",
    "ordinateur",
    "bot",
    "chess",
    "chesscom",
    "login",
    "register",
    "signup",
    "unknown",
    "user",
    "utilisateur",
})


def is_valid_chess_username(name: str) -> bool:
    """Return True if `name` is a real Chess.com account handle and not a generic UI placeholder."""
    u = str(name or "").strip()
    if not u or len(u) < 2 or len(u) > 40:
        return False
    if any(ch.isspace() for ch in u):
        return False
    return u.lower() not in _INVALID_CHESS_USERNAMES


def _check_chesscom_username_exists(username: str) -> Optional[bool]:
    """Read-only check via public Chess.com API whether `username` has been created."""
    uname = str(username or "").strip().lower()
    if not uname:
        return None
    try:
        r = requests.get(
            f"https://api.chess.com/pub/player/{urllib.parse.quote(uname)}",
            headers={"User-Agent": "ChessAssistantPro/1.0 (account-sync)"},
            timeout=3.5,
        )
        if r.status_code == 200:
            return True
        if r.status_code == 404:
            return False
    except Exception:
        pass
    return None


def build_register_step_js(
    email: str,
    password: str,
    username: str,
    allow_submit: bool = True,
    allow_login_fill: bool = False,
    skill_level: str = "tournament",
) -> str:
    """Build safe JS for Chess.com onboarding /register inputs.

    Cloudflare Turnstile checkboxes are located even inside shadow roots; the driver
    clicks the reported checkbox coordinates. Other captcha types stay untouched.
    """
    norm_skill = str(skill_level or "tournament").strip().lower()
    if norm_skill not in {"tournament", "intermediate"}:
        norm_skill = "tournament"
    payload = json.dumps({
        "email": email.strip(),
        "password": password,
        "username": username.strip(),
        "allowSubmit": bool(allow_submit),
        "allowLoginFill": bool(allow_login_fill),
        "skillLevel": norm_skill,
    })
    return f"""(() => {{
      const c = {payload};
      const href = String(window.location.href || '');
      const lowHref = href.toLowerCase();
      const txt = String(document.body ? document.body.innerText : '');
      const low = txt.toLowerCase();

      const isVisibleEl = (el) => {{
        if (!el) return false;
        const r = el.getBoundingClientRect();
        if (!r || r.width < 12 || r.height < 12) return false;
        const st = window.getComputedStyle(el);
        return !(st && (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05));
      }};
      const isVis = (el) => {{
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return !!(r && r.width > 0 && r.height > 0);
      }};
      const collectDeep = (root, selector, out) => {{
        if (!root || !root.querySelectorAll) return;
        try {{
          root.querySelectorAll(selector).forEach((el) => out.push(el));
        }} catch {{}}
        let nodes = [];
        try {{ nodes = root.querySelectorAll('*'); }} catch {{}}
        for (const node of nodes) {{
          if (node && node.shadowRoot) collectDeep(node.shadowRoot, selector, out);
        }}
      }};

      // Strictly detect authenticated session user (context first, then logged-in chrome nav/home elements)
      const INVALID_USERNAMES = new Set([
        'opponent', 'adversaire', 'player', 'joueur', 'guest', 'invité', 'invite',
        'anonymous', 'anonyme', 'computer', 'ordinateur', 'bot', 'chess', 'chesscom',
        'login', 'register', 'signup', 'unknown', 'user', 'utilisateur'
      ]);
      const cleanValidUser = (raw) => {{
        const s = String(raw || '').trim();
        if (!s || s.length < 2 || s.length > 40 || /\\s/.test(s)) return '';
        if (INVALID_USERNAMES.has(s.toLowerCase())) return '';
        return s;
      }};
      let detectedUser = '';
      try {{
        if (window.context && window.context.user && window.context.user.username) {{
          detectedUser = cleanValidUser(window.context.user.username);
        }}
      }} catch {{}}
      if (!detectedUser) {{
        const userEl = document.querySelector('#sb [data-user-activity], #sb [data-username], .nav-user-header [data-username], .nav-user-header .user-username-component, .home-user-info .user-username-component, [data-test-element="user-popover-username"], #sb a.nav-link-component[href*="/member/"]');
        if (userEl) {{
          const ds = userEl.getAttribute('data-username');
          let cand = '';
          if (ds) cand = ds.trim();
          else {{
            const hr = userEl.getAttribute('href') || '';
            const m = hr.match(/\\/member\\/([^/?#]+)/i);
            if (m) cand = m[1].trim();
            else cand = (userEl.textContent || '').trim();
          }}
          detectedUser = cleanValidUser(cand);
        }}
      }}

      const isOnLogin = lowHref.includes('/login');
      const isOnRegister = lowHref.includes('/register');
      const isOnOnboarding = lowHref.includes('/onboarding') || lowHref.includes('/welcome');

      const emailInp = isOnLogin
        ? document.querySelector('#username, input[name="_username"], input[type="email"], input[name*="email" i]')
        : document.querySelector('#registration_email, input[type="email"], input[name*="email" i], input[aria-label*="email" i], input[placeholder*="e-mail" i], input[placeholder*="email" i]');
      const pwInp = isOnLogin
        ? document.querySelector('#password, input[name="_password"], input[type="password"]')
        : document.querySelector('#registration_password, input[type="password"], input[autocomplete="new-password"], input[name*="password" i], input[placeholder*="mot de passe" i]');
      const userInp = isOnLogin
        ? null
        : document.querySelector('#registration_username, input[name*="username" i], input[id*="username" i], input[aria-label*="username" i], input[aria-label*="utilisateur" i], input[placeholder*="utilisateur" i], input[placeholder*="username" i]');
      const codeInp = document.querySelector('input[autocomplete="one-time-code"], input[name*="code" i], input[placeholder*="code" i]');

      const hasRegInputs = !isOnLogin && ((emailInp && isVis(emailInp)) || (pwInp && isVis(pwInp)) || (userInp && isVis(userInp)));
      const accountCreated = !!(detectedUser && !isOnLogin && (!isOnRegister || !hasRegInputs));

      if (accountCreated && !isOnOnboarding) {{
        return {{ stage: 'logged_in', regStep: 'logged_in', username: detectedUser, accountCreated: true, href }};
      }}

      // Locate Cloudflare Turnstile so the driver can click the checkbox.
      // Other captcha types stay untouched.
      const isLoop508 = (
        low.includes('error 508') ||
        low.includes('erreur 508') ||
        low.includes('508 loop') ||
        low.includes('loop detected') ||
        low.includes('boucle détectée') ||
        low.includes('boucle detectee') ||
        low.includes('stuck in a loop') ||
        low.includes('bloqué dans une boucle') ||
        low.includes('bloque dans une boucle') ||
        (/\\b508\\b/.test(low) && (low.includes('loop') || low.includes('boucle') || low.includes('error') || low.includes('erreur')))
      );
      const isFullPageChallenge = (
        low.includes('vérification de sécurité en cours') ||
        low.includes('checking if the site connection is secure') ||
        low.includes('performing security verification') ||
        low.includes('checking your browser') ||
        !!document.querySelector('#challenge-stage, #challenge-form, #challenge-running')
      );
      let hasCaptcha = (
        isFullPageChallenge ||
        low.includes('verify you are human') ||
        low.includes('vérifiez que vous êtes humain') ||
        low.includes('vérifier que vous êtes humain') ||
        low.includes('complete the security check') ||
        low.includes('compléter la vérification de sécurité') ||
        low.includes('completer la verification de securite')
      );
      if (!hasCaptcha) {{
        const captchaEls = [];
        collectDeep(document, 'iframe[src*="captcha" i], iframe[src*="turnstile" i], iframe[src*="challenges.cloudflare" i], iframe[src*="challenge-platform" i], iframe[title*="cloudflare" i], iframe[title*="security challenge" i], iframe[src*="arkose" i], iframe[src*="hcaptcha" i], .g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey]', captchaEls);
        for (const el of captchaEls) {{
          if (isVisibleEl(el)) {{ hasCaptcha = true; break; }}
        }}
      }}

      let regStep = 'other';
      if (isOnLogin) regStep = 'login';
      else if (codeInp && isVis(codeInp)) regStep = 'verify_email';
      else if (userInp && isVis(userInp)) regStep = 'username';
      else if ((emailInp && isVis(emailInp)) || (pwInp && isVis(pwInp))) regStep = 'email_pw';
      else if (isOnOnboarding) regStep = 'onboarding';
      else if (isOnRegister) regStep = 'splash';

      const setVal = (el, val) => {{
        if (!el || !val) return false;
        const r = el.getBoundingClientRect();
        if (!r || r.width <= 0 || r.height <= 0) return false;
        if ((el.value || '').trim() === val.trim()) return false;
        el.focus();
        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
        if (desc && desc.set) desc.set.call(el, val);
        else el.value = val;
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
        el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
        return true;
      }};

      const isBtnLoading = (b) => {{
        if (!b) return true;
        if (b.disabled || b.getAttribute('aria-disabled') === 'true' || b.getAttribute('aria-busy') === 'true') return true;
        const cls = String(b.className || '');
        if (/(?:^|\\s)(loading|spinner|disabled|submitting|is-loading)(?:\\s|$)/i.test(cls)) return true;
        if (b.querySelector('[class*="spinner" i], [class*="loader" i], [class*="loading" i], svg.animate-spin')) return true;
        return false;
      }};

      const acted = [];
      let submittedStep = '';
      let isLoading = false;

      if (!isFullPageChallenge) {{
        // Dismiss cookie popup if present and not blocked by challenge
        if (!hasCaptcha) {{
          for (const b of document.querySelectorAll('button')) {{
            if (!isVis(b) || isBtnLoading(b)) continue;
            const bt = (b.innerText || '').trim().toLowerCase().replace(/\\u2019/g, "'");
            if (
              bt === 'i accept' ||
              bt === 'accept all' ||
              bt === 'tout accepter' ||
              bt === "j'accepte" ||
              bt === 'accepter' ||
              bt === 'accepter tout' ||
              bt === 'accept' ||
              bt === 'agree'
            ) {{
              b.click();
              acted.push('cookie');
              break;
            }}
          }}
        }}

        // Fill credentials on /register (or /login only when recovering an already-created account)
        if (!isOnLogin || c.allowLoginFill) {{
          if (emailInp && setVal(emailInp, c.email)) acted.push('email');
          if (pwInp && setVal(pwInp, c.password)) acted.push('password');
          if (userInp && setVal(userInp, c.username)) {{
            acted.push('username');
            window.__caUsernameEditedAt = Date.now();
          }}
        }}
      }}

      const usernameGrace = (
        acted.includes('username')
        || !!(window.__caUsernameEditedAt && (Date.now() - window.__caUsernameEditedAt) < 1400)
      );
      const usernameTaken = !!(
        userInp && isVis(userInp) && (
          low.includes('that username is taken') ||
          low.includes('username is taken') ||
          low.includes('username is already taken') ||
          low.includes('username already') ||
          low.includes('ce pseudo est déjà pris') ||
          low.includes('ce pseudo est pris') ||
          low.includes("ce nom d'utilisateur est déjà pris") ||
          low.includes("nom d'utilisateur déjà pris") ||
          low.includes("nom d'utilisateur est pris") ||
          low.includes('already taken')
        )
      ) || (
        low.includes('that username is taken') ||
        low.includes('username is taken') ||
        low.includes('username is already taken') ||
        low.includes('ce pseudo est déjà pris') ||
        low.includes("nom d'utilisateur déjà pris")
      );
      if (usernameTaken && !usernameGrace) {{
        return {{ stage: 'username_taken', regStep, href, acted, accountCreated, username: detectedUser, txt: txt.slice(0, 1200) }};
      }}

      // Error 508 / loop pages block signup until the green Sign Up button is clicked again
      if (isLoop508) {{
        const guard508 = (window.__caStepGuard = window.__caStepGuard || {{}});
        const now508 = Date.now();
        if (!guard508.loop508 || (now508 - guard508.loop508) >= 1800) {{
          const hits = [];
          for (const el of document.querySelectorAll('a, button, [role="button"]')) {{
            if (!isVis(el) || isBtnLoading(el)) continue;
            const bt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase().replace(/\\u2019/g, "'");
            const dt = String(el.getAttribute('data-test-element') || el.getAttribute('data-cy') || '').toLowerCase();
            const isSignup = (
              dt === 'signup' ||
              bt === 'sign up' ||
              bt === 'signup' ||
              bt === "s'inscrire" ||
              bt === 'créer un compte' ||
              bt === 'creer un compte' ||
              (bt.includes('sign up') && bt.length <= 24)
            );
            if (!isSignup) continue;
            const r = el.getBoundingClientRect();
            hits.push({{ el, x: r.left, y: r.bottom }});
          }}
          hits.sort((a, b) => (b.y - a.y) || (a.x - b.x));
          guard508.loop508 = now508;
          if (hits.length) {{
            hits[0].el.click();
            acted.push('recover_508_signup');
            return {{ stage: 'pending', regStep: 'splash', href, acted, submittedStep: 'loop508', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
          }}
          window.location.href = 'https://www.chess.com/register';
          acted.push('recover_508_register');
          return {{ stage: 'pending', regStep: 'splash', href, acted, submittedStep: 'loop508', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
        }}
        return {{ stage: 'pending', regStep: 'splash', href, acted, submittedStep: '', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
      }}

      const cfWidget = (() => {{
        const found = [];
        const sels = [
          'iframe[src*="challenges.cloudflare" i]',
          'iframe[src*="challenge-platform" i]',
          'iframe[src*="turnstile" i]',
          'iframe[src*="cloudflare" i]',
          'iframe[title*="cloudflare" i]',
          'iframe[title*="security challenge" i]',
          'iframe[title*="widget containing" i]',
          '.cf-turnstile',
          '[data-sitekey]',
          '#challenge-stage iframe',
          '#challenge-stage',
          '#cf-turnstile',
          '[id*="turnstile" i]',
          '[class*="turnstile" i]'
        ];
        for (const sel of sels) collectDeep(document, sel, found);
        for (const el of found) {{
          if (isVisibleEl(el)) return el;
        }}
        const labelRe = /verify you are human|vérifiez que vous êtes humain|vérifier que vous êtes humain/i;
        let best = null;
        let bestArea = Infinity;
        const labeled = [];
        collectDeep(document, 'iframe, div, span, label, section, article', labeled);
        for (const el of labeled) {{
          if (!isVisibleEl(el)) continue;
          const t = String(el.innerText || el.textContent || el.getAttribute('title') || el.getAttribute('aria-label') || '');
          if (!labelRe.test(t)) continue;
          const r = el.getBoundingClientRect();
          if (r.width < 160 || r.width > 460 || r.height < 40 || r.height > 140) continue;
          const area = r.width * r.height;
          if (area < bestArea) {{ best = el; bestArea = area; }}
        }}
        if (best) return best;
        const cfContext = (
          hasCaptcha ||
          low.includes('complete the security check') ||
          low.includes('vérification de sécurité') ||
          low.includes('verification de securite')
        );
        if (!cfContext) return null;
        const vw = window.innerWidth || 0;
        const acceptEl = Array.from(document.querySelectorAll('label, span, div, p, a')).find((el) => {{
          const t = String(el.innerText || '').toLowerCase();
          return isVis(el) && (t.includes('i accept the terms') || t.includes("j'accepte") || t.includes('j’accepte'));
        }});
        const acceptTop = acceptEl ? acceptEl.getBoundingClientRect().top : 1e9;
        const userBottom = (userInp && isVis(userInp)) ? userInp.getBoundingClientRect().bottom : 0;
        let geo = null;
        let geoScore = Infinity;
        const boxes = [];
        collectDeep(document, 'div, iframe, section', boxes);
        for (const el of boxes) {{
          if (!isVisibleEl(el)) continue;
          const tag = String(el.tagName || '').toLowerCase();
          if (tag === 'button') continue;
          const r = el.getBoundingClientRect();
          if (r.width < 260 || r.width > 360 || r.height < 54 || r.height > 90) continue;
          if (r.top < userBottom + 4 || r.bottom > acceptTop + 4) continue;
          const dist = Math.abs((r.left + r.width / 2) - vw / 2);
          if (dist > 90) continue;
          if (dist < geoScore) {{ geo = el; geoScore = dist; }}
        }}
        return geo;
      }})();
      if (cfWidget) {{
        const innerBox = cfWidget.querySelector ? cfWidget.querySelector('input[type="checkbox"], [role="checkbox"]') : null;
        const target = (innerBox && isVisibleEl(innerBox)) ? innerBox : cfWidget;
        const r = target.getBoundingClientRect();
        if (r && r.width >= 12 && r.height >= 12) {{
          const clickX = (innerBox && isVisibleEl(innerBox))
            ? (r.left + r.width / 2)
            : (r.left + Math.min(26, Math.max(18, r.width * 0.07)));
          const clickY = r.top + (r.height / 2);
          return {{ stage: 'cloudflare_checkbox', regStep, href, acted, clickX, clickY, accountCreated, username: detectedUser, txt: txt.slice(0, 1200) }};
        }}
      }}

      if (hasCaptcha && (isFullPageChallenge || regStep !== 'splash')) {{
        return {{ stage: 'captcha_required', regStep, href, acted, accountCreated, username: detectedUser, txt: txt.slice(0, 1200) }};
      }}

      // Skill level onboarding buttons if present (prioritize Je joue en tournoi / 1500-1600 ELO)
      const isSkillScreen = !isOnLogin && (
        low.includes('what is your chess skill')
        || low.includes('what is your chess experience')
        || low.includes('quel est votre niveau')
        || low.includes('quel niveau avez')
        || low.includes('skill level')
        || low.includes('je joue en tournoi')
        || low.includes('new to chess')
        || low.includes('nouveau aux échecs')
        || low.includes('je ne sais pas jouer')
        || (!isVis(emailInp) && !isVis(pwInp) && !isVis(userInp) && (
          ((low.includes('tournoi') || low.includes('tournament')) && (low.includes('débutant') || low.includes('beginner') || low.includes('intermédiaire') || low.includes('intermediate') || low.includes('règles') || low.includes('tactiques')))
        ))
      );
      if (isSkillScreen) {{
        regStep = 'skill';
      }}

      if (!c.allowSubmit) {{
        return {{ stage: 'pending', regStep, href, acted, submittedStep: '', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
      }}

      // JS-side per-step debounce guard against hammering Continue on the exact same step while Chess.com responds
      const guard = (window.__caStepGuard = window.__caStepGuard || {{}});
      const stepKey = regStep + '|' + (emailInp ? (emailInp.value || '') : '') + '|' + (userInp ? (userInp.value || '') : '');
      const cooldownMs = regStep === 'splash' ? 1800 : 4500;
      const nowMs = Date.now();
      const canSubmitStep = (k) => !guard[k] || (nowMs - guard[k]) >= cooldownMs;
      const markSubmitted = (k, sName) => {{ guard[k] = nowMs; submittedStep = sName; }};

      if (isSkillScreen) {{
        const candidates = Array.from(document.querySelectorAll(
          'button, [role="button"], [role="radio"], label, [data-cy*="skill" i], [class*="skill" i], [class*="level" i], [class*="option" i], [class*="choice" i], div[tabindex]'
        )).filter(el => isVis(el));
        const pickSkill = (terms) => {{
          const matches = [];
          for (const el of candidates) {{
            const t = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
            if (!t || t.length > 140) continue;
            if (terms.some(term => t.includes(term))) {{
              matches.push({{ el, len: t.length }});
            }}
          }}
          if (!matches.length) return '';
          matches.sort((a, b) => a.len - b.len);
          const targetEl = matches[0].el;
          const alreadySelected = (
            targetEl.getAttribute('aria-checked') === 'true'
            || targetEl.getAttribute('aria-selected') === 'true'
            || targetEl.getAttribute('aria-pressed') === 'true'
            || /selected|is-active|checked/i.test(String(targetEl.className || ''))
          );
          if (!alreadySelected) {{
            targetEl.click();
            acted.push('skill');
            return 'clicked';
          }}
          acted.push('skill-ready');
          return 'ready';
        }};
        let pickState = '';
        if (c.skillLevel === 'intermediate') {{
          // 3rd choice out of 4 (above Tournament / "Je joue en tournoi") -> 800 ELO
          pickState = pickSkill(['intermédiaire', 'intermediaire', 'intermediate', '800', '900', '1000', 'quelques parties', 'casual']);
          if (!pickState) {{
            const skillCards = [];
            for (const el of candidates) {{
              const t = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
              if (!t || t.length > 140) continue;
              if (t === 'continue' || t === 'continuer' || t === 'suivant' || t === 'next' || t.startsWith('déjà') || t.startsWith('already')) continue;
              skillCards.push(el);
            }}
            if (skillCards.length >= 4) {{
              const third = skillCards[skillCards.length - 2];
              const sel = (
                third.getAttribute('aria-checked') === 'true'
                || third.getAttribute('aria-selected') === 'true'
                || third.getAttribute('aria-pressed') === 'true'
                || /selected|is-active|checked/i.test(String(third.className || ''))
              );
              if (!sel) {{
                third.click();
                acted.push('skill');
                pickState = 'clicked';
              }} else {{
                acted.push('skill-ready');
                pickState = 'ready';
              }}
            }}
          }}
        }} else {{
          pickState = pickSkill(['je joue en tournoi', 'tournoi', 'tournament', '1500', '1600']);
          if (!pickState) {{
            pickState = pickSkill(['avancé', 'advanced', 'expert']);
          }}
        }}
        if (pickState === 'clicked') {{
          // Let Chess.com apply cc-button-selected-border & enable Continuer before submitting on the next poll
          return {{ stage: 'pending', regStep: 'skill', href, acted, submittedStep: '', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
        }}
      }}

      // Initial social splash screen: click "Continue with Email" / "Continuer avec une adresse e-mail"
      if (!isOnLogin && !isSkillScreen && (!emailInp || !isVis(emailInp)) && (!pwInp || !isVis(pwInp)) && (!userInp || !isVis(userInp))) {{
        if (canSubmitStep(stepKey)) {{
          for (const el of document.querySelectorAll('button, a, [role="button"]')) {{
            if (!isVis(el) || isBtnLoading(el)) continue;
            const bt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase().replace(/\\u2019/g, "'");
            const normBt = bt.replace(/e[\\s\\u00a0-]?mail/g, 'email');
            const dt = String(el.getAttribute('data-test-element') || el.getAttribute('data-cy') || '').toLowerCase();
            if (normBt.includes('google') || normBt.includes('apple') || normBt.includes('phone') || normBt.includes('téléphone')) continue;
            if (
              dt === 'signup' ||
              normBt.includes('with email') ||
              normBt.includes('use email') ||
              ((normBt.includes('avec') || normBt.includes('par')) && normBt.includes('email'))
            ) {{
              el.click();
              markSubmitted(stepKey, 'splash');
              acted.push('open_email_form');
              return {{ stage: 'pending', regStep: 'splash', href, acted, submittedStep, isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
            }}
          }}
        }}
      }}

      // Post-signup onboarding skip / trial-decline / coach-continue buttons (never skip skill selection)
      if (isOnOnboarding && !isSkillScreen && canSubmitStep(stepKey)) {{
        const obEls = Array.from(document.querySelectorAll('button, a, [role="button"]')).filter(el => isVis(el) && !isBtnLoading(el));
        const declineTerms = ['non, merci', 'non merci', 'no, thanks', 'no thanks', 'skip for now', 'skip', 'passer', 'plus tard', 'pas maintenant', 'maybe later', 'start playing', 'commencer à jouer'];
        for (const term of declineTerms) {{
          const hit = obEls.find(el => {{
            const bt = (el.innerText || el.textContent || '').trim().toLowerCase();
            return bt === term || (term.length >= 10 && bt.includes(term));
          }});
          if (hit) {{
            const bt = (hit.innerText || hit.textContent || '').trim().toLowerCase();
            hit.click();
            markSubmitted(stepKey, 'onboarding');
            acted.push('onboarding:' + bt);
            return {{ stage: 'pending', regStep: 'onboarding', href, acted, submittedStep, isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
          }}
        }}
        if (!isSkillScreen) {{
          const contHit = obEls.find(el => {{
            const bt = (el.innerText || el.textContent || '').trim().toLowerCase();
            return bt === 'continuer' || bt === 'continue' || bt === 'suivant' || bt === 'next';
          }});
          if (contHit) {{
            const bt = (contHit.innerText || contHit.textContent || '').trim().toLowerCase();
            contHit.click();
            markSubmitted(stepKey, 'onboarding');
            acted.push('onboarding:' + bt);
            return {{ stage: 'pending', regStep: 'onboarding', href, acted, submittedStep, isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
          }}
        }}
      }}

      // Advance Continue / Sign Up / Login button only if inputs are filled (or skill is selected), NOT loading, and off cooldown
      const canContinue = (
        isSkillScreen
          ? acted.includes('skill-ready')
          : (
            (emailInp && isVis(emailInp) && (emailInp.value || '').includes('@'))
            || (pwInp && isVis(pwInp) && (pwInp.value || '').length >= 6)
            || (userInp && isVis(userInp) && (userInp.value || '').length >= 4)
          )
      ) && (!isOnLogin || c.allowLoginFill);

      if (canContinue) {{
        for (const b of document.querySelectorAll('button[type="submit"], button')) {{
          if (!isVis(b)) continue;
          const bt = (b.innerText || '').trim().toLowerCase();
          const isAuthBtn = (
            bt === 'continue' || bt === 'continuer' || bt === 'next' || bt === 'suivant' ||
            bt === 'sign up' || bt === "s'inscrire" || bt === 'get started' || bt === 'commencer' ||
            (isOnLogin && c.allowLoginFill && (bt === 'log in' || bt === 'se connecter' || b.id === 'login'))
          );
          if (!isAuthBtn && !b.querySelector('[class*="spinner" i], [class*="loader" i]')) continue;
          if (isBtnLoading(b)) {{
            isLoading = true;
            continue;
          }}
          if (!isAuthBtn) continue;
          if (canSubmitStep(stepKey)) {{
            b.click();
            markSubmitted(stepKey, regStep);
            acted.push('submit:' + bt);
          }} else {{
            acted.push('submit_cooldown');
          }}
          break;
        }}
      }}

      return {{ stage: 'pending', regStep, href, acted, submittedStep, isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
    }})()"""


def generate_strong_chess_password(length: int = 15) -> str:
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = "!@#$%&*"
    pool = upper + lower + digits + symbols
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
        *[secrets.choice(pool) for _ in range(max(4, length - 4))],
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def classify_registration_page_issue(page_text: str) -> str:
    """Detect structured Chess.com / network / CAPTCHA blocker states from visible page text."""
    txt = str(page_text or "").lower()
    if not txt:
        return ""
    if any(k in txt for k in (
        "email is already",
        "email address is already",
        "this email is already",
        "email already exists",
        "an account already exists",
        "account already exists",
        "already exists with this email",
        "email is taken",
        "e-mail est déjà",
        "adresse e-mail est déjà",
        "cette adresse est déjà",
        "cette adresse e-mail est déjà",
        "e-mail déjà utilisé",
        "email déjà utilisé",
        "already registered",
        "already in use",
        "already has an account",
        "déjà un compte",
        "un compte existe déjà",
        "compte existe déjà",
        "compte associé à cette adresse",
    )):
        return "email_already_used"
    if any(k in txt for k in (
        "error 508",
        "erreur 508",
        "508 loop",
        "loop detected",
        "boucle détectée",
        "stuck in a loop",
        "bloqué dans une boucle",
    )):
        return ""
    if any(k in txt for k in (
        "captcha",
        "verify you are human",
        "vérifiez que vous êtes humain",
        "vérifier que vous êtes humain",
        "vérification de sécurité en cours",
        "checking if the site connection is secure",
        "performing security verification",
        "turnstile",
        "hcaptcha",
        "recaptcha",
    )):
        return "captcha_required"
    if any(k in txt for k in ("password is too weak", "invalid password", "mot de passe invalide", "must contain")):
        return "invalid_password"
    if any(k in txt for k in (
        "something went wrong",
        "une erreur s'est produite",
        "une erreur est survenue",
        "quelque chose s'est mal passé",
        "too many requests",
        "too many attempts",
        "trop de tentatives",
        "rate limit",
    )):
        return "register_error"
    if any(k in txt for k in ("verify your email", "check your inbox", "confirmation code", "vérifiez votre adresse", "vérifie ton adresse", "enter the code")):
        return "email_verify_required"
    if any(k in txt for k in ("timed out", "err_connection", "network error", "502 bad gateway", "503 service")):
        return "network_timeout"
    return ""


def collect_vault_used_emails(vault: Any) -> set[str]:
    """Return normalized emails already present in SellerVault so they cannot be reused."""
    used: set[str] = set()
    try:
        accs = (vault.snapshot() or {}).get("accounts", {})
    except Exception:
        accs = {}
    for rec in accs.values():
        if not isinstance(rec, dict):
            continue
        for k in ("chess_email", "chess_login"):
            norm = normalize_email(str(rec.get(k) or ""))
            if norm:
                used.add(norm)
    return used


def _build_inspect_email_verify_js() -> str:
    """Return JS inspecting the current Chess.com page for email verification status or button."""
    return """(() => {
  const href = String(window.location.href || '');
  const lowHref = href.toLowerCase();
  const body = document.body;
  const txt = String(body ? body.innerText : '').slice(0, 6000);
  const lowTxt = txt.toLowerCase();
  const isVis = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const verifyTerms = [
    'vérifiez votre mail', 'vérifiez votre e-mail', 'vérifier votre e-mail', 'vérifier votre mail',
    'verify your email', 'verify email', 'confirm your email', 'confirmez votre e-mail', 'confirmez votre adresse',
    'activate your account', 'activez votre compte', 'resend email', 'resend verification',
    'renvoyer le mail', "renvoyer l'e-mail", 'renvoyer', 'resend'
  ];
  const unverifiedTextTerms = [
    'vérifiez votre mail', 'vérifiez votre e-mail', 'vérifier votre e-mail', 'vérifier votre mail',
    'verify your email', 'verify email', 'confirm your email', 'confirmez votre e-mail', 'confirmez votre adresse',
    'activate your account', 'activez votre compte', 'email not verified', 'not verified',
    'non vérifié', 'non vérifiée', 'unverified'
  ];
  let verifyButtonText = '';
  const els = document.querySelectorAll('a, button, [role="button"], [data-test-element*="verify" i], [data-cy*="verify" i]');
  for (const el of els) {
    if (!isVis(el) || el.disabled) continue;
    const t = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
    const lt = t.toLowerCase();
    const dt = String(el.getAttribute('data-test-element') || el.getAttribute('data-cy') || '').toLowerCase();
    const isVerifyEl = verifyTerms.some(k => lt.includes(k)) || (dt.includes('verify') && dt.includes('email'));
    if (isVerifyEl) {
      verifyButtonText = t || dt || 'verify';
      break;
    }
  }
  const hasCodeInput = !!document.querySelector('input[autocomplete="one-time-code"], input[name*="code" i], input[placeholder*="code" i]');
  const hasUnverifiedText = unverifiedTextTerms.some(k => lowTxt.includes(k));
  const explicitlyVerifiedText = (
    lowTxt.includes('email verified') || lowTxt.includes('e-mail vérifié') ||
    lowTxt.includes('email vérifié') || lowTxt.includes('adresse e-mail vérifiée') ||
    lowTxt.includes('email has been verified') || lowTxt.includes('e-mail a été vérifié') ||
    lowTxt.includes('your email is verified') || lowTxt.includes('votre e-mail est vérifié')
  );
  let loggedInUser = '';
  try {
    if (window.context && window.context.user && window.context.user.username) {
      loggedInUser = String(window.context.user.username).trim();
    }
  } catch {}
  if (!loggedInUser) {
    const uEl = document.querySelector('#sb [data-username], .nav-user-header [data-username], [data-test-element="user-popover-username"], .home-user-info .user-username-component');
    if (uEl) loggedInUser = String(uEl.getAttribute('data-username') || uEl.textContent || '').trim();
  }
  const onActivatePage = lowHref.includes('/activate_account');
  const hasResendError = (
    lowTxt.includes("une erreur inconnue s'est produite") ||
    lowTxt.includes('unknown error occurred') ||
    lowTxt.includes('an error occurred while resending') ||
    lowTxt.includes('error occurred while sending')
  );
  const hasCaptcha = !!(
    lowTxt.includes('verify you are human') ||
    lowTxt.includes('vérifiez que vous êtes humain') ||
    document.querySelector('iframe[src*="turnstile" i], iframe[src*="captcha" i], .cf-turnstile')
  );
  const onSettings = lowHref.includes('/settings');
  const onOnboarding = lowHref.includes('/onboarding') || lowHref.includes('/welcome');
  const hasSettingsUi = onSettings && (
    !!document.querySelector('input[type="email"], input[name*="email" i], [data-test-element*="settings"], form') ||
    lowTxt.includes('email') || lowTxt.includes('e-mail') || lowTxt.includes('paramètres') || lowTxt.includes('settings')
  );
  const needsVerify = Boolean(verifyButtonText || hasUnverifiedText || hasCodeInput || onActivatePage);
  const isLoginOrRegister = lowHref.includes('/login') || lowHref.includes('/register');
  return {
    href,
    loggedInUser,
    needsVerify,
    verifyButtonText,
    hasCodeInput,
    hasUnverifiedText,
    explicitlyVerifiedText,
    onSettings,
    onOnboarding,
    hasSettingsUi,
    onActivatePage,
    hasResendError,
    hasCaptcha,
    isLoginOrRegister,
    txt: txt.slice(0, 1200)
  };
})()"""


def _build_click_email_verify_js() -> str:
    """Return JS clicking Chess.com's verify/resend email banner or button."""
    return """(() => {
  const isVis = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const terms = [
    'vérifiez votre mail', 'vérifiez votre e-mail', 'vérifier votre e-mail', 'vérifier votre mail',
    'verify your email', 'verify email', 'confirm your email', 'confirmez votre e-mail', 'confirmez votre adresse',
    'activate your account', 'activez votre compte', 'resend email', 'resend verification',
    'renvoyer le mail', "renvoyer l'e-mail", 'renvoyer', 'resend'
  ];
  const els = document.querySelectorAll('a, button, [role="button"], [data-test-element*="verify" i], [data-cy*="verify" i]');
  for (const el of els) {
    if (!isVis(el) || el.disabled) continue;
    const t = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
    const lt = t.toLowerCase();
    const dt = String(el.getAttribute('data-test-element') || el.getAttribute('data-cy') || '').toLowerCase();
    if (terms.some(k => lt.includes(k)) || (dt.includes('verify') && dt.includes('email'))) {
      el.click();
      return { clicked: true, text: t || dt };
    }
  }
  return { clicked: false, text: '' };
})()"""


def _build_fill_email_code_js(code: str) -> str:
    """Return JS entering a numeric verification code and submitting."""
    code_json = json.dumps(str(code or "").strip())
    return f"""(() => {{
  const val = {code_json};
  const inp = document.querySelector('input[autocomplete="one-time-code"], input[name*="code" i], input[placeholder*="code" i]');
  if (!inp) return false;
  inp.focus();
  const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
  if (desc && desc.set) desc.set.call(inp, val);
  else inp.value = val;
  inp.dispatchEvent(new Event('input', {{bubbles: true}}));
  inp.dispatchEvent(new Event('change', {{bubbles: true}}));
  inp.dispatchEvent(new Event('blur', {{bubbles: true}}));
  for (const b of document.querySelectorAll('button[type="submit"], button')) {{
    if (b.disabled) continue;
    const bt = (b.innerText || '').trim().toLowerCase();
    if (bt.includes('verify') || bt.includes('confirm') || bt.includes('continue') || bt.includes('submit') || bt.includes('valider') || bt.includes('continuer')) {{
      b.click();
      break;
    }}
  }}
  return true;
}})()"""


_CDP_PORT_LOCK = threading.Lock()
_CDP_PORT_RESERVATIONS: dict[int, float] = {}


def _pick_free_cdp_port(prefer: int = 9236) -> int:
    now = time.monotonic()
    with _CDP_PORT_LOCK:
        stale = [p for p, ts in _CDP_PORT_RESERVATIONS.items() if (now - ts) > 12.0]
        for p in stale:
            _CDP_PORT_RESERVATIONS.pop(p, None)
        candidates = [prefer] + [p for p in range(9235, 9265) if p != prefer]
        for port in candidates:
            if port in (9231, 9232, 9233) or port in _CDP_PORT_RESERVATIONS:
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.2)
                    if s.connect_ex(("127.0.0.1", port)) != 0:
                        _CDP_PORT_RESERVATIONS[port] = now
                        return port
            except Exception:
                _CDP_PORT_RESERVATIONS[port] = now
                return port
    return prefer


def verify_chesscom_email_on_reader(
    reader: Any,
    fetch_fn: Callable[[str], dict[str, Any]],
    email_addr: str,
    timeout_sec: float = 40.0,
    log_fn: Optional[Callable[[str, str], None]] = None,
    stop_event: Optional[threading.Event] = None,
    require_active_confirmation: bool = False,
    skill_level: str = "tournament",
) -> dict[str, Any]:
    """
    Verify Chess.com account email on an already-connected ChessComReader CDP session.

    Checks DOM on current tab (and `/settings` if needed), checks inbox first or clicks
    Chess.com's verify/resend banner, polls `fetch_fn(email_addr)` up to `timeout_sec`,
    opens the activation link (or submits code) in the same logged-in tab, confirms the
    unverified prompt disappears, and persists session cookies.
    """
    def _log(msg: str, kind: str = "info") -> None:
        logging.info("[ChessEmailVerify] %s", msg)
        if log_fn is not None:
            try:
                log_fn(msg, kind)
            except Exception:
                pass

    def _safe_eval(expr: str, timeout: float = 3.5) -> Any:
        try:
            return reader.evaluate_js(expr, timeout=timeout)
        except Exception:
            return None

    def _inspect_page() -> Optional[dict[str, Any]]:
        val = _safe_eval(_build_inspect_email_verify_js(), timeout=3.5)
        if not isinstance(val, dict) or "needsVerify" not in val:
            return None
        return val

    def _safe_fetch() -> dict[str, Any]:
        if not email_addr or fetch_fn is None:
            return {}
        try:
            res = fetch_fn(email_addr)
            return res if isinstance(res, dict) else {}
        except Exception:
            return {}

    def _persist_cookies() -> None:
        try:
            reader.persist_session_cookies(allow_phpsessid_only=True)
        except Exception:
            pass

    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "verified": False, "error": "cancelled"}

    inspect = _inspect_page()
    if inspect is None:
        return {"ok": False, "verified": False, "error": "dom_unavailable"}
    if inspect.get("isLoginOrRegister"):
        return {"ok": False, "verified": False, "error": "not_logged_in"}

    # Finish quick onboarding / "Je joue en tournoi" steps if background headless resumed mid-onboarding
    if inspect.get("onOnboarding"):
        for _ in range(5):
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "verified": False, "error": "cancelled"}
            _safe_eval(
                build_register_step_js(
                    email=email_addr,
                    password="",
                    username="",
                    allow_submit=True,
                    skill_level=skill_level or "tournament",
                ),
                timeout=3.0,
            )
            time.sleep(0.8)
            nxt = _inspect_page()
            if not isinstance(nxt, dict):
                break
            inspect = nxt
            if not inspect.get("onOnboarding"):
                break
        if inspect.get("isLoginOrRegister"):
            return {"ok": False, "verified": False, "error": "not_logged_in"}

    hit: dict[str, Any] = {}
    if not inspect.get("needsVerify"):
        pre_hit = _safe_fetch()
        if pre_hit.get("link") or pre_hit.get("code"):
            hit = pre_hit
        else:
            if inspect.get("explicitlyVerifiedText") or (
                not require_active_confirmation and inspect.get("onSettings") and inspect.get("hasSettingsUi")
            ):
                _persist_cookies()
                proof_kind = "explicit" if inspect.get("explicitlyVerifiedText") else "settings"
                return {"ok": True, "already_verified": True, "verified": True, "proof": proof_kind}
            _safe_eval("window.location.href = 'https://www.chess.com/settings';", timeout=3.5)
            inspect2 = None
            for _ in range(3):
                time.sleep(0.9)
                cand_inspect = _inspect_page()
                if cand_inspect is None:
                    return {"ok": False, "verified": False, "error": "dom_unavailable"}
                if cand_inspect.get("isLoginOrRegister"):
                    return {"ok": False, "verified": False, "error": "not_logged_in"}
                inspect2 = cand_inspect
                if inspect2.get("needsVerify") or inspect2.get("explicitlyVerifiedText") or (inspect2.get("onSettings") and inspect2.get("hasSettingsUi")):
                    break
            if inspect2 is None:
                return {"ok": False, "verified": False, "error": "dom_unavailable"}
            if not inspect2.get("needsVerify"):
                pre_hit2 = _safe_fetch()
                if pre_hit2.get("link") or pre_hit2.get("code"):
                    hit = pre_hit2
                elif inspect2.get("explicitlyVerifiedText") or (
                    not require_active_confirmation and inspect2.get("onSettings") and inspect2.get("hasSettingsUi")
                ):
                    _persist_cookies()
                    proof_kind = "explicit" if inspect2.get("explicitlyVerifiedText") else "settings"
                    return {"ok": True, "already_verified": True, "verified": True, "proof": proof_kind}
                elif require_active_confirmation:
                    _safe_eval("window.location.href = 'https://www.chess.com/settings/change-email';", timeout=3.5)
                    inspect3 = None
                    for _ in range(2):
                        time.sleep(0.9)
                        cand3 = _inspect_page()
                        if cand3 is None:
                            return {"ok": False, "verified": False, "error": "dom_unavailable"}
                        if cand3.get("isLoginOrRegister"):
                            return {"ok": False, "verified": False, "error": "not_logged_in"}
                        inspect3 = cand3
                        if inspect3.get("needsVerify") or inspect3.get("explicitlyVerifiedText"):
                            break
                    if inspect3 and inspect3.get("explicitlyVerifiedText") and not inspect3.get("needsVerify"):
                        _persist_cookies()
                        return {"ok": True, "already_verified": True, "verified": True, "proof": "explicit"}
                    if inspect3 and inspect3.get("needsVerify"):
                        inspect = inspect3
                    else:
                        pre_hit3 = _safe_fetch()
                        if pre_hit3.get("link") or pre_hit3.get("code"):
                            hit = pre_hit3
                        else:
                            return {"ok": False, "verified": False, "error": "verification_unconfirmed"}
                else:
                    return {"ok": False, "verified": False, "error": "verification_status_uncertain"}
            else:
                inspect = inspect2

    # Check if an activation link/code from signup already arrived in inbox before clicking Resend
    if not (hit.get("link") or hit.get("code")):
        hit = _safe_fetch()
    if not (hit.get("link") or hit.get("code")):
        if inspect.get("verifyButtonText") or not inspect.get("hasCodeInput"):
            click_res = _safe_eval(_build_click_email_verify_js(), timeout=3.0)
            if isinstance(click_res, dict) and click_res.get("clicked"):
                _log(f"Bouton de vérification cliqué ({click_res.get('text') or 'verify'}) — attente de l'e-mail...", "info")
            time.sleep(0.7)

        start_m = time.monotonic()
        budget = max(1.0, float(timeout_sec or 40.0))
        deadline = start_m + budget
        last_m = start_m
        stagnant_polls = 0
        max_stagnant_polls = max(2, int(budget / 1.0) + 1)
        secondary_clicked = False

        while True:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "verified": False, "error": "cancelled"}
            hit = _safe_fetch()
            if hit.get("link") or hit.get("code"):
                break
            now_m = time.monotonic()
            if now_m <= last_m:
                stagnant_polls += 1
            else:
                stagnant_polls = 0
            last_m = now_m
            if now_m >= deadline or stagnant_polls >= max_stagnant_polls:
                return {"ok": False, "verified": False, "timeout": True, "error": "verification_email_timeout"}
            if not secondary_clicked and (now_m - start_m) >= 8.0 and (deadline - now_m) >= 4.0:
                secondary_clicked = True
                _safe_eval(_build_click_email_verify_js(), timeout=3.0)
            if (now_m - start_m) >= 1.5 and int(now_m - start_m) % 3 == 0:
                chk_err = _inspect_page()
                if isinstance(chk_err, dict) and chk_err.get("hasResendError"):
                    final_hit = _safe_fetch()
                    if final_hit.get("link") or final_hit.get("code"):
                        hit = final_hit
                        break
                    return {"ok": False, "verified": False, "error": "resend_rate_limited"}
            time.sleep(1.0)

    link_val = str(hit.get("link") or "").strip()
    code_val = str(hit.get("code") or "").strip()

    if link_val.startswith("https://"):
        _log("Lien d'activation Chess.com reçu — validation dans le navigateur...", "info")
        _safe_eval(f"window.location.href = {json.dumps(link_val)};", timeout=3.5)
        time.sleep(1.0)
        post = _inspect_page()
        if isinstance(post, dict) and (post.get("onActivatePage") or post.get("needsVerify")):
            last_act_click_at = 0.0
            for _ in range(9):
                if post.get("hasCaptcha"):
                    break
                now_act = time.monotonic()
                if (post.get("onActivatePage") or post.get("verifyButtonText")) and (last_act_click_at <= 0.0 or (now_act - last_act_click_at) >= 3.5):
                    click_act = _safe_eval(_build_click_email_verify_js(), timeout=3.0)
                    last_act_click_at = now_act
                    if isinstance(click_act, dict) and click_act.get("clicked"):
                        _log(f"Bouton d'activation cliqué ({click_act.get('text') or 'activate'})...", "info")
                time.sleep(1.5 if last_act_click_at > 0 else 1.0)
                post2 = _inspect_page()
                if not isinstance(post2, dict):
                    break
                post = post2
                if not post.get("onActivatePage") and not post.get("needsVerify"):
                    break
            if isinstance(post, dict) and (post.get("needsVerify") or post.get("onActivatePage")) and not post.get("hasCaptcha"):
                _safe_eval("window.location.href = 'https://www.chess.com/settings';", timeout=3.5)
                time.sleep(1.2)
                post_s = _inspect_page()
                if isinstance(post_s, dict) and not post_s.get("needsVerify") and not post_s.get("onActivatePage") and not post_s.get("isLoginOrRegister"):
                    post = post_s
            if isinstance(post, dict) and post.get("needsVerify") and not post.get("onActivatePage"):
                _safe_eval("window.location.href = 'https://www.chess.com/home';", timeout=3.5)
                time.sleep(0.9)
                post = _inspect_page()
        if isinstance(post, dict) and not post.get("needsVerify") and not post.get("onActivatePage") and not post.get("isLoginOrRegister"):
            _persist_cookies()
            return {"ok": True, "verified": True, "already_verified": False, "method": "link", "proof": "link", "link": link_val}
        return {"ok": False, "verified": False, "error": "verification_link_unconfirmed", "link": link_val}

    if code_val:
        _log(f"Code de confirmation Chess.com reçu ({code_val}) — saisie...", "info")
        _safe_eval(_build_fill_email_code_js(code_val), timeout=3.0)
        time.sleep(0.9)
        post = _inspect_page()
        if isinstance(post, dict) and not post.get("needsVerify") and not post.get("isLoginOrRegister"):
            _persist_cookies()
            return {"ok": True, "verified": True, "already_verified": False, "method": "code", "proof": "code", "code": code_val}
        return {"ok": False, "verified": False, "error": "verification_code_unconfirmed", "code": code_val}

    return {"ok": False, "verified": False, "error": "no_code_or_link"}


def _build_account_mail_fetch_fn(
    *,
    vault_acc: dict[str, Any],
    reserve_entry: Optional[dict[str, Any]] = None,
    browser_automator: Any = None,
    eldorado_cfg: Optional[dict[str, Any]] = None,
) -> Callable[[str], dict[str, Any]]:
    """Build an inbox polling callback for `verify_chesscom_email_on_reader`."""
    auth_token = str(vault_acc.get("auth_token") or (reserve_entry or {}).get("auth_token") or "").strip()
    client_id = str(vault_acc.get("uuid_or_client_id") or (reserve_entry or {}).get("uuid_or_client_id") or "").strip()
    mail_pw = str(vault_acc.get("mail_password") or (reserve_entry or {}).get("email_password") or "").strip()
    mail_provider = str(vault_acc.get("mail_provider") or (reserve_entry or {}).get("mail_provider") or "").strip()

    def _fetch(target_email: str) -> dict[str, Any]:
        em = str(target_email or "").strip()
        prov_info = resolve_mail_provider_info(email=em, stored_provider=mail_provider)
        if auth_token and prov_info["provider"] == "outlook" and em:
            try:
                from eldorado_browser import fetch_outlook_oauth_verification_code
                res = fetch_outlook_oauth_verification_code(em, auth_token, client_id)
                if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                    return res
            except Exception:
                pass
        if browser_automator is not None:
            try:
                if hasattr(browser_automator, "read_webmail_code"):
                    res = browser_automator.read_webmail_code(
                        email=em,
                        mail_provider=prov_info["provider"],
                        auth_token=auth_token,
                        uuid_or_client_id=client_id,
                    )
                elif hasattr(browser_automator, "read_proton_inbox_code"):
                    res = browser_automator.read_proton_inbox_code()
                else:
                    res = None
                if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                    return res
            except Exception:
                pass
        if em and mail_pw:
            try:
                spec = get_provider_spec(prov_info["provider"], email=em)
                prov_imap = str(spec.get("imap_host") or "").strip()
                if prov_imap:
                    from eldorado_browser import fetch_imap_verification_code
                    res = fetch_imap_verification_code(prov_imap, em, mail_pw)
                    if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                        return res
            except Exception:
                pass
        try:
            el = eldorado_cfg or {}
            host = str(el.get("imap_host") or "").strip()
            imap_em = str(el.get("imap_email") or em).strip()
            imap_pw = str(el.get("imap_password") or "").strip()
            if host and imap_em and imap_pw:
                from eldorado_browser import fetch_imap_verification_code
                res = fetch_imap_verification_code(host, imap_em, imap_pw)
                if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                    return res
        except Exception:
            pass
        return {"ok": False}

    return _fetch


def ensure_chesscom_email_verified(
    profile_id: str,
    vault: Any,
    reserve: Any = None,
    base_dir: Optional[Path] = None,
    profile_rel_dir: str = "",
    profile_dir: Optional[Path] = None,
    browser_automator: Any = None,
    eldorado_cfg: Optional[dict[str, Any]] = None,
    timeout_sec: float = 40.0,
    launch_if_needed: bool = True,
    headless: bool = True,
    verify_mail_api: bool = True,
    force_browser_check: bool = False,
    require_active_confirmation: bool = False,
    stop_event: Optional[threading.Event] = None,
    log_fn: Optional[Callable[[str, str], None]] = None,
    reader: Any = None,
    cdp_port: Optional[int] = None,
    skill_level: str = "",
    proxy_server: str = "",
) -> dict[str, Any]:
    """
    Ensure a Chess.com account's email is verified, checking mail API readiness first.

    Connects to an existing CDP Chrome for the profile (or launches headless stealth Chrome
    if `launch_if_needed=True`, closing Chrome only if launched here), triggers/pollls email
    confirmation, opens the link in-browser, and persists `chess_email_verified` in SellerVault.
    """
    def _log(msg: str, kind: str = "info") -> None:
        logging.info("[ChessEmailVerify] %s", msg)
        if log_fn is not None:
            try:
                log_fn(msg, kind)
            except Exception:
                pass

    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "verified": False, "error": "cancelled"}

    vault_acc: dict[str, Any] = {}
    if vault is not None and profile_id:
        try:
            vault_acc = dict(vault.get_account(profile_id) or {})
        except Exception:
            vault_acc = {}

    if eldorado_cfg is None and vault is not None and hasattr(vault, "snapshot"):
        try:
            eldorado_cfg = (vault.snapshot() or {}).get("eldorado") or {}
        except Exception:
            eldorado_cfg = {}

    reserve_entry: Optional[dict[str, Any]] = None
    email_hint = str(vault_acc.get("chess_email") or vault_acc.get("chess_login") or "").strip()
    if reserve is not None:
        try:
            if vault_acc.get("reserve_id"):
                reserve_entry = reserve.get_entry(int(vault_acc["reserve_id"]))
            if not reserve_entry and email_hint and hasattr(reserve, "get_entry_by_email"):
                reserve_entry = reserve.get_entry_by_email(email_hint)
            if not reserve_entry and profile_id and hasattr(reserve, "get_entry_by_profile"):
                reserve_entry = reserve.get_entry_by_profile(profile_id)
        except Exception:
            reserve_entry = None

    email_addr = str(
        vault_acc.get("chess_email")
        or vault_acc.get("chess_login")
        or (reserve_entry or {}).get("email")
        or ""
    ).strip()
    auth_token = str(vault_acc.get("auth_token") or (reserve_entry or {}).get("auth_token") or "").strip()
    mail_pw = str(vault_acc.get("mail_password") or (reserve_entry or {}).get("email_password") or "").strip()

    if verify_mail_api and (auth_token or mail_pw):
        try:
            from eldorado_api import verify_account_mail_ready
            mail_res = verify_account_mail_ready(vault_acc, reserve=reserve, eldorado_cfg=eldorado_cfg, check_web_login=False)
        except Exception as exc:
            mail_res = {"ok": False, "blocked": False, "message": str(exc)}
        if mail_res.get("blocked") or not mail_res.get("ok"):
            err_msg = str(mail_res.get("message") or "Boîte mail bloquée ou inaccessible")
            _log(f"Vérif e-mail Chess.com annulée ({email_addr or profile_id}) : {err_msg}", "warn")
            return {
                "ok": False,
                "verified": False,
                "blocked": bool(mail_res.get("blocked")),
                "error": err_msg,
                "mail_check": mail_res,
            }

    if not force_browser_check and bool(vault_acc.get("chess_email_verified")):
        return {
            "ok": True,
            "verified": True,
            "already_verified": True,
            "from_vault": True,
            "chess_email_verified": True,
            "chess_email_verified_at": str(vault_acc.get("chess_email_verified_at") or ""),
        }

    if not email_addr or "@" not in email_addr:
        return {"ok": False, "verified": False, "error": "missing_email"}

    target_dir: Optional[Path] = None
    if profile_dir is not None:
        target_dir = Path(profile_dir).resolve()
    elif profile_rel_dir:
        root_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
        target_dir = (root_dir / profile_rel_dir).resolve()
    elif profile_id:
        root_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
        rel = "browser_profile" if profile_id == "default" else f"browser_profiles/{profile_id}"
        target_dir = (root_dir / rel).resolve()

    active_reader = reader
    should_close_ws = False
    launched_port: Optional[int] = None

    try:
        if active_reader is None:
            port = cdp_port or (_find_cdp_port_owning_dir(target_dir) if target_dir is not None else None)
            if port:
                cand_reader = ChessComReader()
                if cand_reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                    active_reader = cand_reader
                    should_close_ws = True
                else:
                    cand_reader.close()
            if active_reader is None and launch_if_needed and target_dir is not None:
                launch_port = _pick_free_cdp_port(9236)
                cand_reader = ChessComReader()
                cand_reader.launch_stealth_browser(
                    url="https://www.chess.com/home",
                    profile_dir=target_dir,
                    headless=headless,
                    cdp_port=launch_port,
                    bring_front=False,
                    proxy_server=proxy_server,
                )
                active_reader = cand_reader
                should_close_ws = True
                launched_port = launch_port
                time.sleep(2.0)

        if active_reader is None:
            return {"ok": False, "verified": False, "error": "browser_not_available"}

        eff_skill = str(skill_level or ("intermediate" if int(vault_acc.get("initial_elo") or 0) == 800 else "tournament"))
        fetch_fn = _build_account_mail_fetch_fn(
            vault_acc=vault_acc,
            reserve_entry=reserve_entry,
            browser_automator=browser_automator,
            eldorado_cfg=eldorado_cfg,
        )
        res = verify_chesscom_email_on_reader(
            active_reader,
            fetch_fn,
            email_addr,
            timeout_sec=timeout_sec,
            log_fn=log_fn,
            stop_event=stop_event,
            require_active_confirmation=require_active_confirmation,
            skill_level=eff_skill,
        )
        if res.get("ok") and res.get("verified"):
            now_iso = _now_iso()
            proof_val = str(res.get("proof") or res.get("method") or "verified")
            if vault is not None and profile_id:
                vault.save_account(
                    profile_id,
                    {
                        "chess_email_verified": True,
                        "chess_email_verified_at": now_iso,
                        "chess_email_verify_proof": proof_val,
                    },
                )
            res["chess_email_verified"] = True
            res["chess_email_verified_at"] = now_iso
            res["chess_email_verify_proof"] = proof_val
        else:
            if vault is not None and profile_id:
                vault.save_account(profile_id, {"chess_email_verified": False, "chess_email_verify_proof": ""})
            res["chess_email_verified"] = False
        return res
    finally:
        if should_close_ws and active_reader is not None:
            try:
                active_reader.close()
            except Exception:
                pass
        if launched_port is not None:
            try:
                close_cdp_browser(f"http://127.0.0.1:{launched_port}")
            except Exception:
                pass


def sync_vault_into_reserve(reserve: EmailReserveStore, vault: Any) -> int:
    """Ensure every account already saved in SellerVault is registered as consumed in SQLite."""
    inserted = 0
    try:
        accs = (vault.snapshot() or {}).get("accounts", {})
    except Exception:
        accs = {}
    known_emails: set[str] = set()
    if hasattr(reserve, "list_email_norms"):
        try:
            known_emails = set(reserve.list_email_norms() or [])
        except Exception:
            known_emails = set()
    for pid, rec in accs.items():
        if not isinstance(rec, dict):
            continue
        em = str(rec.get("chess_email") or "").strip()
        if not normalize_email(em):
            em = str(rec.get("chess_login") or "").strip()
        norm = normalize_email(em)
        if not norm:
            continue
        if norm in known_emails:
            continue
        st_raw = str(rec.get("status") or "ready").lower()
        if st_raw == "sold":
            target_status = STATUS_DELIVERED
        elif st_raw == "refund_reserve":
            target_status = STATUS_REFUND_RESERVE
        elif st_raw == "refund_delivered":
            target_status = STATUS_REFUND_DELIVERED
        else:
            target_status = STATUS_CREATED
        ok = reserve.register_existing_account(
            email=em,
            email_password=str(rec.get("mail_password") or ""),
            chess_username=str(rec.get("username") or ""),
            chess_password=str(rec.get("chess_password") or ""),
            profile_id=str(pid),
            status=target_status,
            created_at=str(rec.get("created_at") or rec.get("updated_at") or ""),
            auth_token=str(rec.get("auth_token") or ""),
            uuid_or_client_id=str(rec.get("uuid_or_client_id") or ""),
            mail_provider=str(rec.get("mail_provider") or ""),
            mail_provider_url=str(rec.get("mail_provider_url") or ""),
            additional_info=str(rec.get("additional_info") or ""),
            queue_state=QUEUE_BANNED if rec.get("banned") else "",
        )
        if ok:
            inserted += 1
            known_emails.add(norm)
    return inserted


class AccountCreationManager:
    """Coordinates rate-limited atomic email reservation, Chrome registration, and SellerVault sync."""

    def __init__(
        self,
        reserve: EmailReserveStore,
        vault: Any,
        browser_automator: Any = None,
        config: Optional[AccountCreationConfig] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.reserve = reserve
        self.vault = vault
        self.browser = browser_automator
        self.config = config or AccountCreationConfig()
        self._log_fn = log_fn
        self._rate_lock = threading.Lock()
        self._last_attempt_mono = 0.0

    def _log(self, msg: str, kind: str = "info") -> None:
        logging.info("[AccountCreator] %s", msg)
        if self._log_fn is not None:
            try:
                self._log_fn(msg, kind)
            except Exception:
                pass

    def _respect_cooldown(self) -> float:
        wait_needed = max(0.0, float(self.config.cooldown_sec or 0.0))
        if wait_needed <= 0.0:
            return 0.0
        slept = 0.0
        with self._rate_lock:
            elapsed = time.monotonic() - self._last_attempt_mono if self._last_attempt_mono > 0 else wait_needed
            rem = wait_needed - elapsed
            if rem > 0:
                time.sleep(rem)
                slept = rem
            self._last_attempt_mono = time.monotonic()
        return round(slept, 2)

    def _is_verifiable_entry(self, entry: dict[str, Any], include_password_only: bool = True) -> bool:
        """Return True when the entry is an Outlook or IMAP mailbox (Firstmail/GMX/Yahoo) testable before use."""
        em = str(entry.get("email") or "").strip()
        prov = str(entry.get("mail_provider") or "").strip().lower() or resolve_mail_provider_info(email=em)["provider"]
        if prov in ("firstmail", "gmx", "yahoo"):
            return bool(str(entry.get("email_password") or "").strip())
        if prov != "outlook":
            return False
        if str(entry.get("auth_token") or "").strip():
            return True
        return bool(include_password_only and str(entry.get("email_password") or "").strip())

    def _verify_entry_token(self, entry: dict[str, Any], check_web_login: bool = True) -> dict[str, Any]:
        """Check that a reserve entry's mailbox (Outlook OAuth2/web login or Firstmail/GMX/Yahoo IMAP) works."""
        em = str(entry.get("email") or "").strip()
        prov_info = resolve_mail_provider_info(
            email=em,
            stored_provider=str(entry.get("mail_provider") or ""),
            stored_url=str(entry.get("mail_provider_url") or entry.get("email_provider_url") or ""),
        )
        prov = prov_info["provider"]
        tok = str(entry.get("auth_token") or "").strip()
        pw = str(entry.get("email_password") or "").strip()

        if prov in ("firstmail", "gmx", "yahoo"):
            if not pw:
                return {"ok": False, "blocked": True, "block_prefix": "mail_imap_blocked", "error": "Mot de passe mail manquant."}
            imap_host = str(prov_info.get("imap_host") or "").strip()
            if not imap_host:
                return {"ok": True, "skipped": True}
            import imaplib
            conn = None
            try:
                conn = imaplib.IMAP4_SSL(imap_host, timeout=8)
                conn.login(em, pw)
                conn.select("INBOX", readonly=True)
                return {"ok": True, "blocked": False, "method": f"imap:{prov}", "web_login_ok": True}
            except imaplib.IMAP4.error as exc:
                return {"ok": False, "blocked": True, "block_prefix": "mail_imap_blocked", "error": f"Boîte IMAP refusée ({prov}) : {exc}"}
            except Exception as exc:
                return {"ok": False, "blocked": False, "error": f"Erreur réseau IMAP ({prov}) : {exc}"}
            finally:
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:
                        pass

        if prov != "outlook":
            return {"ok": True, "skipped": True}
        if not tok and not (check_web_login and pw):
            return {"ok": True, "skipped": True}

        method = ""
        web_login_ok = False
        try:
            if tok:
                from eldorado_browser import verify_outlook_oauth_token
                tok_res = dict(verify_outlook_oauth_token(
                    email_addr=em,
                    refresh_token=tok,
                    client_id=str(entry.get("uuid_or_client_id") or "").strip(),
                ) or {})
                if not tok_res.get("ok"):
                    if tok_res.get("blocked"):
                        tok_res.setdefault("block_prefix", "mail_token_blocked")
                    return tok_res
                method = str(tok_res.get("method") or "oauth2")

            if check_web_login and pw:
                from eldorado_browser import verify_outlook_web_login
                web_res = dict(verify_outlook_web_login(em, pw) or {})
                if not web_res.get("ok"):
                    if web_res.get("blocked"):
                        web_res.setdefault("block_prefix", "mail_web_login_blocked")
                    return web_res
                web_login_ok = True
                web_method = str(web_res.get("method") or "outlook_web_login")
                method = f"{method}+{web_method}" if method else web_method

            return {"ok": True, "blocked": False, "method": method or "outlook", "web_login_ok": web_login_ok}
        except Exception as exc:
            return {"ok": False, "blocked": False, "error": str(exc)}

    def verify_available_tokens(
        self,
        limit: int = 0,
        check_web_login: bool = True,
        progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
    ) -> dict[str, Any]:
        """Pre-check available Outlook mailboxes and quarantine genuinely blocked ones (preserving intact ones)."""
        avail = self.reserve.list_entries(status="available")
        verifiable = [item for item in avail if self._is_verifiable_entry(item, include_password_only=check_web_login)]
        total = min(len(verifiable), limit) if limit > 0 else len(verifiable)
        checked = 0
        valid_count = 0
        blocked_items: list[dict[str, Any]] = []
        network_errors = 0
        consecutive_transient = 0
        stopped_rate_limit = False
        for idx, item in enumerate(verifiable):
            if limit > 0 and checked >= limit:
                break
            checked += 1
            res = self._verify_entry_token(item, check_web_login=check_web_login)
            if res.get("ok"):
                valid_count += 1
                consecutive_transient = 0
            elif res.get("blocked"):
                consecutive_transient = 0
                err = str(res.get("error") or "token_invalide_ou_bloque")
                prefix = str(res.get("block_prefix") or "mail_token_blocked")
                self.reserve.mark_failed(int(item["id"]), f"{prefix}: {err}")
                blocked_items.append({"id": int(item["id"]), "email": item["email"], "error": err, "reason_prefix": prefix})
                kind_lbl = "connexion web acheteur impossible" if prefix == "mail_web_login_blocked" else "token bloqué"
                self._log(f"E-mail #{item['id']} ({item['email']}) mis de côté ({kind_lbl} : {err})", "warn")
            else:
                network_errors += 1
                consecutive_transient += 1
                if check_web_login and consecutive_transient >= 3:
                    stopped_rate_limit = True
                    self._log(
                        "Vérification web en lot mise en pause (limitation/anti-bot Microsoft) — les e-mails restants sont conservés en Dispo et seront testés un par un à la création.",
                        "warn",
                    )
                    break
            if progress_cb is not None and (checked % 3 == 0 or checked == total):
                try:
                    progress_cb(checked, total, valid_count, len(blocked_items))
                except Exception:
                    pass
            if check_web_login and str(item.get("email_password") or "").strip() and idx + 1 < len(verifiable) and (limit <= 0 or checked < limit):
                time.sleep(0.15)
        return {
            "ok": True,
            "checked": checked,
            "valid": valid_count,
            "blocked": len(blocked_items),
            "blocked_items": blocked_items,
            "network_errors": network_errors,
            "stopped_rate_limit": stopped_rate_limit,
        }

    def reserve_and_prepare(
        self,
        profile_id: str,
        profile_rel_dir: str = "",
        username: str = "",
        reuse_email_password: Optional[bool] = None,
        email_or_id: Optional[int | str] = None,
        open_browser: bool = True,
        verify_token: Optional[bool] = None,
        proxy_server: str = "",
        skill_level: str = "tournament",
    ) -> dict[str, Any]:
        """Atomically claim an unused email, verify buyer webmail access + OAuth2, and prepare Chess.com /register."""
        sync_vault_into_reserve(self.reserve, self.vault)
        waited = self._respect_cooldown()
        should_verify = open_browser if verify_token is None else bool(verify_token)
        skipped_blocked: list[dict[str, Any]] = []
        entry: Optional[dict[str, Any]] = None
        verified_web_login = False

        while True:
            if email_or_id is not None and str(email_or_id).strip() != "":
                cand = self.reserve.reserve_specific(email_or_id, profile_id=profile_id)
            else:
                cand = self.reserve.reserve_next(profile_id=profile_id)

            if not cand:
                if skipped_blocked:
                    msg = (
                        f"Tous les e-mails restants testés ({len(skipped_blocked)}) sont inutilisables "
                        "(connexion web acheteur ou token bloqué) et ont été mis de côté."
                    )
                else:
                    wait_min = 0
                    if hasattr(self.reserve, "has_ready_available"):
                        try:
                            _has_r, wait_sec = self.reserve.has_ready_available()
                            if not _has_r and wait_sec > 0:
                                wait_min = max(1, (int(wait_sec) + 59) // 60)
                        except Exception:
                            wait_min = 0
                    if wait_min > 0:
                        msg = f"E-mails en attente temporaire (limitation Chess.com) — réessai dans ~{wait_min} min."
                    else:
                        msg = "Aucun e-mail disponible dans la réserve."
                self._log(msg, "warn")
                return {"ok": False, "error": msg, "skipped_blocked": skipped_blocked, "reason": "cooldown_waiting" if "attente" in msg else "no_available_emails"}

            if should_verify and self._is_verifiable_entry(cand):
                vres = self._verify_entry_token(cand, check_web_login=True)
                if not vres.get("ok"):
                    if vres.get("blocked"):
                        err = str(vres.get("error") or "token_invalide_ou_bloque")
                        prefix = str(vres.get("block_prefix") or "mail_token_blocked")
                        self.reserve.mark_failed(int(cand["id"]), f"{prefix}: {err}")
                        skipped_blocked.append({"id": int(cand["id"]), "email": cand["email"], "error": err, "reason_prefix": prefix})
                        kind_lbl = "Connexion web Outlook impossible" if prefix == "mail_web_login_blocked" else "Token bloqué"
                        self._log(
                            f"{kind_lbl} sur #{cand['id']} ({cand['email']}) — mis de côté et passage au suivant ({err})",
                            "warn",
                        )
                        if email_or_id is not None and str(email_or_id).strip() != "":
                            return {
                                "ok": False,
                                "entry": cand,
                                "error": f"{kind_lbl} ({err})",
                                "skipped_blocked": skipped_blocked,
                            }
                        continue
                    err = str(vres.get("error") or "verification_outlook_impossible")
                    released = self.reserve.release_unstarted(int(cand["id"])) or cand
                    self._log(
                        f"Vérification Outlook échouée sur #{cand['id']} ({cand['email']}) : {err} — réservation annulée avant utilisation.",
                        "warn",
                    )
                    return {
                        "ok": False,
                        "entry": released,
                        "error": f"Vérification mail impossible ({err})",
                        "skipped_blocked": skipped_blocked,
                    }
                verified_web_login = bool(vres.get("web_login_ok"))

            entry = cand
            break

        use_same = self.config.reuse_email_password if reuse_email_password is None else bool(reuse_email_password)
        chess_pw = str(entry["email_password"]) if use_same else generate_strong_chess_password()
        prov_info = resolve_mail_provider_info(
            email=entry["email"],
            stored_provider=str(entry.get("mail_provider") or ""),
            stored_url=str(entry.get("mail_provider_url") or ""),
        )
        prov_id = prov_info["provider"]
        prov_url = prov_info["provider_url"]
        extra_info = str(entry.get("additional_info") or "").strip()
        if not extra_info or ("proton.me" in extra_info.lower() and prov_id != "proton"):
            extra_info = prov_url

        # Persist chess_password and linkage immediately on SQLite & SellerVault
        # without ever overwriting email_password, auth_token, or uuid_or_client_id.
        try:
            updated_entry = self.reserve.set_reserved_chess_password(
                int(entry["id"]),
                chess_pw,
                profile_id=profile_id,
            )
            if updated_entry:
                entry = updated_entry
        except Exception:
            pass

        if profile_id:
            self.vault.save_account(
                profile_id,
                {
                    "reserve_id": int(entry["id"]),
                    "chess_login": entry["email"],
                    "chess_email": entry["email"],
                    "chess_password": chess_pw,
                    "mail_password": entry["email_password"],
                    "auth_token": str(entry.get("auth_token") or ""),
                    "uuid_or_client_id": str(entry.get("uuid_or_client_id") or ""),
                    "mail_provider": prov_id,
                    "mail_web_login_verified": verified_web_login,
                    "mail_provider_url": prov_url,
                    "email_provider_url": prov_url,
                    "additional_info": extra_info,
                    "original_email": "Yes",
                    "initial_elo": 800 if str(skill_level or "").strip().lower() == "intermediate" else 1500,
                },
            )

        self._log(
            f"Email réservé atomiquement (#{entry['id']}) : {entry['email']} → profil {profile_id or '-'}"
            + (f" (cadence +{waited}s)" if waited > 0 else ""),
            "ok",
        )

        browser_res: dict[str, Any] = {"ok": True}
        if open_browser and self.browser is not None and profile_rel_dir:
            try:
                browser_res = self.browser.open_chesscom_for_account(
                    profile_rel_dir=profile_rel_dir,
                    mode="register",
                    email=entry["email"],
                    password=chess_pw,
                    username=username,
                    proxy_server=proxy_server,
                    skill_level=skill_level,
                )
            except Exception as exc:
                browser_res = {"ok": False, "error": f"browser_error: {exc}"}

            if not browser_res.get("ok"):
                err = str(browser_res.get("error") or "browser_error")
                self.reserve.mark_failed(int(entry["id"]), err)
                self._log(f"Échec ouverture navigateur pour {entry['email']} : {err}", "error")
                return {"ok": False, "entry": entry, "error": err}

        return {
            "ok": True,
            "entry": entry,
            "chess_password": chess_pw,
            "waited_sec": waited,
            "browser": browser_res,
            "skipped_blocked": skipped_blocked,
        }

    def check_browser_state(self, base_dir: Path, profile_rel_dir: str) -> dict[str, Any]:
        """Inspect active Chess.com tab for the profile to detect completion or blockers cleanly."""
        target_dir = (base_dir / profile_rel_dir).resolve()
        port = _find_cdp_port_owning_dir(target_dir)
        if not port:
            return {"connected": False, "status": "disconnected"}
        reader = ChessComReader()
        try:
            if not reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                return {"connected": False, "status": "no_tab"}
            info = reader.evaluate_js(
                """(() => {
                  const href = String(window.location.href || '');
                  const txt = String(document.body ? document.body.innerText : '').slice(0, 4000);
                  const bad = new Set(['opponent','adversaire','player','joueur','guest','invité','invite','anonymous','anonyme','computer','ordinateur','bot','chess','chesscom','login','register','signup','unknown','user','utilisateur']);
                  let uname = '';
                  try {
                    if (window.context && window.context.user && window.context.user.username) {
                      const cand = String(window.context.user.username).trim();
                      if (cand && !bad.has(cand.toLowerCase())) uname = cand;
                    }
                  } catch {}
                  if (!uname) {
                    const userEl = document.querySelector('#sb [data-user-activity], #sb [data-username], .nav-user-header [data-username], .nav-user-header .user-username-component, [data-test-element="user-popover-username"], .home-user-info .user-username-component');
                    const cand = userEl ? (userEl.getAttribute('data-username') || userEl.textContent || '').trim() : '';
                    if (cand && !bad.has(cand.toLowerCase())) uname = cand;
                  }
                  return { href, txt, uname };
                })()""",
                timeout=3.0,
            ) or {}
            href = str(info.get("href") or "")
            txt = str(info.get("txt") or "")
            uname = str(info.get("uname") or "").strip()
            if not is_valid_chess_username(uname):
                uname = ""
            issue = classify_registration_page_issue(txt)
            if issue:
                return {"connected": True, "status": "issue", "reason": issue, "url": href}
            if uname and "/register" not in href.lower() and "/login" not in href.lower():
                return {"connected": True, "status": "created", "username": uname, "url": href}
            return {"connected": True, "status": "pending", "username": uname, "url": href}
        except Exception as exc:
            return {"connected": False, "status": "error", "reason": f"network_timeout: {exc}"}
        finally:
            reader.close()

    def confirm_created(
        self,
        entry_id: int,
        profile_id: str,
        chess_username: str,
        chess_password: str = "",
    ) -> Optional[dict[str, Any]]:
        """Mark reserve entry 'created' and sync final credentials + created_at into SellerVault."""
        clean_user = str(chess_username or "").strip()
        if not is_valid_chess_username(clean_user):
            return None
        existing = self.reserve.get_entry(int(entry_id))
        if not existing:
            return None
        vault_acc = self.vault.get_account(profile_id) if profile_id else {}
        final_pw = str(chess_password or vault_acc.get("chess_password") or existing.get("chess_password") or existing["email_password"])
        updated = self.reserve.mark_created(
            entry_id=int(entry_id),
            chess_username=clean_user,
            chess_password=final_pw,
            profile_id=profile_id,
        )
        if profile_id and updated:
            prov_info = resolve_mail_provider_info(
                email=updated["email"],
                stored_provider=str(updated.get("mail_provider") or ""),
                stored_url=str(updated.get("mail_provider_url") or ""),
            )
            extra_info = str(updated.get("additional_info") or "").strip()
            if not extra_info or ("proton.me" in extra_info.lower() and prov_info["provider"] != "proton"):
                extra_info = prov_info["provider_url"]
            self.vault.save_account(
                profile_id,
                {
                    "reserve_id": int(updated["id"]),
                    "username": updated["chess_username"],
                    "chess_login": updated["email"],
                    "chess_email": updated["email"],
                    "chess_password": final_pw,
                    "mail_password": updated["email_password"],
                    "auth_token": str(updated.get("auth_token") or ""),
                    "uuid_or_client_id": str(updated.get("uuid_or_client_id") or ""),
                    "mail_provider": prov_info["provider"],
                    "mail_provider_url": prov_info["provider_url"],
                    "email_provider_url": prov_info["provider_url"],
                    "additional_info": extra_info,
                    "original_email": "Yes",
                    "created_at": updated["created_at"] or _now_iso(),
                    "status": "ready",
                },
            )
            self._log(
                f"Compte créé et lié (#{updated['id']}) : {updated['chess_username']} ({updated['email']})",
                "ok",
            )
        return updated

    def mark_attempt_failed(self, entry_id: int, reason: str) -> Optional[dict[str, Any]]:
        res = self.reserve.mark_failed(int(entry_id), reason)
        if res:
            self._log(f"Entrée #{entry_id} ({res['email']}) marquée échouée : {res['failure_reason']}", "warn")
        return res

    def defer_attempt_retry(self, entry_id: int, reason: str, delay_minutes: int = 10) -> Optional[dict[str, Any]]:
        """Keep an email in `available` with a temporary cooldown when Chess.com rejects signup (`Something went wrong`)."""
        if hasattr(self.reserve, "defer_available"):
            res = self.reserve.defer_available(int(entry_id), reason, delay_minutes=delay_minutes)
            if res:
                self._log(
                    f"Entrée #{entry_id} ({res['email']}) remise en attente {int(delay_minutes or 10)} min ({reason}) — reste en Dispo.",
                    "warn",
                )
            return res
        return self.mark_attempt_failed(entry_id, reason)

    def _try_auto_fetch_verification_code(self, email_addr: str = "") -> dict[str, Any]:
        """Try reading Chess.com verification code/link from Outlook OAuth, webmail tab, per-account IMAP, or fallback IMAP."""
        entry = self.reserve.get_entry_by_email(email_addr) if email_addr else None
        if self.browser is not None:
            try:
                if hasattr(self.browser, "read_webmail_code"):
                    res = self.browser.read_webmail_code(
                        email=email_addr,
                        mail_provider=str((entry or {}).get("mail_provider") or ""),
                        auth_token=str((entry or {}).get("auth_token") or ""),
                        uuid_or_client_id=str((entry or {}).get("uuid_or_client_id") or ""),
                    )
                else:
                    res = self.browser.read_proton_inbox_code()
                if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                    return res
            except Exception:
                pass
        # Direct IMAP try using the reserve mailbox's own credentials when supported by the provider
        if entry and entry.get("email") and entry.get("email_password"):
            try:
                spec = get_provider_spec(str(entry.get("mail_provider") or ""), email=str(entry["email"]))
                prov_imap = str(spec.get("imap_host") or "").strip()
                if prov_imap:
                    from eldorado_browser import fetch_imap_verification_code
                    res = fetch_imap_verification_code(prov_imap, str(entry["email"]), str(entry["email_password"]))
                    if isinstance(res, dict) and res.get("ok") and (res.get("code") or res.get("link")):
                        return res
            except Exception:
                pass
        try:
            el = (self.vault.snapshot() or {}).get("eldorado", {}) if self.vault else {}
            host = str(el.get("imap_host") or "").strip()
            imap_email = str(el.get("imap_email") or email_addr or "").strip()
            imap_pw = str(el.get("imap_password") or "").strip()
            if host and imap_email and imap_pw and self.browser is not None:
                from eldorado_browser import fetch_imap_verification_code
                res = fetch_imap_verification_code(host, imap_email, imap_pw)
                if isinstance(res, dict) and res.get("ok") and res.get("code"):
                    return res
        except Exception:
            pass
        return {"ok": False}

    def ensure_chesscom_email_verified(
        self,
        profile_id: str,
        base_dir: Optional[Path] = None,
        profile_rel_dir: str = "",
        profile_dir: Optional[Path] = None,
        eldorado_cfg: Optional[dict[str, Any]] = None,
        timeout_sec: float = 40.0,
        launch_if_needed: bool = True,
        headless: bool = True,
        verify_mail_api: bool = True,
        force_browser_check: bool = False,
        require_active_confirmation: bool = False,
        stop_event: Optional[threading.Event] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
        reader: Any = None,
        cdp_port: Optional[int] = None,
        skill_level: str = "",
        proxy_server: str = "",
    ) -> dict[str, Any]:
        """Verify Chess.com email for a managed profile using this manager's vault/reserve/browser."""
        return ensure_chesscom_email_verified(
            profile_id=profile_id,
            vault=self.vault,
            reserve=self.reserve,
            base_dir=base_dir,
            profile_rel_dir=profile_rel_dir,
            profile_dir=profile_dir,
            browser_automator=self.browser,
            eldorado_cfg=eldorado_cfg,
            timeout_sec=timeout_sec,
            launch_if_needed=launch_if_needed,
            headless=headless,
            verify_mail_api=verify_mail_api,
            force_browser_check=force_browser_check,
            require_active_confirmation=require_active_confirmation,
            stop_event=stop_event,
            log_fn=log_fn or self._log,
            reader=reader,
            cdp_port=cdp_port,
            skill_level=skill_level,
            proxy_server=proxy_server,
        )

    def _finalize_created_account(
        self,
        *,
        base_dir: Path,
        entry_id: int,
        profile_id: str,
        profile_rel_dir: str,
        email: str,
        chess_password: str,
        username: str,
        confirmed_entry: Optional[dict[str, Any]],
        active_reader: Any = None,
        stop_event: Optional[threading.Event] = None,
        on_step_fn: Optional[Callable[[str, dict[str, Any]], None]] = None,
        defer_email_verify: bool = False,
    ) -> dict[str, Any]:
        """Finalize created account, running Chess.com email verification either inline or deferred in background."""
        ver_res: dict[str, Any] = {"ok": False, "verified": False, "deferred": bool(defer_email_verify)}
        if not defer_email_verify:
            if on_step_fn:
                on_step_fn("verifying_chess_email", {
                    "entry_id": entry_id,
                    "profile_id": profile_id,
                    "username": username,
                    "chess_password": chess_password,
                    "email": email,
                })
            self._log(f"Vérification automatique de l'e-mail Chess.com ({email})...", "info")
            try:
                ver_res = self.ensure_chesscom_email_verified(
                    profile_id=profile_id,
                    base_dir=base_dir,
                    profile_rel_dir=profile_rel_dir,
                    timeout_sec=35.0,
                    launch_if_needed=False,
                    verify_mail_api=True,
                    force_browser_check=True,
                    require_active_confirmation=True,
                    stop_event=stop_event,
                    reader=active_reader,
                )
            except Exception as exc:
                ver_res = {"ok": False, "verified": False, "error": str(exc)}
                if self.vault is not None and profile_id:
                    try:
                        self.vault.save_account(profile_id, {"chess_email_verified": False})
                    except Exception:
                        pass

            if ver_res.get("ok") and ver_res.get("verified"):
                self._log(f"E-mail Chess.com vérifié automatiquement pour @{username}.", "ok")
                if on_step_fn:
                    on_step_fn("chess_email_verified", {
                        "entry_id": entry_id,
                        "profile_id": profile_id,
                        "username": username,
                        "chess_password": chess_password,
                        "email": email,
                        "already_verified": bool(ver_res.get("already_verified")),
                        "method": str(ver_res.get("method") or ""),
                    })
            else:
                err_detail = str(ver_res.get("error") or "en attente")
                self._log(
                    f"Compte @{username} créé, mais vérif e-mail Chess.com différée ({err_detail}) — sera re-vérifié avant mise en vente.",
                    "warn",
                )
        else:
            if self.vault is not None and profile_id:
                try:
                    self.vault.save_account(profile_id, {"chess_email_verified": False, "chess_email_verify_proof": ""})
                except Exception:
                    pass
            self._log(f"Compte @{username} créé — passage au suivant et activation e-mail en arrière-plan.", "info")

        if on_step_fn:
            on_step_fn("created", {
                "entry_id": entry_id,
                "profile_id": profile_id,
                "username": username,
                "chess_password": chess_password,
                "entry": confirmed_entry,
                "chess_email_verified": bool(ver_res.get("verified")),
                "deferred_verify": bool(defer_email_verify),
            })
        return {
            "ok": True,
            "status": "created",
            "username": username,
            "entry": confirmed_entry,
            "email_verification": ver_res,
            "deferred_verify": bool(defer_email_verify),
        }

    def drive_registration_until_done(
        self,
        base_dir: Path,
        entry_id: int,
        profile_id: str,
        profile_rel_dir: str,
        email: str,
        chess_password: str,
        initial_username: str = "",
        timeout_sec: float = 240.0,
        stop_event: Optional[threading.Event] = None,
        on_step_fn: Optional[Callable[[str, dict[str, Any]], None]] = None,
        background_finalize: bool = False,
        skill_level: str = "tournament",
    ) -> dict[str, Any]:
        """Auto-fill Chess.com onboarding steps & watch until user finishes verification and logs in."""
        target_dir = (base_dir / profile_rel_dir).resolve()
        cand_username = initial_username or generate_available_chess_username()
        tried_usernames: set[str] = {cand_username.lower()}
        deadline = time.monotonic() + max(20.0, timeout_sec)
        notified_captcha = False
        cloudflare_clicks = 0
        notified_verify = False
        opened_webmail_fallback = False
        last_code_try = 0.0
        last_step_ts = 0.0

        # Anti-loop + early onboarding persistence state across reloads
        last_submit_ts_by_step: dict[str, float] = {}
        submitted_counts: dict[str, int] = {}
        reached_username_submit = False
        backtrack_cycles = 0
        loop_paused = False
        checked_pub_after_loop = False
        login_redirect_attempted = False
        confirmed_early = False
        confirmed_username = ""
        confirmed_entry: Optional[dict[str, Any]] = None
        onboarding_started_at = 0.0
        prev_reg_step = ""
        skill_submitted = False

        reader: Optional[ChessComReader] = None
        reader_connected = False
        try:
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    return {"ok": False, "status": "cancelled"}
                if not reader_connected or reader is None:
                    port = _find_cdp_port_owning_dir(target_dir)
                    if not port:
                        time.sleep(0.35)
                        continue
                    reader = ChessComReader()
                    try:
                        if not reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                            reader.close()
                            reader = None
                            time.sleep(0.45)
                            continue
                        reader_connected = True
                    except Exception:
                        try:
                            reader.close()
                        except Exception:
                            pass
                        reader = None
                        reader_connected = False
                        time.sleep(0.45)
                        continue

                try:
                    now_m = time.monotonic()
                    # Short 0.35s cross-step settle; JS canSubmitStep prevents double-clicks on the same step
                    recent_submit = any((now_m - ts) < 0.35 for ts in last_submit_ts_by_step.values())
                    allow_submit = (not loop_paused) and (not recent_submit)
                    res = reader.evaluate_js(
                        build_register_step_js(
                            email=email,
                            password=chess_password,
                            username=cand_username,
                            allow_submit=allow_submit,
                            allow_login_fill=login_redirect_attempted,
                            skill_level=skill_level,
                        ),
                        timeout=3.0,
                    )
                except Exception:
                    res = None
                    try:
                        reader.close()
                    except Exception:
                        pass
                    reader = None
                    reader_connected = False

                stage = ""
                issue = ""
                if isinstance(res, dict):
                    stage = str(res.get("stage") or "")
                    reg_step = str(res.get("regStep") or "")
                    txt = str(res.get("txt") or "")
                    submitted_step = str(res.get("submittedStep") or "")
                    now_m = time.monotonic()

                    if reg_step and reg_step != prev_reg_step:
                        prev_reg_step = reg_step
                        if loop_paused:
                            loop_paused = False

                    if submitted_step:
                        last_submit_ts_by_step[submitted_step] = now_m
                        submitted_counts[submitted_step] = submitted_counts.get(submitted_step, 0) + 1
                        if submitted_step == "username":
                            reached_username_submit = True
                        elif submitted_step == "skill":
                            skill_submitted = True

                    if (reg_step in ("skill", "onboarding") or (reg_step == "splash" and not reached_username_submit)) and loop_paused:
                        # Registration splash (pre-username) / onboarding should keep auto-advancing cleanly
                        loop_paused = False

                    # Early capture on /onboarding or /welcome as soon as Chrome reports authenticated username
                    detected_u = str(res.get("username") or "").strip()
                    if not is_valid_chess_username(detected_u):
                        detected_u = ""
                    if detected_u and (stage == "logged_in" or res.get("accountCreated")):
                        dup_owner = ""
                        try:
                            v_accs = (self.vault.snapshot() or {}).get("accounts") or {}
                            for other_pid, other_rec in v_accs.items():
                                if str(other_pid) == str(profile_id) or not isinstance(other_rec, dict):
                                    continue
                                if str(other_rec.get("username") or "").strip().lower() == detected_u.lower():
                                    dup_owner = str(other_pid)
                                    break
                        except Exception:
                            dup_owner = ""
                        if dup_owner:
                            self._log(f"Session @{detected_u} déjà liée à {dup_owner} — ignorée sur {profile_id}.", "warn")
                            detected_u = ""
                    if detected_u and (stage == "logged_in" or res.get("accountCreated")):
                        try:
                            reader.persist_session_cookies(allow_phpsessid_only=True)
                        except Exception:
                            pass
                        if not confirmed_early or confirmed_username.lower() != detected_u.lower():
                            confirmed_entry = self.confirm_created(
                                entry_id=entry_id,
                                profile_id=profile_id,
                                chess_username=detected_u,
                                chess_password=chess_password,
                            )
                            confirmed_early = True
                            confirmed_username = detected_u
                            if stage != "logged_in" and on_step_fn:
                                on_step_fn("account_detected", {
                                    "entry_id": entry_id,
                                    "profile_id": profile_id,
                                    "username": detected_u,
                                    "chess_password": chess_password,
                                    "entry": confirmed_entry,
                                })
                            if onboarding_started_at <= 0.0:
                                onboarding_started_at = now_m

                    if stage == "username_taken":
                        tried_usernames.add(cand_username.lower())
                        cand_username = generate_available_chess_username(exclude=tried_usernames)
                        tried_usernames.add(cand_username.lower())
                        reached_username_submit = False
                        checked_pub_after_loop = False
                        backtrack_cycles = 0
                        loop_paused = False
                        self._log(f"Pseudo déjà pris, essai avec {cand_username}...", "info")
                        if on_step_fn:
                            on_step_fn("username_retry", {"username": cand_username, "chess_password": chess_password})
                        reader.close()
                        reader = None
                        reader_connected = False
                        time.sleep(0.45)
                        continue

                    if stage == "logged_in" and detected_u:
                        return self._finalize_created_account(
                            base_dir=base_dir,
                            entry_id=entry_id,
                            profile_id=profile_id,
                            profile_rel_dir=profile_rel_dir,
                            email=email,
                            chess_password=chess_password,
                            username=detected_u,
                            confirmed_entry=confirmed_entry,
                            active_reader=reader,
                            stop_event=stop_event,
                            on_step_fn=on_step_fn,
                            defer_email_verify=background_finalize,
                        )

                    # In background_finalize mode, hand off as soon as skill is picked or after short settle (~3.5s)
                    if background_finalize:
                        onb_timeout = 1.2 if skill_submitted else (4.0 if reg_step == "skill" else 3.5)
                    else:
                        onb_timeout = 22.0 if reg_step == "skill" else 8.0
                    if confirmed_early and confirmed_username and onboarding_started_at > 0 and (now_m - onboarding_started_at) >= onb_timeout:
                        return self._finalize_created_account(
                            base_dir=base_dir,
                            entry_id=entry_id,
                            profile_id=profile_id,
                            profile_rel_dir=profile_rel_dir,
                            email=email,
                            chess_password=chess_password,
                            username=confirmed_username,
                            confirmed_entry=confirmed_entry,
                            active_reader=reader,
                            stop_event=stop_event,
                            on_step_fn=on_step_fn,
                            defer_email_verify=background_finalize,
                        )

                    def _abort_failed_issue(reason_code: str) -> dict[str, Any]:
                        nonlocal reader
                        if reader is not None:
                            try:
                                reader.close()
                            except Exception:
                                pass
                            reader = None
                        try:
                            abort_port = _find_cdp_port_owning_dir(target_dir)
                            if abort_port:
                                close_cdp_browser(f"http://127.0.0.1:{abort_port}")
                        except Exception:
                            pass
                        is_transient_defer = reason_code in ("register_error", "network_timeout")
                        if is_transient_defer:
                            self.defer_attempt_retry(entry_id, reason_code, delay_minutes=10)
                        else:
                            self.mark_attempt_failed(entry_id, reason_code)
                        if on_step_fn:
                            on_step_fn("failed", {
                                "entry_id": entry_id,
                                "reason": reason_code,
                                "deferred": is_transient_defer,
                                "email": email,
                                "username": cand_username,
                                "chess_password": chess_password,
                            })
                        return {"ok": False, "status": "deferred" if is_transient_defer else "failed", "reason": reason_code, "deferred": is_transient_defer}

                    issue = classify_registration_page_issue(txt)
                    if issue == "email_already_used":
                        if reached_username_submit:
                            if not checked_pub_after_loop:
                                checked_pub_after_loop = True
                            if _check_chesscom_username_exists(cand_username) is True and not login_redirect_attempted:
                                login_redirect_attempted = True
                                self._log(
                                    f"E-mail déjà créé sur cette tentative (@{cand_username}) — ouverture /login...",
                                    "info",
                                )
                                try:
                                    reader.evaluate_js("window.location.href = 'https://www.chess.com/login';", timeout=2.5)
                                except Exception:
                                    pass
                                reader.close()
                                reader = None
                                reader_connected = False
                                time.sleep(0.7)
                                continue
                        return _abort_failed_issue(issue)

                    if issue in ("invalid_password", "register_error"):
                        self._log(
                            f"Erreur d'inscription Chess.com pour {email} ({issue}) — e-mail mis de côté et passage au suivant.",
                            "warn",
                        )
                        return _abort_failed_issue(issue)

                    # Detect bounce-back to /register splash or email+password after username was already submitted
                    if reached_username_submit and reg_step in ("splash", "email_pw") and stage != "captcha_required" and not login_redirect_attempted:
                        if not checked_pub_after_loop:
                            checked_pub_after_loop = True
                            if _check_chesscom_username_exists(cand_username) is True:
                                login_redirect_attempted = True
                                self._log(
                                    f"Compte @{cand_username} confirmé côté Chess.com après rechargement — connexion automatique...",
                                    "info",
                                )
                                try:
                                    reader.evaluate_js("window.location.href = 'https://www.chess.com/login';", timeout=2.5)
                                except Exception:
                                    pass
                                reader.close()
                                reader = None
                                reader_connected = False
                                time.sleep(0.7)
                                continue
                        backtrack_cycles += 1

                    if (
                        not reached_username_submit
                        and reg_step not in ("skill", "onboarding")
                        and submitted_counts.get("email_pw", 0) >= 3
                    ):
                        self._log(
                            f"Étape e-mail/mot de passe bloquée 3× pour {email} — e-mail mis de côté et passage au suivant.",
                            "warn",
                        )
                        return _abort_failed_issue("register_error")

                    if not loop_paused and reg_step not in ("skill", "onboarding") and (
                        reached_username_submit and backtrack_cycles >= 1 and not login_redirect_attempted
                    ):
                        loop_paused = True
                        self._log(
                            f"Boucle /register détectée pour {email} — clic auto mis en pause (termine manuellement ou clique Couper).",
                            "warn",
                        )
                        if on_step_fn:
                            on_step_fn("loop_paused", {
                                "entry_id": entry_id,
                                "email": email,
                                "username": cand_username,
                                "chess_password": chess_password,
                            })

                    if stage == "cloudflare_checkbox":
                        click_x = res.get("clickX")
                        click_y = res.get("clickY")
                        if (
                            isinstance(click_x, (int, float))
                            and isinstance(click_y, (int, float))
                            and cloudflare_clicks < 4
                            and hasattr(reader, "human_cdp_click")
                        ):
                            try:
                                reader.human_cdp_click((float(click_x), float(click_y)), jitter_px=1, speed_mult=0.7)
                                cloudflare_clicks += 1
                                self._log("Case Cloudflare détectée — clic dans le petit carré.", "info")
                                if on_step_fn:
                                    on_step_fn("advancing", {
                                        "entry_id": entry_id,
                                        "acted": ["cloudflare_checkbox"],
                                        "username": cand_username,
                                        "chess_password": chess_password,
                                    })
                            except Exception:
                                pass
                            time.sleep(0.8)
                            continue
                        stage = "captcha_required"
                    if stage == "captcha_required" or (issue == "captcha_required" and stage != "cloudflare_checkbox"):
                        if not notified_captcha:
                            notified_captcha = True
                            reader.bring_to_front()
                            self._log("Vérification humaine requise sur Chrome — termine-la pour finaliser le compte.", "warn")
                            if on_step_fn:
                                on_step_fn("captcha_required", {"entry_id": entry_id, "email": email, "username": cand_username, "chess_password": chess_password})
                    elif issue == "email_verify_required":
                        if not notified_verify:
                            notified_verify = True
                            self._log("Confirmation e-mail demandée par Chess.com — recherche automatique du code...", "info")
                            if on_step_fn:
                                on_step_fn("email_verify_required", {"entry_id": entry_id, "email": email, "username": cand_username, "chess_password": chess_password})
                        if (time.monotonic() - last_code_try) > 3.0:
                            last_code_try = time.monotonic()
                            code_res = self._try_auto_fetch_verification_code(email)
                            code_val = str(code_res.get("code") or "").strip()
                            link_val = str(code_res.get("link") or "").strip()
                            if code_val:
                                code_json = json.dumps(code_val)
                                reader.evaluate_js(
                                    f"""(() => {{
                                      const val = {code_json};
                                      const inp = document.querySelector('input[autocomplete="one-time-code"], input[name*="code" i], input[placeholder*="code" i]');
                                      if (inp) {{
                                        inp.focus();
                                        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                                        if (desc && desc.set) desc.set.call(inp, val);
                                        else inp.value = val;
                                        inp.dispatchEvent(new Event('input', {{bubbles: true}}));
                                        inp.dispatchEvent(new Event('change', {{bubbles: true}}));
                                        inp.dispatchEvent(new Event('blur', {{bubbles: true}}));
                                        for (const b of document.querySelectorAll('button[type="submit"], button')) {{
                                          if (b.disabled) continue;
                                          const bt = (b.innerText || '').trim().toLowerCase();
                                          if (bt.includes('verify') || bt.includes('confirm') || bt.includes('continue') || bt.includes('submit') || bt.includes('valider') || bt.includes('continuer')) {{
                                            b.click();
                                            break;
                                          }}
                                        }}
                                        return true;
                                      }}
                                      return false;
                                    }})()""",
                                    timeout=2.5,
                                )
                                self._log(f"Code de confirmation e-mail détecté et saisi : {code_val}", "ok")
                                if on_step_fn:
                                    on_step_fn("email_code_found", {"entry_id": entry_id, "email": email, "code": code_val, "username": cand_username, "chess_password": chess_password})
                            elif link_val and link_val.startswith("https://"):
                                reader.evaluate_js(f"window.location.href = {json.dumps(link_val)};", timeout=2.5)
                                self._log("Lien de confirmation Chess.com ouvert automatiquement.", "ok")
                            elif not opened_webmail_fallback and self.browser is not None:
                                opened_webmail_fallback = True
                                try:
                                    res_entry = self.reserve.get_entry(int(entry_id))
                                    if res_entry and not res_entry.get("auth_token") and hasattr(self.browser, "open_webmail_helper"):
                                        self.browser.open_webmail_helper(
                                            email=email,
                                            password=str(res_entry.get("email_password") or ""),
                                            mail_provider=str(res_entry.get("mail_provider") or ""),
                                            target_monitor="left",
                                        )
                                except Exception:
                                    pass
                    elif res.get("acted") and (time.monotonic() - last_step_ts) > 1.2:
                        last_step_ts = time.monotonic()
                        if on_step_fn:
                            on_step_fn("advancing", {"entry_id": entry_id, "acted": res.get("acted"), "username": cand_username, "chess_password": chess_password})

                waiting_external = loop_paused or stage == "captcha_required" or issue in ("captcha_required", "email_verify_required")
                time.sleep(0.55 if waiting_external else 0.28)
        finally:
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass

        # Final recovery before timing out: if onboarding already detected a username or browser is now logged in, confirm it!
        if confirmed_early and confirmed_username:
            rec_reader = None
            try:
                port = _find_cdp_port_owning_dir(target_dir)
                if port:
                    cand_r = ChessComReader()
                    if cand_r.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                        rec_reader = cand_r
                    else:
                        cand_r.close()
                return self._finalize_created_account(
                    base_dir=base_dir,
                    entry_id=entry_id,
                    profile_id=profile_id,
                    profile_rel_dir=profile_rel_dir,
                    email=email,
                    chess_password=chess_password,
                    username=confirmed_username,
                    confirmed_entry=confirmed_entry,
                    active_reader=rec_reader,
                    stop_event=stop_event,
                    on_step_fn=on_step_fn,
                    defer_email_verify=background_finalize,
                )
            finally:
                if rec_reader is not None:
                    try:
                        rec_reader.close()
                    except Exception:
                        pass

        try:
            port = _find_cdp_port_owning_dir(target_dir)
            if port:
                final_reader = ChessComReader()
                if final_reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                    try:
                        u_final = final_reader.read_logged_in_username()
                        if isinstance(u_final, str) and u_final.strip():
                            final_user = u_final.strip()
                            try:
                                final_reader.persist_session_cookies(allow_phpsessid_only=True)
                            except Exception:
                                pass
                            updated = self.confirm_created(
                                entry_id=entry_id,
                                profile_id=profile_id,
                                chess_username=final_user,
                                chess_password=chess_password,
                            )
                            return self._finalize_created_account(
                                base_dir=base_dir,
                                entry_id=entry_id,
                                profile_id=profile_id,
                                profile_rel_dir=profile_rel_dir,
                                email=email,
                                chess_password=chess_password,
                                username=final_user,
                                confirmed_entry=updated,
                                active_reader=final_reader,
                                stop_event=stop_event,
                                on_step_fn=on_step_fn,
                                defer_email_verify=background_finalize,
                            )
                    finally:
                        final_reader.close()
        except Exception:
            pass

        # Avoid leaving orphan in_progress locks after registration timeout
        self.mark_attempt_failed(entry_id, "registration_timeout")
        self._log("Temps d'attente dépassé sur /register — entrée passée en échec (anti-doublon).", "warn")
        if on_step_fn:
            on_step_fn("timeout", {"entry_id": entry_id, "email": email, "reason": "registration_timeout"})
        return {"ok": False, "status": "timeout", "reason": "registration_timeout"}
