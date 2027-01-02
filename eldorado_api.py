# Chess Assistant Pro - eldorado_api.py
"""Eldorado.gg Seller API OAuth 2.0 client, encrypted SellerVault, offer drafts & order sync."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from config import BASE_DIR
from crypto_store import is_protected, protect_secret, unprotect_secret
from email_reserve import EmailReserveStore, infer_mail_provider_url
from mail_providers import resolve_mail_provider_info

ELDORADO_TOKEN_URL = "https://www.eldorado.gg/api/authentication/seller/token"
ELDORADO_BASE_URL = "https://www.eldorado.gg"
ELDORADO_SELL_URL = "https://www.eldorado.gg/sell/offer/Account/547"
ELDORADO_SELLER_API_URL = "https://www.eldorado.gg/dashboard/seller-api"
ELDORADO_SWAGGER_URL = "https://www.eldorado.gg/swagger/seller/index.html"
DEFAULT_OFFER_LOGO = BASE_DIR / "assets" / "offer_logo.jpg"
CUSTOM_OFFER_LOGO_STEM = "custom_offer_logo"


def resolve_offer_logo_path(base_dir: Path = BASE_DIR) -> Path:
    """Return per-collaborator custom local logo if present, else the default `assets/offer_logo.jpg`."""
    root = Path(base_dir)
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        cand = root / "assets" / f"{CUSTOM_OFFER_LOGO_STEM}{ext}"
        if cand.is_file():
            return cand
    local_def = root / "assets" / "offer_logo.jpg"
    return local_def if local_def.is_file() else DEFAULT_OFFER_LOGO


MARKET_ELO_BRACKETS: tuple[dict[str, Any], ...] = (
    {"key": "2000", "min_elo": 2000, "max_elo": 2099, "label": "2000–2099", "default_price": 1.98, "default_quota": 10},
    {"key": "2100", "min_elo": 2100, "max_elo": 2199, "label": "2100–2199", "default_price": 2.48, "default_quota": 10},
    {"key": "2200", "min_elo": 2200, "max_elo": 2299, "label": "2200–2299", "default_price": 2.98, "default_quota": 10},
    {"key": "2300", "min_elo": 2300, "max_elo": 2399, "label": "2300–2399", "default_price": 3.98, "default_quota": 10},
    {"key": "2400", "min_elo": 2400, "max_elo": 9999, "label": "2400+", "default_price": 7.98, "default_quota": 10},
)
MARKET_STOCK_BRACKETS: tuple[dict[str, Any], ...] = (
    {"key": "fresh_800", "label": "Fresh 800", "default_price": 0.05, "min_elo": 800, "max_elo": 1199},
    {"key": "fresh_1500", "label": "Fresh 1500", "default_price": 0.10, "min_elo": 1500, "max_elo": 1999},
    {"key": "1200", "label": "1200+", "default_price": 0.08, "min_elo": 0, "max_elo": 1299},
    {"key": "1300", "label": "1300+", "default_price": 0.08, "min_elo": 1300, "max_elo": 1599},
)
OPENING_LOSS_PRICE: float = 0.08
KNOWN_AUTO_BRACKET_PRICES: frozenset[float] = frozenset({0.05, 0.08, 0.10, 0.98, 1.28, 1.98, 2.48, 2.98, 3.98, 5.98, 7.98, 19.99})


def opening_loss_bundle_tier(elo: int) -> int:
    """Map an opening-loss Blitz rating to its consolidated Eldorado bundle tier (1200 or 1300)."""
    try:
        r = int(elo or 0)
    except Exception:
        r = 0
    return 1200 if 0 < r < 1300 else 1300


def classify_market_stock_bracket(rec: Optional[dict[str, Any]], elo: int) -> str:
    """Classify a sub-2000 account into a stock tile: fresh_800, fresh_1500, 1200, 1300, or ''."""
    rec = rec if isinstance(rec, dict) else {}
    title_l = str(rec.get("title") or "").strip().lower()
    try:
        init_elo = int(rec.get("initial_elo") or rec.get("fresh_elo") or 0)
    except Exception:
        init_elo = 0
    try:
        rating = int(elo or 0)
    except Exception:
        rating = 0
    try:
        price = float(rec.get("price") or 0)
    except Exception:
        price = 0.0

    if "800 elo fresh" in title_l or "fresh 800" in title_l:
        return "fresh_800"
    if "1500 elo fresh" in title_l or "fresh 1500" in title_l:
        return "fresh_1500"

    is_fresh_flag = bool(rec.get("fresh_account") or rec.get("fresh_bundle") or rec.get("unplayed_fresh"))
    if is_fresh_flag and not bool(rec.get("allow_sub_2000_sell")):
        if init_elo == 1500 or (init_elo <= 0 and rating >= 1200):
            return "fresh_1500"
        return "fresh_800"
    if abs(price - 0.05) < 0.001:
        return "fresh_800"
    if abs(price - 0.10) < 0.001:
        return "fresh_1500"

    if "1200+" in title_l:
        return "1200"
    if "1300+" in title_l and (rating <= 0 or rating < 2000):
        return "1300"

    is_opening_loss = bool(rec.get("opening_loss_bundle")) or (
        bool(rec.get("allow_sub_2000_sell")) and (rating <= 0 or rating < 1600)
    )
    if is_opening_loss or abs(price - 0.08) < 0.001:
        return "1200" if opening_loss_bundle_tier(rating or init_elo) == 1200 else "1300"

    if 0 < rating < 1300:
        return "1200"
    if 1300 <= rating < 1600:
        return "1300"
    return ""


DEFAULT_MARKET_QUOTAS: dict[str, int] = {
    b["key"]: int(b["default_quota"]) for b in MARKET_ELO_BRACKETS
}


def normalize_market_quotas(raw: Any) -> dict[str, int]:
    """Normalize per-bracket ELO quotas to safe bounds (0..200) for all 5 market brackets."""
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, int] = {}
    for b in MARKET_ELO_BRACKETS:
        key = b["key"]
        val = src.get(key, src.get(int(key), b["default_quota"]))
        try:
            n = int(val)
        except Exception:
            n = int(b["default_quota"])
        out[key] = max(0, min(200, n))
    return out


def elo_to_bracket_key(elo: int) -> str:
    """Map an ELO rating to its market bracket key ('2000'..'2400'), or '' if below 2000."""
    try:
        r = int(elo or 0)
    except Exception:
        return ""
    if r < 2000:
        return ""
    for b in MARKET_ELO_BRACKETS:
        if int(b["min_elo"]) <= r <= int(b["max_elo"]):
            return str(b["key"])
    return "2400"


def is_listed_or_sold_on_eldorado(rec: Optional[dict[str, Any]]) -> bool:
    """Return True when an account belongs to Eldorado or refund reserve (unavailable for G2G)."""
    if not isinstance(rec, dict):
        return False
    st = str(rec.get("status") or "ready").strip().lower()
    return st in ("listed", "sold", "refund_reserve", "refund_delivered")


def is_listed_or_sold_on_g2g(rec: Optional[dict[str, Any]]) -> bool:
    """Return True when an account is already listed or sold on G2G (unavailable for Eldorado)."""
    if not isinstance(rec, dict):
        return False
    gst = str(rec.get("g2g_status") or "ready").strip().lower()
    return gst in ("listed", "sold")


def get_marketplace_lock_reason(rec: Optional[dict[str, Any]], target_market: str = "eldorado") -> str:
    """Return a clear French explanation if target_market cannot list this account, else empty string."""
    if not isinstance(rec, dict):
        return ""
    if rec.get("banned"):
        return "Compte marqué banni — mise en vente bloquée."
    st = str(rec.get("status") or "ready").strip().lower()
    gst = str(rec.get("g2g_status") or "ready").strip().lower()
    if st in ("refund_reserve", "refund_delivered"):
        return "Compte verrouillé en réserve refund — mise en vente bloquée."
    tgt = str(target_market or "eldorado").strip().lower()
    if tgt == "eldorado":
        if gst == "sold":
            return "Compte déjà Vendu sur G2G — publication Eldorado bloquée (exclusivité)."
        if gst == "listed":
            return "Compte déjà En vente sur G2G — publication Eldorado bloquée pour éviter une double vente."
    elif tgt == "g2g":
        if st == "sold":
            return "Compte déjà Vendu sur Eldorado — publication G2G bloquée (exclusivité)."
        if st == "listed":
            return "Compte déjà En vente sur Eldorado — publication G2G bloquée pour éviter une double vente."
    return ""


def sanitize_g2g_description(text: str) -> str:
    """Remove URLs, contacts, emojis, and Chess.com dots for G2G's strict validator."""
    cleaned_lines: list[str] = []
    for ln in str(text or "").splitlines():
        s = re.sub(r"https?://\S+|www\.\S+", "", ln, flags=re.IGNORECASE)
        # G2G strips "Chess.com" (treats ".com" as a domain/URL); normalize to "Chesscom"
        s = re.sub(r"\bchess\.com\b", "Chesscom", s, flags=re.IGNORECASE)
        # G2G's Vue/Quasar textarea rejects 4-byte emojis and pictographs
        s = re.sub(r"[\U00010000-\U0010FFFF\u2600-\u27BF\uFE00-\uFE0F\u200D]+", "", s)
        s = s.replace("•", "-").replace("–", "-").replace("—", "-").strip()
        if s or (cleaned_lines and cleaned_lines[-1] != ""):
            cleaned_lines.append(s)
    joined = "\n".join(cleaned_lines).strip()
    return re.sub(r"\n{3,}", "\n\n", joined)[:2000]

_VAULT_ELDORADO_SECRETS = ("client_secret", "access_token", "imap_password")
_VAULT_ACCOUNT_SECRETS = ("chess_password", "mail_password", "auth_token")

_LEGACY_V1_TITLE = "Chess.com Account | {best_elo} {best_mode} ELO | Full Access (Email + Password)"
_LEGACY_V2_TITLE = "♞ {best_mode} {elo_floor}+"
_LEGACY_V3_TITLE = "♟️✨Chess Account ✨Blitz {blitz_elo} • Bullet {bullet_elo} • Rapid {rapid_elo} - Instant Delivery⚡"
_LEGACY_V4_TITLE = "♟️✨Chess Account ✨Blitz {blitz_elo} • Bullet {bullet_elo} • Rapid 2000+ - Instant Delivery⚡"
DEFAULT_OFFER_TITLE_TEMPLATE = "Chess.com {elo_floor}+ {best_mode} Account · Full Email Access"
_LEGACY_DEFAULT_TITLES = (_LEGACY_V1_TITLE, _LEGACY_V2_TITLE, _LEGACY_V3_TITLE, _LEGACY_V4_TITLE)
_LEGACY_V1_DESC = (
    "Chess.com account ready to play:\n"
    "- Username: {username}\n"
    "- Ratings: {ratings_line}\n"
    "- Clean account, full email & Chess.com access included\n"
    "- Instant automatic delivery after payment"
)


def _requests_lib():
    mod = sys.modules.get("eldorado_seller")
    if mod is not None and getattr(mod, "requests", requests) is not requests:
        return mod.requests
    return requests


def _infer_mail_provider_url(email: str) -> str:
    return infer_mail_provider_url(email)


def _default_vault() -> dict[str, Any]:
    return {
        "eldorado": {
            "client_id": "",
            "client_secret": "",
            "access_token": "",
            "token_expires_at": 0.0,
            "currency": "USD",
            "default_price": 19.99,
            "delivery_time": "Instant",
            "auto_publish": False,
            "title_template": DEFAULT_OFFER_TITLE_TEMPLATE,
            "desc_template": "",
            "swagger_endpoints": {},
            "swagger_synced_at": "",
            "cached_offer_image": None,
            "imap_host": "imap.gmail.com",
            "imap_email": "",
            "imap_password": "",
            "default_mail_provider": "outlook",
            "orders_synced_at": "",
            "market_quotas": dict(DEFAULT_MARKET_QUOTAS),
            "fresh_bundle_offers": {},
            "opening_loss_bundle_offers": {},
        },
        "g2g": {
            "auto_delivery": True,
            "requires_2fa": True,
            "default_price": 19.99,
            "currency": "USD",
            "title_template": DEFAULT_OFFER_TITLE_TEMPLATE,
            "desc_template": "",
            "media_title": "Chesscom Account",
            "media_url": "",
            "tier_offers": {},
        },
        "accounts": {},
    }


class SellerVault:
    """Thread-safe local JSON vault with Windows DPAPI protection for secrets at rest."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (BASE_DIR / "seller_vault.json")
        self._lock = threading.Lock()
        self._data: dict[str, Any] = _default_vault()
        self._file_mtime_ns: int = 0
        self.load()

    def _current_file_mtime_ns(self) -> int:
        try:
            st = self.path.stat()
            return int(getattr(st, "st_mtime_ns", 0) or int(st.st_mtime * 1_000_000_000))
        except OSError:
            return 0

    def _load_locked(self) -> dict[str, Any]:
        base = _default_vault()
        migrated = False
        file_mtime = self._current_file_mtime_ns()
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if isinstance(raw.get("eldorado"), dict):
                        el_raw = dict(raw["eldorado"])
                        for k in _VAULT_ELDORADO_SECRETS:
                            val = str(el_raw.get(k) or "")
                            if val and not is_protected(val):
                                migrated = True
                            if val:
                                el_raw[k] = unprotect_secret(val)
                        base["eldorado"].update(el_raw)
                    if isinstance(raw.get("g2g"), dict):
                        base["g2g"].update(dict(raw["g2g"]))
                    if isinstance(raw.get("accounts"), dict):
                        accs_dec: dict[str, Any] = {}
                        for pid, rec in raw["accounts"].items():
                            if not isinstance(rec, dict):
                                continue
                            r_dec = dict(rec)
                            for k in _VAULT_ACCOUNT_SECRETS:
                                val = str(r_dec.get(k) or "")
                                if val and not is_protected(val):
                                    migrated = True
                                if val:
                                    r_dec[k] = unprotect_secret(val)
                            accs_dec[str(pid)] = r_dec
                        base["accounts"] = accs_dec
            except Exception:
                logging.warning("seller_vault.json illisible lors du rechargement — conservation des données en mémoire")
                if self._file_mtime_ns > 0:
                    return copy.deepcopy(self._data)
        if base["eldorado"].get("title_template") in _LEGACY_DEFAULT_TITLES:
            base["eldorado"]["title_template"] = DEFAULT_OFFER_TITLE_TEMPLATE
        if base["eldorado"].get("desc_template") == _LEGACY_V1_DESC:
            base["eldorado"]["desc_template"] = ""
        base["eldorado"]["market_quotas"] = normalize_market_quotas(base["eldorado"].get("market_quotas"))
        self._data = base
        self._file_mtime_ns = file_mtime
        if migrated and self.path.is_file():
            try:
                self._save_locked()
            except Exception:
                pass
        return copy.deepcopy(self._data)

    def _sync_from_disk_if_newer_locked(self) -> bool:
        cur_ns = self._current_file_mtime_ns()
        if cur_ns > 0 and cur_ns != self._file_mtime_ns:
            self._load_locked()
            return True
        return False

    def sync_if_changed(self) -> bool:
        """Reload vault from disk if updated externally; return True if reloaded."""
        with self._lock:
            return self._sync_from_disk_if_newer_locked()

    def load(self) -> dict[str, Any]:
        with self._lock:
            return self._load_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        disk_payload = copy.deepcopy(self._data)
        el_disk = disk_payload.setdefault("eldorado", {})
        for k in _VAULT_ELDORADO_SECRETS:
            if el_disk.get(k):
                el_disk[k] = protect_secret(str(el_disk[k]))
        for rec in disk_payload.setdefault("accounts", {}).values():
            if not isinstance(rec, dict):
                continue
            for k in _VAULT_ACCOUNT_SECRETS:
                if rec.get(k):
                    rec[k] = protect_secret(str(rec[k]))
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(disk_payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)
        self._file_mtime_ns = self._current_file_mtime_ns()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            return copy.deepcopy(self._data)

    def update_eldorado(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            el = self._data.setdefault("eldorado", {})
            for key in (
                "client_id",
                "client_secret",
                "access_token",
                "token_expires_at",
                "currency",
                "default_price",
                "delivery_time",
                "auto_publish",
                "title_template",
                "desc_template",
                "swagger_endpoints",
                "swagger_synced_at",
                "cached_offer_image",
                "imap_host",
                "imap_email",
                "imap_password",
                "default_mail_provider",
                "orders_synced_at",
                "market_quotas",
                "fresh_bundle_offers",
                "opening_loss_bundle_offers",
            ):
                if key in patch:
                    if key == "market_quotas":
                        el[key] = normalize_market_quotas(patch[key])
                    else:
                        el[key] = patch[key]
            self._save_locked()
            return copy.deepcopy(el)

    def update_g2g(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            g2g = self._data.setdefault("g2g", dict(_default_vault()["g2g"]))
            for key in (
                "auto_delivery",
                "requires_2fa",
                "default_price",
                "currency",
                "title_template",
                "desc_template",
                "media_title",
                "media_url",
                "tier_offers",
                "csv_headers",
            ):
                if key in patch:
                    g2g[key] = patch[key]
            self._save_locked()
            return copy.deepcopy(g2g)

    def get_account(self, profile_id: str, username: str = "") -> dict[str, Any]:
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            accs = self._data.setdefault("accounts", {})
            rec = accs.get(profile_id)
            if not isinstance(rec, dict) and username:
                u_low = username.strip().lower()
                for cand in accs.values():
                    if isinstance(cand, dict) and str(cand.get("username") or "").strip().lower() == u_low:
                        rec = cand
                        break
            return dict(rec) if isinstance(rec, dict) else {}

    def save_account(self, profile_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            accs = self._data.setdefault("accounts", {})
            cur = dict(accs.get(profile_id) or {})
            for key in (
                "username",
                "chess_login",
                "chess_email",
                "chess_password",
                "mail_password",
                "auth_token",
                "uuid_or_client_id",
                "mail_provider",
                "mail_provider_url",
                "email_provider_url",
                "additional_info",
                "original_email",
                "price",
                "title",
                "description",
                "manual_price_lock",
                "manual_title_lock",
                "manual_desc_lock",
                "blitz_elo",
                "bullet_elo",
                "rapid_elo",
                "blitz_games",
                "bullet_games",
                "rapid_games",
                "ranks_verified_at",
                "delivery_type",
                "delivery_time",
                "status",
                "banned",
                "banned_at",
                "banned_reason",
                "notes",
                "reserve_id",
                "offer_id",
                "created_at",
                "sold_at",
                "eldorado_sent_at",
                "eldorado_order_id",
                "elo_tier",
                "refund_note",
                "refund_reserved_at",
                "refund_delivered_at",
                "fresh_account",
                "initial_elo",
                "fresh_bundle",
                "opening_loss_bundle",
                "account_detail_id",
                "allow_sub_2000_sell",
                "last_listing_url",
                "last_listed_at",
                "chess_email_verified",
                "chess_email_verified_at",
                "chess_email_verify_proof",
                "mail_web_login_verified",
                "g2g_status",
                "g2g_reserved",
                "g2g_reserved_at",
                "g2g_force_dest",
                "g2g_tier",
                "g2g_price",
                "g2g_title",
                "g2g_description",
                "g2g_offer_id",
                "g2g_listing_url",
                "g2g_listed_at",
                "g2g_sold_at",
                "g2g_order_id",
                "g2g_delivery_payload",
            ):
                if key in payload:
                    cur[key] = payload[key]
            # Auto-heal stale Proton default when saving an Outlook/Gmail/etc email
            em_for_prov = str(cur.get("chess_email") or cur.get("chess_login") or "").strip()
            default_prov = str((self._data.get("eldorado") or {}).get("default_mail_provider") or "outlook")
            if em_for_prov or cur.get("mail_provider") or cur.get("mail_provider_url"):
                resolved = resolve_mail_provider_info(
                    email=em_for_prov,
                    stored_provider=str(cur.get("mail_provider") or ""),
                    stored_url=str(cur.get("mail_provider_url") or cur.get("email_provider_url") or ""),
                    default_provider=default_prov,
                )
                cur["mail_provider"] = resolved["provider"]
                cur["mail_provider_url"] = resolved["provider_url"]
                cur["email_provider_url"] = resolved["provider_url"]
                old_info = str(cur.get("additional_info") or "").strip()
                if not old_info or ("proton.me" in old_info.lower() and resolved["provider"] != "proton"):
                    cur["additional_info"] = resolved["provider_url"]
            cur["updated_at"] = datetime.now().isoformat(timespec="seconds")
            accs[profile_id] = cur
            self._save_locked()
            return dict(cur)

    def set_account_banned(self, profile_id: str, banned: bool = True, reason: str = "manual_ban") -> dict[str, Any]:
        """Explicitly mark or unmark an account as banned in SellerVault."""
        now = datetime.now().isoformat(timespec="seconds")
        patch: dict[str, Any] = {
            "banned": bool(banned),
            "banned_at": now if banned else "",
            "banned_reason": str(reason or "manual_ban").strip() if banned else "",
        }
        return self.save_account(profile_id, patch)

    def delete_profile(self, profile_id: str) -> None:
        """Remove an unsold profile record or archive a sold record when the Chrome folder is deleted."""
        pid = str(profile_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._sync_from_disk_if_newer_locked()
            accs = self._data.setdefault("accounts", {})
            rec = accs.pop(pid, None)
            if isinstance(rec, dict) and str(rec.get("status") or "").lower() == "sold":
                arch_key = f"sold_archive_{pid}"
                accs[arch_key] = rec
            self._save_locked()


def _best_rating_summary(badge: Optional[dict]) -> tuple[int, str, str, list[dict]]:
    """Return (best_elo, best_mode_label, ratings_line, modes_list) from cached Chess.com account badge."""
    if not isinstance(badge, dict):
        return 0, "Blitz", "Non renseigné", []
    if badge.get("banned"):
        return 0, "BAN", "Compte restreint / banni", []
    modes = badge.get("modes") or []
    if not modes and isinstance(badge.get("ratings"), dict):
        ratings = badge["ratings"]
        synth: list[dict[str, Any]] = []
        for k, code, lbl in (("blitz", "B", "Blitz"), ("bullet", "Bu", "Bullet"), ("rapid", "R", "Rapide")):
            try:
                val = int(ratings.get(k) or 0)
            except Exception:
                val = 0
            if val > 0:
                synth.append({"code": code, "label": lbl, "rating": val})
        modes = synth
    if not modes:
        return 0, "Blitz", "Non classé", []
    best = max(modes, key=lambda m: int(m.get("rating") or 0))
    ratings_line = " | ".join(f"{m.get('label', m.get('code', ''))}: {m.get('rating')}" for m in modes)
    en_map = {"Rapide": "Rapid", "Blitz": "Blitz", "Bullet": "Bullet"}
    best_lbl = str(best.get("label") or best.get("code") or "Blitz")
    return int(best.get("rating") or 0), en_map.get(best_lbl, best_lbl), ratings_line, list(modes)


def suggest_price_for_elo(elo: int, fresh: bool = False, opening_loss: bool = False) -> float:
    """
    Market bracket ELO-based pricing:
      - Fresh accounts (`fresh=True`): 800 ELO = $0.05 · 1500 ELO = $0.10
      - Opening-loss accounts (`opening_loss=True`, < 1600 ELO): $0.08 (grouped into 1200+ / 1300+)
      - < 2000 ELO (sub-2000 standard): $0.98 (<1000) / $1.28 (<1600) up to $1.98
      - 2000–2099 ELO: 1.98$
      - 2100–2199 ELO: 2.48$
      - 2200–2299 ELO: 2.98$
      - 2300–2399 ELO: 3.98$
      - 2400+ ELO: 7.98$
    """
    try:
        r = int(elo or 0)
    except Exception:
        r = 0
    if fresh and r < 2000:
        if r <= 1000 and r > 0:
            return 0.05
        return 0.10
    if opening_loss and r < 1600:
        return OPENING_LOSS_PRICE
    if r <= 0:
        return 1.28
    if r < 1000:
        return 0.98
    if r < 1600:
        return 1.28
    if r < 2000:
        raw = max(1.28, 1.98 - (2000 - r) * 0.002)
        return round(min(1.98, round(raw * 20.0) / 20.0), 2)
    for b in MARKET_ELO_BRACKETS:
        if int(b["min_elo"]) <= r <= int(b["max_elo"]):
            return float(b["default_price"])
    return 7.98


def _resolve_account_elo_for_quota(
    pid: str,
    rec: dict[str, Any],
    badges: dict[str, Any],
    prof_username: str = "",
) -> int:
    """Resolve best known ELO for quota bucketing (Blitz/best badge rating, fallback to title ELO)."""
    uname = str(rec.get("username") or prof_username or "").strip().lower()
    b = badges.get(uname) or badges.get(pid.lower()) or {}
    if isinstance(b, dict):
        ratings = b.get("ratings") or {}
        if isinstance(ratings, dict):
            for k in ("blitz", "bullet", "rapid"):
                v = ratings.get(k)
                if isinstance(v, int) and v > 0:
                    return v
        best_elo, _, _, _ = _best_rating_summary(b)
        if best_elo > 0:
            return best_elo
    title = str(rec.get("title") or "")
    m = re.search(
        r"(?:(\d{3,4})\+?\s*(?:Blitz|Bullet|Rapid)|(?:Blitz|Bullet|Rapid)\s+(\d{3,4}))",
        title,
        re.IGNORECASE,
    )
    if m:
        try:
            return int(m.group(1) or m.group(2))
        except Exception:
            pass
    try:
        return int(rec.get("blitz_elo") or rec.get("best_elo") or 0)
    except Exception:
        return 0


def format_refund_delivery_block(item: dict[str, Any]) -> str:
    """Format full refund-account credentials and metadata cleanly for one-click clipboard copy."""
    email = str(item.get("chess_email") or item.get("email") or "").strip()
    login = str(item.get("chess_login") or email or "").strip()
    prov_url = str(item.get("mail_provider_url") or item.get("email_provider_url") or "").strip()
    add_info = str(item.get("additional_info") or prov_url or "").strip()
    tier = str(item.get("elo_tier") or elo_to_bracket_key(int(item.get("elo") or item.get("blitz_elo") or 0)) or "").strip()
    blitz_r = int(item.get("blitz_elo") or item.get("elo") or 0)
    bullet_r = int(item.get("bullet_elo") or 0)
    rapid_r = int(item.get("rapid_elo") or 0)
    elo_parts = [f"Blitz {blitz_r}" if blitz_r > 0 else ""]
    if bullet_r > 0:
        elo_parts.append(f"Bullet {bullet_r}")
    if rapid_r > 0:
        elo_parts.append(f"Rapide {rapid_r}")
    elo_summary = " | ".join(p for p in elo_parts if p) or "—"
    lines = [
        f"Chess.com Username: {item.get('username') or item.get('chess_username') or ''}",
        f"Chess.com Login: {login}",
        f"Chess.com Email: {email}",
        f"Chess.com Password: {item.get('chess_password') or ''}",
        f"Email Password: {item.get('mail_password') or item.get('email_password') or ''}",
        f"Email Provider: {item.get('mail_provider') or ''}",
        f"Email Provider URL: {prov_url}",
        f"ELO Tier / Ratings: {tier or '—'} ({elo_summary})",
        f"Additional Info: {add_info}",
    ]
    note = str(item.get("refund_note") or "").strip()
    if note:
        lines.append(f"Refund Note: {note}")
    return "\n".join(lines).strip()


def compute_market_quotas_snapshot(
    vault_accounts: Optional[dict[str, Any]],
    badges: Optional[dict[str, Any]],
    custom_quotas: Any = None,
    running_targets: Optional[dict[str, int]] = None,
    profiles: Optional[list[dict[str, Any]]] = None,
    *,
    refund_reserve_per_tier: int = 2,
    auto_fill_refund_reserve: bool = False,
    running_refund_targets: Optional[dict[str, int]] = None,
    refund_reserve_rows: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Compute live listed, ready, targeting, refund-reserve, and sub-2000 stock counts."""
    quotas = normalize_market_quotas(custom_quotas)
    try:
        refund_target_tier = max(0, min(20, int(2 if refund_reserve_per_tier is None else refund_reserve_per_tier)))
    except Exception:
        refund_target_tier = 2
    auto_fill_refund = bool(auto_fill_refund_reserve)
    accs = vault_accounts if isinstance(vault_accounts, dict) else {}
    bdg = badges if isinstance(badges, dict) else {}
    prof_user_map: dict[str, str] = {}
    if isinstance(profiles, list):
        for p in profiles:
            if isinstance(p, dict) and p.get("id"):
                prof_user_map[str(p["id"])] = str(p.get("username") or "").strip()

    listed_cnt: dict[str, int] = {b["key"]: 0 for b in MARKET_ELO_BRACKETS}
    ready_cnt: dict[str, int] = {b["key"]: 0 for b in MARKET_ELO_BRACKETS}
    targeting_cnt: dict[str, int] = {b["key"]: 0 for b in MARKET_ELO_BRACKETS}
    refund_cnt: dict[str, int] = {b["key"]: 0 for b in MARKET_ELO_BRACKETS}
    refund_targeting_cnt: dict[str, int] = {b["key"]: 0 for b in MARKET_ELO_BRACKETS}
    stock_listed: dict[str, int] = {b["key"]: 0 for b in MARKET_STOCK_BRACKETS}
    stock_ready: dict[str, int] = {b["key"]: 0 for b in MARKET_STOCK_BRACKETS}
    stock_accounts: dict[str, list[dict[str, Any]]] = {b["key"]: [] for b in MARKET_STOCK_BRACKETS}
    ready_accounts: list[dict[str, Any]] = []
    under_2000_accounts: list[dict[str, Any]] = []
    refund_reserve_accounts: list[dict[str, Any]] = []
    refund_delivered_accounts: list[dict[str, Any]] = []
    seen_refund_pids: set[str] = set()
    under_2000_ready = 0

    for pid, rec in accs.items():
        if not isinstance(rec, dict) or str(pid).startswith("sold_archive_"):
            continue
        uname = str(rec.get("username") or prof_user_map.get(str(pid), "")).strip()
        b_info = bdg.get(uname.lower()) or bdg.get(str(pid).lower()) or {}
        if rec.get("banned") or (isinstance(b_info, dict) and b_info.get("banned")):
            continue
        st = str(rec.get("status") or "ready").lower()
        if st == "refund_reserve":
            elo_rr = _resolve_account_elo_for_quota(str(pid), rec, bdg, prof_user_map.get(str(pid), ""))
            tier_rr = str(rec.get("elo_tier") or elo_to_bracket_key(elo_rr) or "").strip()
            if tier_rr in refund_cnt:
                refund_cnt[tier_rr] += 1
            seen_refund_pids.add(str(pid))
            rr_item = {
                "profile_id": str(pid),
                "username": uname or str(pid),
                "elo_tier": tier_rr,
                "elo": int(elo_rr or rec.get("blitz_elo") or 0),
                "blitz_elo": int(rec.get("blitz_elo") or elo_rr or 0),
                "bullet_elo": int(rec.get("bullet_elo") or 0),
                "rapid_elo": int(rec.get("rapid_elo") or 0),
                "chess_email": str(rec.get("chess_email") or ""),
                "chess_login": str(rec.get("chess_login") or rec.get("chess_email") or ""),
                "chess_password": str(rec.get("chess_password") or ""),
                "mail_password": str(rec.get("mail_password") or ""),
                "mail_provider": str(rec.get("mail_provider") or ""),
                "mail_provider_url": str(rec.get("mail_provider_url") or rec.get("email_provider_url") or ""),
                "additional_info": str(rec.get("additional_info") or ""),
                "refund_note": str(rec.get("refund_note") or ""),
                "refund_reserved_at": str(rec.get("refund_reserved_at") or ""),
            }
            rr_item["delivery_block"] = format_refund_delivery_block(rr_item)
            refund_reserve_accounts.append(rr_item)
            continue
        if st == "refund_delivered":
            elo_rd = _resolve_account_elo_for_quota(str(pid), rec, bdg, prof_user_map.get(str(pid), ""))
            tier_rd = str(rec.get("elo_tier") or elo_to_bracket_key(elo_rd) or "").strip()
            refund_delivered_accounts.append({
                "profile_id": str(pid),
                "username": uname or str(pid),
                "elo_tier": tier_rd,
                "elo": int(elo_rd or 0),
                "refund_note": str(rec.get("refund_note") or ""),
                "refund_delivered_at": str(rec.get("refund_delivered_at") or ""),
            })
            continue
        if st not in ("listed", "ready"):
            continue
        if st == "ready" and is_listed_or_sold_on_g2g(rec):
            continue
        elo = _resolve_account_elo_for_quota(str(pid), rec, bdg, prof_user_map.get(str(pid), ""))
        br_key = elo_to_bracket_key(elo)
        if st == "ready" and (rec.get("chess_email") and rec.get("chess_password")) and uname:
            ready_accounts.append({
                "profile_id": str(pid),
                "username": uname,
                "elo": int(elo or 0),
                "bracket": br_key or "",
                "price": float(suggest_price_for_elo(elo or 2000)),
                "email_verified": bool(rec.get("chess_email_verified")),
            })
        if not br_key:
            raw_pr = rec.get("price")
            try:
                u_price = float(raw_pr) if raw_pr is not None and float(raw_pr) > 0 else float(suggest_price_for_elo(elo or 0))
            except Exception:
                u_price = float(suggest_price_for_elo(elo or 0))
            stock_key = classify_market_stock_bracket({**rec, "price": u_price}, elo)
            stock_item = {
                "profile_id": str(pid),
                "username": uname or str(pid),
                "elo": int(elo or 0),
                "price": round(u_price, 2),
                "offer_id": str(rec.get("offer_id") or ""),
            }
            if stock_key in stock_listed:
                if st == "listed":
                    stock_listed[stock_key] += 1
                    stock_accounts[stock_key].append(stock_item)
                elif st == "ready" and (rec.get("chess_email") and rec.get("chess_password")):
                    stock_ready[stock_key] += 1
                continue
            if st == "listed":
                under_2000_accounts.append(stock_item)
            elif st == "ready" and (rec.get("chess_email") and rec.get("chess_password")):
                under_2000_ready += 1
            continue
        if st == "listed":
            listed_cnt[br_key] += 1
        elif st == "ready" and (rec.get("chess_email") and rec.get("chess_password")):
            ready_cnt[br_key] += 1

    if isinstance(refund_reserve_rows, list):
        for rrow in refund_reserve_rows:
            if not isinstance(rrow, dict):
                continue
            if rrow.get("banned_reason"):
                continue
            rpid = str(rrow.get("profile_id") or f"reserve_{rrow.get('id') or ''}").strip()
            if not rpid or rpid in seen_refund_pids:
                continue
            seen_refund_pids.add(rpid)
            r_elo = int(rrow.get("current_elo") or 0)
            tier_rr = str(rrow.get("elo_tier") or elo_to_bracket_key(r_elo) or "").strip()
            if tier_rr in refund_cnt:
                refund_cnt[tier_rr] += 1
            rr_item = {
                "profile_id": rpid,
                "username": str(rrow.get("chess_username") or rpid),
                "elo_tier": tier_rr,
                "elo": r_elo,
                "blitz_elo": r_elo,
                "bullet_elo": 0,
                "rapid_elo": 0,
                "chess_email": str(rrow.get("email") or ""),
                "chess_login": str(rrow.get("email") or ""),
                "chess_password": str(rrow.get("chess_password") or ""),
                "mail_password": str(rrow.get("email_password") or ""),
                "mail_provider": str(rrow.get("mail_provider") or ""),
                "mail_provider_url": str(rrow.get("mail_provider_url") or rrow.get("email_provider_url") or ""),
                "additional_info": str(rrow.get("additional_info") or ""),
                "refund_note": str(rrow.get("refund_note") or ""),
                "refund_reserved_at": str(rrow.get("goal_reached_at") or rrow.get("updated_at") or ""),
            }
            rr_item["delivery_block"] = format_refund_delivery_block(rr_item)
            refund_reserve_accounts.append(rr_item)

    ready_accounts.sort(key=lambda item: (-int(item.get("elo") or 0), str(item.get("profile_id") or "")))
    under_2000_accounts.sort(key=lambda item: (-int(item.get("elo") or 0), str(item.get("profile_id") or "")))
    refund_reserve_accounts.sort(key=lambda item: (-int(item.get("elo") or 0), str(item.get("profile_id") or "")))
    for stock_key in stock_accounts:
        stock_accounts[stock_key].sort(key=lambda item: (-int(item.get("elo") or 0), str(item.get("profile_id") or "")))

    if isinstance(running_targets, dict):
        for tgt_elo in running_targets.values():
            br_key = elo_to_bracket_key(int(tgt_elo or 0))
            if br_key:
                targeting_cnt[br_key] += 1
    if isinstance(running_refund_targets, dict):
        for tgt_elo in running_refund_targets.values():
            br_key = elo_to_bracket_key(int(tgt_elo or 0))
            if br_key:
                refund_targeting_cnt[br_key] += 1

    brackets_out: list[dict[str, Any]] = []
    stock_out: list[dict[str, Any]] = []
    total_listed = 0
    total_quota = 0
    total_ready = 0
    total_targeting = 0
    total_refund_missing = 0
    total_stock_listed = 0
    total_stock_ready = 0
    for b in MARKET_ELO_BRACKETS:
        key = str(b["key"])
        q = int(quotas[key])
        lc = int(listed_cnt[key])
        rc = int(ready_cnt[key])
        tc = int(targeting_cnt[key])
        rr_c = int(refund_cnt[key])
        rr_t = int(refund_targeting_cnt[key])
        refund_missing = max(0, refund_target_tier - rr_c)
        refund_deficit = max(0, refund_target_tier - rr_c - rr_t) if auto_fill_refund else 0
        deficit = max(0, q - lc - tc)
        pct = min(100, int(round((lc / q) * 100))) if q > 0 else (100 if lc > 0 else 0)
        total_listed += lc
        total_quota += q
        total_ready += rc
        total_targeting += tc
        total_refund_missing += refund_missing
        brackets_out.append({
            "key": key,
            "min_elo": int(b["min_elo"]),
            "max_elo": int(b["max_elo"]),
            "label": str(b["label"]),
            "price": float(b["default_price"]),
            "quota": q,
            "listed": lc,
            "ready": rc,
            "targeting": tc,
            "deficit": deficit,
            "pct": pct,
            "refund_count": rr_c,
            "refund_target": refund_target_tier,
            "refund_targeting": rr_t,
            "refund_missing": refund_missing,
            "refund_deficit": refund_deficit,
        })

    for b in MARKET_STOCK_BRACKETS:
        key = str(b["key"])
        lc = int(stock_listed[key])
        rc = int(stock_ready[key])
        total_stock_listed += lc
        total_stock_ready += rc
        stock_out.append({
            "key": key,
            "label": str(b["label"]),
            "price": float(b["default_price"]),
            "min_elo": int(b["min_elo"]),
            "max_elo": int(b["max_elo"]),
            "listed": lc,
            "ready": rc,
            "accounts": list(stock_accounts[key]),
            "kind": "stock",
        })

    return {
        "quotas": quotas,
        "total_listed": total_listed,
        "total_listed_all": total_listed + total_stock_listed + len(under_2000_accounts),
        "total_quota": total_quota,
        "total_ready": total_ready,
        "total_targeting": total_targeting,
        "total_stock_listed": total_stock_listed,
        "total_stock_ready": total_stock_ready,
        "under_2000_listed": len(under_2000_accounts),
        "under_2000_ready": under_2000_ready,
        "under_2000_accounts": under_2000_accounts,
        "brackets": brackets_out,
        "stock_brackets": stock_out,
        "ready_accounts": ready_accounts,
        "auto_fill_refund_reserve": auto_fill_refund,
        "refund_reserve_per_tier": refund_target_tier,
        "total_refund_reserve": len(refund_reserve_accounts),
        "total_refund_target": refund_target_tier * len(MARKET_ELO_BRACKETS),
        "total_refund_missing": total_refund_missing,
        "total_refund_delivered": len(refund_delivered_accounts),
        "refund_reserve_accounts": refund_reserve_accounts,
        "refund_delivered_accounts": refund_delivered_accounts,
    }


def extract_offer_id_from_response(res: Optional[dict[str, Any]]) -> str:
    """Extract Eldorado offer ID cleanly from `create_account_offer` API response."""
    if not isinstance(res, dict):
        return ""
    direct = str(res.get("offer_id") or res.get("offerId") or res.get("id") or "").strip()
    if direct:
        return direct
    rd = res.get("data")
    if isinstance(rd, dict):
        return str(
            rd.get("id")
            or rd.get("offerId")
            or ((rd.get("offer") or {}).get("id") if isinstance(rd.get("offer"), dict) else "")
            or ""
        ).strip()
    if isinstance(rd, str) and len(rd.strip()) >= 8:
        return rd.strip().strip('"')
    return ""


NEAR_NEXT_BRACKET_THRESHOLD = 50


def find_near_next_bracket_target(
    current_elo: int,
    quotas_snap: Optional[dict[str, Any]],
    *,
    max_target_elo: Optional[int] = None,
    threshold_elo: int = NEAR_NEXT_BRACKET_THRESHOLD,
) -> Optional[tuple[int, str]]:
    """
    Return `(next_floor, bracket_key)` when `current_elo` (2000..2399) is within `threshold_elo`
    of the next 100-pt bracket (<= max_target_elo) and that bracket still has free quota.
    """
    try:
        cur = int(current_elo or 0)
    except Exception:
        return None
    if cur < 2000 or cur >= 2400:
        return None
    cur_floor = (cur // 100) * 100
    next_floor = cur_floor + 100
    if (next_floor - cur) > max(1, int(threshold_elo or NEAR_NEXT_BRACKET_THRESHOLD)):
        return None
    if max_target_elo is not None:
        try:
            mv = int(max_target_elo)
            if mv >= 2000 and next_floor > min(2400, (mv // 100) * 100):
                return None
        except Exception:
            pass
    brackets = (quotas_snap or {}).get("brackets") or []
    next_br = next((br for br in brackets if int(br.get("min_elo") or 0) == next_floor), None)
    if next_br is None:
        return None
    quota_val = int(next_br.get("quota") or 0)
    live_used = int(next_br.get("listed") or 0) + int(next_br.get("targeting") or 0)
    if quota_val <= 0 or quota_val <= live_used:
        return None
    return next_floor, str(next_br.get("key") or str(next_floor))


def pick_smart_quota_target_elo(
    current_elo: int,
    quotas_snap: Optional[dict[str, Any]],
    assigned_targets: Optional[dict[str, int]] = None,
    base_target_elo: int = 2200,
    max_target_elo: Optional[int] = None,
) -> tuple[int, str]:
    """
    Choose the optimal bracket target ELO (>= current bracket floor, <= optional max_target_elo)
    based on remaining quota deficit. Counts both live listed/targeting brackets and extra `assigned_targets`.
    """
    brackets = (quotas_snap or {}).get("brackets") or []
    max_cap: Optional[int] = None
    if max_target_elo is not None:
        try:
            mv = int(max_target_elo)
            if mv >= 2000:
                max_cap = min(2400, (mv // 100) * 100)
        except Exception:
            max_cap = None
    if not brackets:
        fallback = max(2000, int(base_target_elo or 2200))
        if max_cap is not None:
            fallback = min(fallback, max_cap)
        return fallback, elo_to_bracket_key(fallback) or "2200"

    try:
        cur = int(current_elo or 0)
    except Exception:
        cur = 0
    if cur >= 2400:
        cur_floor = 2400
    elif cur >= 2000:
        cur_floor = (cur // 100) * 100
    else:
        cur_floor = 2000

    extra_by_key: dict[str, int] = {}
    if isinstance(assigned_targets, dict):
        for tgt in assigned_targets.values():
            bk = elo_to_bracket_key(int(tgt or 0))
            if bk:
                extra_by_key[bk] = extra_by_key.get(bk, 0) + 1

    # Eligible brackets have quota > 0, min_elo >= cur_floor, and min_elo <= max_cap (when capped)
    eligible = [
        b
        for b in brackets
        if int(b.get("quota") or 0) > 0
        and int(b.get("min_elo") or 0) >= cur_floor
        and (max_cap is None or int(b.get("min_elo") or 0) <= max_cap)
    ]
    if not eligible and max_cap is not None and cur_floor > max_cap:
        return cur_floor, elo_to_bracket_key(cur_floor) or "2200"
    if not eligible:
        eligible = [
            b
            for b in brackets
            if int(b.get("quota") or 0) > 0 and (max_cap is None or int(b.get("min_elo") or 0) <= max_cap)
        ]
    if not eligible:
        fallback = max(cur_floor, int(base_target_elo or 2200))
        if max_cap is not None and cur_floor <= max_cap:
            fallback = min(fallback, max_cap)
        return fallback, elo_to_bracket_key(fallback) or "2200"

    with_deficit: list[tuple[float, dict[str, Any]]] = []
    for b in eligible:
        key = str(b["key"])
        q = max(1, int(b.get("quota") or 1))
        used = int(b.get("listed") or 0) + int(b.get("targeting") or 0) + int(extra_by_key.get(key, 0))
        deficit_eff = max(0, q - used)
        if deficit_eff > 0:
            with_deficit.append((deficit_eff / float(q), b))

    if with_deficit:
        # Prioritize reachable core brackets (2000-2200) while they still have deficit
        # so empty slow high-ELO tiers (2300/2400) don't monopolize all active accounts.
        core_with_deficit = [
            item for item in with_deficit if int(item[1].get("min_elo") or 0) <= 2200
        ]
        pool_candidates = core_with_deficit if core_with_deficit else with_deficit
        _, best_with_deficit = max(pool_candidates, key=lambda item: item[0])
        return int(best_with_deficit["min_elo"]), str(best_with_deficit["key"])

    # Overflow if all brackets are full: keep balanced load ratio across eligible brackets
    overflow = min(
        eligible,
        key=lambda b: (
            (int(b.get("listed") or 0) + int(b.get("targeting") or 0) + int(extra_by_key.get(str(b["key"]), 0)))
            / float(max(1, int(b.get("quota") or 1))),
            int(b["min_elo"]),
        ),
    )
    return int(overflow["min_elo"]), str(overflow["key"])


def verify_account_mail_ready(
    vault_acc: dict[str, Any],
    reserve: Any = None,
    eldorado_cfg: Optional[dict[str, Any]] = None,
    check_web_login: bool = True,
) -> dict[str, Any]:
    """
    Verify delivery credentials completeness and live mailbox access (Outlook OAuth2 + buyer web login or IMAP)
    before publishing an account to Eldorado.
    """
    acc = dict(vault_acc or {})
    chess_email = str(acc.get("chess_email") or "").strip()
    chess_login = str(acc.get("chess_login") or "").strip() or chess_email
    chess_pw = str(acc.get("chess_password") or "").strip()
    mail_pw = str(acc.get("mail_password") or "").strip()
    auth_token = str(acc.get("auth_token") or "").strip()
    client_id = str(acc.get("uuid_or_client_id") or "").strip()

    if (not auth_token or not mail_pw) and reserve is not None:
        try:
            res_entry = None
            if acc.get("reserve_id"):
                res_entry = reserve.get_entry(int(acc["reserve_id"]))
            if not res_entry and chess_email:
                res_entry = reserve.get_entry_by_email(chess_email)
            if isinstance(res_entry, dict):
                if not auth_token:
                    auth_token = str(res_entry.get("auth_token") or "").strip()
                if not client_id:
                    client_id = str(res_entry.get("uuid_or_client_id") or "").strip()
                if not mail_pw:
                    mail_pw = str(res_entry.get("email_password") or "").strip()
                if not chess_pw:
                    chess_pw = str(res_entry.get("chess_password") or "").strip()
        except Exception:
            pass

    if not chess_email or "@" not in chess_email:
        return {"ok": False, "verified": False, "blocked": False, "method": "fields", "message": "Adresse e-mail manquante ou invalide."}
    if not chess_login or not chess_pw:
        return {"ok": False, "verified": False, "blocked": False, "method": "fields", "message": "Login ou mot de passe Chess.com manquant."}
    if not mail_pw:
        return {"ok": False, "verified": False, "blocked": False, "method": "fields", "message": "Mot de passe de la boîte e-mail manquant."}

    prov_info = resolve_mail_provider_info(
        email=chess_email,
        stored_provider=str(acc.get("mail_provider") or ""),
        stored_url=str(acc.get("mail_provider_url") or acc.get("email_provider_url") or ""),
        default_provider=str((eldorado_cfg or {}).get("default_mail_provider") or "outlook"),
    )
    provider = prov_info["provider"]

    if provider == "outlook":
        method_parts: list[str] = []
        if auth_token:
            try:
                from eldorado_browser import verify_outlook_oauth_token
                chk = verify_outlook_oauth_token(chess_email, auth_token, client_id=client_id)
                if not chk.get("ok"):
                    err_msg = str(chk.get("error") or "Échec vérification OAuth2 Outlook")
                    if chk.get("blocked"):
                        return {"ok": False, "verified": False, "blocked": True, "method": "oauth2", "message": err_msg}
                    return {"ok": False, "verified": False, "blocked": False, "method": "oauth2", "message": err_msg}
                method_parts.append(str(chk.get("method") or "oauth2"))
            except Exception as exc:
                return {"ok": False, "verified": False, "blocked": False, "method": "oauth2", "message": f"Erreur vérif Outlook : {exc}"}

        if check_web_login and mail_pw:
            try:
                from eldorado_browser import verify_outlook_web_login
                wchk = verify_outlook_web_login(chess_email, mail_pw)
                if wchk.get("ok"):
                    method_parts.append(str(wchk.get("method") or "outlook_web_login"))
                else:
                    werr = str(wchk.get("error") or "Connexion web Outlook impossible")
                    if wchk.get("blocked"):
                        return {"ok": False, "verified": False, "blocked": True, "method": "outlook_web_login", "message": werr}
                    # Transient anti-bot challenge or 429: do not wrongly block sale if OAuth2 passed AND web login was already verified at creation
                    if not (auth_token and bool(acc.get("mail_web_login_verified"))):
                        return {"ok": False, "verified": False, "blocked": False, "method": "outlook_web_login", "message": werr}
                    method_parts.append("web_login_cached")
            except Exception as exc:
                if not (auth_token and bool(acc.get("mail_web_login_verified"))):
                    return {"ok": False, "verified": False, "blocked": False, "method": "outlook_web_login", "message": f"Erreur login web Outlook : {exc}"}

        if method_parts:
            return {
                "ok": True,
                "verified": True,
                "blocked": False,
                "method": "+".join(method_parts),
                "message": f"Mail OK ({' + '.join(method_parts)})",
            }

    imap_hosts = {
        "gmail": "imap.gmail.com",
        "yahoo": "imap.mail.yahoo.com",
        "gmx": "imap.gmx.com",
        "firstmail": "imap.firstmail.ltd",
    }
    imap_host = imap_hosts.get(provider) or str(prov_info.get("imap_host") or "").strip()
    if imap_host and (provider in imap_hosts or provider == "firstmail"):
        import imaplib
        conn = None
        try:
            conn = imaplib.IMAP4_SSL(imap_host, timeout=8)
            conn.login(chess_email, mail_pw)
            conn.select("INBOX", readonly=True)
            return {"ok": True, "verified": True, "blocked": False, "method": f"imap:{provider}", "message": f"Mail OK (IMAP {provider})"}
        except imaplib.IMAP4.error as exc:
            return {"ok": False, "verified": False, "blocked": True, "method": f"imap:{provider}", "message": f"Boîte mail refusée / bloquée ({provider}) : {exc}"}
        except Exception as exc:
            return {"ok": True, "verified": False, "blocked": False, "method": "fields_only", "message": f"Identifiants complets (IMAP {provider} injoignable : {exc})"}
        finally:
            if conn is not None:
                try:
                    conn.logout()
                except Exception:
                    pass

    return {
        "ok": True,
        "verified": False,
        "blocked": False,
        "method": "fields_only",
        "message": f"Identifiants complets ({prov_info['label']}, sans test OAuth/IMAP)",
    }


def verify_account_ranks_ready(
    username: str,
    badge: Optional[dict[str, Any]],
    vault_acc: Optional[dict[str, Any]] = None,
    *,
    target_elo: int = 0,
    require_goal_elo: bool = False,
    require_calibrated_modes: bool = False,
) -> dict[str, Any]:
    """
    Validate live Chess.com profile status and exact mode ratings (Blitz, Bullet, Rapid)
    before publishing an offer to Eldorado.
    """
    b = dict(badge or {})
    if b.get("banned") or (isinstance(vault_acc, dict) and vault_acc.get("banned")):
        return {
            "ok": False,
            "banned": True,
            "error": "Compte détecté banni/fermé sur Chess.com",
            "message": "Compte banni/fermé sur Chess.com",
        }
    best_elo, _, _, modes = _best_rating_summary(b)
    blitz_elo, bullet_elo, rapid_elo = _derive_mode_elos(modes, best_elo)
    v_dict = vault_acc if isinstance(vault_acc, dict) else {}
    init_elo = int(v_dict.get("initial_elo") or v_dict.get("blitz_elo") or 0)
    is_fresh = bool(v_dict.get("fresh_account")) and init_elo in (800, 1500)
    if is_fresh:
        blitz_elo = blitz_elo or init_elo
        bullet_elo = bullet_elo or init_elo
        rapid_elo = rapid_elo or init_elo
    game_counts = dict(b.get("game_counts") or {}) if isinstance(b.get("game_counts"), dict) else {}
    b_cnt = int(game_counts.get("blitz") or (1 if blitz_elo > 0 else 0))
    bu_cnt = int(game_counts.get("bullet") or (1 if bullet_elo > 0 else 0))
    r_cnt = int(game_counts.get("rapid") or (1 if rapid_elo > 0 else 0))

    primary_elo = blitz_elo if blitz_elo > 0 else best_elo
    if primary_elo <= 0 and int(v_dict.get("blitz_elo") or 0) > 0 and (is_fresh or bool(v_dict.get("allow_sub_2000_sell"))):
        primary_elo = int(v_dict["blitz_elo"])
        blitz_elo = blitz_elo or primary_elo
    if primary_elo <= 0:
        return {
            "ok": False,
            "banned": False,
            "error": "Impossible de vérifier le rang ELO réel sur le profil Chess.com.",
            "message": "Rang ELO introuvable sur Chess.com",
        }
    if require_goal_elo and int(target_elo or 0) > 0 and primary_elo < int(target_elo):
        return {
            "ok": False,
            "banned": False,
            "blitz": blitz_elo,
            "bullet": bullet_elo,
            "rapid": rapid_elo,
            "primary_elo": primary_elo,
            "error": "below_target_elo",
            "message": f"ELO réel ({primary_elo}) sous l'objectif ({int(target_elo)})",
        }

    missing_modes: list[str] = []
    if bullet_elo <= 0 or bu_cnt <= 0:
        missing_modes.append("Bullet")
    if rapid_elo <= 0 or r_cnt <= 0:
        missing_modes.append("Rapide")
    calibrated = len(missing_modes) == 0
    if require_calibrated_modes and not calibrated:
        return {
            "ok": False,
            "banned": False,
            "blitz": blitz_elo,
            "bullet": bullet_elo,
            "rapid": rapid_elo,
            "primary_elo": primary_elo,
            "calibrated": False,
            "missing_modes": missing_modes,
            "error": f"calibration_incomplete ({', '.join(missing_modes)})",
            "message": f"Partie(s) requise(s) non terminée(s) : {', '.join(missing_modes)}",
        }

    bu_lbl = str(bullet_elo) if bullet_elo > 0 else "Unrated"
    r_lbl = str(rapid_elo) if rapid_elo > 0 else "Unrated"
    return {
        "ok": True,
        "banned": False,
        "profile_verified": bool(b.get("profile_verified", True)),
        "blitz": blitz_elo,
        "bullet": bullet_elo,
        "rapid": rapid_elo,
        "primary_elo": primary_elo,
        "game_counts": {"blitz": b_cnt, "bullet": bu_cnt, "rapid": r_cnt},
        "calibrated": calibrated,
        "missing_modes": missing_modes,
        "message": f"Rangs vérifiés (profil {username or '?'}) : Blitz {blitz_elo} · Bullet {bu_lbl} · Rapide {r_lbl}",
    }


def _derive_mode_elos(modes: list[dict[str, Any]], best_elo: int) -> tuple[int, int, int]:
    """Return exact real Chess.com ratings `(blitz_elo, bullet_elo, rapid_elo)` without synthetic copying."""
    raw_blitz = 0
    raw_bullet = 0
    raw_rapid = 0
    for m in modes:
        code = str(m.get("code") or "").strip().lower()
        lbl = str(m.get("label") or "").strip().lower()
        try:
            r = int(m.get("rating") or 0)
        except Exception:
            r = 0
        if r <= 0:
            continue
        if code == "b" or lbl == "blitz":
            raw_blitz = r
        elif code == "bu" or lbl == "bullet":
            raw_bullet = r
        elif code == "r" or lbl in ("rapid", "rapide"):
            raw_rapid = r

    blitz_elo = raw_blitz if raw_blitz > 0 else (best_elo if best_elo > 0 else 0)
    return blitz_elo, raw_bullet, raw_rapid


_AUTO_TITLE_RE = re.compile(
    r"(?:chess(?:\.com)?\s+account.*(?:blitz|bullet|rapid|unrated)\s*\d*\+?)"
    r"|(?:chess\.com\s+(?:fresh\s+\d+\s+elo|\d{3,4}\+\s*(?:blitz|bullet|rapid)|unrated\b))",
    re.IGNORECASE,
)


def _is_auto_generated_offer_title(title: str) -> bool:
    t = str(title or "").strip()
    if not t:
        return True
    if t in _LEGACY_DEFAULT_TITLES:
        return True
    return bool(_AUTO_TITLE_RE.search(t))


_SEO_TITLE_SUFFIXES = (
    "Full Email Access",
    "Clean History · No Bans",
    "Full Ownership",
)


def _round_elo_tier(elo: int) -> int:
    val = int(elo or 0)
    return (val // 100) * 100 if val >= 100 else val


def _pick_seo_suffix(seed_key: str) -> str:
    raw = str(seed_key or "chess").encode("utf-8", errors="ignore")
    return _SEO_TITLE_SUFFIXES[sum(raw) % len(_SEO_TITLE_SUFFIXES)]


def _build_seo_offer_title(
    *,
    blitz_elo: int,
    bullet_elo: int,
    rapid_elo: int,
    top_mode: str,
    top_elo: int,
    is_fresh: bool,
    init_elo: int,
    seed_key: str,
) -> str:
    suffix = _pick_seo_suffix(seed_key)
    if blitz_elo <= 0 and bullet_elo <= 0 and rapid_elo <= 0:
        return f"Chess.com Unrated Account · {suffix}"
    if is_fresh:
        return f"Chess.com Fresh {init_elo} ELO Account · {suffix}"
    top_round = _round_elo_tier(top_elo)
    if int(blitz_elo or 0) >= 2000:
        blitz_round = _round_elo_tier(blitz_elo)
        if top_mode == "Blitz":
            return f"Chess.com {top_round}+ Blitz · Rapid 2000+ · {suffix}"
        if top_mode == "Bullet":
            return f"Chess.com {top_round}+ Bullet · {blitz_round}+ Blitz · Rapid 2000+"
        return f"Chess.com {top_round}+ Rapid · {blitz_round}+ Blitz · {suffix}"
    return f"Chess.com {top_round}+ {top_mode} Account · {suffix}"


def _is_auto_generated_offer_desc(desc: str) -> bool:
    d = str(desc or "").strip()
    if not d:
        return True
    if "Thank you for your purchase!" in d and ("Chess.com Account |" in d or "🏆" in d):
        return True
    return "Account Overview" in d and "Verified Ratings" in d


def _format_ordered_modes_for_draft(
    blitz_elo: int,
    bullet_elo: int,
    rapid_elo: int,
    *,
    is_fresh: bool = False,
) -> tuple[str, list[str], int, str]:
    """Return `(title_modes_str, desc_rating_lines, highest_elo, highest_mode)` ordered highest ELO first."""
    specs = [
        (0, "Blitz", int(blitz_elo or 0)),
        (1, "Bullet", int(bullet_elo or 0)),
        (2, "Rapid", int(rapid_elo or 0)),
    ]
    specs.sort(key=lambda item: (-item[2], item[0]))
    highest_mode = specs[0][1] if specs[0][2] > 0 else "Blitz"
    highest_elo = specs[0][2]
    include_rapid_2000 = int(blitz_elo or 0) >= 2000

    title_parts: list[str] = []
    rating_lines: list[str] = []
    fresh_tag = " (Fresh)" if is_fresh else ""
    for _order, name, val in specs:
        if name == "Rapid":
            if include_rapid_2000:
                title_parts.append(f"Rapid {val} (2000+)" if val >= 2000 else "Rapid 2000+")
            else:
                title_parts.append(f"Rapid {val}" if val > 0 else "Rapid Unrated")
        else:
            title_parts.append(f"{name} {val}" if val > 0 else f"{name} Unrated")
        if val > 0:
            rating_lines.append(f"🏆 {name} rating: {val} Elo{fresh_tag}")
        else:
            rating_lines.append(f"🏆 {name} rating: Unrated")
    return " • ".join(title_parts), rating_lines, highest_elo, highest_mode


def generate_offer_draft(
    profile: dict[str, Any],
    badge: Optional[dict[str, Any]],
    vault_acc: dict[str, Any],
    el_defaults: dict[str, Any],
    force_auto_text: bool = False,
) -> dict[str, Any]:
    """Build title, description, price, and instant-delivery credentials block matching seller template."""
    username = str(profile.get("username") or vault_acc.get("username") or profile.get("label") or profile.get("id") or "ChessAccount").strip()
    best_elo, best_mode, ratings_line, modes = _best_rating_summary(badge)
    blitz_elo, bullet_elo, rapid_elo = _derive_mode_elos(modes, best_elo)
    init_elo = int(vault_acc.get("initial_elo") or vault_acc.get("blitz_elo") or 0)
    badge_game_counts = (badge or {}).get("game_counts") if isinstance((badge or {}).get("game_counts"), dict) else {}
    has_no_games = sum(int(v or 0) for v in badge_game_counts.values()) == 0
    is_fresh = bool(vault_acc.get("fresh_account")) and init_elo in (800, 1500)
    is_unplayed_starting_elo = (
        not is_fresh
        and not bool(vault_acc.get("allow_sub_2000_sell"))
        and blitz_elo == 0
        and bullet_elo == 0
        and rapid_elo == 0
        and init_elo in (800, 1500)
        and has_no_games
    )
    if is_fresh or is_unplayed_starting_elo:
        blitz_elo = blitz_elo or init_elo
        bullet_elo = bullet_elo or init_elo
        rapid_elo = rapid_elo or init_elo
    elif bool(vault_acc.get("allow_sub_2000_sell")):
        blitz_elo = blitz_elo or int(vault_acc.get("blitz_elo") or 0)
        # Do not copy initial_elo (1500/800) into unplayed Bullet/Rapid once real games have been played.
        if not (isinstance(badge, dict) and modes):
            v_bu = int(vault_acc.get("bullet_elo") or 0)
            v_ra = int(vault_acc.get("rapid_elo") or 0)
            if v_bu > 0 and v_bu != init_elo:
                bullet_elo = bullet_elo or v_bu
            if v_ra > 0 and v_ra != init_elo:
                rapid_elo = rapid_elo or v_ra

    canonical_elo = blitz_elo or best_elo
    if blitz_elo > 0 or bullet_elo > 0 or rapid_elo > 0:
        ordered_title_modes, rating_lines, top_elo, top_mode = _format_ordered_modes_for_draft(
            blitz_elo, bullet_elo, rapid_elo, is_fresh=is_fresh
        )
        best_elo = top_elo or best_elo
        best_mode = top_mode or best_mode
    else:
        ordered_title_modes = ""
        rating_lines = [f"🏆 {best_mode} rating: Unrated"]

    elo_floor = (best_elo // 50) * 50 if best_elo >= 50 else best_elo
    elo_band = f"{elo_floor}–{elo_floor + 50}" if elo_floor >= 100 else (str(best_elo) if best_elo > 0 else "Unrated")
    elo_txt = str(best_elo) if best_elo > 0 else "Unrated"

    ctx = {
        "username": username,
        "best_elo": elo_txt,
        "elo_floor": str(elo_floor) if best_elo > 0 else "Unrated",
        "elo_band": elo_band,
        "best_mode": best_mode,
        "ratings_line": ratings_line,
        "blitz_elo": str(blitz_elo) if blitz_elo > 0 else "Unrated",
        "bullet_elo": str(bullet_elo) if bullet_elo > 0 else "Unrated",
        "rapid_elo": str(rapid_elo) if rapid_elo > 0 else "Unrated",
        "title_rapid_elo": "2000+",
    }
    is_opening_loss = (
        not is_fresh
        and bool(vault_acc.get("allow_sub_2000_sell"))
        and int(canonical_elo or 0) < 1600
    )
    is_opening_loss_bundle = is_opening_loss and bool(vault_acc.get("opening_loss_bundle"))
    ol_tier = opening_loss_bundle_tier(canonical_elo) if is_opening_loss_bundle else 0
    if is_fresh:
        if bool(vault_acc.get("fresh_bundle")):
            seo_title = f"Chess.com {init_elo} ELO Fresh Account · All Modes {init_elo} · Full Access"
        else:
            seo_title = _build_seo_offer_title(
                blitz_elo=blitz_elo,
                bullet_elo=bullet_elo,
                rapid_elo=rapid_elo,
                top_mode=best_mode,
                top_elo=best_elo,
                is_fresh=is_fresh,
                init_elo=init_elo,
                seed_key=f"{profile.get('id') or ''}:{username}",
            )
    elif is_opening_loss_bundle:
        seo_title = f"Chess.com {ol_tier}+ Blitz Account · Full Email Access"
    else:
        seo_title = _build_seo_offer_title(
            blitz_elo=blitz_elo,
            bullet_elo=bullet_elo,
            rapid_elo=rapid_elo,
            top_mode=best_mode,
            top_elo=best_elo,
            is_fresh=is_fresh,
            init_elo=init_elo,
            seed_key=f"{profile.get('id') or ''}:{username}",
        )
    title_tpl = str(el_defaults.get("title_template") or DEFAULT_OFFER_TITLE_TEMPLATE)
    if title_tpl in _LEGACY_DEFAULT_TITLES:
        title_tpl = DEFAULT_OFFER_TITLE_TEMPLATE
    if title_tpl == DEFAULT_OFFER_TITLE_TEMPLATE:
        auto_title = seo_title
    else:
        try:
            auto_title = title_tpl.format(**ctx)
        except Exception:
            auto_title = seo_title

    if is_fresh:
        fresh_overview = f"♟️ Chess.com Fresh {init_elo} ELO Account (All Modes {init_elo} ELO)"
    elif is_opening_loss_bundle:
        fresh_overview = f"♟️ Chess.com {ol_tier}+ Blitz Account ({ol_tier}–{ol_tier + 99} Blitz Elo)"
        rating_lines = [
            f"🏆 Blitz rating: {ol_tier}+ Elo",
            "🏆 Bullet rating: Unrated",
            "🏆 Rapid rating: Unrated",
        ]
    else:
        fresh_overview = f"♟️ Chess.com Account | {elo_band} {best_mode} Elo"
    desc_lines = [
        fresh_overview,
        "",
        *rating_lines,
        "✅ Clean history — No bans or warnings",
        "📧 Original email included (Full access)",
        "⚡ Instant automatic delivery — 24/7",
        "",
        "📦 Included:",
        "• Chess.com login & password",
        "• Original email login & password (full mailbox access)",
        "",
        "🔒 After purchase:",
        "1. Log into Chess.com & the email, then change both passwords.",
        "2. Avoid changing VPN/country during a game in the first 30–40 min.",
        "",
        "⚠️ Important (Buyer protection):",
        "Please record your screen from before completing the purchase until you are logged in (required in case of any dispute).",
        "",
        "Thank you for your purchase!",
    ]
    auto_desc = "\n".join(desc_lines)
    custom_desc_tpl = str(el_defaults.get("desc_template") or "").strip()
    if custom_desc_tpl:
        try:
            auto_desc = custom_desc_tpl.format(**ctx)
        except Exception:
            pass

    chess_email = str(vault_acc.get("chess_email") or "").strip()
    chess_login = str(vault_acc.get("chess_login") or "").strip() or chess_email or username
    chess_password = str(vault_acc.get("chess_password") or "")
    mail_password = str(vault_acc.get("mail_password") or "") or chess_password
    default_prov = str(el_defaults.get("default_mail_provider") or "outlook")
    prov_info = resolve_mail_provider_info(
        email=chess_email or (chess_login if "@" in chess_login else ""),
        stored_provider=str(vault_acc.get("mail_provider") or ""),
        stored_url=str(vault_acc.get("mail_provider_url") or vault_acc.get("email_provider_url") or ""),
        default_provider=default_prov,
    )
    mail_provider = prov_info["provider"]
    mail_provider_url = prov_info["provider_url"]
    raw_info = str(vault_acc.get("additional_info") or "").strip()
    if not raw_info or ("proton.me" in raw_info.lower() and mail_provider != "proton"):
        additional_info = mail_provider_url
    else:
        additional_info = raw_info
    original_email = str(vault_acc.get("original_email") or "Yes")
    is_banned = bool(vault_acc.get("banned") or (badge and badge.get("banned")))
    banned_reason = str(vault_acc.get("banned_reason") or ("closed" if (badge and badge.get("banned")) else ""))
    delivery_block = "\n".join([
        f"Chess.com Username: {username}",
        f"Chess.com Login: {chess_login}",
        f"Chess.com Email: {chess_email}",
        f"Chess.com Password: {chess_password}",
        f"Email Password: {mail_password}",
        f"Email Provider: {mail_provider_url}",
    ]).strip()

    canonical_elo = blitz_elo or best_elo
    auto_price = suggest_price_for_elo(canonical_elo, fresh=is_fresh, opening_loss=is_opening_loss)
    raw_saved_price = vault_acc.get("price")
    manual_price_lock = bool(vault_acc.get("manual_price_lock"))
    try:
        if raw_saved_price not in (None, ""):
            parsed_price = round(float(raw_saved_price), 2)
            if (not manual_price_lock) and canonical_elo > 0 and parsed_price in KNOWN_AUTO_BRACKET_PRICES:
                price = auto_price
            else:
                price = float(raw_saved_price)
        elif canonical_elo > 0:
            price = auto_price
        else:
            price = float(el_defaults.get("default_price", auto_price))
    except Exception:
        price = auto_price

    saved_title = str(vault_acc.get("title") or "").strip()
    saved_desc = str(vault_acc.get("description") or "").strip()
    use_saved_title = bool(
        saved_title
        and not force_auto_text
        and (bool(vault_acc.get("manual_title_lock")) or not _is_auto_generated_offer_title(saved_title))
    )
    use_saved_desc = bool(
        saved_desc
        and not force_auto_text
        and (bool(vault_acc.get("manual_desc_lock")) or not _is_auto_generated_offer_desc(saved_desc))
    )

    g2g_status = str(vault_acc.get("g2g_status") or "ready").strip().lower() or "ready"
    el_status = str(vault_acc.get("status") or "ready").strip().lower() or "ready"
    g2g_title_raw = str(vault_acc.get("g2g_title") or "").strip()
    g2g_desc_raw = str(vault_acc.get("g2g_description") or "").strip()
    eff_title = (saved_title if use_saved_title else auto_title)[:140]
    eff_desc = (saved_desc if use_saved_desc else auto_desc)[:2000]
    g2g_title = (g2g_title_raw or eff_title)[:128]
    g2g_desc = sanitize_g2g_description(g2g_desc_raw or eff_desc)
    lock_for_eldorado = get_marketplace_lock_reason(vault_acc, "eldorado")
    lock_for_g2g = get_marketplace_lock_reason(vault_acc, "g2g")
    if is_banned:
        mkt_owner = "banned"
    elif el_status in ("refund_reserve", "refund_delivered"):
        mkt_owner = "refund"
    elif el_status in ("listed", "sold"):
        mkt_owner = "eldorado"
    elif g2g_status in ("listed", "sold"):
        mkt_owner = "g2g"
    else:
        mkt_owner = ""

    return {
        "profile_id": str(profile.get("id") or ""),
        "username": username,
        "best_elo": best_elo,
        "best_mode": best_mode,
        "blitz_elo": blitz_elo,
        "bullet_elo": bullet_elo,
        "rapid_elo": rapid_elo,
        "initial_elo": init_elo,
        "fresh_account": bool(vault_acc.get("fresh_account")),
        "unplayed_fresh": bool(is_fresh or is_unplayed_starting_elo),
        "ratings_line": ratings_line,
        "banned": is_banned,
        "banned_reason": banned_reason,
        "last_online": int((badge or {}).get("last_online") or 0),
        "profile_url": str((badge or {}).get("profile_url") or (f"https://www.chess.com/member/{username}" if profile.get("username") else "")),
        "eldorado_order_id": str(vault_acc.get("eldorado_order_id") or ""),
        "sold_at": str(vault_acc.get("sold_at") or vault_acc.get("eldorado_sent_at") or ""),
        "offer_id": str(vault_acc.get("offer_id") or ""),
        "reserve_id": vault_acc.get("reserve_id") or "",
        "title": eff_title,
        "description": eff_desc,
        "price": round(max(0.01, price), 2),
        "suggested_price": auto_price,
        "currency": str(el_defaults.get("currency") or "USD").upper(),
        "delivery_type": str(vault_acc.get("delivery_type") or "instant"),
        "delivery_time": str(vault_acc.get("delivery_time") or el_defaults.get("delivery_time") or "Instant"),
        "chess_login": chess_login,
        "chess_email": chess_email,
        "chess_password": chess_password,
        "mail_password": mail_password,
        "auth_token": str(vault_acc.get("auth_token") or ""),
        "has_auth_token": bool(vault_acc.get("auth_token")),
        "uuid_or_client_id": str(vault_acc.get("uuid_or_client_id") or ""),
        "mail_provider": mail_provider,
        "mail_provider_label": prov_info["label"],
        "mail_provider_url": mail_provider_url,
        "email_provider_url": mail_provider_url,
        "additional_info": additional_info,
        "original_email": original_email,
        "delivery_block": delivery_block,
        "g2g_status": g2g_status,
        "g2g_price": round(max(0.01, float(vault_acc.get("g2g_price") or (auto_price if canonical_elo > 0 else price))), 2),
        "g2g_title": g2g_title,
        "g2g_description": g2g_desc,
        "g2g_offer_id": str(vault_acc.get("g2g_offer_id") or ""),
        "g2g_listing_url": str(vault_acc.get("g2g_listing_url") or ""),
        "g2g_listed_at": str(vault_acc.get("g2g_listed_at") or ""),
        "g2g_sold_at": str(vault_acc.get("g2g_sold_at") or ""),
        "g2g_order_id": str(vault_acc.get("g2g_order_id") or ""),
        "g2g_delivery_payload": str(vault_acc.get("g2g_delivery_payload") or ""),
        "marketplace_owner": mkt_owner,
        "eldorado_lock_reason": lock_for_eldorado,
        "g2g_lock_reason": lock_for_g2g,
    }


def _extract_order_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for k in ("results", "orders", "items", "data"):
            val = data.get(k)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _extract_order_offer_id(order: dict[str, Any]) -> str:
    offer = order.get("offer") if isinstance(order.get("offer"), dict) else {}
    return str(order.get("offerId") or offer.get("id") or order.get("offer_id") or "").strip()


def _extract_order_logins(order: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    sources: list[Any] = [order]
    for key in (
        "deliveryDetails",
        "accountDeliveryDetails",
        "orderDeliveryDetails",
        "orderAccountDetails",
        "secretDetails",
        "structuredDetails",
        "accountDetails",
        "emailDetails",
    ):
        val = order.get(key)
        if isinstance(val, list):
            sources.extend(val)
        elif isinstance(val, dict):
            sources.append(val)
    for src in sources:
        if not isinstance(src, dict):
            continue
        for sub_k in ("accountDetails", "emailDetails"):
            if isinstance(src.get(sub_k), dict):
                sources.append(src[sub_k])
        for field in ("accountLogin", "emailLogin", "email", "login", "username"):
            v = str(src.get(field) or "").strip().lower()
            if v:
                found.add(v)
    return found


class EldoradoApiClient:
    """Official Eldorado.gg Seller API OAuth 2.0 client."""

    def __init__(self, vault: SellerVault) -> None:
        self.vault = vault
        self._publish_op_lock = threading.Lock()
        self._fresh_bundle_lock = threading.RLock()
        self._inflight_publish_keys: set[str] = set()

    def token_status(self) -> dict[str, Any]:
        el = self.vault.snapshot().get("eldorado", {})
        cid = str(el.get("client_id") or "").strip()
        sec = str(el.get("client_secret") or "").strip()
        tok = str(el.get("access_token") or "").strip()
        exp = float(el.get("token_expires_at") or 0.0)
        now = time.time()
        rem = max(0, int(exp - now))
        return {
            "has_credentials": bool(cid and sec),
            "client_id_masked": (cid[:6] + "..." + cid[-4:]) if len(cid) > 10 else cid,
            "has_token": bool(tok and rem > 10),
            "expires_in_sec": rem if tok else 0,
            "swagger_endpoints_count": len(el.get("swagger_endpoints") or {}),
            "swagger_synced_at": str(el.get("swagger_synced_at") or ""),
            "orders_synced_at": str(el.get("orders_synced_at") or ""),
        }

    def request_token(self, client_id: Optional[str] = None, client_secret: Optional[str] = None) -> dict[str, Any]:
        el = self.vault.snapshot().get("eldorado", {})
        cid = str(client_id if client_id is not None else el.get("client_id") or "").strip()
        sec = str(client_secret if client_secret is not None else el.get("client_secret") or "").strip()
        if not cid or not sec:
            return {"ok": False, "error": "Renseigne d'abord ton Client ID et Client Secret Eldorado."}
        try:
            resp = _requests_lib().post(
                ELDORADO_TOKEN_URL,
                json={"clientId": cid, "clientSecret": sec},
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                timeout=12.0,
            )
            data = {}
            try:
                data = resp.json() or {}
            except Exception:
                pass
            if not resp.ok:
                msg = data.get("messages") or data.get("message") or resp.text[:200]
                return {"ok": False, "status_code": resp.status_code, "error": f"Refus Eldorado ({resp.status_code}): {msg}"}
            tok = str(data.get("accessToken") or "").strip()
            expires_in = int(data.get("expiresIn") or 900)
            if not tok:
                return {"ok": False, "error": "Réponse Eldorado sans accessToken."}
            self.vault.update_eldorado({
                "client_id": cid,
                "client_secret": sec,
                "access_token": tok,
                "token_expires_at": time.time() + max(60, expires_in),
            })
            return {"ok": True, "expires_in": expires_in, "token_type": data.get("tokenType", "Bearer")}
        except Exception as exc:
            return {"ok": False, "error": f"Erreur réseau Eldorado : {exc}"}

    def ensure_valid_token(self) -> tuple[Optional[str], str]:
        el = self.vault.snapshot().get("eldorado", {})
        tok = str(el.get("access_token") or "").strip()
        exp = float(el.get("token_expires_at") or 0.0)
        if tok and (exp - time.time()) > 60:
            return tok, ""
        res = self.request_token()
        if not res.get("ok"):
            return None, str(res.get("error") or "Impossible d'obtenir le token")
        el2 = self.vault.snapshot().get("eldorado", {})
        return str(el2.get("access_token") or ""), ""

    def call_api(self, method: str, path: str, payload: Optional[dict] = None, params: Optional[dict] = None) -> dict[str, Any]:
        tok, err = self.ensure_valid_token()
        if not tok:
            return {"ok": False, "error": err}
        url = path if path.startswith("http") else f"https://www.eldorado.gg{path if path.startswith('/') else '/' + path}"
        try:
            resp = _requests_lib().request(
                method.upper(),
                url,
                json=payload,
                params=params,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "swagger": "Swager request",
                },
                timeout=15.0,
            )
            body: Any = None
            try:
                body = resp.json()
            except Exception:
                body = resp.text[:600]
            out: dict[str, Any] = {"ok": resp.ok, "status_code": resp.status_code, "data": body}
            if not resp.ok:
                err_txt = ""
                if isinstance(body, dict):
                    msgs = body.get("messages")
                    if isinstance(msgs, list) and msgs:
                        err_txt = "; ".join(str(x) for x in msgs if x)
                    if not err_txt:
                        err_txt = str(body.get("message") or body.get("error") or body.get("title") or "").strip()
                elif isinstance(body, str):
                    err_txt = body.strip()
                out["error"] = err_txt or f"HTTP {resp.status_code}"
            return out
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def fetch_my_offers_and_learn_image(self, game_id: str = "547") -> dict[str, Any]:
        """Fetch seller's Chess.com account offers and cache mainOfferImage DTO for pure-API publishing."""
        res = self.call_api(
            "GET",
            "/api/v1/account-management/me/offers",
            params={"gameId": game_id, "category": "Account", "pageIndex": 1, "pageSize": 25},
        )
        if not res.get("ok"):
            return res
        data = res.get("data")
        items = data.get("results") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(items, list):
            items = []
        learned = None
        for item in items:
            if not isinstance(item, dict):
                continue
            cand_imgs: list[Any] = [item.get("mainOfferImage")]
            if isinstance(item.get("offerImages"), list):
                cand_imgs.extend(item["offerImages"])
            for img in cand_imgs:
                if isinstance(img, dict) and (img.get("smallImage") or img.get("largeImage") or img.get("originalSizeImage")):
                    learned = img
                    break
            if learned:
                break
        if learned:
            self.vault.update_eldorado({"cached_offer_image": learned})
        return {"ok": True, "count": len(items), "learned_image": learned, "items": items}

    @staticmethod
    def _extract_secret_identity(sec_data: Any) -> dict[str, Any]:
        """
        Extract strict account identity fields from Eldorado `/secret-details`.
        Only single-account structured entries are treated as unambiguous deduplication keys.
        """
        entries: list[Any]
        if isinstance(sec_data, list):
            entries = sec_data
        elif isinstance(sec_data, dict):
            if isinstance(sec_data.get("results"), list):
                entries = sec_data["results"]
            else:
                entries = [sec_data]
        else:
            entries = [sec_data] if sec_data else []

        account_count = len(entries)
        account_login = ""
        email_login = ""
        if account_count == 1 and isinstance(entries[0], dict):
            first = entries[0]
            struct = first.get("structuredDetails") if isinstance(first.get("structuredDetails"), dict) else first
            acc_d = struct.get("accountDetails") if isinstance(struct.get("accountDetails"), dict) else {}
            em_d = struct.get("emailDetails") if isinstance(struct.get("emailDetails"), dict) else {}
            account_login = str(
                acc_d.get("accountLogin")
                or acc_d.get("login")
                or acc_d.get("username")
                or struct.get("accountLogin")
                or ""
            ).strip().lower()
            email_login = str(
                em_d.get("emailLogin")
                or em_d.get("email")
                or struct.get("emailLogin")
                or struct.get("email")
                or ""
            ).strip().lower()

        sec_txt = json.dumps(sec_data) if not isinstance(sec_data, str) else sec_data
        emails = list(dict.fromkeys(
            em.lower() for em in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", sec_txt)
        ))
        all_logins = _extract_order_logins(sec_data if isinstance(sec_data, dict) else {"secretDetails": sec_data})
        for em in emails:
            all_logins.add(em)
        if account_login:
            all_logins.add(account_login)
        if email_login:
            all_logins.add(email_login)

        canonical_email = ""
        if email_login and "@" in email_login:
            canonical_email = email_login
        elif account_login and "@" in account_login:
            canonical_email = account_login
        elif account_count == 1 and len(emails) == 1:
            canonical_email = emails[0]

        canonical_key = canonical_email or (account_login if account_count == 1 and len(account_login) >= 3 and len(emails) <= 1 else "")
        return {
            "account_count": account_count,
            "account_login": account_login,
            "email_login": email_login,
            "emails": emails,
            "all_logins": all_logins,
            "canonical_email": canonical_email,
            "canonical_key": canonical_key,
        }

    def fetch_seller_offers_map(
        self,
        game_id: str = "547",
        states: tuple[str, ...] = ("Active", "Paused"),
        max_pages: int = 50,
    ) -> dict[str, Any]:
        """Fetch seller offers across states (`Active` and `Paused`) and map their `secret-details` identities."""
        collected: list[dict[str, Any]] = []
        seen_ids: dict[str, int] = {}

        def _fetch_state_pages(state_name: Optional[str]) -> dict[str, Any]:
            page_index = 1
            while page_index <= max_pages:
                params: dict[str, Any] = {
                    "gameId": game_id,
                    "category": "Account",
                    "pageIndex": page_index,
                    "pageSize": 50,
                }
                if state_name:
                    params["offerState"] = state_name
                res = self.call_api("GET", "/api/v1/account-management/me/offers", params=params)
                if not res.get("ok"):
                    return {
                        "ok": False,
                        "status_code": int(res.get("status_code") or 0),
                        "error": str(res.get("error") or f"HTTP {res.get('status_code')}"),
                    }
                data = res.get("data")
                items = data.get("results") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                if not isinstance(items, list) or not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    oid = str(item.get("id") or item.get("offerId") or "").strip()
                    st_raw = str(item.get("offerState") or item.get("state") or state_name or "Active").strip()
                    st_low = st_raw.lower()
                    if state_name and st_low and st_low != state_name.lower():
                        # If API ignored offerState filter, still keep valid Active/Paused states without duplicating
                        if st_low not in ("active", "paused"):
                            continue
                    if not state_name and st_low not in ("active", "paused", ""):
                        continue
                    item_copy = dict(item)
                    item_copy["_offer_state"] = "Paused" if st_low == "paused" else "Active"
                    if oid and oid in seen_ids:
                        idx = seen_ids[oid]
                        if collected[idx].get("_offer_state") != "Active" and item_copy["_offer_state"] == "Active":
                            collected[idx] = item_copy
                        continue
                    if oid:
                        seen_ids[oid] = len(collected)
                    collected.append(item_copy)
                if len(items) < 50:
                    break
                page_index += 1
            return {"ok": True}

        fallback_all_queried = False
        for state in states:
            st_res = _fetch_state_pages(state)
            if not st_res.get("ok"):
                if state != "Active" and int(st_res.get("status_code") or 0) in (400, 404, 422) and not fallback_all_queried:
                    fallback_all_queried = True
                    all_res = _fetch_state_pages(None)
                    if all_res.get("ok"):
                        continue
                    return {"ok": False, "error": str(all_res.get("error") or st_res.get("error")), "offers": []}
                return {"ok": False, "error": str(st_res.get("error") or "API offers error"), "offers": []}

        by_id: dict[str, dict[str, Any]] = {}
        login_to_offer_id: dict[str, str] = {}
        login_to_offers: dict[str, list[dict[str, Any]]] = {}
        for o in collected:
            oid = str(o.get("id") or o.get("offerId") or "").strip()
            if not oid:
                continue
            r_sec = self.call_api("GET", f"/api/v1/account-management/me/offers/{oid}/secret-details")
            if r_sec.get("ok"):
                ident = self._extract_secret_identity(r_sec.get("data"))
                o["_secret_ok"] = True
                o["_secret_identity"] = ident
                for key in ident["all_logins"]:
                    login_to_offers.setdefault(key, []).append(o)
                    if key not in login_to_offer_id or o.get("_offer_state") == "Active":
                        login_to_offer_id[key] = oid
            else:
                o["_secret_ok"] = False
                o["_secret_identity"] = {"account_count": 0, "canonical_key": "", "all_logins": set()}
            by_id[oid] = o

        return {
            "ok": True,
            "offers": collected,
            "by_id": by_id,
            "login_to_offer_id": login_to_offer_id,
            "login_to_offers": login_to_offers,
        }

    def fetch_active_offers_map(self, game_id: str = "547") -> dict[str, Any]:
        """Fetch all Active Eldorado offers (paginated) and map their secret-details logins/emails."""
        res = self.fetch_seller_offers_map(game_id=game_id, states=("Active",), max_pages=10)
        if not res.get("ok"):
            return res
        return {
            "ok": True,
            "offers": res.get("offers") or [],
            "by_id": res.get("by_id") or {},
            "login_to_offer_id": res.get("login_to_offer_id") or {},
        }

    def find_existing_offer_for_account(
        self,
        vault_acc: Optional[dict[str, Any]],
        chess_login: str = "",
        username: str = "",
        game_id: str = "547",
    ) -> dict[str, Any]:
        """Check Eldorado for an existing Active or Paused offer matching this account before creating a new offer."""
        el = self.vault.snapshot().get("eldorado", {})
        tok_st = self.token_status()
        if not tok_st.get("has_credentials") and not str(el.get("access_token") or "").strip():
            return {"ok": False, "skipped": True, "reason": "no_credentials", "found": False}

        acc = dict(vault_acc or {})
        cand_keys: list[str] = []
        for raw_val in (
            acc.get("chess_email"),
            acc.get("chess_login"),
            chess_login,
            acc.get("username"),
            username,
        ):
            s = str(raw_val or "").strip().lower()
            if s and s not in cand_keys:
                cand_keys.append(s)
        recorded_oid = str(acc.get("offer_id") or "").strip()

        offers_res = self.fetch_seller_offers_map(game_id=game_id, states=("Active", "Paused"), max_pages=50)
        if not offers_res.get("ok"):
            return {"ok": False, "found": False, "error": str(offers_res.get("error") or "Impossible de vérifier les offres Eldorado")}

        by_id = offers_res.get("by_id") or {}
        login_to_offers = offers_res.get("login_to_offers") or {}
        matches: list[dict[str, Any]] = []
        seen_match_ids: set[str] = set()

        if recorded_oid and recorded_oid in by_id:
            o = by_id[recorded_oid]
            seen_match_ids.add(recorded_oid)
            matches.append(o)

        for key in cand_keys:
            # Match email/login strictly; only match bare username against structured account_login/email_login
            is_email = "@" in key
            for o in login_to_offers.get(key, []):
                oid = str(o.get("id") or o.get("offerId") or "").strip()
                if not oid or oid in seen_match_ids:
                    continue
                if not is_email:
                    ident = o.get("_secret_identity") or {}
                    if key not in (ident.get("account_login"), ident.get("email_login")):
                        continue
                seen_match_ids.add(oid)
                matches.append(o)

        if not matches:
            return {"ok": True, "found": False, "total_checked": len(offers_res.get("offers") or [])}

        matches.sort(key=lambda o: (0 if o.get("_offer_state") == "Active" else 1, str(o.get("id") or o.get("offerId") or "")))
        best = matches[0]
        best_id = str(best.get("id") or best.get("offerId") or "").strip()
        return {
            "ok": True,
            "found": True,
            "offer_id": best_id,
            "state": str(best.get("_offer_state") or "Active"),
            "offer": best,
            "matches": matches,
        }

    def cleanup_duplicate_offers(
        self,
        game_id: str = "547",
        dry_run: bool = True,
        expected_offer_ids: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """
        Detect and safely delete ONLY verified duplicate offers for the exact same Eldorado account secret login.
        Strict safety invariants:
          - Never groups by title/price/ELO; requires verified identical `secret-details` email/login.
          - Skips any offer whose `secret-details` could not be loaded or contains >1 account / quantity > 1.
          - Skips any group with any credential mismatch (`ambiguous`).
          - Always keeps at least 1 offer per group (prioritizing Active over Paused, then vault `offer_id`).
        """
        offers_res = self.fetch_seller_offers_map(game_id=game_id, states=("Active", "Paused"), max_pages=50)
        if not offers_res.get("ok"):
            return {"ok": False, "error": str(offers_res.get("error") or "Impossible de récupérer les offres Eldorado")}

        offers = offers_res.get("offers") or []
        snap_accs = (self.vault.snapshot().get("accounts") or {})
        email_to_pid: dict[str, str] = {}
        vault_offer_ids: set[str] = set()
        for pid, rec in snap_accs.items():
            if not isinstance(rec, dict):
                continue
            v_oid = str(rec.get("offer_id") or "").strip()
            if v_oid:
                vault_offer_ids.add(v_oid)
            for k_field in ("chess_email", "chess_login", "username"):
                val = str(rec.get(k_field) or "").strip().lower()
                if val and val not in email_to_pid:
                    email_to_pid[val] = str(pid)

        grouped: dict[str, list[dict[str, Any]]] = {}
        skipped_unverified = 0
        for o in offers:
            if not o.get("_secret_ok"):
                skipped_unverified += 1
                continue
            ident = o.get("_secret_identity") or {}
            qty = 1
            try:
                qty = int((((o.get("pricing") or {}).get("quantity")) or ((o.get("details") or {}).get("pricing") or {}).get("quantity") or o.get("quantity") or 1))
            except Exception:
                qty = 1
            if int(ident.get("account_count") or 0) != 1 or qty != 1:
                skipped_unverified += 1
                continue
            c_key = str(ident.get("canonical_key") or "").strip().lower()
            if not c_key:
                skipped_unverified += 1
                continue
            grouped.setdefault(c_key, []).append(o)

        expected_set = {str(x).strip() for x in expected_offer_ids if str(x).strip()} if expected_offer_ids is not None else None
        duplicate_groups: list[dict[str, Any]] = []
        to_delete_items: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        skipped_ambiguous = 0

        for c_key, grp in grouped.items():
            if len(grp) < 2:
                continue
            # Pairwise consistency guard: verify zero conflicting email_login or non-email account_login in group
            em_set = {
                str((item.get("_secret_identity") or {}).get("email_login") or "").strip().lower()
                for item in grp
                if str((item.get("_secret_identity") or {}).get("email_login") or "").strip()
            }
            if len(em_set) > 1:
                skipped_ambiguous += len(grp)
                continue
            canon_email = next(iter(em_set), c_key if "@" in c_key else "")
            acc_set = {
                str((item.get("_secret_identity") or {}).get("account_login") or "").strip().lower()
                for item in grp
                if str((item.get("_secret_identity") or {}).get("account_login") or "").strip()
            }
            if len(acc_set) > 1:
                # Allow only if one is the chess email and the other matches our vault username for that email
                pid_match = email_to_pid.get(canon_email or c_key)
                known_vals = {canon_email} if canon_email else set()
                if pid_match and isinstance(snap_accs.get(pid_match), dict):
                    known_vals.add(str(snap_accs[pid_match].get("username") or "").strip().lower())
                    known_vals.add(str(snap_accs[pid_match].get("chess_email") or "").strip().lower())
                    known_vals.add(str(snap_accs[pid_match].get("chess_login") or "").strip().lower())
                if not acc_set.issubset(known_vals):
                    skipped_ambiguous += len(grp)
                    continue

            sorted_grp = sorted(
                grp,
                key=lambda item: (
                    1 if item.get("_offer_state") == "Active" else 0,
                    1 if str(item.get("id") or item.get("offerId") or "").strip() in vault_offer_ids else 0,
                    str(item.get("createdDate") or item.get("createdAt") or item.get("updatedAt") or ""),
                    str(item.get("id") or item.get("offerId") or ""),
                ),
                reverse=True,
            )
            keep_offer = sorted_grp[0]
            keep_id = str(keep_offer.get("id") or keep_offer.get("offerId") or "").strip()
            dup_offers = sorted_grp[1:]
            if expected_set is not None:
                dup_offers = [
                    d for d in dup_offers
                    if str(d.get("id") or d.get("offerId") or "").strip() in expected_set
                ]
                if not dup_offers:
                    continue
            # Hard invariant: never delete the last surviving offer in any group
            assert len(sorted_grp) - len(dup_offers) >= 1
            if not keep_id:
                skipped_ambiguous += len(grp)
                continue

            dup_ids = [str(d.get("id") or d.get("offerId") or "").strip() for d in dup_offers]
            if any(not x or x == keep_id for x in dup_ids):
                skipped_ambiguous += len(grp)
                continue

            duplicate_groups.append({
                "account_key": c_key,
                "keep_offer_id": keep_id,
                "keep_state": str(keep_offer.get("_offer_state") or "Active"),
                "keep_title": str(keep_offer.get("offerTitle") or (keep_offer.get("details") or {}).get("offerTitle") or ""),
                "delete_offer_ids": dup_ids,
                "delete_states": [str(d.get("_offer_state") or "Paused") for d in dup_offers],
            })
            for d in dup_offers:
                to_delete_items.append((d, keep_offer, c_key))

        to_delete_ids = [str(d.get("id") or d.get("offerId") or "").strip() for d, _, _ in to_delete_items]
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "total_offers": len(offers),
                "unique_accounts": len(grouped),
                "duplicate_groups": duplicate_groups,
                "duplicates_count": len(to_delete_ids),
                "to_delete_ids": to_delete_ids,
                "skipped_unverified": skipped_unverified,
                "skipped_ambiguous": skipped_ambiguous,
            }

        deleted_ids: list[str] = []
        errors: list[dict[str, str]] = []
        touched_keeps: dict[str, str] = {}
        for d, keep_offer, c_key in to_delete_items:
            del_id = str(d.get("id") or d.get("offerId") or "").strip()
            keep_id = str(keep_offer.get("id") or keep_offer.get("offerId") or "").strip()
            res_del = self.call_api("DELETE", f"/api/v1/account-management/me/offers/{del_id}")
            if res_del.get("ok"):
                deleted_ids.append(del_id)
                touched_keeps[c_key] = keep_id
            else:
                errors.append({"offer_id": del_id, "error": str(res_del.get("error") or f"HTTP {res_del.get('status_code')}")})

        for c_key, keep_id in touched_keeps.items():
            pid = email_to_pid.get(c_key)
            if pid and keep_id:
                rec = snap_accs.get(pid) or {}
                if str(rec.get("status") or "").lower() != "sold":
                    self.vault.save_account(pid, {
                        "status": "listed",
                        "offer_id": keep_id,
                        "last_listing_url": f"https://www.eldorado.gg/account-offers/{keep_id}",
                    })

        return {
            "ok": len(errors) == 0 or len(deleted_ids) > 0,
            "dry_run": False,
            "total_offers": len(offers),
            "unique_accounts": len(grouped),
            "duplicate_groups": duplicate_groups,
            "duplicates_count": len(to_delete_ids),
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "errors": errors,
            "skipped_unverified": skipped_unverified,
            "skipped_ambiguous": skipped_ambiguous,
        }

    def fetch_seller_orders(self, page_size: int = 50, max_pages: int = 10) -> dict[str, Any]:
        """Query official Eldorado Seller API order endpoints (with cursor pagination) to retrieve sold orders."""
        orders: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        last_err = ""
        cursor: Optional[str] = None
        for page_num in range(1, max_pages + 1):
            params: dict[str, Any] = {"pageSize": page_size}
            if cursor:
                params["cursor"] = cursor
            else:
                params["pageIndex"] = page_num
            res = self.call_api("GET", "/api/v1/orders/me/seller/orders", params=params)
            if not res.get("ok"):
                last_err = str(res.get("error") or f"HTTP {res.get('status_code')}")
                break
            data = res.get("data")
            extracted = _extract_order_items(data)
            if not extracted:
                break
            added_here = 0
            for o in extracted:
                oid = str(o.get("id") or o.get("orderId") or "").strip()
                if oid and oid in seen_ids:
                    continue
                if oid:
                    seen_ids.add(oid)
                orders.append(o)
                added_here += 1
            next_cursor = data.get("nextPageCursor") if isinstance(data, dict) else None
            if next_cursor and str(next_cursor) != str(cursor or ""):
                cursor = str(next_cursor)
                continue
            if len(extracted) < page_size or added_here == 0:
                break

        if not orders:
            res = self.call_api("GET", "/api/v1/orders/me/sold-order-data", params={"pageIndex": 1, "pageSize": page_size})
            if res.get("ok"):
                orders = _extract_order_items(res.get("data"))
            elif not last_err:
                last_err = str(res.get("error") or f"HTTP {res.get('status_code')}")

        if not orders and last_err:
            return {"ok": False, "error": last_err, "orders": []}
        return {"ok": True, "orders": orders}

    def sync_orders_with_vault_and_reserve(
        self,
        profiles: list[dict[str, Any]],
        reserve: Optional[EmailReserveStore] = None,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> dict[str, Any]:
        """Match live Eldorado active offers & sold orders with local accounts accurately (no duplicate-title drops)."""
        fetched = self.fetch_seller_orders()
        if not fetched.get("ok"):
            return fetched

        orders = fetched.get("orders") or []
        snap = self.vault.snapshot()
        accs = snap.get("accounts", {})
        updated_profiles: list[str] = []

        # Build candidate lookup maps for fast exact matching
        pid_by_offer: dict[str, str] = {}
        offer_id_counts: dict[str, int] = {}
        pid_by_email: dict[str, str] = {}
        rec_by_pid: dict[str, dict[str, Any]] = {}
        for p in profiles:
            pid = str(p.get("id") or "")
            if not pid:
                continue
            rec = self.vault.get_account(pid, str(p.get("username") or ""))
            rec_by_pid[pid] = rec
            oid = str(rec.get("offer_id") or "").strip()
            st_l = str(rec.get("status") or "").lower()
            if oid:
                if st_l == "listed" or oid not in pid_by_offer:
                    pid_by_offer[oid] = pid
                if st_l == "listed":
                    offer_id_counts[oid] = offer_id_counts.get(oid, 0) + 1
            lurl = str(rec.get("last_listing_url") or "")
            m_oid = re.search(r"/([0-9a-fA-F-]{8,})/?$", lurl)
            if m_oid:
                pid_by_offer.setdefault(m_oid.group(1), pid)
            for key in ("chess_email", "chess_login", "username"):
                v = str(rec.get(key) or "").strip().lower()
                if v:
                    pid_by_email[v] = pid

        # Fallback: inspect vault-only entries too
        for pid, rec in accs.items():
            if not isinstance(rec, dict) or pid.startswith("sold_archive_"):
                continue
            rec_by_pid.setdefault(pid, rec)
            oid = str(rec.get("offer_id") or "").strip()
            if oid:
                pid_by_offer.setdefault(oid, pid)
                if pid not in {str(p.get("id") or "") for p in profiles} and str(rec.get("status") or "").lower() == "listed":
                    offer_id_counts[oid] = offer_id_counts.get(oid, 0) + 1
            for key in ("chess_email", "chess_login", "username"):
                v = str(rec.get(key) or "").strip().lower()
                if v:
                    pid_by_email.setdefault(v, pid)

        # Pass 0: Reconcile live Active offers (backfill missing offer_id via secret-details email)
        active_pids: set[str] = set()
        active_info = self.fetch_active_offers_map("547")
        if active_info.get("ok"):
            active_by_id: dict[str, dict[str, Any]] = active_info.get("by_id") or {}
            login_to_oid: dict[str, str] = active_info.get("login_to_offer_id") or {}
            for oid, pid in list(pid_by_offer.items()):
                if oid not in active_by_id:
                    continue
                ident_o = (active_by_id.get(oid) or {}).get("_secret_identity") or {}
                is_bundle_oid = offer_id_counts.get(oid, 0) > 1 or int(ident_o.get("account_count") or 0) > 1
                if not is_bundle_oid:
                    active_pids.add(pid)
            for pid, rec in rec_by_pid.items():
                oid = str(rec.get("offer_id") or "").strip()
                if oid and oid in active_by_id:
                    ident_o = (active_by_id.get(oid) or {}).get("_secret_identity") or {}
                    all_logins = ident_o.get("all_logins") or set()
                    acc_logins = {
                        str(rec.get(k) or "").strip().lower()
                        for k in ("chess_email", "chess_login", "username")
                        if str(rec.get(k) or "").strip()
                    }
                    if acc_logins and all_logins and (acc_logins & set(all_logins)):
                        active_pids.add(pid)
            for em_low, oid in login_to_oid.items():
                pid = pid_by_email.get(em_low)
                if not pid:
                    continue
                active_pids.add(pid)
                pid_by_offer.setdefault(oid, pid)
                cur_rec = rec_by_pid.get(pid) or {}
                if str(cur_rec.get("offer_id") or "").strip() != oid:
                    patch = {
                        "offer_id": oid,
                        "last_listing_url": f"https://www.eldorado.gg/account-offers/{oid}",
                    }
                    if str(cur_rec.get("status") or "").lower() not in ("sold", "listed"):
                        patch["status"] = "listed"
                    self.vault.save_account(pid, patch)
                    cur_rec.update(patch)
                    rec_by_pid[pid] = cur_rec

        # Track already-claimed order_ids (1-to-1 invariant so two accounts never share one order_id)
        claimed_order_ids: set[str] = set()
        for pid, rec in rec_by_pid.items():
            if str(rec.get("status") or "").lower() == "sold":
                existing_ord = str(rec.get("eldorado_order_id") or "").strip()
                if existing_ord:
                    claimed_order_ids.add(existing_ord)

        def _order_state_low(order: dict[str, Any]) -> str:
            raw_state = order.get("orderState") or order.get("status") or order.get("state") or ""
            if isinstance(raw_state, dict):
                raw_state = raw_state.get("state") or raw_state.get("status") or ""
            return str(raw_state).lower()

        def _order_title_low(order: dict[str, Any]) -> str:
            offer = order.get("offer") if isinstance(order.get("offer"), dict) else {}
            ood = order.get("orderOfferDetails") if isinstance(order.get("orderOfferDetails"), dict) else {}
            return str(
                order.get("offerTitle")
                or ood.get("offerTitle")
                or ood.get("title")
                or offer.get("offerTitle")
                or offer.get("title")
                or ""
            ).strip().lower()

        def _mark_sold(pid: str, order: dict[str, Any], order_id: str) -> None:
            rec = self.vault.get_account(pid)
            already_sold = str(rec.get("status") or "").lower() == "sold" and str(rec.get("eldorado_order_id") or "") == order_id
            if already_sold:
                return
            sold_ts = str(
                order.get("completedDate")
                or order.get("createdDate")
                or order.get("orderDate")
                or datetime.now().isoformat(timespec="seconds")
            )
            self.vault.save_account(pid, {
                "status": "sold",
                "eldorado_order_id": order_id,
                "sold_at": sold_ts,
                "eldorado_sent_at": sold_ts,
            })
            rec["status"] = "sold"
            rec["eldorado_order_id"] = order_id
            rec_by_pid[pid] = rec
            claimed_order_ids.add(order_id)
            if reserve is not None:
                target_res = rec.get("reserve_id") or rec.get("chess_email") or ""
                if target_res:
                    reserve.mark_delivered_eldorado(target_res, order_id=order_id)
            updated_profiles.append(pid)
            if log_fn:
                log_fn(f"Commande Eldorado #{order_id} détectée → {rec.get('username') or pid} passé en Vendu !", "ok")

        # Pass 1: Strict match by offer_id or exact login/email
        unmatched_orders: list[dict[str, Any]] = []
        cancelled_order_ids: set[str] = set()
        active_order_pids: set[str] = set()
        for order in orders:
            order_id = str(order.get("id") or order.get("orderId") or "").strip()
            state = _order_state_low(order)
            if any(bad in state for bad in ("cancel", "refund", "disputed_refund")):
                if order_id:
                    cancelled_order_ids.add(order_id)
                continue
            if not order_id:
                continue

            matched_pid = ""
            offer_id = _extract_order_offer_id(order)
            for cand in _extract_order_logins(order):
                if cand in pid_by_email:
                    matched_pid = pid_by_email[cand]
                    break
            if not matched_pid and offer_id and offer_id in pid_by_offer and offer_id_counts.get(offer_id, 0) <= 1:
                matched_pid = pid_by_offer[offer_id]
            if matched_pid:
                active_order_pids.add(matched_pid)
                if matched_pid not in active_pids:
                    _mark_sold(matched_pid, order, order_id)
                continue
            if order_id not in claimed_order_ids:
                unmatched_orders.append(order)

        # Pass 2: 1-to-1 title match ONLY for non-active, non-banned local 'listed' accounts
        # (protects live Active accounts like a surviving duplicate Blitz Elo offer from false sold flips!)
        unmatched_by_title: dict[str, list[dict[str, Any]]] = {}
        for order in unmatched_orders:
            t_low = _order_title_low(order)
            if t_low:
                unmatched_by_title.setdefault(t_low, []).append(order)

        listed_by_title: dict[str, list[str]] = {}
        for pid, rec in rec_by_pid.items():
            if pid in active_pids:
                continue
            if rec.get("banned"):
                continue
            st_low = str(rec.get("status") or "").lower()
            if st_low != "listed":
                continue
            t_low = str(rec.get("title") or "").strip().lower()
            if t_low:
                listed_by_title.setdefault(t_low, []).append(pid)

        for t_low, cand_pids in listed_by_title.items():
            ord_list = [o for o in (unmatched_by_title.get(t_low) or []) if str(o.get("id") or o.get("orderId") or "").strip() not in claimed_order_ids]
            if not ord_list:
                continue
            # Require either exact single match OR enough unclaimed orders for all remaining non-active listed accounts
            if len(cand_pids) == 1 or len(ord_list) >= len(cand_pids):
                for pid, order in zip(sorted(cand_pids), ord_list):
                    order_id = str(order.get("id") or order.get("orderId") or "").strip()
                    if order_id and order_id not in claimed_order_ids:
                        active_order_pids.add(pid)
                        _mark_sold(pid, order, order_id)

        # Pass 3: Automatically revert 'sold' accounts whose matched Eldorado order was cancelled/refunded
        if cancelled_order_ids:
            for pid, rec in list(rec_by_pid.items()):
                if pid in active_pids or pid in active_order_pids or rec.get("banned"):
                    continue
                if str(rec.get("status") or "").lower() != "sold":
                    continue
                ord_id = str(rec.get("eldorado_order_id") or "").strip()
                if not ord_id or ord_id not in cancelled_order_ids:
                    continue
                self.vault.save_account(pid, {
                    "status": "ready",
                    "eldorado_order_id": "",
                    "sold_at": "",
                    "eldorado_sent_at": "",
                    "offer_id": "",
                    "last_listing_url": "",
                })
                if reserve is not None and hasattr(reserve, "revert_cancelled_delivery"):
                    target_res = rec.get("reserve_id") or rec.get("chess_email") or ""
                    if target_res:
                        reserve.revert_cancelled_delivery(target_res, order_id=ord_id)
                updated_profiles.append(pid)
                if log_fn:
                    log_fn(f"Commande Eldorado #{ord_id} annulée → {rec.get('username') or pid} remis en Prêt !", "info")

        self.vault.update_eldorado({"orders_synced_at": datetime.now().isoformat(timespec="seconds")})
        return {
            "ok": True,
            "orders_checked": len(orders),
            "active_offers_checked": len(active_info.get("offers") or []) if active_info.get("ok") else -1,
            "updated_count": len(updated_profiles),
            "updated_profiles": updated_profiles,
        }

    @staticmethod
    def _build_structured_delivery_item(draft: dict[str, Any]) -> dict[str, Any]:
        """Build a single Eldorado `StructuredDetailsPrivateDTO` payload for account offers."""
        delivery_item: dict[str, Any] = {
            "accountDetails": {
                "accountLogin": str(draft.get("chess_login") or draft.get("chess_email") or draft.get("username") or ""),
                "accountPassword": str(draft.get("chess_password") or ""),
            },
            "emailDetails": {
                "emailProviderUrl": str(draft.get("mail_provider_url") or ""),
                "emailLogin": str(draft.get("chess_email") or ""),
                "emailPassword": str(draft.get("mail_password") or ""),
            },
            "additionalInfo": str(draft.get("additional_info") or draft.get("mail_provider_url") or ""),
        }
        mfa_login = str(draft.get("mfa_login") or "").strip()
        if mfa_login:
            delivery_item["mfaDetails"] = {
                "mfaLogin": mfa_login,
                "mfaPassword": str(draft.get("mfa_password") or ""),
            }
        return delivery_item

    def _find_matching_secret_detail_id(self, offer_id: str, draft: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        """Fetch an offer's secret-details items and find the detail_id matching draft credentials."""
        r_sec = self.call_api("GET", f"/api/v1/account-management/me/offers/{offer_id}/secret-details")
        if not r_sec.get("ok"):
            return "", []
        raw_items = r_sec.get("data") if isinstance(r_sec.get("data"), list) else []
        sec_items = [x for x in raw_items if isinstance(x, dict)]
        cand_keys = {
            str(draft.get(k) or "").strip().lower()
            for k in ("chess_email", "chess_login", "username")
            if str(draft.get(k) or "").strip()
        }
        for item in sec_items:
            sd = item.get("structuredDetails") if isinstance(item.get("structuredDetails"), dict) else {}
            item_keys = {
                str((sd.get("accountDetails") or {}).get("accountLogin") or "").strip().lower(),
                str((sd.get("emailDetails") or {}).get("emailLogin") or "").strip().lower(),
            }
            item_keys.discard("")
            if cand_keys and (cand_keys & item_keys):
                return str(item.get("id") or ""), sec_items
        return "", sec_items

    def _find_live_bundle_offer_id(
        self,
        *,
        map_key: str,
        tier_key: str,
        title_needles: tuple[str, ...],
    ) -> tuple[str, str]:
        """Find an Active or Paused Eldorado consolidated bundle offer by stored id or title needles."""
        el_cfg = self.vault.snapshot().get("eldorado", {}) or {}
        stored_map = el_cfg.get(map_key) if isinstance(el_cfg.get(map_key), dict) else {}
        stored_oid = str(stored_map.get(tier_key) or "").strip()

        r_off = self.fetch_seller_offers_map(game_id="547", states=("Active", "Paused", "Offline"), max_pages=10)
        if not r_off.get("ok"):
            # On transient API/network errors, keep reusing the known stored bundle ID instead of spawning a duplicate.
            if stored_oid:
                return stored_oid, "Active"
            return "", ""
        by_id = r_off.get("by_id") or {}
        if stored_oid and stored_oid in by_id:
            o = by_id[stored_oid]
            return stored_oid, str(o.get("_offer_state") or "Active")

        needles = tuple(n.lower() for n in title_needles if n)
        matches: list[tuple[int, str, str]] = []
        for o in (r_off.get("offers") or []):
            if not isinstance(o, dict):
                continue
            oid = str(o.get("id") or o.get("offerId") or "").strip()
            if not oid:
                continue
            det = o.get("details") if isinstance(o.get("details"), dict) else o
            t_low = str(det.get("offerTitle") or o.get("offerTitle") or o.get("title") or "").strip().lower()
            if any(nd in t_low for nd in needles):
                st = str(o.get("_offer_state") or "Active")
                matches.append((0 if st == "Active" else 1, oid, st))
        if not matches:
            return "", ""
        matches.sort(key=lambda item: (item[0], item[1]))
        return matches[0][1], matches[0][2]

    def _find_live_fresh_bundle_offer_id(self, init_elo: int) -> tuple[str, str]:
        """Find an Active or Paused Eldorado Fresh offer matching `init_elo` (800 or 1500)."""
        return self._find_live_bundle_offer_id(
            map_key="fresh_bundle_offers",
            tier_key=str(init_elo),
            title_needles=(f"{init_elo} elo fresh", f"fresh {init_elo} elo"),
        )

    def _find_live_opening_loss_bundle_offer_id(self, blitz_elo: int) -> tuple[str, str]:
        """Find an Active or Paused Eldorado opening-loss bundle offer matching tier 1200+ or 1300+."""
        tier_elo = opening_loss_bundle_tier(blitz_elo)
        return self._find_live_bundle_offer_id(
            map_key="opening_loss_bundle_offers",
            tier_key=str(tier_elo),
            title_needles=(f"{tier_elo}+ blitz",),
        )

    def _create_or_add_bundle_offer(
        self,
        draft: dict[str, Any],
        *,
        map_key: str,
        tier_key: str,
        label: str,
        title_needles: tuple[str, ...],
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> dict[str, Any]:
        """
        Add an account to an existing consolidated Eldorado bundle offer (shared stock),
        or create that tier's storefront offer if none exists yet.
        Serialized with `_fresh_bundle_lock` so parallel publishes never spawn duplicate offers.
        """
        lock = getattr(self, "_fresh_bundle_lock", None)
        if lock is None:
            lock = threading.RLock()
            try:
                self._fresh_bundle_lock = lock
            except Exception:
                pass
        with lock:
            bundle_oid, bundle_state = self._find_live_bundle_offer_id(
                map_key=map_key,
                tier_key=tier_key,
                title_needles=title_needles,
            )
            delivery_item = self._build_structured_delivery_item(draft)

            if bundle_oid:
                existing_did, sec_items = self._find_matching_secret_detail_id(bundle_oid, draft)
                if existing_did:
                    if log_fn:
                        log_fn(f"Compte déjà présent dans le stock {label} (offer={bundle_oid}).", "info")
                    return {
                        "ok": True,
                        "bundled": True,
                        "offer_id": bundle_oid,
                        "account_detail_id": existing_did,
                        "stock_count": len(sec_items),
                        "listing_url": f"https://www.eldorado.gg/account-offers/{bundle_oid}",
                    }
                res_add = self.call_api(
                    "POST",
                    f"/api/v1/account-management/me/offers/{bundle_oid}/secret-details",
                    payload={"structuredDetails": delivery_item},
                )
                if not res_add.get("ok"):
                    time.sleep(0.8)
                    res_add = self.call_api(
                        "POST",
                        f"/api/v1/account-management/me/offers/{bundle_oid}/secret-details",
                        payload={"structuredDetails": delivery_item},
                    )
                if res_add.get("ok"):
                    if bundle_state in ("Paused", "Offline"):
                        self.call_api("PUT", f"/api/v1/account-management/me/offers/{bundle_oid}/resume")
                    d_data = res_add.get("data")
                    detail_id = str(d_data.get("id") or "") if isinstance(d_data, dict) else ""
                    if not detail_id:
                        detail_id, sec_after = self._find_matching_secret_detail_id(bundle_oid, draft)
                        stock_cnt = len(sec_after)
                    else:
                        stock_cnt = len(sec_items) + 1
                    el_cfg = self.vault.snapshot().get("eldorado", {}) or {}
                    b_map = dict(el_cfg.get(map_key) or {}) if isinstance(el_cfg.get(map_key), dict) else {}
                    b_map[tier_key] = bundle_oid
                    self.vault.update_eldorado({map_key: b_map})
                    return {
                        "ok": True,
                        "bundled": True,
                        "offer_id": bundle_oid,
                        "account_detail_id": detail_id,
                        "stock_count": stock_cnt,
                        "listing_url": f"https://www.eldorado.gg/account-offers/{bundle_oid}",
                    }
                err_msg = str(res_add.get("error") or res_add.get("message") or f"HTTP {res_add.get('status_code') or '?'}")
                if log_fn:
                    log_fn(
                        f"Échec ajout au stock {label} existant ({bundle_oid}) : {err_msg} — création de doublon bloquée.",
                        "warn",
                    )
                return {
                    "ok": False,
                    "bundled": True,
                    "offer_id": bundle_oid,
                    "duplicate_prevented": True,
                    "error": err_msg,
                }

            res_new = self.create_account_offer(draft)
            if not res_new.get("ok"):
                return res_new
            new_oid = extract_offer_id_from_response(res_new)
            detail_id = ""
            if new_oid:
                detail_id, _ = self._find_matching_secret_detail_id(new_oid, draft)
                el_cfg = self.vault.snapshot().get("eldorado", {}) or {}
                b_map = dict(el_cfg.get(map_key) or {}) if isinstance(el_cfg.get(map_key), dict) else {}
                b_map[tier_key] = new_oid
                self.vault.update_eldorado({map_key: b_map})
            res_out = dict(res_new)
            res_out["bundled"] = True
            res_out["created_new_bundle"] = True
            res_out["offer_id"] = new_oid
            res_out["account_detail_id"] = detail_id
            res_out["stock_count"] = 1
            res_out["listing_url"] = f"https://www.eldorado.gg/account-offers/{new_oid}" if new_oid else ""
            return res_out

    def create_or_add_fresh_bundle_offer(
        self,
        draft: dict[str, Any],
        init_elo: int,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> dict[str, Any]:
        """Publish a Fresh (800 or 1500 ELO) account into the consolidated tier offer (shared stock)."""
        tier_elo = 800 if int(init_elo or 0) == 800 else 1500
        return self._create_or_add_bundle_offer(
            draft,
            map_key="fresh_bundle_offers",
            tier_key=str(tier_elo),
            label=f"Fresh {tier_elo} ELO",
            title_needles=(f"{tier_elo} elo fresh", f"fresh {tier_elo} elo"),
            log_fn=log_fn,
        )

    def create_or_add_opening_loss_bundle_offer(
        self,
        draft: dict[str, Any],
        blitz_elo: int,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> dict[str, Any]:
        """Publish an opening-loss (1200+ or 1300+) account into the consolidated $0.08 tier offer."""
        tier_elo = opening_loss_bundle_tier(blitz_elo)
        return self._create_or_add_bundle_offer(
            draft,
            map_key="opening_loss_bundle_offers",
            tier_key=str(tier_elo),
            label=f"{tier_elo}+ Blitz",
            title_needles=(f"{tier_elo}+ blitz",),
            log_fn=log_fn,
        )

    def create_account_offer(self, draft: dict[str, Any], dedup_remote: bool = False) -> dict[str, Any]:
        """Create a Chess.com Account offer directly via official Eldorado Seller API (concurrency-safe)."""
        inflight_key = (
            str(draft.get("chess_email") or "").strip().lower()
            or str(draft.get("chess_login") or "").strip().lower()
            or str(draft.get("username") or "").strip().lower()
        )
        lock = getattr(self, "_publish_op_lock", None)
        inflight = getattr(self, "_inflight_publish_keys", None)
        if lock is not None and isinstance(inflight, set) and inflight_key:
            with lock:
                if inflight_key in inflight:
                    return {
                        "ok": False,
                        "duplicate": True,
                        "error": f"Publication déjà en cours pour {inflight_key} (doublon bloqué).",
                    }
                inflight.add(inflight_key)

        try:
            if dedup_remote:
                dup = self.find_existing_offer_for_account(
                    draft,
                    chess_login=str(draft.get("chess_login") or ""),
                    username=str(draft.get("username") or ""),
                )
                if dup.get("found"):
                    oid = str(dup.get("offer_id") or "")
                    st_lbl = str(dup.get("state") or "Active")
                    return {
                        "ok": False,
                        "duplicate": True,
                        "offer_id": oid,
                        "state": st_lbl,
                        "error": f"Offre déjà existante sur Eldorado (id={oid or '?'}, état={st_lbl}) — doublon bloqué.",
                    }
                if not dup.get("ok") and not dup.get("skipped"):
                    return {
                        "ok": False,
                        "error": f"Vérification anti-doublon Eldorado impossible : {dup.get('error')}",
                    }

            snap = self.vault.snapshot().get("eldorado", {})
            cached_img = snap.get("cached_offer_image")
            if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
                learned_res = self.fetch_my_offers_and_learn_image("547")
                cached_img = learned_res.get("learned_image") if learned_res.get("ok") else None

            if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
                return {
                    "ok": False,
                    "needs_browser_image": True,
                    "error": "Aucune image Eldorado en cache : publie ou pré-remplis d'abord une offre via Chrome (+ Logo) pour mettre le logo en cache.",
                }

            is_instant = str(draft.get("delivery_type") or "instant").lower() != "manual"
            details: dict[str, Any] = {
                "offerTitle": str(draft.get("title") or "")[:140],
                "description": str(draft.get("description") or "")[:2000],
                "guaranteedDeliveryTime": "Instant" if is_instant else "Minute20",
                "hasOriginalEmail": str(draft.get("original_email") or "Yes").lower() == "yes",
                "mainOfferImage": cached_img,
                "offerImages": [cached_img],
                "pricing": {
                    "quantity": 1,
                    "minQuantity": 1,
                    "pricePerUnit": {
                        "amount": round(float(draft.get("price") or 19.99), 2),
                        # Eldorado Seller API accepts USD only for account offers regardless of UI display currency
                        "currency": "USD",
                    },
                },
            }

            payload: dict[str, Any] = {
                "details": details,
                "augmentedGame": {
                    "gameId": "547",
                    "category": "Account",
                },
            }
            if is_instant:
                payload["accountDeliveryDetails"] = [self._build_structured_delivery_item(draft)]
            return self.call_api("POST", "/api/v1/account-management/me/offers", payload=payload)
        finally:
            if lock is not None and isinstance(inflight, set) and inflight_key:
                with lock:
                    inflight.discard(inflight_key)

    def remove_active_offer_for_account(
        self,
        vault_acc: dict[str, Any],
        allow_sold_manual: bool = False,
    ) -> dict[str, Any]:
        """
        Find and delete (fallback: pause) the matching Active Eldorado offer (or single stock entry
        when part of a Fresh multi-account bundle) for a banned or manually-marked-sold account.
        """
        if not isinstance(vault_acc, dict):
            return {"ok": False, "error": "Compte invalide"}
        if not allow_sold_manual and str(vault_acc.get("status") or "").lower() == "sold":
            return {"ok": False, "skipped": "sold"}
        if not self.token_status().get("has_credentials"):
            return {"ok": False, "skipped": "no_credentials"}

        target_logins = {
            str(vault_acc.get(k) or "").strip().lower()
            for k in ("chess_email", "chess_login", "username")
            if str(vault_acc.get(k) or "").strip()
        }
        stored_oid = str(vault_acc.get("offer_id") or "").strip()
        if not stored_oid:
            lurl = str(vault_acc.get("last_listing_url") or "")
            m_oid = re.search(r"/([0-9a-fA-F-]{8,})/?$", lurl)
            if m_oid:
                stored_oid = m_oid.group(1)

        matched_oid = stored_oid
        matched_detail_id = str(vault_acc.get("account_detail_id") or "").strip()
        matched_sec_items: list[dict[str, Any]] = []

        is_bundled_flag = bool(vault_acc.get("fresh_bundle") or vault_acc.get("opening_loss_bundle"))
        if matched_oid:
            snap_r = self.vault.snapshot()
            el_r = snap_r.get("eldorado") or {}
            bundle_oids: set[str] = set()
            for map_k in ("fresh_bundle_offers", "opening_loss_bundle_offers"):
                b_offers = el_r.get(map_k) or {}
                if isinstance(b_offers, dict):
                    bundle_oids.update(str(v or "").strip() for v in b_offers.values() if str(v or "").strip())
            shared_count = sum(
                1 for a in (snap_r.get("accounts") or {}).values()
                if isinstance(a, dict) and str(a.get("offer_id") or "").strip() == matched_oid
            )
            if is_bundled_flag or bool(matched_detail_id) or matched_oid in bundle_oids or shared_count > 1:
                found_did, matched_sec_items = self._find_matching_secret_detail_id(matched_oid, vault_acc)
                if found_did:
                    matched_detail_id = found_did
        else:
            r_off = self.call_api("GET", "/api/v1/account-management/me/offers", params={"pageSize": 50})
            if not r_off.get("ok"):
                return {"ok": False, "error": str(r_off.get("error") or "Impossible de lister les offres Eldorado")}
            data = r_off.get("data") or {}
            items = data.get("results") if isinstance(data, dict) else (data if isinstance(data, list) else [])
            active_offers = [
                o for o in items
                if isinstance(o, dict) and str(o.get("offerState") or o.get("state") or "").lower() == "active" and o.get("id")
            ]
            for o in active_offers:
                oid = str(o.get("id") or "").strip()
                if not oid:
                    continue
                found_did, sec_items = self._find_matching_secret_detail_id(oid, vault_acc)
                if found_did or (target_logins and sec_items):
                    for item in sec_items:
                        sd = item.get("structuredDetails") if isinstance(item.get("structuredDetails"), dict) else {}
                        cands = {
                            str((sd.get("accountDetails") or {}).get("accountLogin") or "").strip().lower(),
                            str((sd.get("emailDetails") or {}).get("emailLogin") or "").strip().lower(),
                        }
                        cands.discard("")
                        if target_logins and (target_logins & cands):
                            matched_oid = oid
                            matched_detail_id = str(item.get("id") or found_did or "")
                            matched_sec_items = sec_items
                            break
                if matched_oid:
                    break

        if not matched_oid:
            return {"ok": True, "removed": False, "reason": "no_active_offer_found"}

        # Multi-account bundle safety: never delete the whole bundle offer if >1 accounts are stocked inside
        if len(matched_sec_items) > 1 or (is_bundled_flag and matched_detail_id):
            if matched_detail_id:
                r_del_item = self.call_api(
                    "DELETE",
                    f"/api/v1/account-management/me/offers/{matched_oid}/secret-details/{matched_detail_id}",
                )
                if r_del_item.get("ok"):
                    return {"ok": True, "removed": True, "action": "deleted_detail", "offer_id": matched_oid, "account_detail_id": matched_detail_id}
                err_item = str(r_del_item.get("error") or "")
                err_item_low = err_item.lower()
                if (
                    int(r_del_item.get("status_code") or 0) == 404
                    or "were not found" in err_item_low
                    or "already reserved" in err_item_low
                    or "already sold" in err_item_low
                    or "not found" in err_item_low
                ):
                    return {
                        "ok": True,
                        "removed": False,
                        "action": "deleted_detail",
                        "reason": "detail_already_reserved_or_sold",
                        "offer_id": matched_oid,
                        "account_detail_id": matched_detail_id,
                    }
                return {
                    "ok": False,
                    "removed": False,
                    "offer_id": matched_oid,
                    "error": err_item or "Échec suppression du compte dans l'annonce groupée",
                }
            if len(matched_sec_items) > 1:
                return {"ok": True, "removed": False, "reason": "bundle_detail_not_found"}

        r_del = self.call_api("DELETE", f"/api/v1/account-management/me/offers/{matched_oid}")
        if r_del.get("ok"):
            return {"ok": True, "removed": True, "action": "deleted", "offer_id": matched_oid}
        err_del_low = str(r_del.get("error") or "").lower()
        if int(r_del.get("status_code") or 0) == 404 or "were not found" in err_del_low or "not found" in err_del_low:
            return {"ok": True, "removed": False, "reason": "no_active_offer_found", "offer_id": matched_oid}
        r_pause = self.call_api("PUT", f"/api/v1/account-management/me/offers/{matched_oid}/pause")
        if r_pause.get("ok"):
            return {"ok": True, "removed": True, "action": "paused", "offer_id": matched_oid}
        return {
            "ok": False,
            "removed": False,
            "offer_id": matched_oid,
            "error": str(r_del.get("error") or r_pause.get("error") or "Échec suppression/pause"),
        }

    def switch_online(self) -> dict[str, Any]:
        """Ensure the seller account is switched Online via Eldorado's official Seller API."""
        st = self.token_status()
        if not st.get("has_credentials"):
            return {"ok": False, "skipped": True, "reason": "no_credentials"}
        res = self.call_api("PUT", "/api/offerUser/me/switchOnline")
        if res.get("ok"):
            return {"ok": True, "already_online": False, "status_code": int(res.get("status_code") or 200)}
        err_low = str(res.get("error") or "").lower()
        data_txt = str(res.get("data") or "").lower()
        if int(res.get("status_code") or 0) == 400 and ("already online" in err_low or "already online" in data_txt):
            return {"ok": True, "already_online": True, "status_code": 400}
        return {
            "ok": False,
            "status_code": int(res.get("status_code") or 0),
            "error": str(res.get("error") or "Échec passage en ligne Eldorado"),
        }

    def update_account_offer_price(self, offer_id: str, new_price_usd: float) -> dict[str, Any]:
        """Update the USD price of an existing Eldorado Account offer via the official Seller API."""
        oid = str(offer_id or "").strip()
        if not oid:
            return {"ok": False, "error": "offer_id manquant"}
        try:
            amt = round(max(0.05, float(new_price_usd)), 2)
        except Exception:
            return {"ok": False, "error": "Prix invalide"}
        st = self.token_status()
        if not st.get("has_credentials"):
            return {"ok": False, "skipped": True, "error": "Identifiants API Eldorado manquants"}
        path = f"/api/v1/account-management/me/offers/{oid}/price"
        r = self.call_api("PUT", path, payload={"pricePerUnit": {"amount": amt, "currency": "USD"}})
        if not r.get("ok") and int(r.get("status_code") or 0) == 400:
            r2 = self.call_api("PUT", path, payload={"amount": amt, "currency": "USD"})
            if r2.get("ok"):
                return r2
        return r

    def create_arbitrage_account_offer(
        self,
        *,
        game_id: str,
        title: str,
        description: str,
        price_usd: float,
        login: str,
        password: str,
        email: str = "",
        email_password: str = "",
        additional_note: str = "",
        has_original_email: bool = True,
        instant_delivery: bool = True,
        floor_price_usd: float = 0.0,
    ) -> dict[str, Any]:
        """Create a non-Chess Eldorado Account offer (strictly enforcing price >= floor_price_usd)."""
        gid = str(game_id or "").strip()
        if not gid:
            return {"ok": False, "error": "game_id Eldorado manquant"}
        try:
            amt = round(float(price_usd), 2)
            floor_amt = round(max(0.0, float(floor_price_usd or 0.0)), 2)
        except Exception:
            return {"ok": False, "error": "Prix invalide"}
        if amt <= 0:
            return {"ok": False, "error": "Le prix doit être strictement positif."}
        if floor_amt > 0 and amt < floor_amt:
            return {
                "ok": False,
                "blocked_floor": True,
                "error": f"Publication bloquée : prix ${amt:.2f} inférieur au prix plancher ${floor_amt:.2f}.",
            }
        snap = self.vault.snapshot().get("eldorado", {})
        cached_img = snap.get("cached_offer_image")
        if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
            learned = self.fetch_my_offers_and_learn_image(gid)
            cached_img = learned.get("learned_image") if learned.get("ok") else None
        if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
            learned_fb = self.fetch_my_offers_and_learn_image("547")
            cached_img = learned_fb.get("learned_image") if learned_fb.get("ok") else None
        if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
            return {
                "ok": False,
                "needs_browser_image": True,
                "error": "Aucune image Eldorado en cache : ouvre d'abord une offre dans Eldorado pour mettre une image en cache.",
            }
        details: dict[str, Any] = {
            "offerTitle": str(title or "").strip()[:140],
            "description": str(description or "").strip()[:2000],
            "guaranteedDeliveryTime": "Instant" if instant_delivery else "Minute20",
            "hasOriginalEmail": bool(has_original_email),
            "mainOfferImage": cached_img,
            "offerImages": [cached_img],
            "pricing": {
                "quantity": 1,
                "minQuantity": 1,
                "pricePerUnit": {"amount": amt, "currency": "USD"},
            },
        }
        payload: dict[str, Any] = {
            "details": details,
            "augmentedGame": {"gameId": gid, "category": "Account"},
        }
        if instant_delivery:
            if not str(login or "").strip() or not str(password or "").strip():
                return {"ok": False, "error": "Login et mot de passe requis pour l'Instant Delivery."}
            note = str(additional_note or "").strip()
            if email and email_password and email not in note:
                extra = f"Email: {email} | Email Password: {email_password}"
                note = f"{extra}\n{note}".strip()
            payload["accountDeliveryDetails"] = [{
                "login": str(login).strip(),
                "password": str(password),
                "additionalInfo": note[:1000],
            }]
        return self.call_api("POST", "/api/v1/account-management/me/offers", payload=payload)
