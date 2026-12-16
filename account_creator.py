# Chess Assistant Pro - account_creator.py
"""Modular Chess.com account creation runner bound to EmailReserveStore & SellerVault."""
from __future__ import annotations

import logging
import secrets
import string
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from board_reader import ChessComReader, _find_cdp_port_owning_dir
from email_reserve import (
    STATUS_CREATED,
    STATUS_DELIVERED,
    EmailReserveStore,
    infer_mail_provider_url,
    normalize_email,
)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class AccountCreationConfig:
    cooldown_sec: float = 5.0
    reuse_email_password: bool = False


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
    if any(k in txt for k in ("already taken", "already in use", "already registered", "déjà utilisé", "déjà pris")):
        return "email_already_used"
    if any(k in txt for k in ("captcha", "verify you are human", "vérifiez que vous êtes humain", "turnstile", "hcaptcha", "recaptcha")):
        return "captcha_required"
    if any(k in txt for k in ("password is too weak", "invalid password", "mot de passe invalide", "must contain")):
        return "invalid_password"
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

    def reserve_and_prepare(
        self,
        profile_id: str,
        profile_rel_dir: str = "",
        username: str = "",
        reuse_email_password: Optional[bool] = None,
        email_or_id: Optional[int | str] = None,
        open_browser: bool = True,
    ) -> dict[str, Any]:
        """Atomically claim an unused email, bind email_password into SellerVault, and open Chess.com /register."""
        sync_vault_into_reserve(self.reserve, self.vault)
        waited = self._respect_cooldown()

        if email_or_id is not None and str(email_or_id).strip() != "":
            entry = self.reserve.reserve_specific(email_or_id, profile_id=profile_id)
        else:
            entry = self.reserve.reserve_next(profile_id=profile_id)

        if not entry:
            msg = "Aucun e-mail disponible dans la réserve."
            self._log(msg, "warn")
            return {"ok": False, "error": msg}

        use_same = self.config.reuse_email_password if reuse_email_password is None else bool(reuse_email_password)
        chess_pw = str(entry["email_password"]) if use_same else generate_strong_chess_password()
        prov_url = str(entry.get("mail_provider_url") or infer_mail_provider_url(entry["email"]))

        # Persist linkage immediately on SellerVault so email_password can never be lost
        if profile_id:
            self.vault.save_account(
                profile_id,
                {
                    "reserve_id": int(entry["id"]),
                    "chess_login": entry["email"],
                    "chess_email": entry["email"],
                    "chess_password": chess_pw,
                    "mail_password": entry["email_password"],
                    "mail_provider_url": prov_url,
                    "additional_info": prov_url,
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
                  const userEl = document.querySelector('[data-username], .user-username-component');
                  const uname = userEl ? (userEl.getAttribute('data-username') || userEl.textContent || '').trim() : '';
                  return { href, txt, uname };
                })()""",
                timeout=3.0,
            ) or {}
            href = str(info.get("href") or "")
            txt = str(info.get("txt") or "")
            uname = str(info.get("uname") or "").strip()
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
        existing = self.reserve.get_entry(int(entry_id))
        if not existing:
            return None
        vault_acc = self.vault.get_account(profile_id) if profile_id else {}
        final_pw = str(chess_password or vault_acc.get("chess_password") or existing.get("chess_password") or existing["email_password"])
        updated = self.reserve.mark_created(
            entry_id=int(entry_id),
            chess_username=chess_username,
            chess_password=final_pw,
            profile_id=profile_id,
        )
        if profile_id and updated:
            self.vault.save_account(
                profile_id,
                {
                    "reserve_id": int(updated["id"]),
                    "username": updated["chess_username"],
                    "chess_login": updated["email"],
                    "chess_email": updated["email"],
                    "chess_password": final_pw,
                    "mail_password": updated["email_password"],
                    "mail_provider_url": updated["mail_provider_url"],
                    "additional_info": updated["mail_provider_url"],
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
