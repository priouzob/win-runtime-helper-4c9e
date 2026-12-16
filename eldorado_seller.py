# Chess Assistant Pro - eldorado_seller.py
from __future__ import annotations

import email as email_stdlib
import imaplib
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from websockets.sync.client import connect as ws_connect

from account_creator import AccountCreationManager, build_register_step_js, collect_vault_used_emails, sync_vault_into_reserve
from board_reader import ChessComReader, _find_cdp_port_owning_dir, close_cdp_browser
from config import BASE_DIR
from email_reserve import EmailReserveStore

ELDORADO_CDP_PORT = 9233
ELDORADO_TOKEN_URL = "https://eldorado.gg/api/authentication/seller/token"
ELDORADO_BASE_URL = "https://www.eldorado.gg"
ELDORADO_SELL_URL = "https://www.eldorado.gg/sell/offer/Account/547"
ELDORADO_SELLER_API_URL = "https://www.eldorado.gg/dashboard/seller-api"
ELDORADO_SWAGGER_URL = "https://www.eldorado.gg/swagger/seller/index.html"
DEFAULT_OFFER_LOGO = BASE_DIR / "assets" / "offer_logo.jpg"


def _infer_mail_provider_url(email: str) -> str:
    em = (email or "").strip().lower()
    if "@" not in em:
        return ""
    dom = em.split("@", 1)[1]
    if "gmail" in dom or "googlemail" in dom:
        return "https://mail.google.com"
    if any(k in dom for k in ("outlook", "hotmail", "live.", "msn.")):
        return "https://outlook.live.com"
    if "yahoo" in dom:
        return "https://mail.yahoo.com"
    if "proton" in dom or "pm.me" in dom:
        return "https://mail.proton.me/"
    if "gmx" in dom:
        return "https://www.gmx.com/"
    if "icloud" in dom or "me.com" in dom:
        return "https://www.icloud.com/mail/"
    return f"https://{dom}/"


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
            "title_template": "♞ {best_mode} {elo_floor}+",
            "desc_template": "",
            "swagger_endpoints": {},
            "swagger_synced_at": "",
            "cached_offer_image": None,
            "imap_host": "imap.gmail.com",
            "imap_email": "",
            "imap_password": "",
        },
        "accounts": {},
    }


def _extract_verification_code(text: str) -> str:
    """Extract a 4-8 digit verification code from email or webmail text."""
    txt = str(text or "")
    for pat in (
        r"(?:code|verification|vérification|otp|pin)\s*(?:is|est|:)?\s*([0-9]{4,8})",
        r"\b([0-9]{6})\b",
    ):
        m = re.search(pat, txt, flags=re.IGNORECASE)
        if m:
            return m.group(1)
    return ""


_LEGACY_V1_TITLE = "Chess.com Account | {best_elo} {best_mode} ELO | Full Access (Email + Password)"
_LEGACY_V1_DESC = (
    "Chess.com account ready to play:\n"
    "- Username: {username}\n"
    "- Ratings: {ratings_line}\n"
    "- Clean account, full email & Chess.com access included\n"
    "- Instant automatic delivery after payment"
)


class SellerVault:
    """Thread-safe local JSON vault for Chess.com sale credentials and Eldorado API settings."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or (BASE_DIR / "seller_vault.json")
        self._lock = threading.Lock()
        self._data: dict[str, Any] = _default_vault()
        self.load()

    def load(self) -> dict[str, Any]:
        with self._lock:
            base = _default_vault()
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        if isinstance(raw.get("eldorado"), dict):
                            base["eldorado"].update(raw["eldorado"])
                        if isinstance(raw.get("accounts"), dict):
                            base["accounts"] = raw["accounts"]
                except Exception:
                    logging.warning("seller_vault.json illisible, réinitialisation en mémoire")
            if base["eldorado"].get("title_template") == _LEGACY_V1_TITLE:
                base["eldorado"]["title_template"] = "♞ {best_mode} {elo_floor}+"
            if base["eldorado"].get("desc_template") == _LEGACY_V1_DESC:
                base["eldorado"]["desc_template"] = ""
            self._data = base
            return json.loads(json.dumps(self._data))

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))

    def update_eldorado(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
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
            ):
                if key in patch:
                    el[key] = patch[key]
            self._save_locked()
            return json.loads(json.dumps(el))

    def get_account(self, profile_id: str, username: str = "") -> dict[str, Any]:
        with self._lock:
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
            accs = self._data.setdefault("accounts", {})
            cur = dict(accs.get(profile_id) or {})
            for key in (
                "username",
                "chess_login",
                "chess_email",
                "chess_password",
                "mail_password",
                "mail_provider_url",
                "additional_info",
                "original_email",
                "price",
                "title",
                "description",
                "delivery_type",
                "delivery_time",
                "status",
                "notes",
                "reserve_id",
                "created_at",
                "eldorado_sent_at",
                "eldorado_order_id",
                "last_listing_url",
                "last_listed_at",
            ):
                if key in payload:
                    cur[key] = payload[key]
            cur["updated_at"] = datetime.now().isoformat(timespec="seconds")
            accs[profile_id] = cur
            self._save_locked()
            return dict(cur)


def _best_rating_summary(badge: Optional[dict]) -> tuple[int, str, str, list[dict]]:
    """Return (best_elo, best_mode_label, ratings_line, modes_list) from cached Chess.com account badge."""
    if not isinstance(badge, dict):
        return 0, "Blitz", "Non renseigné", []
    if badge.get("banned"):
        return 0, "BAN", "Compte restreint / banni", []
    modes = badge.get("modes") or []
    if not modes:
        return 0, "Blitz", "Non classé", []
    best = max(modes, key=lambda m: int(m.get("rating") or 0))
    ratings_line = " | ".join(f"{m.get('label', m.get('code', ''))}: {m.get('rating')}" for m in modes)
    en_map = {"Rapide": "Rapid", "Blitz": "Blitz", "Bullet": "Bullet"}
    best_lbl = str(best.get("label") or best.get("code") or "Blitz")
    return int(best.get("rating") or 0), en_map.get(best_lbl, best_lbl), ratings_line, list(modes)


def generate_offer_draft(
    profile: dict[str, Any],
    badge: Optional[dict[str, Any]],
    vault_acc: dict[str, Any],
    el_defaults: dict[str, Any],
) -> dict[str, Any]:
    """Build title, description, price, and instant-delivery credentials block matching seller template."""
    username = str(profile.get("username") or vault_acc.get("username") or profile.get("label") or profile.get("id") or "ChessAccount").strip()
    best_elo, best_mode, ratings_line, modes = _best_rating_summary(badge)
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
    }
    title_tpl = str(el_defaults.get("title_template") or "♞ {best_mode} {elo_floor}+")
    try:
        auto_title = title_tpl.format(**ctx)
    except Exception:
        auto_title = f"♞ {best_mode} {elo_floor}+"

    en_labels = {"Rapide": "Rapid", "Rapid": "Rapid", "Blitz": "Blitz", "Bullet": "Bullet"}
    rating_lines = [
        f"🏆 {en_labels.get(str(m.get('label') or ''), str(m.get('label') or m.get('code') or 'Rating'))} rating: {m.get('rating')} Elo"
        for m in modes
        if isinstance(m.get("rating"), int) and m.get("rating", 0) > 0
    ]
    if not rating_lines:
        rating_lines = [f"🏆 {best_mode} rating: {elo_txt} Elo"]

    desc_lines = [
        f"♟️ Chess.com Account | {elo_band} {best_mode} Elo",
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
    mail_provider_url = str(vault_acc.get("mail_provider_url") or "").strip() or _infer_mail_provider_url(chess_email) or "https://mail.proton.me/"
    additional_info = str(vault_acc.get("additional_info") or "").strip() or mail_provider_url
    original_email = str(vault_acc.get("original_email") or "Yes")
    delivery_block = "\n".join([
        f"Chess.com Username: {username}",
        f"Chess.com Login: {chess_login}",
        f"Chess.com Email: {chess_email}",
        f"Chess.com Password: {chess_password}",
        f"Email Password: {mail_password}",
        f"Email Provider: {mail_provider_url}",
    ]).strip()

    try:
        price = float(vault_acc.get("price") if vault_acc.get("price") not in (None, "") else el_defaults.get("default_price", 19.99))
    except Exception:
        price = 19.99

    return {
        "profile_id": str(profile.get("id") or ""),
        "username": username,
        "best_elo": best_elo,
        "best_mode": best_mode,
        "ratings_line": ratings_line,
        "banned": bool(badge and badge.get("banned")),
        "title": (str(vault_acc.get("title") or "").strip() or auto_title)[:140],
        "description": (str(vault_acc.get("description") or "").strip() or auto_desc)[:2000],
        "price": round(max(0.5, price), 2),
        "currency": str(el_defaults.get("currency") or "USD").upper(),
        "delivery_type": str(vault_acc.get("delivery_type") or "instant"),
        "delivery_time": str(vault_acc.get("delivery_time") or el_defaults.get("delivery_time") or "Instant"),
        "chess_login": chess_login,
        "chess_email": chess_email,
        "chess_password": chess_password,
        "mail_password": mail_password,
        "mail_provider_url": mail_provider_url,
        "additional_info": additional_info,
        "original_email": original_email,
        "delivery_block": delivery_block,
    }


class EldoradoApiClient:
    """Official Eldorado.gg Seller API OAuth 2.0 client."""

    def __init__(self, vault: SellerVault) -> None:
        self.vault = vault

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
        }

    def request_token(self, client_id: Optional[str] = None, client_secret: Optional[str] = None) -> dict[str, Any]:
        el = self.vault.snapshot().get("eldorado", {})
        cid = str(client_id if client_id is not None else el.get("client_id") or "").strip()
        sec = str(client_secret if client_secret is not None else el.get("client_secret") or "").strip()
        if not cid or not sec:
            return {"ok": False, "error": "Renseigne d'abord ton Client ID et Client Secret Eldorado."}
        try:
            resp = requests.post(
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
        url = path if path.startswith("http") else f"https://eldorado.gg{path if path.startswith('/') else '/' + path}"
        try:
            resp = requests.request(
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
            return {"ok": resp.ok, "status_code": resp.status_code, "data": body}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def fetch_my_offers_and_learn_image(self, game_id: str = "547") -> dict[str, Any]:
        """Fetch seller's Chess.com account offers and cache mainOfferImage DTO for pure-API publishing."""
        res = self.call_api(
            "GET",
            "/api/v1/account-management/me/offers",
            params={"gameId": game_id, "category": "Account", "pageIndex": 1, "pageSize": 10},
        )
        if not res.get("ok"):
            return res
        data = res.get("data")
        items = data.get("results") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(items, list):
            items = []
        learned = None
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("mainOfferImage"), dict):
                img = item["mainOfferImage"]
                if img.get("smallImage") or img.get("largeImage") or img.get("originalSizeImage"):
                    learned = img
                    break
        if learned:
            self.vault.update_eldorado({"cached_offer_image": learned})
        return {"ok": True, "count": len(items), "learned_image": learned, "items": items}

    def create_account_offer(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Create a Chess.com Account offer directly via official Eldorado Seller API."""
        snap = self.vault.snapshot().get("eldorado", {})
        cached_img = snap.get("cached_offer_image")
        if not isinstance(cached_img, dict) or not any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
            # Try auto-learning from seller's existing offers once
            learned_res = self.fetch_my_offers_and_learn_image("547")
            cached_img = learned_res.get("learned_image") if learned_res.get("ok") else None

        is_instant = str(draft.get("delivery_type") or "instant").lower() != "manual"
        details: dict[str, Any] = {
            "offerTitle": str(draft.get("title") or "")[:140],
            "description": str(draft.get("description") or "")[:2000],
            "guaranteedDeliveryTime": "Instant" if is_instant else "Minute20",
            "hasOriginalEmail": str(draft.get("original_email") or "Yes").lower() == "yes",
            "pricing": {
                "quantity": 1,
                "minQuantity": 1,
                "pricePerUnit": {
                    "amount": float(draft.get("price") or 19.99),
                    "currency": str(draft.get("currency") or "USD").upper(),
                },
            },
        }
        if isinstance(cached_img, dict) and any(cached_img.get(k) for k in ("smallImage", "largeImage", "originalSizeImage")):
            details["mainOfferImage"] = cached_img
            details["offerImages"] = [cached_img]

        payload: dict[str, Any] = {
            "details": details,
            "augmentedGame": {
                "gameId": "547",
                "category": "Account",
            },
        }
        if is_instant:
            payload["accountDeliveryDetails"] = [
                {
                    "accountDetails": {
                        "accountLogin": str(draft.get("chess_login") or draft.get("chess_email") or draft.get("username") or ""),
                        "accountPassword": str(draft.get("chess_password") or ""),
                    },
                    "emailDetails": {
                        "emailProviderUrl": str(draft.get("mail_provider_url") or ""),
                        "emailLogin": str(draft.get("chess_email") or ""),
                        "emailPassword": str(draft.get("mail_password") or ""),
                    },
                    "mfaDetails": {
                        "mfaLogin": "",
                        "mfaPassword": "",
                    },
                    "additionalInfo": str(draft.get("additional_info") or draft.get("mail_provider_url") or ""),
                }
            ]
        return self.call_api("POST", "/api/v1/account-management/me/offers", payload=payload)


class EldoradoBrowserAutomator:
    """Persistent Chrome CDP helper (:9233) for Eldorado.gg login, Swagger reading & offer publishing with logo."""

    def __init__(
        self,
        vault: SellerVault,
        base_dir: Path = BASE_DIR,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.vault = vault
        self.base_dir = base_dir
        self.profile_dir = (base_dir / "browser_profiles" / "eldorado_seller").resolve()
        self.cdp_port = ELDORADO_CDP_PORT
        self.cdp_url = f"http://127.0.0.1:{self.cdp_port}"
        self._log_cb = log_fn
        self._lock = threading.RLock()
        self._ws = None
        self._msg_id = 0

    def _log(self, msg: str, kind: str = "info") -> None:
        logging.info("EldoradoCDP: %s", msg)
        if self._log_cb:
            try:
                self._log_cb(msg, kind)
            except Exception:
                pass

    def _close_ws(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _attach_tab(self, domain_hint: str = "eldorado.gg", open_url: Optional[str] = None) -> None:
        self._close_ws()
        resp = requests.get(f"{self.cdp_url}/json", timeout=1.0)
        resp.raise_for_status()
        pages = [t for t in (resp.json() or []) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError("Aucun onglet Chrome ouvert sur :9233")
        chosen = next((p for p in pages if domain_hint in (p.get("url") or "").lower()), None)
        if chosen is None and open_url:
            try:
                created = requests.put(f"{self.cdp_url}/json/new?{urllib.parse.quote(open_url, safe=':/?=&')}", timeout=2.0).json()
                if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
                    chosen = created
            except Exception:
                pass
        if chosen is None:
            chosen = pages[0]
        self._ws = ws_connect(chosen["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)

    def _attach_eldorado_tab(self) -> None:
        self._attach_tab("eldorado.gg")

    def _send_cdp(self, method: str, params: Optional[dict] = None, timeout: float = 5.0) -> dict:
        if self._ws is None:
            self._attach_eldorado_tab()
        self._msg_id += 1
        mid = self._msg_id
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            msg = json.loads(self._ws.recv(timeout=rem))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result") or {}

    def _eval_js(self, expr: str, await_promise: bool = False, timeout: float = 8.0) -> Any:
        res = self._send_cdp(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": bool(await_promise),
            },
            timeout=timeout,
        )
        return res.get("result", {}).get("value")

    def open_browser(self, target_url: str = ELDORADO_SELL_URL) -> dict[str, Any]:
        with self._lock:
            self._close_ws()
            reader = ChessComReader()
            try:
                # Avoid launching if another port owns the directory
                other = _find_cdp_port_owning_dir(self.profile_dir)
                if other is not None and other != self.cdp_port:
                    close_cdp_browser(f"http://127.0.0.1:{other}")
                ch = reader.launch_stealth_browser(
                    url=target_url,
                    profile_dir=self.profile_dir,
                    headless=False,
                    cdp_port=self.cdp_port,
                    bring_front=True,
                )
                reader.close()
                self._attach_eldorado_tab()
                cur_url = str(self._eval_js("window.location.href") or "")
                if "eldorado.gg" not in cur_url.lower() or (target_url != ELDORADO_SELL_URL and target_url not in cur_url):
                    self._send_cdp("Page.navigate", {"url": target_url})
                self._send_cdp("Page.bringToFront")
                self._log(f"Navigateur Eldorado ouvert ({ch}, :{self.cdp_port})", "ok")
                return {"ok": True, "browser": ch, "url": target_url}
            except Exception as exc:
                self._log(f"Impossible d'ouvrir Eldorado dans Chrome : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def inspect_status(self) -> dict[str, Any]:
        with self._lock:
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.5)
                if not ver.ok:
                    return {"connected": False, "logged_in": False, "url": ""}
                self._attach_eldorado_tab()
                info = self._eval_js(
                    """(() => {
                      const url = window.location.href || '';
                      const txt = (document.body && document.body.innerText || '').toLowerCase();
                      const hasLoginBtn = !!document.querySelector('a[href*="/login"], button[data-cy*="login"]');
                      const loggedIn = !url.includes('/login') && !hasLoginBtn && (txt.includes('dashboard') || txt.includes('tableau de bord') || txt.includes('sell') || txt.includes('vendre') || txt.includes('orders') || txt.includes('commandes'));
                      const fileInputs = document.querySelectorAll('input[type="file"]').length;
                      return { url, loggedIn, fileInputs, title: document.title || '' };
                    })()""",
                    timeout=3.0,
                )
                if isinstance(info, dict):
                    return {
                        "connected": True,
                        "logged_in": bool(info.get("loggedIn")),
                        "url": str(info.get("url") or ""),
                        "file_inputs": int(info.get("fileInputs") or 0),
                    }
            except Exception:
                pass
            self._close_ws()
            return {"connected": False, "logged_in": False, "url": ""}

    def sync_swagger_via_browser(self) -> dict[str, Any]:
        """Fetch Swagger OpenAPI spec from inside the authenticated Eldorado browser tab."""
        with self._lock:
            try:
                self._attach_eldorado_tab()
            except Exception:
                return {"ok": False, "error": "Ouvre d'abord Eldorado.gg (:9233) et connecte-toi."}
            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "eldorado.gg" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": ELDORADO_SWAGGER_URL})
                    time.sleep(2.2)
                spec = self._eval_js(
                    """(async () => {
                      const candidates = [
                        '/swagger/seller/swagger.json',
                        '/swagger/seller/v1/swagger.json',
                      ];
                      try {
                        const html = await (await fetch('/swagger/seller/index.html', {credentials: 'include'})).text();
                        const m = html.match(/url\\s*:\\s*["']([^"']+\\.json[^"']*)["']/i) || html.match(/["']([^"']*swagger[^"']*\\.json)["']/i);
                        if (m && m[1]) candidates.unshift(m[1]);
                      } catch {}
                      for (const u of candidates) {
                        try {
                          const r = await fetch(u, {credentials: 'include'});
                          if (!r.ok) continue;
                          const j = await r.json();
                          if (j && j.paths) return { ok: true, url: u, paths: j.paths };
                        } catch {}
                      }
                      return { ok: false, error: 'Swagger inaccessible (connecte-toi en vendeur vérifié sur Eldorado.gg puis réessaie).' };
                    })()""",
                    await_promise=True,
                    timeout=12.0,
                )
                if not isinstance(spec, dict) or not spec.get("ok"):
                    err = (spec or {}).get("error") if isinstance(spec, dict) else "Lecture Swagger échouée"
                    self._log(str(err), "error")
                    return {"ok": False, "error": str(err)}
                paths = spec.get("paths") or {}
                summary: dict[str, list[str]] = {}
                for p_url, methods in paths.items():
                    if isinstance(methods, dict):
                        summary[str(p_url)] = [str(m).upper() for m in methods.keys()]
                self.vault.update_eldorado({
                    "swagger_endpoints": summary,
                    "swagger_synced_at": datetime.now().isoformat(timespec="seconds"),
                })
                self._log(f"Swagger Eldorado synchronisé : {len(summary)} endpoints lus ({spec.get('url')})", "ok")
                return {"ok": True, "count": len(summary), "endpoints": summary}
            except Exception as exc:
                self._log(f"Erreur lecture Swagger : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def publish_offer_via_browser(
        self,
        draft: dict[str, Any],
        logo_path: Path = DEFAULT_OFFER_LOGO,
        auto_publish: bool = False,
    ) -> dict[str, Any]:
        """Navigate directly to Eldorado Chess.com Account offer page (/sell/offer/Account/547), upload logo & fill all sections."""
        with self._lock:
            self._log(f"Préparation de l'annonce Chess.com pour {draft.get('username')}...")
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.6)
                if not ver.ok:
                    raise RuntimeError("not running")
                self._attach_eldorado_tab()
            except Exception:
                res_open = self.open_browser(ELDORADO_SELL_URL)
                if not res_open.get("ok"):
                    return res_open
                time.sleep(2.2)

            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "/login" in cur_url.lower():
                    self._send_cdp("Page.bringToFront")
                    msg = "Connecte-toi à ton compte Eldorado.gg dans la fenêtre Chrome ouverte, puis reclique sur Publier."
                    self._log(msg, "warn")
                    return {"ok": False, "needs_login": True, "error": msg}

                if "/sell/offer/account/547" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": ELDORADO_SELL_URL})

                self._send_cdp("Page.bringToFront")

                # Wait until the Chess.com Account offer form mounts
                ready = False
                for _ in range(20):
                    state = self._eval_js(
                        """(() => {
                          const url = (window.location.href || '').toLowerCase();
                          if (url.includes('/login')) return 'login';
                          const txt = (document.body && document.body.innerText || '').toLowerCase();
                          if (txt.includes('about the offer') && txt.includes('price per account')) return 'ready';
                          return 'wait';
                        })()""",
                        timeout=3.0,
                    )
                    if state == "login":
                        msg = "Connecte-toi à ton compte Eldorado.gg dans Chrome, puis reclique sur Publier."
                        self._log(msg, "warn")
                        return {"ok": False, "needs_login": True, "error": msg}
                    if state == "ready":
                        ready = True
                        break
                    time.sleep(0.4)
                if not ready:
                    self._log("Page /sell/offer/Account/547 encore en chargement, tentative de remplissage...", "warn")

                # Upload offer_logo.jpg via CDP DOM.setFileInputFiles
                logo_uploaded = False
                if logo_path.is_file():
                    try:
                        self._send_cdp("DOM.enable")
                        doc = self._send_cdp("DOM.getDocument", {"depth": -1})
                        root_id = (doc.get("root") or {}).get("nodeId")
                        if root_id:
                            q = self._send_cdp("DOM.querySelector", {"nodeId": root_id, "selector": 'input[type="file"]'})
                            nid = q.get("nodeId") or 0
                            if nid:
                                self._send_cdp("DOM.setFileInputFiles", {"nodeId": nid, "files": [str(logo_path.resolve())]})
                                logo_uploaded = True
                                self._log(f"Logo envoyé automatiquement ({logo_path.name})", "ok")
                    except Exception as exc:
                        self._log(f"Upload logo non détecté : {exc}", "warn")

                payload_json = json.dumps({
                    "title": str(draft.get("title", ""))[:140],
                    "description": str(draft.get("description", ""))[:2000],
                    "price": str(draft.get("price", "")),
                    "delivery_type": draft.get("delivery_type", "instant"),
                    "original_email": draft.get("original_email", "Yes"),
                    "chess_login": draft.get("chess_login") or draft.get("chess_email") or draft.get("username") or "",
                    "chess_password": draft.get("chess_password", ""),
                    "chess_email": draft.get("chess_email", ""),
                    "mail_password": draft.get("mail_password", ""),
                    "mail_provider_url": draft.get("mail_provider_url", ""),
                    "additional_info": draft.get("additional_info", ""),
                    "auto_publish": bool(auto_publish),
                })

                fill_res = self._eval_js(
                    f"""(async () => {{
                      const data = {payload_json};
                      const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                      const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                      const isVis = (el) => {{
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return !!(r && r.width > 0 && r.height > 0);
                      }};
                      const setVal = (el, val) => {{
                        if (!el) return false;
                        el.focus();
                        const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        el.dispatchEvent(new Event('blur', {{bubbles: true}}));
                        return true;
                      }};

                      const filled = [];

                      // 1) Original Email Angular combobox (role="combobox" aria-label="Single-select dropdown")
                      const origCombo = document.querySelector('div[role="combobox"][aria-label*="Single-select"], .dropdown-trigger[role="combobox"]');
                      if (origCombo && isVis(origCombo)) {{
                        origCombo.click();
                        await sleep(300);
                        const wanted = norm(data.original_email || 'yes');
                        for (const opt of document.querySelectorAll('[role="option"], li, button, div[class*="option"], span')) {{
                          if (!isVis(opt)) continue;
                          const ot = norm(opt.textContent);
                          if (!ot || ot.length > 24) continue;
                          if (ot === wanted || (wanted === 'yes' && (ot === 'yes' || ot === 'oui')) || (wanted === 'no' && (ot === 'no' || ot === 'non'))) {{
                            opt.click();
                            filled.push('original_email');
                            await sleep(200);
                            break;
                          }}
                        }}
                      }}

                      // 2) Title * (1st visible textarea), Description (2nd visible textarea) & Additional Info (3rd visible textarea)
                      const textareas = Array.from(document.querySelectorAll('textarea')).filter(isVis);
                      if (textareas.length >= 1 && setVal(textareas[0], data.title)) filled.push('title');
                      if (textareas.length >= 2 && setVal(textareas[1], data.description)) filled.push('description');
                      if (textareas.length >= 3 && data.additional_info && setVal(textareas[2], data.additional_info)) filled.push('additional_info');

                      // 3) Delivery method radio (button[aria-label="Automatic delivery" | "Manual delivery"])
                      const wantManual = norm(data.delivery_type) === 'manual';
                      const delBtn = document.querySelector(wantManual ? 'button[aria-label="Manual delivery"]' : 'button[aria-label="Automatic delivery"]');
                      if (delBtn) {{
                        delBtn.click();
                        filled.push('delivery_method');
                        await sleep(250);
                      }}

                      // 4) Account 1 structured inputs (all visible text inputs with placeholder="Type here..." -> [Login, Password, EmailProvider, EmailLogin, EmailPassword, 2FALogin, 2FAPassword])
                      if (!wantManual) {{
                        const accInputs = Array.from(document.querySelectorAll('input[type="text"][placeholder="Type here..."]')).filter(isVis);
                        if (accInputs.length >= 2) {{
                          if (data.chess_login && setVal(accInputs[0], data.chess_login)) filled.push('account_login');
                          if (data.chess_password && setVal(accInputs[1], data.chess_password)) filled.push('account_password');
                        }}
                        if (accInputs.length >= 5) {{
                          if (data.mail_provider_url && setVal(accInputs[2], data.mail_provider_url)) filled.push('email_provider');
                          if (data.chess_email && setVal(accInputs[3], data.chess_email)) filled.push('email_login');
                          if (data.mail_password && setVal(accInputs[4], data.mail_password)) filled.push('email_password');
                        }}
                      }}

                      // 5) Pricing -> Price per account (input[placeholder="Price"])
                      const priceInp = document.querySelector('input[placeholder="Price"], input[aria-label="Numeric input field"]');
                      if (priceInp && isVis(priceInp) && setVal(priceInp, data.price)) filled.push('price');

                      // 6) Check Terms of Service & Seller Rules checkboxes
                      let checkedBoxes = 0;
                      for (const cb of document.querySelectorAll('input[type="checkbox"]')) {{
                        if (!isVis(cb)) continue;
                        if (!cb.checked) cb.click();
                        checkedBoxes++;
                      }}
                      if (checkedBoxes > 0) filled.push(`terms(${{checkedBoxes}})`);

                      // 7) Scroll to Place offer button (and click only if auto_publish is enabled)
                      let submitted = false;
                      const placeBtn = document.querySelector('button[aria-label="Place offer"]');
                      if (placeBtn) {{
                        placeBtn.scrollIntoView({{behavior: 'smooth', block: 'center'}});
                        if (data.auto_publish && !placeBtn.disabled) {{
                          placeBtn.click();
                          submitted = true;
                        }}
                      }}
                      return {{ filled, submitted, url: window.location.href }};
                    }})()""",
                    await_promise=True,
                    timeout=10.0,
                )
                filled = (fill_res or {}).get("filled") or []
                submitted = bool((fill_res or {}).get("submitted"))
                self._log(
                    f"Champs remplis : {', '.join(filled) if filled else 'aucun'} · "
                    f"Logo : {'OK' if logo_uploaded else 'non détecté'} · "
                    f"Place offer : {'Cliqué' if submitted else 'Prêt à vérifier'}",
                    "ok" if filled else "warn",
                )
                return {
                    "ok": True,
                    "filled": filled,
                    "logo_uploaded": logo_uploaded,
                    "submitted": submitted,
                    "url": (fill_res or {}).get("url", ""),
                }
            except Exception as exc:
                self._log(f"Erreur pendant le remplissage Eldorado : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def _ensure_browser_for_url(self, target_url: str, domain_hint: str) -> Optional[dict[str, Any]]:
        """Ensure Chrome :9233 is open and attached to a tab matching `domain_hint`. Returns error dict or None."""
        try:
            ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.6)
            if not ver.ok:
                raise RuntimeError("not running")
            self._attach_tab(domain_hint, open_url=target_url)
            cur_url = str(self._eval_js("window.location.href") or "")
            if domain_hint not in cur_url.lower():
                self._send_cdp("Page.navigate", {"url": target_url})
            self._send_cdp("Page.bringToFront")
            return None
        except Exception:
            res_open = self.open_browser(target_url)
            if not res_open.get("ok"):
                return res_open
            self._attach_tab(domain_hint, open_url=target_url)
            self._send_cdp("Page.bringToFront")
            return None

    def open_proton_helper(self, email: str = "", password: str = "") -> dict[str, Any]:
        """Open Proton Mail login in Chrome :9233 and pre-fill credentials so user only handles 2FA/CAPTCHA."""
        with self._lock:
            err = self._ensure_browser_for_url("https://account.proton.me/mail", "proton.me")
            if err:
                return err
            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "account.proton.me" not in cur_url.lower() and "mail.proton.me" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": "https://account.proton.me/mail"})
                    time.sleep(2.4)
                self._send_cdp("Page.bringToFront")
                cred_json = json.dumps({"email": email.strip(), "password": password})
                self._eval_js(
                    f"""(() => {{
                      const c = {cred_json};
                      const setVal = (el, val) => {{
                        if (!el || !val) return false;
                        el.focus();
                        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        return true;
                      }};
                      const u = document.querySelector('#username, input[type="email"], input[autocomplete="username"]');
                      const p = document.querySelector('#password, input[type="password"]');
                      if (u) setVal(u, c.email);
                      if (p) setVal(p, c.password);
                    }})()""",
                    timeout=5.0,
                )
                self._log("Proton Mail ouvert et pré-rempli (valide la connexion / 2FA dans la fenêtre Chrome).", "ok")
                return {"ok": True}
            except Exception as exc:
                self._log(f"Erreur ouverture Proton Mail : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def read_chesscom_email(self, profile_rel_dir: str) -> dict[str, Any]:
        """Read the Chess.com account's registered email directly from its Chrome profile settings page."""
        target_dir = (self.base_dir / profile_rel_dir).resolve()
        if not target_dir.is_dir():
            return {"ok": False, "error": f"Profil navigateur introuvable ({profile_rel_dir})."}
        port = _find_cdp_port_owning_dir(target_dir)
        opened_temp = False
        reader = ChessComReader()
        if port is None:
            port = 9234
            opened_temp = True
            try:
                reader.launch_stealth_browser(
                    url="https://www.chess.com/settings",
                    profile_dir=target_dir,
                    headless=True,
                    cdp_port=port,
                    bring_front=False,
                )
            except Exception as exc:
                return {"ok": False, "error": f"Impossible d'ouvrir ce profil Chess.com : {exc}"}
        else:
            try:
                reader.attach_cdp(f"http://127.0.0.1:{port}")
            except Exception as exc:
                return {"ok": False, "error": f"Impossible de lire le port :{port} : {exc}"}

        try:
            if opened_temp:
                time.sleep(2.4)
            else:
                # Open a background tab so we don't disturb any active game tab
                try:
                    new_tab = requests.put(f"http://127.0.0.1:{port}/json/new?https://www.chess.com/settings", timeout=2.0).json()
                    ws_url = new_tab.get("webSocketDebuggerUrl")
                    tab_id = new_tab.get("id")
                    if ws_url:
                        ws = ws_connect(ws_url, open_timeout=3.0, close_timeout=1.0)
                        try:
                            time.sleep(2.8)
                            ws.send(json.dumps({
                                "id": 1,
                                "method": "Runtime.evaluate",
                                "params": {
                                    "expression": """(() => {
                                      const els = document.querySelectorAll('input[type="email"], input[name*="email" i], input[id*="email" i]');
                                      for (const e of els) {
                                        const v = (e.value || '').trim();
                                        if (v.includes('@')) return v;
                                      }
                                      const m = (document.body ? document.body.innerText : '').match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
                                      return m ? m[0] : '';
                                    })()""",
                                    "returnByValue": True,
                                },
                            }))
                            res = json.loads(ws.recv(timeout=6.0))
                            email = str(res.get("result", {}).get("result", {}).get("value") or "").strip()
                        finally:
                            ws.close()
                        if tab_id:
                            requests.get(f"http://127.0.0.1:{port}/json/close/{tab_id}", timeout=1.0)
                        if email:
                            self._log(f"Email Chess.com lu automatiquement : {email}", "ok")
                            return {"ok": True, "email": email, "provider_url": _infer_mail_provider_url(email)}
                        return {"ok": False, "error": "Aucun email visible sur chess.com/settings (vérifie que le compte est connecté)."}
                except Exception as exc:
                    return {"ok": False, "error": f"Lecture /settings échouée : {exc}"}

            # Temp headless path
            email = ""
            for _ in range(8):
                val = reader.evaluate_js(
                    """(() => {
                      const els = document.querySelectorAll('input[type="email"], input[name*="email" i], input[id*="email" i]');
                      for (const e of els) {
                        const v = (e.value || '').trim();
                        if (v.includes('@')) return v;
                      }
                      const m = (document.body ? document.body.innerText : '').match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
                      return m ? m[0] : '';
                    })()"""
                )
                if isinstance(val, str) and "@" in val:
                    email = val.strip()
                    break
                time.sleep(0.5)
            if email:
                self._log(f"Email Chess.com lu automatiquement : {email}", "ok")
                return {"ok": True, "email": email, "provider_url": _infer_mail_provider_url(email)}
            return {"ok": False, "error": "Aucun email trouvé sur chess.com/settings (compte peut-être déconnecté)."}
        finally:
            reader.close()
            if opened_temp:
                close_cdp_browser(f"http://127.0.0.1:{port}")

    def open_proton_signup(self, email: str = "", password: str = "") -> dict[str, Any]:
        """Open Proton Free signup in Chrome :9233, pre-fill username & passwords, and pause for human verification."""
        local_part = (email or "").split("@", 1)[0].strip()
        signup_url = "https://account.proton.me/mail/signup?plan=free"
        with self._lock:
            err = self._ensure_browser_for_url(signup_url, "proton.me")
            if err:
                return err
            try:
                cur_url = str(self._eval_js("window.location.href") or "")
                if "/signup" not in cur_url.lower():
                    self._send_cdp("Page.navigate", {"url": signup_url})
                self._send_cdp("Page.bringToFront")
                for _ in range(16):
                    has_pw = self._eval_js("!!document.querySelector('input[type=\"password\"]')", timeout=2.0)
                    if has_pw:
                        break
                    time.sleep(0.4)
                cred_json = json.dumps({"username": local_part, "password": password})
                filled = self._eval_js(
                    f"""(() => {{
                      const c = {cred_json};
                      const setVal = (el, val) => {{
                        if (!el || !val) return false;
                        el.focus();
                        const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                        if (desc && desc.set) desc.set.call(el, val);
                        else el.value = val;
                        el.dispatchEvent(new Event('input', {{bubbles: true}}));
                        el.dispatchEvent(new Event('change', {{bubbles: true}}));
                        el.dispatchEvent(new Event('blur', {{bubbles: true}}));
                        return true;
                      }};
                      const out = [];
                      const docs = [document];
                      for (const f of document.querySelectorAll('iframe')) {{
                        try {{ if (f.contentDocument) docs.push(f.contentDocument); }} catch {{}}
                      }}
                      for (const d of docs) {{
                        const u = d.querySelector('#email, input[autocomplete="username"], input[name="username"]');
                        if (u && setVal(u, c.username)) out.push('username');
                      }}
                      const p = document.querySelector('#password');
                      const pc = document.querySelector('#password-confirm');
                      const pws = Array.from(document.querySelectorAll('input[type="password"]'));
                      const pw1 = p || pws[0];
                      const pw2 = pc || (pws[1] && pws[1] !== pw1 ? pws[1] : null);
                      if (pw1 && setVal(pw1, c.password)) out.push('password');
                      if (pw2 && setVal(pw2, c.password)) out.push('password_confirm');
                      return out;
                    }})()""",
                    timeout=6.0,
                )
                self._log(
                    f"Inscription Proton ouverte (pré-rempli : {', '.join(filled) if filled else 'à compléter'}) — "
                    "valide le formulaire et la vérification humaine dans la fenêtre Chrome.",
                    "ok",
                )
                return {"ok": True, "filled": filled or []}
            except Exception as exc:
                self._log(f"Erreur ouverture inscription Proton : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def read_proton_inbox_code(self) -> dict[str, Any]:
        """Read the latest visible verification code or Chess.com link from an already-logged-in mail.proton.me tab."""
        with self._lock:
            try:
                tabs = [t for t in requests.get(f"{self.cdp_url}/json", timeout=1.0).json() if t.get("type") == "page"]
                ptab = next((t for t in tabs if "proton.me" in (t.get("url") or "").lower() and t.get("webSocketDebuggerUrl")), None)
                if not ptab:
                    return {"ok": False, "error": "Aucun onglet mail.proton.me ouvert sur Chrome :9233."}
                ws = ws_connect(ptab["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)
                try:
                    ws.send(json.dumps({
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {
                            "expression": """(() => {
                              const txt = document.body ? document.body.innerText : '';
                              const links = Array.from(document.querySelectorAll('a[href*="chess.com"]')).map(a => a.href);
                              return { txt: txt.slice(0, 6000), links };
                            })()""",
                            "returnByValue": True,
                        },
                    }))
                    res = json.loads(ws.recv(timeout=5.0))
                    val = res.get("result", {}).get("result", {}).get("value") or {}
                finally:
                    ws.close()
                code = _extract_verification_code(val.get("txt", ""))
                links = [l for l in (val.get("links") or []) if "confirm" in l.lower() or "verify" in l.lower()]
                if code or links:
                    self._log(f"Code/lien Proton détecté : {code or links[0]}", "ok")
                    return {"ok": True, "code": code, "link": links[0] if links else ""}
                return {"ok": False, "error": "Aucun code visible dans l'onglet Proton (ouvre le message reçu puis réessaie)."}
            except Exception as exc:
                return {"ok": False, "error": f"Lecture onglet Proton échouée : {exc}"}

    @staticmethod
    def _pick_free_cdp_port(prefer: int = 9229) -> int:
        candidates = [prefer, 9235, 9236, 9237, 9238, 9239, 9240]
        for port in candidates:
            if port in (9231, 9232, 9233):
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.settimeout(0.25)
                    if s.connect_ex(("127.0.0.1", port)) != 0:
                        return port
            except Exception:
                return port
        return prefer

    def open_chesscom_for_account(
        self,
        profile_rel_dir: str,
        mode: str = "register",
        email: str = "",
        password: str = "",
        username: str = "",
    ) -> dict[str, Any]:
        """Open the account's Chess.com Chrome profile on /register or /settings and pre-fill credentials when on /register."""
        target_dir = (self.base_dir / profile_rel_dir).resolve()
        target_url = "https://www.chess.com/settings" if mode == "settings" else "https://www.chess.com/register"
        port = _find_cdp_port_owning_dir(target_dir) or self._pick_free_cdp_port(9229)
        reader = ChessComReader()
        try:
            reader.launch_stealth_browser(
                url=target_url,
                profile_dir=target_dir,
                headless=False,
                cdp_port=port,
                bring_front=True,
            )
            if mode == "register" and (email or password):
                time.sleep(2.2)
                reader.evaluate_js(build_register_step_js(email=email, password=password, username=username))
            self._log(f"Chess.com ouvert sur le profil ({target_url} · :{port})", "ok")
            return {"ok": True, "url": target_url, "port": port}
        except Exception as exc:
            self._log(f"Erreur ouverture Chess.com : {exc}", "error")
            return {"ok": False, "error": str(exc)}
        finally:
            reader.close()


def fetch_imap_verification_code(host: str, email_addr: str, password: str) -> dict[str, Any]:
    """Fetch the latest verification code from a user-configured secondary IMAP inbox."""
    host = (host or "").strip()
    email_addr = (email_addr or "").strip()
    if not host or not email_addr or not password:
        return {"ok": False, "error": "Renseigne Serveur IMAP, Email secondaire et Mot de passe d'application."}
    conn = None
    try:
        conn = imaplib.IMAP4_SSL(host, timeout=10)
        conn.login(email_addr, password)
        conn.select("INBOX", readonly=True)
        _, data = conn.search(None, "ALL")
        ids = (data[0] or b"").split()
        if not ids:
            return {"ok": False, "error": "Boîte IMAP vide."}
        for msg_id in reversed(ids[-6:]):
            _, msg_data = conn.fetch(msg_id, "(RFC822)")
            for part in msg_data:
                if not isinstance(part, tuple):
                    continue
                msg = email_stdlib.message_from_bytes(part[1])
                subj = str(msg.get("Subject") or "")
                sender = str(msg.get("From") or "")
                body_parts = []
                if msg.is_multipart():
                    for sub in msg.walk():
                        if sub.get_content_type() in ("text/plain", "text/html"):
                            raw_b = sub.get_payload(decode=True) or b""
                            body_parts.append(raw_b.decode("utf-8", errors="replace"))
                else:
                    raw_b = msg.get_payload(decode=True) or b""
                    body_parts.append(raw_b.decode("utf-8", errors="replace"))
                full_txt = f"{subj}\n{sender}\n" + "\n".join(body_parts)
                if any(k in full_txt.lower() for k in ("proton", "chess", "verification", "vérification", "code")):
                    code = _extract_verification_code(full_txt)
                    if code:
                        return {"ok": True, "code": code, "subject": subj[:120], "sender": sender[:80]}
        return {"ok": False, "error": "Aucun code récent Proton/Chess.com trouvé dans les 6 derniers mails."}
    except Exception as exc:
        return {"ok": False, "error": f"Erreur IMAP : {exc}"}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


_SALE_PAGE_HTML = r"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Vente Eldorado.gg — Chess Assistant Pro</title>
  <style>
    :root {
      --bg: #0b0f17;
      --panel: #121826;
      --panel-2: #182032;
      --border: #253047;
      --text: #e6edf7;
      --muted: #8ea0bd;
      --accent: #38bdf8;
      --ok: #34d399;
      --warn: #fbbf24;
      --err: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    .wrap { max-width: 1220px; margin: 0 auto; padding: 20px; }
    .topbar {
      display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
      background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 14px 18px; margin-bottom: 16px;
    }
    .brand { display: flex; align-items: center; gap: 12px; }
    .brand img { width: 42px; height: 42px; border-radius: 10px; object-fit: cover; border: 1px solid var(--border); }
    .title { font-size: 18px; font-weight: 700; }
    .sub { font-size: 12px; color: var(--muted); }
    .pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .pill {
      font-size: 12px; padding: 5px 10px; border-radius: 999px; border: 1px solid var(--border);
      background: var(--panel-2); color: var(--muted);
    }
    .pill.ok { color: var(--ok); border-color: rgba(52,211,153,.35); }
    .pill.warn { color: var(--warn); border-color: rgba(251,191,36,.35); }
    .grid { display: grid; grid-template-columns: 330px 1fr; gap: 16px; }
    @media (max-width: 920px) { .grid { grid-template-columns: 1fr; } }
    .card {
      background: var(--panel); border: 1px solid var(--border); border-radius: 14px; padding: 16px;
      margin-bottom: 16px;
    }
    .card h2 { margin: 0 0 10px; font-size: 15px; display: flex; align-items: center; justify-content: space-between; }
    .acc-list { display: flex; flex-direction: column; gap: 8px; max-height: 640px; overflow-y: auto; }
    .acc-item {
      text-align: left; width: 100%; background: var(--panel-2); border: 1px solid var(--border);
      border-radius: 10px; padding: 10px 12px; color: var(--text); cursor: pointer;
    }
    .acc-item.active { border-color: var(--accent); box-shadow: 0 0 0 1px rgba(56,189,248,.35); }
    .acc-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-weight: 600; font-size: 13.5px; }
    .acc-meta { font-size: 11.5px; color: var(--muted); margin-top: 3px; display: flex; justify-content: space-between; gap: 6px; }
    .badge-ban { color: var(--err); font-weight: 700; }
    .badge-elo { color: var(--ok); font-family: Consolas, monospace; font-size: 11.5px; }
    .form-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    @media (max-width: 700px) { .form-grid { grid-template-columns: 1fr; } }
    .field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 10px; }
    .field label { font-size: 12px; color: var(--muted); }
    input, textarea, select {
      width: 100%; background: #0c121e; color: var(--text); border: 1px solid var(--border);
      border-radius: 9px; padding: 8px 10px; font-size: 13px; font-family: inherit;
    }
    textarea { min-height: 92px; resize: vertical; }
    .pw-wrap { display: flex; gap: 6px; }
    .pw-wrap input { flex: 1; }
    .btn {
      background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
      border-radius: 9px; padding: 8px 12px; font-size: 12.5px; font-weight: 600; cursor: pointer;
    }
    .btn:hover { border-color: var(--accent); }
    .btn-primary { background: #0284c7; border-color: #38bdf8; color: #fff; }
    .btn-ok { background: #059669; border-color: #34d399; color: #fff; }
    .btn-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 8px; }
    .logs {
      background: #080b11; border: 1px solid var(--border); border-radius: 10px; padding: 10px;
      font-family: Consolas, monospace; font-size: 11.5px; max-height: 170px; overflow-y: auto;
    }
    .log-ok { color: var(--ok); }
    .log-warn { color: var(--warn); }
    .log-error { color: var(--err); }
    .toast {
      position: fixed; right: 18px; bottom: 18px; background: #1e293b; border: 1px solid var(--accent);
      padding: 10px 14px; border-radius: 10px; font-size: 13px; display: none; z-index: 99;
    }
    .logo-preview { display: flex; align-items: center; gap: 10px; background: #0c121e; border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px; }
    .logo-preview img { width: 46px; height: 46px; border-radius: 8px; object-fit: cover; }
    .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
    .tab-btn { background: var(--panel); color: var(--muted); border: 1px solid var(--border); border-radius: 10px; padding: 8px 14px; font-weight: 600; font-size: 13px; cursor: pointer; }
    .tab-btn.active { background: #0c2238; color: var(--accent); border-color: var(--accent); }
    .code-box { font-family: Consolas, monospace; font-size: 20px; font-weight: 700; color: var(--ok); background: #080b11; border: 1px solid var(--border); border-radius: 9px; padding: 8px 12px; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="brand">
        <img id="logoTop" src="" alt="Logo offre" />
        <div>
          <div class="title">Vente Eldorado.gg — Chess Assistant Pro</div>
          <div class="sub">Coffre local des comptes Chess.com, API Vendeur OAuth 2.0 &amp; publication automatisée</div>
        </div>
      </div>
      <div class="pills">
        <span id="pillApi" class="pill">API Eldorado : —</span>
        <span id="pillBrowser" class="pill">Chrome Eldorado : —</span>
        <button class="btn" onclick="openEldorado('sell')">Ouvrir Eldorado.gg</button>
        <button class="btn" onclick="openEldorado('seller-api')">Page API Vendeur</button>
      </div>
    </div>

    <div class="grid">
      <div>
        <div class="card">
          <h2><span>Mes comptes Chess.com</span><span id="accCount" class="sub">0</span></h2>
          <div class="form-grid" style="margin-bottom:8px;">
            <input id="accSearchInput" type="text" placeholder="Rechercher pseudo / email..." oninput="renderAccSidebar()" />
            <select id="accFilterSel" onchange="renderAccSidebar()">
              <option value="all">Tous</option>
              <option value="ready">Prêts à vendre</option>
              <option value="listed">En vente</option>
              <option value="sold">Vendus</option>
              <option value="banned">Bannis</option>
            </select>
          </div>
          <div id="accList" class="acc-list" style="max-height:360px;"></div>
        </div>

        <div class="card">
          <h2><span>API Vendeur Eldorado</span></h2>
          <div class="field"><label>Client ID</label><input id="elClientId" type="text" placeholder="Ton Client ID Eldorado" /></div>
          <div class="field"><label>Client Secret</label>
            <div class="pw-wrap"><input id="elClientSecret" type="password" placeholder="Ton Client Secret" /><button class="btn" type="button" onclick="togglePw('elClientSecret')">Voir</button></div>
          </div>
          <div class="form-grid">
            <div class="field"><label>Prix par défaut</label><input id="elDefPrice" type="number" step="0.01" min="0.5" value="19.99" /></div>
            <div class="field"><label>Devise</label><select id="elCurrency"><option value="EUR">EUR (€)</option><option value="USD">USD ($)</option></select></div>
          </div>
          <div class="field">
            <label><input id="elAutoPublish" type="checkbox" style="width:auto;margin-right:6px;" />Cliquer automatiquement sur « Publier »</label>
          </div>
          <div class="btn-row">
            <button class="btn btn-primary" onclick="saveEldorado(true)">Sauver &amp; Obtenir Token</button>
            <button class="btn" onclick="syncSwagger()">Lire Swagger API</button>
          </div>
          <div id="swaggerHint" class="sub" style="margin-top:8px;">Connecte-toi à Eldorado via « Ouvrir Eldorado.gg » puis clique sur « Lire Swagger API » pour récupérer tous les endpoints vendeur.</div>
        </div>
      </div>

      <div>
        <div class="tabs">
          <button id="tabBtnSell" class="tab-btn active" type="button" onclick="switchTab('sell')">Vente Eldorado.gg</button>
          <button id="tabBtnPrep" class="tab-btn" type="button" onclick="switchTab('prep')">Préparation Mail &amp; Compte</button>
          <button id="tabBtnReserve" class="tab-btn" type="button" onclick="switchTab('reserve')">Réserve Emails</button>
        </div>

        <div id="paneReserve" class="card" style="display: none;">
          <h2><span>Réserve locale d'e-mails &amp; Anti-doublon SQLite</span><span id="resStatsBadge" class="badge-elo">0 dispo</span></h2>
          <div class="sub" style="margin-bottom: 10px;">
            Chaque e-mail importé est unique (vérifié en base avant utilisation), verrouillé atomiquement dès réservation (`in_progress`), et lié à vie au mot de passe du mail pour Eldorado.
          </div>

          <div class="field">
            <label>Importer des e-mails (`email:password`, CSV ou JSON — 1 par ligne)</label>
            <textarea id="resImportTxt" style="min-height: 78px;" placeholder="mail1@proton.me:MotDePasseMail1&#10;mail2@gmail.com:MotDePasseMail2"></textarea>
          </div>
          <div class="form-grid">
            <div class="field"><label>Cadence min entre créations (sec)</label><input id="resCooldown" type="number" min="0" step="1" value="5" /></div>
            <div class="field"><label>Filtre d'état</label>
              <select id="resFilter" onchange="renderReserveList()">
                <option value="">Tous</option>
                <option value="available">available (disponible)</option>
                <option value="in_progress">in_progress (verrouillé)</option>
                <option value="created">created (prêt Eldorado)</option>
                <option value="failed">failed (échoué)</option>
                <option value="delivered_eldorado">delivered_eldorado (livré)</option>
              </select>
            </div>
          </div>

          <div class="btn-row" style="margin-bottom: 12px;">
            <button class="btn btn-primary" type="button" onclick="resImportEmails()">Importer dans la réserve</button>
            <button class="btn btn-ok" type="button" onclick="resReserveAndOpen()">Prendre prochain e-mail → Créer sur Chrome</button>
            <button class="btn" type="button" onclick="resConfirmCreated()">Valider création</button>
            <button class="btn" type="button" onclick="resMarkFailed()">Signaler échec</button>
            <button class="btn" type="button" onclick="resExportReady('text')">Copier prêts Eldorado</button>
          </div>

          <div id="resActiveBanner" class="sub" style="margin-bottom: 8px;"></div>
          <div id="resList" class="logs" style="max-height: 250px;"></div>
        </div>

        <div id="panePrep" class="card" style="display: none;">
          <h2><span>Préparer le mail Proton &amp; le compte Chess.com</span><span id="prepAccBadge" class="badge-elo"></span></h2>
          <div class="sub" style="margin-bottom: 12px;">
            1) Génère l'adresse Proton + mot de passe · 2) Ouvre l'inscription Proton (tu valides juste la vérification humaine / CAPTCHA à la main) · 3) Lis les codes ici · 4) Ouvre l'inscription Chess.com.
          </div>

          <div class="btn-row" style="margin-bottom: 12px;">
            <button class="btn btn-primary" type="button" onclick="prepGenerateAll()">1. Générer Mail Proton + MDP fort</button>
            <button class="btn btn-ok" type="button" onclick="openProtonSignup()">2. Ouvrir création Proton (Auto-rempli)</button>
            <button class="btn" type="button" onclick="openChessRegister('register')">3. Ouvrir création Chess.com</button>
            <button class="btn" type="button" onclick="openChessRegister('settings')">Paramètres Chess.com</button>
          </div>

          <div class="form-grid">
            <div class="field"><label>Nouvel email Proton préparé</label><input id="prepEmail" type="email" placeholder="ex: chess7k2m9@proton.me" /></div>
            <div class="field"><label>Mot de passe unique (Chess.com + Proton)</label>
              <div class="pw-wrap"><input id="prepPw" type="text" placeholder="Mot de passe généré" /><button class="btn" type="button" onclick="copyText($('prepPw').value, 'Mot de passe copié !')">Copier</button></div>
            </div>
          </div>

          <div class="card" style="background:#0c121e; margin-top: 10px;">
            <h2><span>Récupération de code de vérification</span></h2>
            <div class="btn-row" style="margin-bottom: 10px;">
              <button class="btn btn-primary" type="button" onclick="readProtonCode()">Lire dernier code dans l'onglet Proton (:9233)</button>
              <button class="btn" type="button" onclick="openProtonMail()">Ouvrir boîte Proton</button>
            </div>
            <div class="code-box" style="margin-bottom: 12px;">
              <span id="detectedCodeVal">—</span>
              <button class="btn" type="button" onclick="copyText($('detectedCodeVal').textContent, 'Code copié !')">Copier code</button>
            </div>

            <div class="sub" style="margin-bottom: 8px;">Optionnel — Boîte secondaire IMAP (si Proton demande un mail de secours pour envoyer un code à l'inscription ; Proton gratuit n'a pas d'IMAP sans Bridge payant) :</div>
            <div class="form-grid">
              <div class="field"><label>Serveur IMAP (ex: imap.gmail.com)</label><input id="imapHost" type="text" placeholder="imap.gmail.com" /></div>
              <div class="field"><label>Email secondaire</label><input id="imapEmail" type="email" placeholder="tonmail@gmail.com" /></div>
              <div class="field"><label>Mot de passe d'application IMAP</label>
                <div class="pw-wrap"><input id="imapPw" type="password" placeholder="App Password" /><button class="btn" type="button" onclick="togglePw('imapPw')">Voir</button></div>
              </div>
              <div class="field"><label>Action IMAP</label>
                <div class="btn-row" style="margin-top:0;">
                  <button class="btn" type="button" onclick="saveImapConfig()">Sauver IMAP</button>
                  <button class="btn btn-ok" type="button" onclick="readImapCode()">Lire code IMAP</button>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div id="paneSell" class="card">
          <h2>
            <span id="selTitle">Sélectionne un compte</span>
            <span id="selElo" class="badge-elo"></span>
          </h2>

          <div class="btn-row" style="margin-bottom: 12px; margin-top: 0;">
            <button class="btn btn-primary" type="button" onclick="readChessEmail()">Lire email depuis Chess.com</button>
            <button class="btn" type="button" onclick="genStrongPassword()">Générer MDP fort (Chess + Proton)</button>
            <button class="btn" type="button" onclick="openProtonMail()">Ouvrir Proton Mail (2FA)</button>
          </div>

          <div class="form-grid">
            <div class="field"><label>Login du compte Chess.com (Account details)</label><input id="accChessLogin" type="text" placeholder="Email Proton (ex: xxxx@proton.me)" /></div>
            <div class="field"><label>Mot de passe Chess.com (Account details)</label>
              <div class="pw-wrap"><input id="accChessPw" type="password" placeholder="Mot de passe Chess.com" /><button class="btn" type="button" onclick="togglePw('accChessPw')">Voir</button></div>
            </div>
            <div class="field"><label>Email du compte (Email details → Login)</label><input id="accEmail" type="email" placeholder="xxxx@proton.me" /></div>
            <div class="field"><label>Mot de passe du mail Proton (Email details → Password)</label>
              <div class="pw-wrap"><input id="accMailPw" type="password" placeholder="Identique à Chess.com si laissé vide" /><button class="btn" type="button" onclick="togglePw('accMailPw')">Voir</button></div>
            </div>
            <div class="field"><label>URL fournisseur mail (Provider URL)</label><input id="accMailProvider" type="text" placeholder="https://mail.proton.me/" /></div>
            <div class="field"><label>Informations supplémentaires (Additional Info)</label><input id="accAdditionalInfo" type="text" placeholder="https://mail.proton.me/" /></div>
            <div class="field"><label>Original Email (Offer Details)</label>
              <select id="accOrigEmail">
                <option value="Yes">Yes (Email d'origine fourni)</option>
                <option value="No">No</option>
              </select>
            </div>
            <div class="field"><label>Statut de vente</label>
              <select id="accStatus">
                <option value="ready">Prêt à vendre</option>
                <option value="listed">En vente sur Eldorado</option>
                <option value="sold">Vendu</option>
              </select>
            </div>
            <div class="field"><label>Prix par compte ($ USD sur Eldorado)</label><input id="accPrice" type="number" step="0.01" min="0.5" /></div>
            <div class="field"><label>Livraison (Delivery method)</label>
              <select id="accDelivery">
                <option value="instant">Automatic (Livraison instantanée)</option>
                <option value="manual">Manual (Livraison manuelle)</option>
              </select>
            </div>
          </div>

          <div class="field"><label>Titre de l'annonce Eldorado</label><input id="accTitle" type="text" /></div>
          <div class="field"><label>Description de l'annonce</label><textarea id="accDesc"></textarea></div>

          <div class="field">
            <label>Image utilisée automatiquement sur l'annonce</label>
            <div class="logo-preview">
              <img id="logoCard" src="" alt="Logo roi noir" />
              <div class="sub">Logo d'échecs configuré (`assets/offer_logo.jpg`) — envoyé automatiquement dans le formulaire Eldorado.</div>
            </div>
          </div>

          <div class="btn-row">
            <button class="btn" onclick="saveAccount()">Enregistrer le coffre</button>
            <button class="btn" onclick="setAccountStatus('listed')">Marquer En vente</button>
            <button class="btn" onclick="setAccountStatus('sold')">Marquer Vendu</button>
            <button class="btn" onclick="regenDraft()">Auto-générer depuis ELO</button>
            <button class="btn" onclick="copyDelivery()">Copier bloc livraison</button>
            <button class="btn btn-primary" onclick="publishOffer()">Pré-remplir sur Chrome (+ Logo)</button>
            <button class="btn btn-ok" onclick="publishViaApi()">Publier direct via API (1-clic)</button>
          </div>
        </div>

        <div class="card">
          <h2><span>Journal d'automatisation</span></h2>
          <div id="logsBox" class="logs"></div>
        </div>
      </div>
    </div>
  </div>
  <div id="toast" class="toast"></div>

  <script>
    const TOKEN = new URLSearchParams(location.search).get('token') || '';
    let stateData = null;
    let selectedPid = null;

    const $ = (id) => document.getElementById(id);
    function toast(msg) {
      const t = $('toast');
      t.textContent = msg;
      t.style.display = 'block';
      clearTimeout(t._tm);
      t._tm = setTimeout(() => { t.style.display = 'none'; }, 3000);
    }
    function togglePw(id) {
      const el = $(id);
      el.type = el.type === 'password' ? 'text' : 'password';
    }
    async function api(path, body = null) {
      const opts = { headers: { 'X-Sale-Token': TOKEN } };
      if (body !== null) {
        opts.method = 'POST';
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body);
      }
      const r = await fetch(path + (path.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(TOKEN), opts);
      return await r.json();
    }
    async function refreshState(keepForm = false) {
      const data = await api('/api/state');
      stateData = data;
      $('logoTop').src = '/logo.jpg?token=' + encodeURIComponent(TOKEN);
      $('logoCard').src = '/logo.jpg?token=' + encodeURIComponent(TOKEN);

      const tok = data.token_status || {};
      const pApi = $('pillApi');
      if (tok.has_token) {
        pApi.textContent = `API Token actif (${Math.ceil(tok.expires_in_sec / 60)} min)`;
        pApi.className = 'pill ok';
      } else if (tok.has_credentials) {
        pApi.textContent = 'API configurée (token à rafraîchir)';
        pApi.className = 'pill warn';
      } else {
        pApi.textContent = 'API non configurée';
        pApi.className = 'pill';
      }
      if (tok.swagger_endpoints_count > 0) {
        $('swaggerHint').textContent = `Swagger synchronisé : ${tok.swagger_endpoints_count} endpoints connus (${tok.swagger_synced_at}).`;
      }

      const br = data.browser_status || {};
      const pBr = $('pillBrowser');
      if (br.connected && br.logged_in) {
        pBr.textContent = 'Chrome Eldorado connecté';
        pBr.className = 'pill ok';
      } else if (br.connected) {
        pBr.textContent = 'Chrome ouvert (connexion requise)';
        pBr.className = 'pill warn';
      } else {
        pBr.textContent = 'Chrome Eldorado fermé';
        pBr.className = 'pill';
      }

      if (!keepForm) {
        const el = data.eldorado || {};
        $('elClientId').value = el.client_id || '';
        $('elClientSecret').value = el.client_secret || '';
        $('elDefPrice').value = el.default_price ?? 19.99;
        $('elCurrency').value = el.currency || 'EUR';
        $('elAutoPublish').checked = !!el.auto_publish;
        $('imapHost').value = el.imap_host || 'imap.gmail.com';
        $('imapEmail').value = el.imap_email || '';
        $('imapPw').value = el.imap_password || '';
      }

      const accounts = data.accounts || [];
      if (!selectedPid && accounts.length) selectedPid = accounts[0].profile_id;
      renderAccSidebar();
      if (!keepForm && selectedPid) {
        const cur = accounts.find(x => x.profile_id === selectedPid);
        if (cur) fillAccountForm(cur);
      }
      renderReserveList();
      renderLogs(data.logs || []);
    }
    function renderAccSidebar() {
      const list = $('accList');
      if (!list) return;
      const accounts = stateData?.accounts || [];
      const q = ($('accSearchInput')?.value || '').trim().toLowerCase();
      const flt = $('accFilterSel')?.value || 'all';
      const filtered = accounts.filter(a => {
        if (q && !(String(a.username || '').toLowerCase().includes(q) || String(a.chess_email || '').toLowerCase().includes(q) || String(a.label || '').toLowerCase().includes(q))) return false;
        if (flt === 'banned') return !!a.banned;
        if (flt === 'ready') return !a.banned && a.status === 'ready';
        if (flt === 'listed') return a.status === 'listed';
        if (flt === 'sold') return a.status === 'sold';
        return true;
      });
      $('accCount').textContent = `${filtered.length}/${accounts.length}`;
      list.innerHTML = '';
      filtered.forEach((a) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'acc-item' + (a.profile_id === selectedPid ? ' active' : '');
        const hasCreds = !!(a.chess_email && a.chess_password);
        const statusLbl = a.status === 'sold' ? 'Vendu' : (a.status === 'listed' ? 'En vente' : (a.pending_publish ? 'À valider (Chrome)' : (hasCreds ? 'Prêt' : 'À remplir')));
        btn.innerHTML = `
          <div class="acc-row">
            <span>${a.username || a.label}</span>
            <span class="${a.banned ? 'badge-ban' : 'badge-elo'}">${a.banned ? 'BAN' : (a.best_elo ? `${a.best_mode} ${a.best_elo}` : '—')}</span>
          </div>
          <div class="acc-meta">
            <span>${a.chess_email || 'Email manquant'}</span>
            <span>${statusLbl}</span>
          </div>`;
        btn.onclick = () => { selectedPid = a.profile_id; fillAccountForm(a); renderAccSidebar(); };
        list.appendChild(btn);
      });
    }
    function fillAccountForm(a) {
      $('selTitle').textContent = `${a.username || a.label} (${a.profile_id})`;
      $('selElo').textContent = a.banned ? 'COMPTE BANNI' : (a.ratings_line || '');
      $('accChessLogin').value = a.chess_login || '';
      $('accEmail').value = a.chess_email || '';
      $('accChessPw').value = a.chess_password || '';
      $('accMailPw').value = a.mail_password || '';
      $('accMailProvider').value = a.mail_provider_url || '';
      $('accAdditionalInfo').value = a.additional_info || a.mail_provider_url || '';
      $('accOrigEmail').value = a.original_email || 'Yes';
      $('accStatus').value = a.vault_status || 'ready';
      $('accPrice').value = a.price ?? 19.99;
      $('accDelivery').value = a.delivery_type || 'instant';
      $('accTitle').value = a.title || '';
      $('accDesc').value = a.description || '';
      if ($('prepAccBadge')) $('prepAccBadge').textContent = a.username || a.label || '';
      if ($('prepEmail')) $('prepEmail').value = a.chess_email || '';
      if ($('prepPw')) $('prepPw').value = a.chess_password || '';
    }
    function renderLogs(logs) {
      const box = $('logsBox');
      box.innerHTML = logs.map(l => `<div class="log-${l.kind || 'info'}">[${l.time}] ${l.message}</div>`).join('') || '<div class="sub">Aucune action pour le moment.</div>';
      box.scrollTop = box.scrollHeight;
    }
    async function saveAccount() {
      if (!selectedPid) return;
      const cur = (stateData?.accounts || []).find(x => x.profile_id === selectedPid);
      const res = await api('/api/account/save', {
        profile_id: selectedPid,
        username: cur?.username || '',
        chess_login: $('accChessLogin').value.trim(),
        chess_email: $('accEmail').value.trim(),
        chess_password: $('accChessPw').value,
        mail_password: $('accMailPw').value,
        mail_provider_url: $('accMailProvider').value.trim(),
        additional_info: $('accAdditionalInfo').value.trim(),
        original_email: $('accOrigEmail').value,
        status: $('accStatus').value,
        price: parseFloat($('accPrice').value || '19.99'),
        delivery_type: $('accDelivery').value,
        title: $('accTitle').value.trim(),
        description: $('accDesc').value.trim(),
      });
      toast(res.ok ? 'Identifiants et annonce enregistrés !' : (res.error || 'Erreur'));
      await refreshState(true);
    }
    async function setAccountStatus(st) {
      if (!selectedPid) return;
      $('accStatus').value = st;
      await saveAccount();
    }
    async function regenDraft() {
      if (!selectedPid) return;
      const res = await api('/api/draft/generate', { profile_id: selectedPid });
      if (res.ok && res.draft) {
        $('accTitle').value = res.draft.title;
        $('accDesc').value = res.draft.description;
        toast('Titre et description régénérés depuis ton ELO !');
      }
    }
    function copyDelivery() {
      const cur = (stateData?.accounts || []).find(x => x.profile_id === selectedPid);
      const txt = [
        `Chess.com Username: ${cur?.username || ''}`,
        `Chess.com Email: ${$('accEmail').value.trim()}`,
        `Chess.com Password: ${$('accChessPw').value}`,
        `Email Password: ${$('accMailPw').value || $('accChessPw').value}`,
      ].join('\n');
      navigator.clipboard.writeText(txt).then(() => toast('Bloc livraison copié !'));
    }
    function switchTab(name) {
      $('paneSell').style.display = name === 'sell' ? 'block' : 'none';
      $('panePrep').style.display = name === 'prep' ? 'block' : 'none';
      if ($('paneReserve')) $('paneReserve').style.display = name === 'reserve' ? 'block' : 'none';
      $('tabBtnSell').classList.toggle('active', name === 'sell');
      $('tabBtnPrep').classList.toggle('active', name === 'prep');
      if ($('tabBtnReserve')) $('tabBtnReserve').classList.toggle('active', name === 'reserve');
    }
    let lastReservedId = 0;
    function renderReserveList() {
      const resData = stateData?.reserve || {};
      const st = resData.stats || {};
      if ($('resStatsBadge')) {
        $('resStatsBadge').textContent = `${st.available || 0} dispo · ${st.in_progress || 0} en cours · ${st.created || 0} prêts · ${st.failed || 0} échecs`;
      }
      const box = $('resList');
      if (!box) return;
      const flt = $('resFilter') ? $('resFilter').value : '';
      const rows = (resData.entries || []).filter(r => !flt || r.status === flt);
      const inProg = (resData.entries || []).find(r => r.status === 'in_progress');
      if (inProg) lastReservedId = inProg.id;
      if ($('resActiveBanner')) {
        $('resActiveBanner').textContent = inProg
          ? `En cours (#${inProg.id}) : ${inProg.email} — profil ${inProg.profile_id || 'non lié'}`
          : 'Aucune réservation active (`in_progress`).';
      }
      box.innerHTML = rows.map(r => {
        const cls = r.status === 'created' || r.status === 'delivered_eldorado' ? 'log-ok' : (r.status === 'failed' ? 'log-err' : (r.status === 'in_progress' ? 'log-warn' : 'log-info'));
        const extra = r.chess_username ? ` · @${r.chess_username}` : (r.failure_reason ? ` · ${r.failure_reason}` : '');
        return `<div class="${cls}">[#${r.id}] [${r.status}] ${r.email}${extra}</div>`;
      }).join('') || '<div class="sub">Réserve vide pour ce filtre.</div>';
    }
    async function resImportEmails() {
      const raw = ($('resImportTxt')?.value || '').trim();
      if (!raw) { toast('Colle au moins une ligne email:motdepasse.'); return; }
      const r = await api('/api/reserve/import', { raw_text: raw });
      if (r.ok) {
        $('resImportTxt').value = '';
        toast(`Importé : +${r.added} ajouté(s), ${r.skipped_duplicate} doublon(s), ${r.skipped_invalid} invalide(s).`);
      } else {
        toast(r.error || 'Erreur import');
      }
      await refreshState(true);
    }
    async function resReserveAndOpen() {
      if (!selectedPid) { toast('Sélectionne d\'abord un profil à gauche.'); return; }
      const cd = parseFloat($('resCooldown')?.value || '5');
      const cur = (stateData?.accounts || []).find(x => x.profile_id === selectedPid);
      toast('Réservation atomique + ouverture Chess.com...');
      const r = await api('/api/reserve/start', {
        profile_id: selectedPid,
        cooldown_sec: isNaN(cd) ? 5 : cd,
        username: cur?.username || '',
      });
      if (r.ok && r.entry) {
        lastReservedId = r.entry.id;
        toast(`Réservé #${r.entry.id} (${r.entry.email}) — Chess.com /register ouvert !`);
        await refreshState(false);
      } else {
        toast(r.error || 'Impossible de réserver');
        await refreshState(true);
      }
    }
    async function resConfirmCreated() {
      const entries = stateData?.reserve?.entries || [];
      const target = entries.find(r => r.status === 'in_progress') || entries.find(r => r.id === lastReservedId);
      if (!target) { toast('Aucune entrée in_progress à valider.'); return; }
      const defaultUser = (stateData?.accounts || []).find(x => x.profile_id === (target.profile_id || selectedPid))?.username || '';
      const uname = prompt(`Pseudo Chess.com créé pour ${target.email} :`, defaultUser);
      if (!uname) return;
      const r = await api('/api/reserve/complete', {
        entry_id: target.id,
        profile_id: target.profile_id || selectedPid || '',
        chess_username: uname.trim(),
      });
      toast(r.ok ? `Compte @${uname.trim()} enregistré et lié pour Eldorado !` : (r.error || 'Erreur validation'));
      await refreshState(false);
    }
    async function resMarkFailed() {
      const entries = stateData?.reserve?.entries || [];
      const target = entries.find(r => r.status === 'in_progress') || entries.find(r => r.id === lastReservedId);
      if (!target) { toast('Aucune entrée in_progress à marquer en échec.'); return; }
      const reason = prompt(`Raison de l'échec pour ${target.email} :`, 'captcha_required');
      if (!reason) return;
      const r = await api('/api/reserve/fail', { entry_id: target.id, reason: reason.trim() });
      toast(r.ok ? `Entrée #${target.id} marquée failed (${reason.trim()}).` : (r.error || 'Erreur'));
      await refreshState(true);
    }
    async function resExportReady(fmt) {
      const r = await fetch(`/api/reserve/export?format=${encodeURIComponent(fmt || 'text')}&token=${encodeURIComponent(TOKEN)}`);
      const txt = await r.text();
      if (navigator.clipboard && txt) await navigator.clipboard.writeText(txt).catch(() => {});
      toast('Comptes prêts (avec mot de passe e-mail) copiés !');
    }
    function copyText(txt, okMsg) {
      if (!txt || txt === '—') return;
      navigator.clipboard.writeText(txt).then(() => toast(okMsg || 'Copié !'));
    }
    async function prepGenerateAll() {
      const chars = 'abcdefghjkmnpqrstuvwxyz23456789';
      const pwChars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';
      const syms = '!@#$';
      const a1 = new Uint32Array(9);
      const a2 = new Uint32Array(14);
      const a3 = new Uint32Array(1);
      crypto.getRandomValues(a1);
      crypto.getRandomValues(a2);
      crypto.getRandomValues(a3);
      const userPart = 'ch' + Array.from(a1, x => chars[x % chars.length]).join('');
      const email = `${userPart}@proton.me`;
      const pw = Array.from(a2, x => pwChars[x % pwChars.length]).join('') + syms[a3[0] % syms.length];
      $('prepEmail').value = email;
      $('prepPw').value = pw;
      $('accEmail').value = email;
      $('accChessLogin').value = email;
      $('accChessPw').value = pw;
      $('accMailPw').value = pw;
      $('accMailProvider').value = 'https://mail.proton.me/';
      $('accAdditionalInfo').value = 'https://mail.proton.me/';
      await saveAccount();
      toast(`Préparé : ${email}`);
    }
    async function openProtonSignup() {
      const email = $('prepEmail').value.trim() || $('accEmail').value.trim();
      const pw = $('prepPw').value || $('accChessPw').value;
      if (!email || !pw) {
        toast('Clique d\'abord sur "1. Générer Mail Proton + MDP fort".');
        return;
      }
      const userPart = email.split('@')[0] || email;
      if (navigator.clipboard) {
        navigator.clipboard.writeText(userPart).catch(() => {});
      }
      toast('Ouverture inscription Proton (identifiant copié : fais Ctrl+V dans Nom d\'utilisateur)...');
      const res = await api('/api/proton/signup', { email, password: pw });
      toast(res.ok ? `Proton ouvert ! Identifiant "${userPart}" copié (Ctrl+V dans Nom d'utilisateur).` : (res.error || 'Erreur ouverture Proton'));
      await refreshState(true);
    }
    async function openChessRegister(mode) {
      if (!selectedPid) return;
      toast('Ouverture Chess.com...');
      await api('/api/chesscom/open', {
        profile_id: selectedPid,
        mode: mode || 'register',
        email: $('prepEmail').value.trim() || $('accEmail').value.trim(),
        password: $('prepPw').value || $('accChessPw').value,
      });
    }
    async function readProtonCode() {
      toast('Lecture du code dans l\'onglet Proton...');
      const res = await api('/api/proton/read_code', {});
      if (res.ok) {
        $('detectedCodeVal').textContent = res.code || res.link || '—';
        toast(res.code ? `Code trouvé : ${res.code}` : 'Lien trouvé !');
      } else {
        toast(res.error || 'Aucun code trouvé');
      }
    }
    async function saveImapConfig() {
      await api('/api/eldorado/save', {
        imap_host: $('imapHost').value.trim(),
        imap_email: $('imapEmail').value.trim(),
        imap_password: $('imapPw').value,
      });
      toast('Config IMAP enregistrée !');
    }
    async function readImapCode() {
      await saveImapConfig();
      toast('Lecture des mails IMAP...');
      const res = await api('/api/imap/read_code', {});
      if (res.ok && res.code) {
        $('detectedCodeVal').textContent = res.code;
        toast(`Code IMAP trouvé : ${res.code}`);
      } else {
        toast(res.error || 'Aucun code trouvé');
      }
    }
    async function readChessEmail() {
      if (!selectedPid) return;
      toast('Lecture de l\'email depuis Chess.com...');
      const res = await api('/api/account/read_email', { profile_id: selectedPid });
      if (res.ok && res.email) {
        $('accEmail').value = res.email;
        $('accChessLogin').value = res.email;
        if (res.provider_url) {
          $('accMailProvider').value = res.provider_url;
          $('accAdditionalInfo').value = res.provider_url;
        }
        toast(`Email lu : ${res.email}`);
        await refreshState(true);
      } else {
        toast(res.error || 'Email non trouvé');
      }
    }
    function genStrongPassword() {
      const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789';
      const syms = '!@#$';
      const arr = new Uint32Array(14);
      const sArr = new Uint32Array(1);
      crypto.getRandomValues(arr);
      crypto.getRandomValues(sArr);
      const pw = Array.from(arr, x => chars[x % chars.length]).join('') + syms[sArr[0] % syms.length];
      $('accChessPw').value = pw;
      $('accMailPw').value = pw;
      toast('Mot de passe fort généré pour Chess.com & Proton !');
    }
    async function openProtonMail() {
      toast('Ouverture de Proton Mail (:9233)...');
      const res = await api('/api/proton/open', {
        email: $('accEmail').value.trim(),
        password: $('accMailPw').value || $('accChessPw').value,
      });
      if (!res.ok) toast(res.error || 'Erreur ouverture Proton');
    }
    async function saveEldorado(testToken) {
      const res = await api('/api/eldorado/save', {
        client_id: $('elClientId').value.trim(),
        client_secret: $('elClientSecret').value.trim(),
        default_price: parseFloat($('elDefPrice').value || '19.99'),
        currency: $('elCurrency').value,
        auto_publish: $('elAutoPublish').checked,
        test_token: !!testToken,
      });
      if (res.token_result && res.token_result.ok) {
        toast('API connectée : Token JWT actif !');
      } else if (res.token_result && res.token_result.error) {
        toast(res.token_result.error);
      } else {
        toast('Réglages Eldorado enregistrés.');
      }
      await refreshState(true);
    }
    async function openEldorado(dest) {
      toast('Ouverture de Chrome Eldorado...');
      await api('/api/eldorado/browser/open', { dest });
      setTimeout(() => refreshState(true), 1500);
    }
    async function syncSwagger() {
      toast('Lecture Swagger Eldorado en cours...');
      const res = await api('/api/eldorado/browser/swagger', {});
      toast(res.ok ? `${res.count} endpoints lus !` : (res.error || 'Échec Swagger'));
      await refreshState(true);
    }
    async function publishOffer() {
      await saveAccount();
      toast('Automatisation Chrome Eldorado lancée...');
      const res = await api('/api/eldorado/publish', {
        profile_id: selectedPid,
        auto_publish: $('elAutoPublish').checked,
      });
      toast(res.ok ? 'Annonce pré-remplie sur Eldorado.gg !' : (res.error || 'Vérifie Chrome Eldorado'));
      await refreshState(true);
    }
    async function publishViaApi() {
      await saveAccount();
      toast('Publication directe via API Eldorado...');
      const res = await api('/api/eldorado/publish_api', {
        profile_id: selectedPid,
      });
      toast(res.ok ? 'Offre créée directement sur Eldorado via API !' : (res.error || 'Erreur API Eldorado'));
      await refreshState(true);
    }
    refreshState(false);
    setInterval(() => refreshState(true), 5000);
  </script>
</body>
</html>
"""


class LocalSaleServer:
    """Loopback-only HTTP server powering the local 'Vente Eldorado.gg' automation page."""

    def __init__(
        self,
        get_profiles_fn: Callable[[], list[dict[str, Any]]],
        get_badges_fn: Callable[[], dict[str, dict[str, Any]]],
        base_dir: Path = BASE_DIR,
        on_vault_change: Optional[Callable[[], None]] = None,
    ) -> None:
        self._get_profiles = get_profiles_fn
        self._get_badges = get_badges_fn
        self._on_vault_change = on_vault_change
        self.base_dir = base_dir
        self.vault = SellerVault(base_dir / "seller_vault.json")
        self.api = EldoradoApiClient(self.vault)
        self._logs: deque[dict[str, str]] = deque(maxlen=80)
        self.browser = EldoradoBrowserAutomator(self.vault, base_dir=base_dir, log_fn=self._add_log)
        self.reserve = EmailReserveStore(base_dir / "email_reserve.db")
        self.creator = AccountCreationManager(self.reserve, self.vault, self.browser, log_fn=self._add_log)
        sync_vault_into_reserve(self.reserve, self.vault)
        self._token = secrets.token_urlsafe(24)
        self._pending_publish_pid: str = ""
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0

    def _notify_vault_change(self) -> None:
        if self._on_vault_change is not None:
            try:
                self._on_vault_change()
            except Exception:
                pass

    def _add_log(self, message: str, kind: str = "info") -> None:
        self._logs.append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "message": message,
            "kind": kind,
        })

    @property
    def url(self) -> str:
        if not self._port:
            return ""
        return f"http://127.0.0.1:{self._port}/?token={self._token}"

    def _build_state_payload(self) -> dict[str, Any]:
        profiles = self._get_profiles() or []
        badges = self._get_badges() or {}
        browser_st = self.browser.inspect_status()
        cur_el_url = str(browser_st.get("url") or "").lower()
        if (
            self._pending_publish_pid
            and browser_st.get("connected")
            and "eldorado.gg" in cur_el_url
            and "/sell/offer/account/547" not in cur_el_url
            and "/login" not in cur_el_url
        ):
            done_pid = self._pending_publish_pid
            self._pending_publish_pid = ""
            self.vault.save_account(done_pid, {
                "status": "listed",
                "last_listing_url": str(browser_st.get("url") or ""),
                "last_listed_at": datetime.now().isoformat(timespec="seconds"),
            })
            self._notify_vault_change()
            self._add_log(f"Annonce validée dans Chrome → statut passé à En vente ({done_pid})", "ok")

        snap = self.vault.snapshot()
        el = snap.get("eldorado", {})
        accs_out = []
        for p in profiles:
            pid = str(p.get("id") or "")
            uname = str(p.get("username") or "").strip()
            badge = badges.get(uname.lower()) if uname else None
            v_acc = self.vault.get_account(pid, uname)
            draft = generate_offer_draft(p, badge, v_acc, el)
            draft["label"] = str(p.get("label") or pid)
            draft["vault_status"] = str(v_acc.get("status") or "ready")
            draft["status"] = draft["vault_status"]
            draft["pending_publish"] = bool(self._pending_publish_pid == pid)
            accs_out.append(draft)
        return {
            "ok": True,
            "eldorado": {
                "client_id": el.get("client_id", ""),
                "client_secret": el.get("client_secret", ""),
                "currency": el.get("currency", "USD"),
                "default_price": el.get("default_price", 19.99),
                "delivery_time": el.get("delivery_time", "Instant"),
                "auto_publish": bool(el.get("auto_publish", False)),
                "imap_host": el.get("imap_host", "imap.gmail.com"),
                "imap_email": el.get("imap_email", ""),
                "imap_password": el.get("imap_password", ""),
            },
            "token_status": self.api.token_status(),
            "browser_status": browser_st,
            "accounts": accs_out,
            "reserve": {
                "stats": self.reserve.stats(),
                "entries": self.reserve.list_entries()[:120],
            },
            "logs": list(self._logs),
        }

    def start(self) -> str:
        if self._httpd is not None and self._port:
            return self.url
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _authorized(self) -> bool:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = (qs.get("token") or [""])[0]
                h_tok = self.headers.get("X-Sale-Token", "")
                return secrets.compare_digest(q_tok, parent._token) or secrets.compare_digest(h_tok, parent._token)

            def _send_json(self, obj: Any, status: int = 200) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                ln = int(self.headers.get("Content-Length") or 0)
                if ln <= 0 or ln > 262144:
                    return {}
                raw = self.rfile.read(ln)
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}

            def do_GET(self) -> None:
                if not self._authorized():
                    self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                path = urllib.parse.urlparse(self.path).path
                if path == "/":
                    raw = _SALE_PAGE_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif path == "/logo.jpg":
                    logo = parent.base_dir / "assets" / "offer_logo.jpg"
                    if not logo.is_file():
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    raw = logo.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif path == "/api/state":
                    self._send_json(parent._build_state_payload())
                elif path == "/api/reserve/export":
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    fmt = (qs.get("format") or ["text"])[0]
                    raw_txt = parent.reserve.export_eldorado_ready(format_kind=fmt).encode("utf-8")
                    ctype = "application/json" if fmt == "json" else ("text/csv" if fmt == "csv" else "text/plain")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", f"{ctype}; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw_txt)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(raw_txt)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                if not self._authorized():
                    self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                if path == "/api/account/save":
                    pid = str(body.get("profile_id") or "").strip()
                    if not pid:
                        self._send_json({"ok": False, "error": "profile_id manquant"}, 400)
                        return
                    saved = parent.vault.save_account(pid, body)
                    if str(body.get("status") or "").lower() == "sold":
                        target_res = saved.get("reserve_id") or saved.get("chess_email") or ""
                        if target_res:
                            dlv = parent.reserve.mark_delivered_eldorado(target_res, order_id=str(body.get("eldorado_order_id") or ""))
                            if dlv:
                                parent.vault.save_account(pid, {
                                    "eldorado_sent_at": dlv.get("eldorado_sent_at", ""),
                                    "eldorado_order_id": dlv.get("eldorado_order_id", ""),
                                })
                    parent._add_log(f"Coffre mis à jour pour {saved.get('username') or pid}", "ok")
                    parent._notify_vault_change()
                    self._send_json({"ok": True})
                elif path == "/api/reserve/import":
                    sync_vault_into_reserve(parent.reserve, parent.vault)
                    res = parent.reserve.import_text(
                        str(body.get("raw_text") or ""),
                        existing_used_emails=collect_vault_used_emails(parent.vault),
                    )
                    res["ok"] = True
                    parent._add_log(
                        f"Réserve importée : +{res['added']} ajouté(s), {res['skipped_duplicate']} doublon(s).",
                        "ok" if res["added"] else "info",
                    )
                    self._send_json(res)
                elif path == "/api/reserve/start":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    rel_dir = str(prof.get("dir") or "") if prof else ""
                    if "cooldown_sec" in body:
                        try:
                            parent.creator.config.cooldown_sec = max(0.0, float(body["cooldown_sec"]))
                        except Exception:
                            pass
                    res = parent.creator.reserve_and_prepare(
                        profile_id=pid,
                        profile_rel_dir=rel_dir,
                        username=str(body.get("username") or ""),
                        email_or_id=body.get("email_or_id"),
                        open_browser=bool(rel_dir),
                    )
                    self._send_json(res)
                elif path == "/api/reserve/complete":
                    eid = int(body.get("entry_id") or 0)
                    res = parent.creator.confirm_created(
                        entry_id=eid,
                        profile_id=str(body.get("profile_id") or ""),
                        chess_username=str(body.get("chess_username") or ""),
                        chess_password=str(body.get("chess_password") or ""),
                    )
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/reserve/fail":
                    eid = int(body.get("entry_id") or 0)
                    res = parent.creator.mark_attempt_failed(eid, str(body.get("reason") or "manual_failure"))
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/reserve/delivered":
                    target = body.get("target") or body.get("entry_id") or ""
                    res = parent.reserve.mark_delivered_eldorado(target, order_id=str(body.get("order_id") or ""))
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/account/read_email":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof or not prof.get("dir"):
                        self._send_json({"ok": False, "error": "Profil navigateur introuvable"}, 404)
                        return
                    res = parent.browser.read_chesscom_email(str(prof["dir"]))
                    if res.get("ok") and res.get("email"):
                        prov = res.get("provider_url") or "https://mail.proton.me/"
                        parent.vault.save_account(pid, {
                            "username": str(prof.get("username") or ""),
                            "chess_email": res["email"],
                            "chess_login": res["email"],
                            "mail_provider_url": prov,
                            "additional_info": prov,
                        })
                    self._send_json(res)
                elif path == "/api/proton/open":
                    res = parent.browser.open_proton_helper(
                        email=str(body.get("email") or ""),
                        password=str(body.get("password") or ""),
                    )
                    self._send_json(res)
                elif path == "/api/proton/signup":
                    res = parent.browser.open_proton_signup(
                        email=str(body.get("email") or ""),
                        password=str(body.get("password") or ""),
                    )
                    self._send_json(res)
                elif path == "/api/proton/read_code":
                    res = parent.browser.read_proton_inbox_code()
                    self._send_json(res)
                elif path == "/api/chesscom/open":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof or not prof.get("dir"):
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    res = parent.browser.open_chesscom_for_account(
                        str(prof["dir"]),
                        mode=str(body.get("mode") or "register"),
                        email=str(body.get("email") or ""),
                        password=str(body.get("password") or ""),
                        username=str(prof.get("username") or ""),
                    )
                    self._send_json(res)
                elif path == "/api/imap/read_code":
                    el = parent.vault.snapshot().get("eldorado", {})
                    res = fetch_imap_verification_code(
                        el.get("imap_host", ""),
                        el.get("imap_email", ""),
                        el.get("imap_password", ""),
                    )
                    if res.get("ok"):
                        parent._add_log(f"Code IMAP trouvé : {res.get('code')} ({res.get('subject')})", "ok")
                    else:
                        parent._add_log(str(res.get("error") or "Échec lecture IMAP"), "warn")
                    self._send_json(res)
                elif path == "/api/draft/generate":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    uname = str(prof.get("username") or "").strip().lower()
                    badge = (parent._get_badges() or {}).get(uname) if uname else None
                    el = parent.vault.snapshot().get("eldorado", {})
                    draft = generate_offer_draft(prof, badge, {}, el)
                    self._send_json({"ok": True, "draft": draft})
                elif path == "/api/eldorado/save":
                    el = parent.vault.update_eldorado(body)
                    tok_res = None
                    if body.get("test_token"):
                        tok_res = parent.api.request_token(el.get("client_id"), el.get("client_secret"))
                        if tok_res.get("ok"):
                            parent._add_log("Token OAuth Eldorado obtenu avec succès", "ok")
                        else:
                            parent._add_log(str(tok_res.get("error") or "Échec token Eldorado"), "error")
                    self._send_json({"ok": True, "token_result": tok_res})
                elif path == "/api/eldorado/browser/open":
                    dest = str(body.get("dest") or "sell")
                    url = ELDORADO_SELLER_API_URL if dest == "seller-api" else ELDORADO_SELL_URL
                    res = parent.browser.open_browser(url)
                    self._send_json(res)
                elif path == "/api/eldorado/browser/swagger":
                    res = parent.browser.sync_swagger_via_browser()
                    self._send_json(res)
                elif path == "/api/eldorado/publish_api":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    uname = str(prof.get("username") or "").strip().lower()
                    badge = (parent._get_badges() or {}).get(uname) if uname else None
                    el = parent.vault.snapshot().get("eldorado", {})
                    v_acc = parent.vault.get_account(pid, uname)
                    draft = generate_offer_draft(prof, badge, v_acc, el)
                    res = parent.api.create_account_offer(draft)
                    if res.get("ok"):
                        offer_id = (res.get("data") or {}).get("id") if isinstance(res.get("data"), dict) else ""
                        parent.vault.save_account(pid, {
                            "status": "listed",
                            "last_listing_url": f"https://www.eldorado.gg/account-offers/{offer_id}" if offer_id else "",
                            "last_listed_at": datetime.now().isoformat(timespec="seconds"),
                        })
                        parent._notify_vault_change()
                        parent._add_log(f"Offre créée via API Eldorado (id={offer_id or '?'})", "ok")
                    else:
                        parent._add_log(f"Échec publication API : {res.get('error') or res.get('data')}", "error")
                    self._send_json(res)
                elif path == "/api/eldorado/publish":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    uname = str(prof.get("username") or "").strip().lower()
                    badge = (parent._get_badges() or {}).get(uname) if uname else None
                    el = parent.vault.snapshot().get("eldorado", {})
                    v_acc = parent.vault.get_account(pid, uname)
                    draft = generate_offer_draft(prof, badge, v_acc, el)
                    auto_pub = bool(body.get("auto_publish", el.get("auto_publish", False)))
                    res = parent.browser.publish_offer_via_browser(
                        draft,
                        logo_path=parent.base_dir / "assets" / "offer_logo.jpg",
                        auto_publish=auto_pub,
                    )
                    if res.get("ok") and res.get("submitted"):
                        parent._pending_publish_pid = ""
                        parent.vault.save_account(pid, {
                            "status": "listed",
                            "last_listing_url": res.get("url", ""),
                            "last_listed_at": datetime.now().isoformat(timespec="seconds"),
                        })
                        parent._notify_vault_change()
                    elif res.get("ok"):
                        parent._pending_publish_pid = pid
                    self._send_json(res)
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="LocalSaleServer", daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        self._port = 0
        self.browser._close_ws()
