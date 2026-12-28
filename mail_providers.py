# Chess Assistant Pro - mail_providers.py
"""Extensible multi-provider email registry, domain inference, and login/inbox helpers."""
from __future__ import annotations

import copy
import re
from typing import Any

MAIL_PROVIDERS: dict[str, dict[str, Any]] = {
    "outlook": {
        "id": "outlook",
        "label": "Outlook / Hotmail",
        "webmail_url": "https://outlook.live.com/",
        "login_url": "https://login.live.com/",
        "signup_url": "https://signup.live.com/",
        "imap_host": "outlook.office365.com",
        "domains": ("outlook.", "hotmail.", "live.", "msn."),
        "tab_hints": ("outlook.live.com", "outlook.office", "login.live.com", "live.com"),
        "default_domain": "outlook.com",
    },
    "proton": {
        "id": "proton",
        "label": "Proton Mail",
        "webmail_url": "https://mail.proton.me/",
        "login_url": "https://account.proton.me/mail",
        "signup_url": "https://account.proton.me/mail/signup?plan=free",
        "imap_host": "",
        "domains": ("proton.me", "protonmail.com", "protonmail.ch", "pm.me"),
        "tab_hints": ("proton.me", "mail.proton.me", "account.proton.me"),
        "default_domain": "proton.me",
    },
    "gmail": {
        "id": "gmail",
        "label": "Gmail",
        "webmail_url": "https://mail.google.com/",
        "login_url": "https://accounts.google.com/",
        "signup_url": "https://accounts.google.com/signup",
        "imap_host": "imap.gmail.com",
        "domains": ("gmail.com", "googlemail.com"),
        "tab_hints": ("mail.google.com", "accounts.google.com"),
        "default_domain": "gmail.com",
    },
    "yahoo": {
        "id": "yahoo",
        "label": "Yahoo Mail",
        "webmail_url": "https://mail.yahoo.com/",
        "login_url": "https://login.yahoo.com/",
        "signup_url": "https://login.yahoo.com/account/create",
        "imap_host": "imap.mail.yahoo.com",
        "domains": ("yahoo.", "ymail.com"),
        "tab_hints": ("mail.yahoo.com", "login.yahoo.com", "yahoo.com"),
        "default_domain": "yahoo.com",
    },
    "icloud": {
        "id": "icloud",
        "label": "iCloud Mail",
        "webmail_url": "https://www.icloud.com/mail",
        "login_url": "https://www.icloud.com/mail",
        "signup_url": "https://appleid.apple.com/account",
        "imap_host": "imap.mail.me.com",
        "domains": ("icloud.com", "me.com", "mac.com"),
        "tab_hints": ("icloud.com", "appleid.apple.com"),
        "default_domain": "icloud.com",
    },
    "gmx": {
        "id": "gmx",
        "label": "GMX Mail",
        "webmail_url": "https://www.gmx.com/",
        "login_url": "https://www.gmx.com/",
        "signup_url": "https://signup.gmx.com/",
        "imap_host": "imap.gmx.com",
        "domains": ("gmx.",),
        "tab_hints": ("gmx.com", "gmx.net", "gmx.fr", "gmx.de"),
        "default_domain": "gmx.com",
    },
    "firstmail": {
        "id": "firstmail",
        "label": "Firstmail",
        "webmail_url": "https://firstmail.ltd/webmail/",
        "login_url": "https://firstmail.ltd/webmail/",
        "signup_url": "https://firstmail.ltd/",
        "imap_host": "imap.firstmail.ltd",
        "domains": (
            "firstmail.ltd",
            "firstmailprime.com",
            "fmze.net",
            "otpzmail.com",
            "durovmail.com",
            "skytacoblitz.com",
            "flytellablitz.com",
            "fmailler.com",
            "fmaillerbox.com",
            "fmaillerbox.net",
            "firstmailler.com",
            "firstmailler.net",
        ),
        "tab_hints": ("firstmail.ltd",),
        "default_domain": "firstmail.ltd",
    },
}


def register_mail_provider(
    provider_id: str,
    label: str,
    webmail_url: str,
    domains: tuple[str, ...] | list[str],
    login_url: str = "",
    signup_url: str = "",
    imap_host: str = "",
    tab_hints: tuple[str, ...] | list[str] = (),
    default_domain: str = "",
) -> None:
    """Register or extend a custom mail provider dynamically."""
    pid = re.sub(r"[^a-z0-9_-]", "", str(provider_id or "").strip().lower())
    if not pid:
        raise ValueError("provider_id requis")
    doms = (domains,) if isinstance(domains, str) else tuple(domains)
    hints = (tab_hints,) if isinstance(tab_hints, str) else tuple(tab_hints)
    MAIL_PROVIDERS[pid] = {
        "id": pid,
        "label": label or pid.title(),
        "webmail_url": webmail_url,
        "login_url": login_url or webmail_url,
        "signup_url": signup_url or webmail_url,
        "imap_host": imap_host,
        "domains": tuple(d.lower() for d in doms if d),
        "tab_hints": tuple(h.lower() for h in (hints or doms) if h),
        "default_domain": default_domain or (doms[0].rstrip(".") if doms else f"{pid}.com"),
    }


def list_mail_providers() -> list[dict[str, Any]]:
    return [copy.deepcopy(v) for v in MAIL_PROVIDERS.values()]


def get_known_provider_urls() -> set[str]:
    urls: set[str] = set()
    for p in MAIL_PROVIDERS.values():
        for k in ("webmail_url", "login_url"):
            u = str(p.get(k) or "").strip().rstrip("/").lower()
            if u:
                urls.add(u)
    return urls


def infer_mail_provider(email: str, explicit_provider: str = "") -> str:
    """Infer canonical provider ID from email address or explicit override."""
    exp = str(explicit_provider or "").strip().lower()
    if exp and exp != "auto" and exp in MAIL_PROVIDERS:
        return exp
    em = (email or "").strip().lower()
    if "@" not in em:
        return ""
    dom = em.split("@", 1)[1].strip()
    if not dom:
        return ""
    for pid, spec in MAIL_PROVIDERS.items():
        for pat in spec.get("domains", ()):
            if pat.endswith("."):
                if dom.startswith(pat) or f".{pat}" in dom:
                    return pid
            else:
                if dom == pat or dom.endswith(f".{pat}"):
                    return pid
    return "custom"


def infer_mail_provider_url(email: str, explicit_provider: str = "") -> str:
    """Return canonical webmail URL matching email domain or explicit provider."""
    pid = infer_mail_provider(email, explicit_provider=explicit_provider)
    if pid in MAIL_PROVIDERS:
        return str(MAIL_PROVIDERS[pid]["webmail_url"])
    em = (email or "").strip().lower()
    if "@" in em:
        dom = em.split("@", 1)[1].strip()
        if dom:
            return f"https://{dom}/"
    return ""


def get_provider_spec(provider_id: str, email: str = "") -> dict[str, Any]:
    """Return provider metadata dict resolved from provider_id or email address."""
    pid = infer_mail_provider(email, explicit_provider=provider_id)
    if pid in MAIL_PROVIDERS:
        return copy.deepcopy(MAIL_PROVIDERS[pid])
    dom = email.split("@", 1)[1].strip() if "@" in (email or "") else ""
    base_url = f"https://{dom}/" if dom else ""
    return {
        "id": pid or "custom",
        "label": dom or "Webmail",
        "webmail_url": base_url,
        "login_url": base_url,
        "signup_url": base_url,
        "imap_host": f"imap.{dom}" if dom else "",
        "domains": (dom,) if dom else (),
        "tab_hints": (dom,) if dom else (),
        "default_domain": dom,
    }


def resolve_mail_provider_info(
    email: str = "",
    stored_provider: str = "",
    stored_url: str = "",
    default_provider: str = "outlook",
) -> dict[str, str]:
    """
    Resolve `(mail_provider, mail_provider_url, label, login_url, signup_url, imap_host)`.
    Automatically heals stale mismatched provider defaults (e.g. saved `mail.proton.me` on an `@outlook.com` address).
    """
    inferred_from_email = infer_mail_provider(email)
    clean_url = str(stored_url or "").strip()
    clean_prov = str(stored_provider or "").strip().lower()
    if not clean_prov and "firstmail.ltd" in clean_url.lower():
        clean_prov = "firstmail"

    if inferred_from_email and inferred_from_email in MAIL_PROVIDERS:
        spec = MAIL_PROVIDERS[inferred_from_email]
        known_urls = get_known_provider_urls()
        dom_urls = {f"https://{d}".lower() for d in spec.get("domains", ()) if "." in d} | {f"http://{d}".lower() for d in spec.get("domains", ()) if "." in d}
        url_norm = clean_url.rstrip("/").lower()
        # Only keep a stored URL if it wasn't another provider's hardcoded default or raw domain fallback
        use_url = clean_url if (clean_url and url_norm not in dom_urls and (url_norm not in known_urls or url_norm == spec["webmail_url"].rstrip("/").lower())) else spec["webmail_url"]
        return {
            "provider": inferred_from_email,
            "provider_url": use_url,
            "mail_provider": inferred_from_email,
            "mail_provider_url": use_url,
            "label": spec["label"],
            "login_url": spec["login_url"],
            "signup_url": spec["signup_url"],
            "imap_host": spec["imap_host"],
        }

    if clean_prov and clean_prov in MAIL_PROVIDERS:
        spec = MAIL_PROVIDERS[clean_prov]
        final_url = clean_url or spec["webmail_url"]
        return {
            "provider": clean_prov,
            "provider_url": final_url,
            "mail_provider": clean_prov,
            "mail_provider_url": final_url,
            "label": spec["label"],
            "login_url": spec["login_url"],
            "signup_url": spec["signup_url"],
            "imap_host": spec["imap_host"],
        }

    if email and "@" in email:
        spec = get_provider_spec("", email)
        final_url = clean_url or spec["webmail_url"]
        return {
            "provider": "custom",
            "provider_url": final_url,
            "mail_provider": "custom",
            "mail_provider_url": final_url,
            "label": spec["label"],
            "login_url": clean_url or spec["login_url"],
            "signup_url": clean_url or spec["signup_url"],
            "imap_host": spec["imap_host"],
        }

    fallback_pid = str(default_provider or "outlook").strip().lower()
    if fallback_pid not in MAIL_PROVIDERS:
        fallback_pid = "outlook"
    spec = MAIL_PROVIDERS[fallback_pid]
    final_url = clean_url or spec["webmail_url"]
    return {
        "provider": fallback_pid,
        "provider_url": final_url,
        "mail_provider": fallback_pid,
        "mail_provider_url": final_url,
        "label": spec["label"],
        "login_url": spec["login_url"],
        "signup_url": spec["signup_url"],
        "imap_host": spec["imap_host"],
    }
