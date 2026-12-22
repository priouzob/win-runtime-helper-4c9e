# Chess Assistant Pro - account_creator.py
"""Modular Chess.com account creation runner bound to EmailReserveStore & SellerVault."""
from __future__ import annotations

import logging
import json
import secrets
import string
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from board_reader import ChessComReader, _find_cdp_port_owning_dir
from email_reserve import (
    QUEUE_BANNED,
    STATUS_CREATED,
    STATUS_DELIVERED,
    EmailReserveStore,
    infer_mail_provider_url,
    normalize_email,
)
from mail_providers import get_provider_spec, resolve_mail_provider_info


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class AccountCreationConfig:
    cooldown_sec: float = 5.0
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
        return f"{clean_pre}{suffix}"
    adj = secrets.choice(_ADJ)
    noun = secrets.choice(_NOUN)
    num = secrets.randbelow(899) + 100
    return f"{adj}{noun}{num}"[:18]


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
) -> str:
    """Build safe JS for Chess.com onboarding /register inputs without touching any anti-bot widgets."""
    payload = json.dumps({
        "email": email.strip(),
        "password": password,
        "username": username.strip(),
        "allowSubmit": bool(allow_submit),
        "allowLoginFill": bool(allow_login_fill),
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

      // Never interact with CAPTCHA / Cloudflare Turnstile / human verification challenges
      const isFullPageChallenge = (
        low.includes('vérification de sécurité en cours') ||
        low.includes('checking if the site connection is secure') ||
        low.includes('performing security verification') ||
        low.includes('checking your browser') ||
        low.includes('bloqué dans une boucle') ||
        low.includes('stuck in a loop') ||
        !!document.querySelector('#challenge-stage, #challenge-form, #challenge-running')
      );
      let hasCaptcha = (
        isFullPageChallenge ||
        low.includes('verify you are human') ||
        low.includes('vérifiez que vous êtes humain') ||
        low.includes('vérifier que vous êtes humain')
      );
      if (!hasCaptcha) {{
        for (const el of document.querySelectorAll('iframe[src*="captcha" i], iframe[src*="turnstile" i], iframe[src*="challenges.cloudflare" i], iframe[src*="arkose" i], iframe[src*="hcaptcha" i], .g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey]')) {{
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
            const bt = (b.innerText || '').trim().toLowerCase();
            if (bt === 'i accept' || bt === 'accept all' || bt === 'tout accepter' || bt === 'accept' || bt === 'agree') {{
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
          if (userInp && setVal(userInp, c.username)) acted.push('username');
        }}
      }}

      const usernameTaken = !!(
        userInp && isVis(userInp) && (
          low.includes('username is already taken') ||
          low.includes('username already') ||
          low.includes('ce pseudo est déjà pris') ||
          low.includes("nom d'utilisateur déjà pris") ||
          low.includes('already taken')
        )
      ) || (
        low.includes('username is already taken') ||
        low.includes('ce pseudo est déjà pris') ||
        low.includes("nom d'utilisateur déjà pris")
      );
      if (usernameTaken) {{
        return {{ stage: 'username_taken', regStep, href, acted, accountCreated, username: detectedUser, txt: txt.slice(0, 1200) }};
      }}

      if (hasCaptcha) {{
        return {{ stage: 'captcha_required', regStep, href, acted, accountCreated, username: detectedUser, txt: txt.slice(0, 1200) }};
      }}

      // Skill level onboarding buttons if present (prioritize Tournoi / 1500-1600 ELO)
      const isSkillScreen = !isOnLogin && (
        low.includes('what is your chess skill')
        || low.includes('what is your chess experience')
        || low.includes('quel est votre niveau')
        || low.includes('quel niveau avez')
        || low.includes('skill level')
        || (!emailInp && !pwInp && !userInp && (
          ((low.includes('tournoi') || low.includes('tournament')) && (low.includes('débutant') || low.includes('beginner') || low.includes('intermédiaire') || low.includes('intermediate')))
        ))
      );
      if (isSkillScreen && regStep === 'splash') {{
        regStep = 'skill';
      }}

      if (!c.allowSubmit) {{
        return {{ stage: 'pending', regStep, href, acted, submittedStep: '', isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
      }}

      // JS-side per-step debounce guard against hammering Continue every 1.3s while Chess.com responds
      const guard = (window.__caStepGuard = window.__caStepGuard || {{}});
      const stepKey = regStep + '|' + (emailInp ? (emailInp.value || '') : '') + '|' + (userInp ? (userInp.value || '') : '');
      const nowMs = Date.now();
      const canSubmitStep = (k) => !guard[k] || (nowMs - guard[k]) >= 5500;
      const markSubmitted = (k, sName) => {{ guard[k] = nowMs; submittedStep = sName; }};

      if (isSkillScreen) {{
        const candidates = Array.from(document.querySelectorAll(
          'button, [role="button"], [role="radio"], label, [data-cy*="skill" i], [class*="skill" i], [class*="level" i], [class*="option" i], [class*="choice" i], div[tabindex]'
        )).filter(el => isVis(el));
        const pickSkill = (terms) => {{
          const matches = [];
          for (const el of candidates) {{
            const t = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim().toLowerCase();
            if (!t || t.length > 60) continue;
            if (terms.some(term => t.includes(term))) {{
              matches.push({{ el, len: t.length }});
            }}
          }}
          if (!matches.length) return false;
          matches.sort((a, b) => a.len - b.len);
          const targetEl = matches[0].el;
          const alreadySelected = (
            targetEl.getAttribute('aria-checked') === 'true'
            || targetEl.getAttribute('aria-selected') === 'true'
            || targetEl.getAttribute('aria-pressed') === 'true'
            || /(?:^|\\s)(is-selected|selected|is-active|checked)(?:\\s|$)/i.test(String(targetEl.className || ''))
          );
          if (!alreadySelected) {{
            targetEl.click();
            acted.push('skill');
          }} else {{
            acted.push('skill-ready');
          }}
          return true;
        }};
        if (!pickSkill(['tournoi', 'tournament', '1500', '1600'])) {{
          pickSkill(['avancé', 'advanced', 'expert']);
        }}
      }}

      // Initial social splash screen: click "Sign up with Email" / "Continue with Email"
      if (!isOnLogin && !isSkillScreen && (!emailInp || !isVis(emailInp)) && (!pwInp || !isVis(pwInp)) && (!userInp || !isVis(userInp))) {{
        if (canSubmitStep(stepKey)) {{
          for (const el of document.querySelectorAll('button, a, [role="button"]')) {{
            if (!isVis(el) || isBtnLoading(el)) continue;
            const bt = (el.innerText || '').trim().toLowerCase();
            if (
              bt.includes('with email') ||
              bt.includes('avec un e-mail') ||
              bt.includes("avec l'e-mail") ||
              bt.includes('avec e-mail') ||
              bt.includes('avec votre adresse') ||
              bt.includes('par e-mail') ||
              bt.includes('use email')
            ) {{
              el.click();
              markSubmitted(stepKey, 'splash');
              acted.push('open_email_form');
              return {{ stage: 'pending', regStep: 'splash', href, acted, submittedStep, isLoading, accountCreated, username: detectedUser, txt: txt.slice(0, 1500) }};
            }}
          }}
        }}
      }}

      // Post-signup onboarding skip / trial-decline / coach-continue buttons
      if (isOnOnboarding && canSubmitStep(stepKey)) {{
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

      // Advance Continue / Sign Up / Login button only if inputs are filled, NOT loading, and off cooldown
      const canContinue = (
        (emailInp && isVis(emailInp) && (emailInp.value || '').includes('@'))
        || (pwInp && isVis(pwInp) && (pwInp.value || '').length >= 6)
        || (userInp && isVis(userInp) && (userInp.value || '').length >= 4)
        || acted.includes('skill')
        || acted.includes('skill-ready')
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
        "compte existe déjà",
    )):
        return "email_already_used"
    if any(k in txt for k in (
        "captcha",
        "verify you are human",
        "vérifiez que vous êtes humain",
        "vérifier que vous êtes humain",
        "vérification de sécurité en cours",
        "checking if the site connection is secure",
        "performing security verification",
        "bloqué dans une boucle",
        "stuck in a loop",
        "turnstile",
        "hcaptcha",
        "recaptcha",
    )):
        return "captcha_required"
    if any(k in txt for k in ("password is too weak", "invalid password", "mot de passe invalide", "must contain")):
        return "invalid_password"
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


def sync_vault_into_reserve(reserve: EmailReserveStore, vault: Any) -> int:
    """Ensure every account already saved in SellerVault is registered as consumed in SQLite."""
    inserted = 0
    try:
        accs = (vault.snapshot() or {}).get("accounts", {})
    except Exception:
        accs = {}
    for pid, rec in accs.items():
        if not isinstance(rec, dict):
            continue
        em = str(rec.get("chess_email") or "").strip()
        if not normalize_email(em):
            em = str(rec.get("chess_login") or "").strip()
        if not normalize_email(em):
            continue
        st_raw = str(rec.get("status") or "ready").lower()
        target_status = STATUS_DELIVERED if st_raw == "sold" else STATUS_CREATED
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

    def _verify_entry_token(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Check whether an entry's OAuth2 token can access its mailbox before using it."""
        tok = str(entry.get("auth_token") or "").strip()
        if not tok:
            return {"ok": True, "skipped": True}
        prov = str(entry.get("mail_provider") or "").strip().lower()
        em = str(entry.get("email") or "").strip()
        if not prov:
            prov = resolve_mail_provider_info(email=em)["provider"]
        if prov != "outlook":
            return {"ok": True, "skipped": True}
        try:
            from eldorado_browser import verify_outlook_oauth_token
            return verify_outlook_oauth_token(
                email_addr=em,
                refresh_token=tok,
                client_id=str(entry.get("uuid_or_client_id") or "").strip(),
            )
        except Exception as exc:
            return {"ok": False, "blocked": False, "error": str(exc)}

    def verify_available_tokens(self, limit: int = 0) -> dict[str, Any]:
        """Pre-check available Outlook OAuth2 tokens and quarantine blocked/invalid ones as failed."""
        avail = self.reserve.list_entries(status="available")
        checked = 0
        valid_count = 0
        blocked_items: list[dict[str, Any]] = []
        network_errors = 0
        for item in avail:
            if limit > 0 and checked >= limit:
                break
            if not str(item.get("auth_token") or "").strip():
                continue
            checked += 1
            res = self._verify_entry_token(item)
            if res.get("ok"):
                valid_count += 1
            elif res.get("blocked"):
                err = str(res.get("error") or "token_invalide_ou_bloque")
                self.reserve.mark_failed(int(item["id"]), f"mail_token_blocked: {err}")
                blocked_items.append({"id": int(item["id"]), "email": item["email"], "error": err})
                self._log(f"E-mail #{item['id']} ({item['email']}) mis de côté (token bloqué : {err})", "warn")
            else:
                network_errors += 1
        return {
            "ok": True,
            "checked": checked,
            "valid": valid_count,
            "blocked": len(blocked_items),
            "blocked_items": blocked_items,
            "network_errors": network_errors,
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
    ) -> dict[str, Any]:
        """Atomically claim an unused email, bind email_password into SellerVault, and open Chess.com /register."""
        sync_vault_into_reserve(self.reserve, self.vault)
        waited = self._respect_cooldown()
        should_verify = open_browser if verify_token is None else bool(verify_token)
        skipped_blocked: list[dict[str, Any]] = []
        entry: Optional[dict[str, Any]] = None

        while True:
            if email_or_id is not None and str(email_or_id).strip() != "":
                cand = self.reserve.reserve_specific(email_or_id, profile_id=profile_id)
            else:
                cand = self.reserve.reserve_next(profile_id=profile_id)

            if not cand:
                if skipped_blocked:
                    msg = f"Tous les e-mails restants testés ({len(skipped_blocked)}) ont un token bloqué/invalide et ont été mis de côté."
                else:
                    msg = "Aucun e-mail disponible dans la réserve."
                self._log(msg, "warn")
                return {"ok": False, "error": msg, "skipped_blocked": skipped_blocked}

            if should_verify and str(cand.get("auth_token") or "").strip():
                vres = self._verify_entry_token(cand)
                if not vres.get("ok"):
                    if vres.get("blocked"):
                        err = str(vres.get("error") or "token_invalide_ou_bloque")
                        self.reserve.mark_failed(int(cand["id"]), f"mail_token_blocked: {err}")
                        skipped_blocked.append({"id": int(cand["id"]), "email": cand["email"], "error": err})
                        self._log(
                            f"Token bloqué sur #{cand['id']} ({cand['email']}) — mis de côté et passage au suivant ({err})",
                            "warn",
                        )
                        if email_or_id is not None and str(email_or_id).strip() != "":
                            return {
                                "ok": False,
                                "entry": cand,
                                "error": f"Token mail bloqué/invalide ({err})",
                                "skipped_blocked": skipped_blocked,
                            }
                        continue
                    err = str(vres.get("error") or "verification_outlook_impossible")
                    released = self.reserve.release_unstarted(int(cand["id"])) or cand
                    self._log(
                        f"Vérification Outlook API échouée sur #{cand['id']} ({cand['email']}) : {err} — réservation annulée avant utilisation.",
                        "warn",
                    )
                    return {
                        "ok": False,
                        "entry": released,
                        "error": f"Vérification mail API impossible ({err})",
                        "skipped_blocked": skipped_blocked,
                    }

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
                    "mail_provider_url": prov_url,
                    "email_provider_url": prov_url,
                    "additional_info": extra_info,
                    "original_email": "Yes",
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
        if entry and entry.get("email") and entry.get("email_password") and self.browser is not None:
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
    ) -> dict[str, Any]:
        """Auto-fill Chess.com onboarding steps & watch until user finishes verification and logs in."""
        target_dir = (base_dir / profile_rel_dir).resolve()
        cand_username = initial_username or generate_chess_username()
        deadline = time.monotonic() + max(20.0, timeout_sec)
        notified_captcha = False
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

        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return {"ok": False, "status": "cancelled"}
            port = _find_cdp_port_owning_dir(target_dir)
            if not port:
                time.sleep(1.0)
                continue

            reader = ChessComReader()
            try:
                if not reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                    time.sleep(1.0)
                    continue
                now_m = time.monotonic()
                recent_submit = any((now_m - ts) < 5.5 for ts in last_submit_ts_by_step.values())
                allow_submit = (not loop_paused) and (not recent_submit)
                res = reader.evaluate_js(
                    build_register_step_js(
                        email=email,
                        password=chess_password,
                        username=cand_username,
                        allow_submit=allow_submit,
                        allow_login_fill=login_redirect_attempted,
                    ),
                    timeout=3.0,
                )
            except Exception:
                res = None

            if isinstance(res, dict):
                stage = str(res.get("stage") or "")
                reg_step = str(res.get("regStep") or "")
                txt = str(res.get("txt") or "")
                submitted_step = str(res.get("submittedStep") or "")
                now_m = time.monotonic()

                if submitted_step:
                    last_submit_ts_by_step[submitted_step] = now_m
                    submitted_counts[submitted_step] = submitted_counts.get(submitted_step, 0) + 1
                    if submitted_step == "username":
                        reached_username_submit = True

                # Early capture on /onboarding or /welcome as soon as Chrome reports authenticated username
                detected_u = str(res.get("username") or "").strip()
                if not is_valid_chess_username(detected_u):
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
                    if reached_username_submit and not checked_pub_after_loop:
                        checked_pub_after_loop = True
                        if _check_chesscom_username_exists(cand_username) is True and not login_redirect_attempted:
                            login_redirect_attempted = True
                            self._log(
                                f"Compte @{cand_username} détecté déjà créé — redirection vers connexion Chess.com...",
                                "info",
                            )
                            try:
                                reader.evaluate_js("window.location.href = 'https://www.chess.com/login';", timeout=2.5)
                            except Exception:
                                pass
                            reader.close()
                            time.sleep(1.5)
                            continue
                    cand_username = generate_chess_username()
                    self._log(f"Pseudo déjà pris, essai avec {cand_username}...", "info")
                    if on_step_fn:
                        on_step_fn("username_retry", {"username": cand_username, "chess_password": chess_password})
                    reader.close()
                    time.sleep(1.0)
                    continue

                if stage == "logged_in" and detected_u:
                    reader.close()
                    if on_step_fn:
                        on_step_fn("created", {
                            "entry_id": entry_id,
                            "profile_id": profile_id,
                            "username": detected_u,
                            "chess_password": chess_password,
                            "entry": confirmed_entry,
                        })
                    return {"ok": True, "status": "created", "username": detected_u, "entry": confirmed_entry}

                # If already created on /onboarding and user has stayed >25s on onboarding screens, finish cleanly
                if confirmed_early and confirmed_username and onboarding_started_at > 0 and (now_m - onboarding_started_at) >= 25.0:
                    reader.close()
                    if on_step_fn:
                        on_step_fn("created", {
                            "entry_id": entry_id,
                            "profile_id": profile_id,
                            "username": confirmed_username,
                            "chess_password": chess_password,
                            "entry": confirmed_entry,
                        })
                    return {"ok": True, "status": "created", "username": confirmed_username, "entry": confirmed_entry}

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
                            time.sleep(1.5)
                            continue
                    reader.close()
                    self.mark_attempt_failed(entry_id, issue)
                    if on_step_fn:
                        on_step_fn("failed", {"entry_id": entry_id, "reason": issue, "email": email, "username": cand_username, "chess_password": chess_password})
                    return {"ok": False, "status": "failed", "reason": issue}

                if issue == "invalid_password":
                    reader.close()
                    self.mark_attempt_failed(entry_id, issue)
                    if on_step_fn:
                        on_step_fn("failed", {"entry_id": entry_id, "reason": issue, "email": email, "username": cand_username, "chess_password": chess_password})
                    return {"ok": False, "status": "failed", "reason": issue}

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
                            time.sleep(1.5)
                            continue
                    backtrack_cycles += 1

                if not loop_paused and (
                    (reached_username_submit and backtrack_cycles >= 1 and not login_redirect_attempted)
                    or submitted_counts.get("email_pw", 0) >= 2
                    or submitted_counts.get("splash", 0) >= 3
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

                if stage == "captcha_required" or issue == "captcha_required":
                    if not notified_captcha:
                        notified_captcha = True
                        self._log("Vérification humaine requise sur Chrome — termine-la pour finaliser le compte.", "warn")
                        if on_step_fn:
                            on_step_fn("captcha_required", {"entry_id": entry_id, "email": email, "username": cand_username, "chess_password": chess_password})
                elif issue == "email_verify_required":
                    if not notified_verify:
                        notified_verify = True
                        self._log("Confirmation e-mail demandée par Chess.com — recherche automatique du code...", "info")
                        if on_step_fn:
                            on_step_fn("email_verify_required", {"entry_id": entry_id, "email": email, "username": cand_username, "chess_password": chess_password})
                    if (time.monotonic() - last_code_try) > 5.0:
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
                                    )
                            except Exception:
                                pass
                elif res.get("acted") and (time.monotonic() - last_step_ts) > 2.5:
                    last_step_ts = time.monotonic()
                    if on_step_fn:
                        on_step_fn("advancing", {"entry_id": entry_id, "acted": res.get("acted"), "username": cand_username, "chess_password": chess_password})
            reader.close()
            time.sleep(1.3)

        # Final recovery before timing out: if onboarding already detected a username or browser is now logged in, confirm it!
        if confirmed_early and confirmed_username:
            if on_step_fn:
                on_step_fn("created", {
                    "entry_id": entry_id,
                    "profile_id": profile_id,
                    "username": confirmed_username,
                    "chess_password": chess_password,
                    "entry": confirmed_entry,
                })
            return {"ok": True, "status": "created", "username": confirmed_username, "entry": confirmed_entry}

        try:
            port = _find_cdp_port_owning_dir(target_dir)
            if port:
                final_reader = ChessComReader()
                if final_reader.connect(f"http://127.0.0.1:{port}", prefer_chess_tab=True):
                    u_final = final_reader.read_logged_in_username()
                    if isinstance(u_final, str) and u_final.strip():
                        final_user = u_final.strip()
                        try:
                            final_reader.persist_session_cookies(allow_phpsessid_only=True)
                        except Exception:
                            pass
                        final_reader.close()
                        updated = self.confirm_created(
                            entry_id=entry_id,
                            profile_id=profile_id,
                            chess_username=final_user,
                            chess_password=chess_password,
                        )
                        if on_step_fn:
                            on_step_fn("created", {
                                "entry_id": entry_id,
                                "profile_id": profile_id,
                                "username": final_user,
                                "chess_password": chess_password,
                                "entry": updated,
                            })
                        return {"ok": True, "status": "created", "username": final_user, "entry": updated}
                    final_reader.close()
        except Exception:
            pass

        # Avoid leaving orphan in_progress locks after registration timeout
        self.mark_attempt_failed(entry_id, "registration_timeout")
        self._log("Temps d'attente dépassé sur /register — entrée passée en échec (anti-doublon).", "warn")
        if on_step_fn:
            on_step_fn("timeout", {"entry_id": entry_id, "email": email, "reason": "registration_timeout"})
        return {"ok": False, "status": "timeout", "reason": "registration_timeout"}
