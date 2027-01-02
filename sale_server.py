# Chess Assistant Pro - sale_server.py
"""Loopback-only HTTP server powering the local 'Vente Eldorado.gg' UI & automation API."""
from __future__ import annotations

import base64
import io
import json
import os
import secrets
import threading
import urllib.parse
import zipfile
from collections import deque
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from account_creator import (
    AccountCreationManager,
    collect_vault_used_emails,
    ensure_chesscom_email_verified,
    generate_available_chess_username,
    generate_chess_username,
    sync_vault_into_reserve,
)
from board_reader import _find_cdp_port_owning_dir, close_cdp_browser
from config import BASE_DIR
from eldorado_api import (
    CUSTOM_OFFER_LOGO_STEM,
    ELDORADO_SELLER_API_URL,
    ELDORADO_SELL_URL,
    EldoradoApiClient,
    SellerVault,
    compute_market_quotas_snapshot,
    extract_offer_id_from_response,
    generate_offer_draft,
    get_marketplace_lock_reason,
    resolve_offer_logo_path,
    sanitize_g2g_description,
    suggest_price_for_elo,
    verify_account_mail_ready,
    verify_account_ranks_ready,
)
from eldorado_browser import EldoradoBrowserAutomator, fetch_imap_verification_code
from email_reserve import EmailReserveStore, QUEUE_DELIVERED
from g2g_browser import (
    G2GBrowserAutomator,
    G2G_BULK_CSV_DEFAULT_HEADERS,
    G2G_OFFER_ID_RE,
    G2G_TIER_MAP,
    G2G_TIER_SPECS,
    build_g2g_tier_draft,
    collect_g2g_bulk_candidates,
    export_g2g_bulk_csvs,
    format_g2g_delivery_payload,
    load_last_g2g_bulk_export,
    mark_g2g_batch_listed,
    parse_g2g_csv_headers,
    resolve_g2g_destination_url,
    resolve_g2g_tier_key,
)
from game_tracker import enrich_badge_with_latest_game, fetch_chesscom_account_badge
from mail_providers import list_mail_providers, resolve_mail_provider_info
from arbitrage_scanner import (
    ArbitrageManager,
    ArbitrageStore,
    build_seo_description,
    build_seo_title,
    compute_economics,
)


class LocalSaleServer:
    """Loopback-only HTTP server powering the local 'Vente Eldorado.gg' automation page."""

    def __init__(
        self,
        get_profiles_fn: Callable[[], list[dict[str, Any]]],
        get_badges_fn: Callable[[], dict[str, dict[str, Any]]],
        base_dir: Path = BASE_DIR,
        on_vault_change: Optional[Callable[[], None]] = None,
        set_ban_fn: Optional[Callable[[str, bool, str], dict[str, Any]]] = None,
        allocate_profile_fn: Optional[Callable[[], dict[str, Any]]] = None,
        on_reserve_created_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._get_profiles = get_profiles_fn
        self._get_badges = get_badges_fn
        self._on_vault_change = on_vault_change
        self._set_ban_fn = set_ban_fn
        self._allocate_profile_fn = allocate_profile_fn
        self._on_reserve_created_fn = on_reserve_created_fn
        self.base_dir = base_dir
        self.vault = SellerVault(base_dir / "seller_vault.json")
        self.api = EldoradoApiClient(self.vault)
        self._logs: deque[dict[str, str]] = deque(maxlen=80)
        self.arbitrage = ArbitrageManager(
            self.api,
            store=ArbitrageStore(base_dir / "arbitrage_store.json"),
            log_fn=self._add_log,
        )
        self.browser = EldoradoBrowserAutomator(self.vault, base_dir=base_dir, log_fn=self._add_log)
        self.g2g_browser = G2GBrowserAutomator(self.vault, base_dir=base_dir, log_fn=self._add_log)
        self.reserve = EmailReserveStore(base_dir / "email_reserve.db")
        self.creator = AccountCreationManager(self.reserve, self.vault, self.browser, log_fn=self._add_log)
        sync_vault_into_reserve(self.reserve, self.vault)
        self._token = self._load_or_create_ui_token()
        self._pending_publish_pid: str = ""
        self._reg_stop_event = threading.Event()
        self._publish_lock = threading.Lock()
        self._publish_inflight: set[str] = set()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._port: int = 0

    def _refresh_fresh_badge_for_account(self, pid: str, uname: str) -> dict[str, Any]:
        """Fetch fresh Chess.com rating (+ latest archive game) and reconcile with cached live badge."""
        import time as _time
        badges_map = self._get_badges() or {}
        cached = (badges_map.get(uname.lower()) if uname else None) or badges_map.get(pid.lower()) or {}
        live: dict[str, Any] = {}
        if uname:
            try:
                try:
                    live = fetch_chesscom_account_badge(uname, timeout=3.0, include_web_stats=True) or {}
                except TypeError:
                    live = fetch_chesscom_account_badge(uname, timeout=3.0) or {}
                if live and not live.get("banned") and live.get("stats_dates"):
                    live = enrich_badge_with_latest_game(uname, live, timeout=2.0) or live
            except Exception:
                live = {}
        if live.get("banned"):
            return live
        live_ratings = (live.get("ratings") or {}) if isinstance(live, dict) else {}
        has_live_ratings = any(isinstance(v, int) and v > 0 for v in live_ratings.values())
        if has_live_ratings:
            live_ts = float((cached.get("live_updated_at") if isinstance(cached, dict) else 0) or 0)
            if live_ts > 0 and (_time.time() - live_ts) <= 300.0:
                c_ratings = (cached.get("ratings") or {}) if isinstance(cached, dict) else {}
                merged = dict(live)
                merged_ratings = dict(live_ratings)
                merged_modes = [dict(m) for m in (live.get("modes") or []) if isinstance(m, dict)]
                cat_meta = {"blitz": ("B", "Blitz"), "bullet": ("Bu", "Bullet"), "rapid": ("R", "Rapide")}
                changed = False
                for cat, (code, label) in cat_meta.items():
                    cv = int(c_ratings.get(cat) or 0)
                    lv = int(merged_ratings.get(cat) or 0)
                    if cv > lv:
                        merged_ratings[cat] = cv
                        updated = False
                        for m in merged_modes:
                            if str(m.get("code") or "").lower() == code.lower() or str(m.get("label") or "").lower() == label.lower():
                                m["rating"] = cv
                                updated = True
                        if not updated:
                            merged_modes.append({"code": code, "label": label, "rating": cv})
                        changed = True
                if changed:
                    merged["ratings"] = merged_ratings
                    merged["modes"] = merged_modes
                return merged
            return live
        return cached if isinstance(cached, dict) else {}

    def _resolve_sale_asset(self, filename: str) -> Optional[Path]:
        for root in (self.base_dir, BASE_DIR):
            cand = (root / "ui" / "sale" / filename).resolve()
            if cand.is_file():
                return cand
        return None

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

    def _ui_token_path(self) -> Path:
        return self.base_dir / ".sale_ui_token"

    def _ui_port_path(self) -> Path:
        return self.base_dir / ".sale_ui_port"

    def _load_or_create_ui_token(self) -> str:
        path = self._ui_token_path()
        try:
            if path.is_file():
                existing = path.read_text(encoding="utf-8").strip()
                if len(existing) >= 16:
                    return existing
        except Exception:
            pass
        token = secrets.token_urlsafe(24)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(token, encoding="utf-8")
        except Exception:
            pass
        return token

    def _preferred_ui_port(self) -> int:
        try:
            raw = self._ui_port_path().read_text(encoding="utf-8").strip()
            port = int(raw)
            if 1024 <= port <= 65535:
                return port
        except Exception:
            pass
        return 0

    def _remember_ui_port(self, port: int) -> None:
        try:
            self._ui_port_path().write_text(str(int(port)), encoding="utf-8")
        except Exception:
            pass

    def _inject_ui_token(self, html: bytes) -> bytes:
        text = html.decode("utf-8")
        token_js = json.dumps(self._token)
        snippet = f"<script>window.__SALE_TOKEN__={token_js};</script>"
        if "</head>" in text:
            text = text.replace("</head>", snippet + "\n</head>", 1)
        else:
            text = snippet + text
        quoted = urllib.parse.quote(self._token)
        text = text.replace('href="/arbitrage"', f'href="/arbitrage?token={quoted}"')
        text = text.replace('href="/"', f'href="/?token={quoted}"')
        return text.encode("utf-8")

    @property
    def url(self) -> str:
        if not self._port:
            return ""
        return f"http://127.0.0.1:{self._port}/?token={self._token}"

    def sync_eldorado_orders(self) -> dict[str, Any]:
        """Synchronize live Eldorado sold orders with SellerVault and EmailReserveStore."""
        res = self.api.sync_orders_with_vault_and_reserve(
            profiles=self._get_profiles() or [],
            reserve=self.reserve,
            log_fn=self._add_log,
        )
        if res.get("ok") and res.get("updated_count", 0) > 0:
            self._notify_vault_change()
        return res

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
        g2g_cfg = snap.get("g2g", {})
        g2g_browser_st = self.g2g_browser.inspect_status()
        accs_out = []
        seen_pids: set[str] = set()
        for p in profiles:
            pid = str(p.get("id") or "")
            seen_pids.add(pid)
            uname = str(p.get("username") or "").strip()
            badge = badges.get(uname.lower()) if uname else None
            v_acc = self.vault.get_account(pid, uname)
            st_vault = str(v_acc.get("status") or "ready").lower()
            if st_vault in ("refund_reserve", "refund_delivered"):
                continue
            res_entry = self.reserve.get_entry_by_profile_or_username(pid, uname)
            draft = generate_offer_draft(p, badge, v_acc, el)
            draft["label"] = str(p.get("label") or pid)
            draft["vault_status"] = str(v_acc.get("status") or "ready")
            draft["status"] = draft["vault_status"]
            draft["g2g_status"] = str(v_acc.get("g2g_status") or "ready").strip().lower() or "ready"
            g2g_tier = resolve_g2g_tier_key({**draft, **v_acc}, badge)
            g2g_tpl = build_g2g_tier_draft(g2g_tier)
            draft["g2g_tier"] = g2g_tier
            if not str(v_acc.get("g2g_title") or "").strip():
                draft["g2g_title"] = g2g_tpl["g2g_title"]
            if not str(v_acc.get("g2g_description") or "").strip():
                draft["g2g_description"] = g2g_tpl["g2g_description"]
            if v_acc.get("g2g_price") in (None, ""):
                draft["g2g_price"] = g2g_tpl["g2g_price"]
            if not draft.get("g2g_delivery_payload"):
                draft["g2g_delivery_payload"] = format_g2g_delivery_payload(draft)
            draft["g2g_eligible"] = bool(
                not draft.get("banned")
                and draft["vault_status"] == "ready"
                and draft["g2g_status"] == "ready"
                and bool(draft.get("chess_email") and draft.get("chess_password"))
                and (int(draft.get("best_elo") or draft.get("blitz_elo") or 0) >= 800 or bool(v_acc.get("fresh_account")))
            )
            draft["queue_state"] = str((res_entry or {}).get("queue_state") or "")
            draft["pending_publish"] = bool(self._pending_publish_pid == pid)
            accs_out.append(draft)

        # Include archived sold accounts whose browser profile was cleaned up
        for k, v_acc in (snap.get("accounts") or {}).items():
            if not k.startswith("sold_archive_") or not isinstance(v_acc, dict):
                continue
            uname = str(v_acc.get("username") or "").strip()
            badge = badges.get(uname.lower()) if uname else None
            stub = {"id": k, "label": uname or k, "username": uname}
            draft = generate_offer_draft(stub, badge, v_acc, el)
            draft["label"] = uname or k
            draft["vault_status"] = "sold"
            draft["status"] = "sold"
            draft["pending_publish"] = False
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
                "default_mail_provider": el.get("default_mail_provider", "outlook"),
                "market_quotas": el.get("market_quotas", {}),
            },
            "market_quotas": compute_market_quotas_snapshot(
                snap.get("accounts"),
                badges,
                el.get("market_quotas"),
                profiles=profiles,
            ),
            "mail_providers": list_mail_providers(),
            "token_status": self.api.token_status(),
            "has_custom_logo": resolve_offer_logo_path(self.base_dir).stem == CUSTOM_OFFER_LOGO_STEM,
            "browser_status": browser_st,
            "g2g": {
                "auto_delivery": bool(g2g_cfg.get("auto_delivery", True)),
                "requires_2fa": bool(g2g_cfg.get("requires_2fa", True)),
                "default_price": g2g_cfg.get("default_price", 19.99),
                "currency": g2g_cfg.get("currency", "USD"),
                "media_title": str(g2g_cfg.get("media_title") or "Chesscom Account"),
                "media_url": str(g2g_cfg.get("media_url") or ""),
                "local_logo_path": str((self.base_dir / "assets" / "g2g_chess_king.jpg").resolve()),
                "tier_offers": dict(g2g_cfg.get("tier_offers") or {}),
                "tier_specs": [build_g2g_tier_draft(t["key"]) | {"label": t["label"]} for t in G2G_TIER_SPECS],
                "csv_headers": parse_g2g_csv_headers(g2g_cfg.get("csv_headers")),
                "default_csv_headers": list(G2G_BULK_CSV_DEFAULT_HEADERS),
                "bulk_counts": {
                    "reserved": collect_g2g_bulk_candidates(self.vault, self._get_profiles(), badges, scope="reserved")["counts_by_tier"],
                    "all_free": collect_g2g_bulk_candidates(self.vault, self._get_profiles(), badges, scope="all_free")["counts_by_tier"],
                },
                "last_bulk_export": load_last_g2g_bulk_export(self.base_dir),
            },
            "g2g_browser_status": g2g_browser_st,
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

            def _token_matches(self, candidate: str) -> bool:
                got = str(candidate or "")
                expected = str(parent._token or "")
                if not got or not expected or len(got) != len(expected):
                    return False
                return secrets.compare_digest(got, expected)

            def _cookie_token(self) -> str:
                raw = self.headers.get("Cookie") or ""
                for part in raw.split(";"):
                    if "=" not in part:
                        continue
                    key, val = part.split("=", 1)
                    if key.strip() == "sale_ui_token":
                        return urllib.parse.unquote(val.strip())
                return ""

            def _authorized(self) -> bool:
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = (qs.get("token") or [""])[0]
                h_tok = self.headers.get("X-Sale-Token", "")
                return (
                    self._token_matches(q_tok)
                    or self._token_matches(h_tok)
                    or self._token_matches(self._cookie_token())
                )

            def _wants_html(self) -> bool:
                path = urllib.parse.urlparse(self.path).path
                if path in ("/", "/arbitrage", "/arbitrage.html"):
                    return True
                accept = str(self.headers.get("Accept") or "").lower()
                return "text/html" in accept

            def _send_unauthorized(self) -> None:
                if self._wants_html():
                    page = (
                        "<!DOCTYPE html><html lang='fr'><head><meta charset='UTF-8'/>"
                        "<meta name='viewport' content='width=device-width, initial-scale=1'/>"
                        "<title>Sniper Eldorado — session requise</title>"
                        "<style>body{margin:0;background:#000;color:#f5f5f7;font:15px/1.5 Segoe UI,sans-serif;"
                        "display:flex;min-height:100vh;align-items:center;justify-content:center}"
                        "main{max-width:520px;padding:28px;border:1px solid rgba(255,255,255,.12);"
                        "border-radius:18px;background:#111113}h1{margin:0 0 10px;font-size:22px}"
                        "p{color:#a1a1a6;margin:0 0 10px}</style></head><body><main>"
                        "<h1>Sniper Eldorado inaccessible</h1>"
                        "<p>La session locale a expiré ou le jeton manque dans l’adresse.</p>"
                        "<p>Rouvre <strong>Vente</strong> depuis Chess Assistant, puis clique sur "
                        "<strong>Sniper Eldorado</strong>. Un favori d’hier sans jeton ne suffit plus.</p>"
                        "</main></body></html>"
                    ).encode("utf-8")
                    self.send_response(HTTPStatus.UNAUTHORIZED)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(page)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(page)
                    return
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)

            def _send_bytes(self, raw: bytes, ctype: str, set_auth_cookie: bool = False) -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                if set_auth_cookie:
                    cookie = (
                        f"sale_ui_token={urllib.parse.quote(parent._token)}; "
                        "Path=/; SameSite=Lax; HttpOnly"
                    )
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                self.wfile.write(raw)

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
                if ln <= 0 or ln > 16_777_216:
                    return {}
                raw = self.rfile.read(ln)
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}

            def do_GET(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                static_mimes = {
                    "/sale.css": "text/css; charset=utf-8",
                    "/sale.js": "application/javascript; charset=utf-8",
                    "/arbitrage.css": "text/css; charset=utf-8",
                    "/arbitrage.js": "application/javascript; charset=utf-8",
                    "/favicon.svg": "image/svg+xml",
                    "/arbitrage-logo.svg": "image/svg+xml",
                }
                if path in static_mimes:
                    asset = parent._resolve_sale_asset(path.lstrip("/"))
                    if asset is None:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(asset.read_bytes(), static_mimes[path])
                    return

                if not self._authorized():
                    self._send_unauthorized()
                    return
                if path == "/":
                    asset = parent._resolve_sale_asset("index.html")
                    if asset is None:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(parent._inject_ui_token(asset.read_bytes()), "text/html; charset=utf-8", set_auth_cookie=True)
                elif path in ("/arbitrage", "/arbitrage.html"):
                    asset = parent._resolve_sale_asset("arbitrage.html")
                    if asset is None:
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    self._send_bytes(parent._inject_ui_token(asset.read_bytes()), "text/html; charset=utf-8", set_auth_cookie=True)
                elif path == "/api/arbitrage/state":
                    self._send_json(parent.arbitrage.build_state_payload())
                elif path == "/logo.jpg":
                    logo = resolve_offer_logo_path(parent.base_dir)
                    if not logo.is_file():
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    ext = logo.suffix.lower()
                    mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
                    self._send_bytes(logo.read_bytes(), mime)
                elif path == "/g2g-logo.jpg":
                    g2g_logo = parent.base_dir / "assets" / "g2g_chess_king.jpg"
                    if not g2g_logo.is_file():
                        g2g_logo = resolve_offer_logo_path(parent.base_dir)
                    if not g2g_logo.is_file():
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    ext = g2g_logo.suffix.lower()
                    mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")
                    self._send_bytes(g2g_logo.read_bytes(), mime)
                elif path == "/api/state":
                    self._send_json(parent._build_state_payload())
                elif path == "/api/reserve/export":
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    fmt = (qs.get("format") or ["text"])[0]
                    raw_txt = parent.reserve.export_eldorado_ready(format_kind=fmt).encode("utf-8")
                    ctype = "application/json" if fmt == "json" else ("text/csv" if fmt == "csv" else "text/plain")
                    self._send_bytes(raw_txt, f"{ctype}; charset=utf-8")
                elif path == "/api/g2g/bulk/download":
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    batch_id = str((qs.get("batch") or [""])[0]).strip()
                    fname = str((qs.get("file") or [""])[0]).strip()
                    if not batch_id or not fname:
                        self.send_error(HTTPStatus.BAD_REQUEST)
                        return
                    exports_root = (parent.base_dir / "exports" / "g2g_bulk").resolve()
                    batch_dir = (exports_root / batch_id).resolve()
                    if not batch_dir.is_relative_to(exports_root) or not batch_dir.is_dir():
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    if fname.upper() == "ALL.ZIP":
                        zbuf = io.BytesIO()
                        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                            for fp in sorted(batch_dir.glob("*.csv")):
                                zf.write(fp, arcname=fp.name)
                            summ = batch_dir / "SUMMARY.txt"
                            if summ.is_file():
                                zf.write(summ, arcname=summ.name)
                        data = zbuf.getvalue()
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "application/zip")
                        self.send_header("Content-Disposition", f'attachment; filename="g2g_bulk_{batch_id}.zip"')
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    fpath = (batch_dir / fname).resolve()
                    if not fpath.is_relative_to(batch_dir) or not fpath.is_file() or fpath.suffix.lower() not in (".csv", ".txt"):
                        self.send_error(HTTPStatus.NOT_FOUND)
                        return
                    data = fpath.read_bytes()
                    ctype = "text/csv; charset=utf-8" if fpath.suffix.lower() == ".csv" else "text/plain; charset=utf-8"
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Disposition", f'attachment; filename="{fpath.name}"')
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/g2g/browser/dom":
                    self._send_json(parent.g2g_browser.inspect_dom_snapshot())
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                if not self._authorized():
                    self._send_unauthorized()
                    return
                path = urllib.parse.urlparse(self.path).path
                body = self._read_json()
                if path == "/api/account/save":
                    pid = str(body.get("profile_id") or "").strip()
                    if not pid:
                        self._send_json({"ok": False, "error": "profile_id manquant"}, 400)
                        return
                    prev_acc = parent.vault.get_account(pid)
                    next_el_st = str(body.get("status") or "").strip().lower()
                    if next_el_st in ("listed", "sold"):
                        g2g_lock = get_marketplace_lock_reason(prev_acc, "eldorado")
                        if g2g_lock:
                            self._send_json({"ok": False, "locked": True, "g2g_locked": True, "error": g2g_lock})
                            return
                    saved = parent.vault.save_account(pid, body)
                    el_remove_res = None
                    if str(body.get("status") or "").lower() == "sold":
                        target_res = saved.get("reserve_id") or saved.get("chess_email") or ""
                        if target_res:
                            dlv = parent.reserve.mark_delivered_eldorado(target_res, order_id=str(body.get("eldorado_order_id") or ""))
                            if dlv:
                                parent.vault.save_account(pid, {
                                    "eldorado_sent_at": dlv.get("eldorado_sent_at", ""),
                                    "eldorado_order_id": dlv.get("eldorado_order_id", ""),
                                    "sold_at": saved.get("sold_at") or dlv.get("eldorado_sent_at", ""),
                                })
                        elif not saved.get("sold_at"):
                            parent.vault.save_account(pid, {"sold_at": datetime.now().isoformat(timespec="seconds")})
                        manual_no_order = not str(body.get("eldorado_order_id") or saved.get("eldorado_order_id") or "").strip()
                        had_listing = bool(
                            str(prev_acc.get("offer_id") or "").strip()
                            or str(prev_acc.get("last_listing_url") or "").strip()
                            or str(prev_acc.get("status") or "").lower() == "listed"
                        )
                        if manual_no_order and had_listing:
                            el_remove_res = parent.api.remove_active_offer_for_account(saved, allow_sold_manual=True)
                            if el_remove_res.get("removed"):
                                parent.vault.save_account(pid, {"offer_id": "", "last_listing_url": ""})
                                parent._add_log(
                                    f"Annonce Eldorado supprimée automatiquement (Vendu manuel : {saved.get('username') or pid})",
                                    "ok",
                                )
                            elif el_remove_res.get("error"):
                                parent._add_log(
                                    f"Suppression auto Eldorado échouée ({saved.get('username') or pid}) : {el_remove_res['error']}",
                                    "warn",
                                )
                    parent._add_log(f"Coffre mis à jour pour {saved.get('username') or pid}", "ok")
                    parent._notify_vault_change()
                    self._send_json({
                        "ok": True,
                        "eldorado_offer_removed": bool((el_remove_res or {}).get("removed")),
                        "eldorado_remove": el_remove_res,
                    })
                elif path == "/api/reserve/import":
                    sync_vault_into_reserve(parent.reserve, parent.vault)
                    raw_txt = str(body.get("raw_text") or "")
                    blk_txt = str(body.get("blocklist_text") or "")
                    auto_verify = bool(body.get("auto_verify", True))
                    if blk_txt.strip() and not raw_txt.strip():
                        blk_res = parent.reserve.add_blocklist(blk_txt)
                        self._send_json({"ok": True, "added": 0, "skipped_duplicate": 0, "skipped_invalid": 0, "skipped_blocklist": 0, "blocklist": blk_res})
                        return
                    res = parent.reserve.import_text(
                        raw_txt,
                        existing_used_emails=collect_vault_used_emails(parent.vault),
                        blocklist_text=blk_txt,
                    )
                    verify_res = None
                    if auto_verify and res.get("added", 0) > 0:
                        added_set = set(res.get("added_ids") or [])
                        avail = parent.reserve.list_entries(status="available")
                        has_verifiable = any(
                            int(e["id"]) in added_set and parent.creator._is_verifiable_entry(e, include_password_only=False)
                            for e in avail
                        )
                        if has_verifiable:
                            verify_res = parent.creator.verify_available_tokens(check_web_login=False)
                    res["ok"] = True
                    if verify_res is not None:
                        res["verify"] = verify_res
                    parent._add_log(
                        f"Réserve importée : +{res['added']} ajouté(s), {res['skipped_duplicate']} doublon(s)"
                        + (f", {res['skipped_blocklist']} blocklist" if res.get("skipped_blocklist") else "") + ".",
                        "ok" if res["added"] else "info",
                    )
                    self._send_json(res)
                elif path == "/api/reserve/start":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    rel_dir = str(prof.get("dir") or "") if prof else ""
                    already_logged_in = bool(
                        not pid
                        or pid == "default"
                        or (prof and str(prof.get("username") or "").strip())
                        or (rel_dir and (parent.base_dir / rel_dir / "Default").exists())
                    )
                    if already_logged_in:
                        if parent._allocate_profile_fn is not None:
                            new_prof = parent._allocate_profile_fn()
                            pid = str(new_prof.get("id") or "")
                            rel_dir = str(new_prof.get("dir") or "")
                        else:
                            idx = 2
                            existing_ids = {str(p.get("id") or "") for p in parent._get_profiles()}
                            while f"acc_{idx}" in existing_ids or (parent.base_dir / "browser_profiles" / f"acc_{idx}").exists():
                                idx += 1
                            pid = f"acc_{idx}"
                            rel_dir = f"browser_profiles/{pid}"
                        cand_user = generate_available_chess_username(str(body.get("prefix") or ""))
                    else:
                        cand_user = str(body.get("username") or "").strip() or generate_available_chess_username(str(body.get("prefix") or ""))
                    if "cooldown_sec" in body:
                        try:
                            parent.creator.config.cooldown_sec = max(0.0, float(body["cooldown_sec"]))
                        except Exception:
                            pass
                    should_open_browser = bool(body["open_browser"]) if "open_browser" in body else bool(rel_dir)
                    res = parent.creator.reserve_and_prepare(
                        profile_id=pid,
                        profile_rel_dir=rel_dir,
                        username=cand_user,
                        email_or_id=body.get("email_or_id"),
                        open_browser=should_open_browser,
                    )
                    if res.get("ok") and res.get("entry") and should_open_browser and rel_dir:
                        res["profile_id"] = pid
                        res["username"] = cand_user
                        eid = int(res["entry"]["id"])
                        em = str(res["entry"]["email"])
                        cpw = str(res.get("chess_password") or res["entry"].get("chess_password") or "")
                        parent._reg_stop_event.clear()

                        def _drive_sale_reg() -> None:
                            try:
                                def _on_sale_step(stg: str, payload: dict) -> None:
                                    if stg == "account_detected" and payload.get("username"):
                                        parent._notify_vault_change()
                                        if parent._on_reserve_created_fn is not None:
                                            parent._on_reserve_created_fn(pid, str(payload["username"]))

                                out = parent.creator.drive_registration_until_done(
                                    base_dir=parent.base_dir,
                                    entry_id=eid,
                                    profile_id=pid,
                                    profile_rel_dir=rel_dir,
                                    email=em,
                                    chess_password=cpw,
                                    initial_username=cand_user,
                                    timeout_sec=420.0,
                                    stop_event=parent._reg_stop_event,
                                    on_step_fn=_on_sale_step,
                                )
                                if out.get("ok") and out.get("username"):
                                    parent._notify_vault_change()
                                    if parent._on_reserve_created_fn is not None:
                                        parent._on_reserve_created_fn(pid, str(out["username"]))
                            except Exception:
                                pass

                        threading.Thread(target=_drive_sale_reg, daemon=True).start()
                    self._send_json(res)
                elif path == "/api/reserve/cancel":
                    parent._reg_stop_event.set()
                    eid = int(body.get("entry_id") or 0)
                    target_entry = parent.reserve.get_entry(eid) if eid > 0 else None
                    if target_entry is None:
                        in_prog = parent.reserve.list_entries(status="in_progress")
                        target_entry = in_prog[0] if in_prog else None
                    cancelled_entry = None
                    if target_entry and target_entry.get("status") == "in_progress":
                        cancelled_entry = parent.creator.mark_attempt_failed(int(target_entry["id"]), "cancelled_by_user")
                        pid = str(target_entry.get("profile_id") or "").strip()
                        prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                        rel_dir = str((prof or {}).get("dir") or (f"browser_profiles/{pid}" if pid and pid != "default" else ""))
                        if rel_dir:
                            try:
                                port = _find_cdp_port_owning_dir((parent.base_dir / rel_dir).resolve())
                                if port:
                                    close_cdp_browser(f"http://127.0.0.1:{port}")
                            except Exception:
                                pass
                    parent._add_log("Création de compte coupée par l'utilisateur.", "warn")
                    self._send_json({"ok": True, "entry": cancelled_entry})
                elif path == "/api/reserve/complete":
                    eid = int(body.get("entry_id") or 0)
                    pid = str(body.get("profile_id") or "").strip()
                    uname = str(body.get("chess_username") or "").strip()
                    res = parent.creator.confirm_created(
                        entry_id=eid,
                        profile_id=pid,
                        chess_username=uname,
                        chess_password=str(body.get("chess_password") or ""),
                    )
                    if res:
                        parent._notify_vault_change()
                        if pid and (res.get("chess_username") or uname) and parent._on_reserve_created_fn is not None:
                            parent._on_reserve_created_fn(pid, str(res.get("chess_username") or uname))
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/reserve/fail":
                    eid = int(body.get("entry_id") or 0)
                    res = parent.creator.mark_attempt_failed(eid, str(body.get("reason") or "manual_failure"))
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/reserve/verify_tokens":
                    try:
                        lim = max(0, int(body.get("limit") or 0))
                    except Exception:
                        lim = 0
                    res = parent.creator.verify_available_tokens(limit=lim)
                    self._send_json(res)
                elif path == "/api/reserve/recheck_blocked":
                    failed_rows = parent.reserve.list_entries(status="failed")
                    checked = 0
                    restored = 0
                    still_bad = 0
                    for row in failed_rows:
                        reason = str(row.get("failure_reason") or "")
                        if not reason.startswith(("mail_token_blocked", "mail_web_login_blocked", "mail_imap_blocked")) or row.get("chess_username"):
                            continue
                        if not parent.creator._is_verifiable_entry(row):
                            continue
                        checked += 1
                        chk = parent.creator._verify_entry_token(row)
                        if chk.get("ok"):
                            parent.reserve.restore_verified_entry(int(row["id"]))
                            restored += 1
                        else:
                            still_bad += 1
                    self._send_json({"ok": True, "checked": checked, "restored": restored, "still_bad": still_bad})
                elif path == "/api/reserve/delivered":
                    target = body.get("target") or body.get("entry_id") or ""
                    order_id = str(body.get("order_id") or "")
                    res = parent.reserve.mark_delivered_eldorado(target, order_id=order_id)
                    if res:
                        pid = str(res.get("profile_id") or "").strip()
                        if not pid:
                            # Locate matching vault account by email if profile_id wasn't linked on reserve row
                            em_low = str(res.get("email") or "").strip().lower()
                            for cand_pid, cand_rec in (parent.vault.snapshot().get("accounts") or {}).items():
                                if isinstance(cand_rec, dict) and str(cand_rec.get("chess_email") or "").strip().lower() == em_low:
                                    pid = cand_pid
                                    break
                        if pid:
                            parent.vault.save_account(pid, {
                                "status": "sold",
                                "eldorado_order_id": res.get("eldorado_order_id", order_id),
                                "eldorado_sent_at": res.get("eldorado_sent_at", ""),
                                "sold_at": res.get("eldorado_sent_at", ""),
                            })
                            parent._notify_vault_change()
                        parent._add_log(f"Entrée #{res['id']} ({res['email']}) marquée vendue & livrée.", "ok")
                    self._send_json({"ok": bool(res), "entry": res} if res else {"ok": False, "error": "Entrée introuvable"})
                elif path == "/api/account/ban":
                    pid = str(body.get("profile_id") or "").strip()
                    if not pid:
                        self._send_json({"ok": False, "error": "profile_id manquant"}, 400)
                        return
                    banned = bool(body.get("banned", True))
                    reason = str(body.get("reason") or ("manual_ban" if banned else "")).strip()
                    if parent._set_ban_fn is not None:
                        res = parent._set_ban_fn(pid, banned, reason)
                    else:
                        saved = parent.vault.set_account_banned(pid, banned=banned, reason=reason)
                        parent.reserve.mark_banned(
                            profile_id=pid,
                            chess_username=str(saved.get("username") or ""),
                            banned=banned,
                            reason=reason,
                        )
                        parent._notify_vault_change()
                        res = {"ok": True, "profile_id": pid, "banned": banned, "reason": reason}
                    parent._add_log(
                        f"Compte {pid} {'marqué Banni (BAN)' if banned else 'retiré des Bannis'}.",
                        "warn" if banned else "ok",
                    )
                    self._send_json(res)
                elif path == "/api/account/read_email":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof or not prof.get("dir"):
                        self._send_json({"ok": False, "error": "Profil navigateur introuvable"}, 404)
                        return
                    res = parent.browser.read_chesscom_email(str(prof["dir"]))
                    if res.get("ok") and res.get("email"):
                        default_prov = str((parent.vault.snapshot().get("eldorado") or {}).get("default_mail_provider") or "outlook")
                        p_info = resolve_mail_provider_info(
                            email=res["email"],
                            stored_url=str(res.get("provider_url") or ""),
                            default_provider=default_prov,
                        )
                        res["provider_url"] = p_info["provider_url"]
                        res["mail_provider"] = p_info["provider"]
                        parent.vault.save_account(pid, {
                            "username": str(prof.get("username") or ""),
                            "chess_email": res["email"],
                            "chess_login": res["email"],
                            "mail_provider": p_info["provider"],
                            "mail_provider_url": p_info["provider_url"],
                            "email_provider_url": p_info["provider_url"],
                            "additional_info": p_info["provider_url"],
                        })
                        parent._notify_vault_change()
                    self._send_json(res)
                elif path in ("/api/mail/open", "/api/proton/open"):
                    em = str(body.get("email") or "").strip()
                    prov = str(body.get("mail_provider") or ("proton" if path == "/api/proton/open" and not em else "")).strip()
                    res = parent.browser.open_webmail_helper(
                        email=em,
                        password=str(body.get("password") or ""),
                        mail_provider=prov,
                        custom_url=str(body.get("provider_url") or ""),
                    )
                    self._send_json(res)
                elif path in ("/api/mail/signup", "/api/proton/signup"):
                    em = str(body.get("email") or "").strip()
                    prov = str(body.get("mail_provider") or ("proton" if path == "/api/proton/signup" and not em else "")).strip()
                    res = parent.browser.open_mail_signup(
                        email=em,
                        password=str(body.get("password") or ""),
                        mail_provider=prov,
                        custom_url=str(body.get("provider_url") or ""),
                    )
                    self._send_json(res)
                elif path in ("/api/mail/read_code", "/api/proton/read_code"):
                    pid = str(body.get("profile_id") or "").strip()
                    em = str(body.get("email") or "").strip()
                    prov = str(body.get("mail_provider") or "").strip()
                    v_acc = parent.vault.get_account(pid) if pid else {}
                    if not em and v_acc:
                        em = str(v_acc.get("chess_email") or "").strip()
                    res_entry = parent.reserve.get_entry_by_profile_or_username(pid, str(v_acc.get("username") or "")) if (pid or v_acc) else None
                    auth_tok = str(v_acc.get("auth_token") or (res_entry or {}).get("auth_token") or "")
                    uuid_cid = str(v_acc.get("uuid_or_client_id") or (res_entry or {}).get("uuid_or_client_id") or "")
                    res = parent.browser.read_webmail_code(
                        email=em,
                        mail_provider=prov or ("proton" if path == "/api/proton/read_code" and not em else ""),
                        auth_token=auth_tok,
                        uuid_or_client_id=uuid_cid,
                    )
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
                    badge = parent._refresh_fresh_badge_for_account(pid, uname)
                    el = parent.vault.snapshot().get("eldorado", {})
                    draft = generate_offer_draft(prof, badge, {}, el, force_auto_text=True)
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
                elif path == "/api/eldorado/quotas":
                    raw_q = body.get("market_quotas") if isinstance(body, dict) and "market_quotas" in body else body
                    el = parent.vault.update_eldorado({"market_quotas": raw_q})
                    parent._notify_vault_change()
                    parent._add_log("Quotas marché ELO mis à jour", "ok")
                    snap = parent.vault.snapshot()
                    badges = parent._get_badges() or {}
                    profiles = parent._get_profiles()
                    mq = compute_market_quotas_snapshot(
                        snap.get("accounts"),
                        badges,
                        el.get("market_quotas"),
                        profiles=profiles,
                    )
                    self._send_json({"ok": True, "market_quotas": mq})
                elif path == "/api/account/verify_mail":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    uname = str((prof or {}).get("username") or body.get("username") or "").strip().lower()
                    el = parent.vault.snapshot().get("eldorado", {})
                    v_acc = parent.vault.get_account(pid, uname) if (pid or uname) else {}
                    mail_res = verify_account_mail_ready(v_acc, reserve=parent.reserve, eldorado_cfg=el)
                    lvl = "ok" if mail_res.get("ok") else "error"
                    parent._add_log(f"Test mail ({uname or pid or 'compte'}) : {mail_res.get('message')}", lvl)
                    if mail_res.get("ok") and body.get("verify_chesscom", True) and pid and not v_acc.get("chess_email_verified"):
                        c_res = self._maybe_verify_chesscom_email(pid, prof or {}, el)
                        if c_res is not None:
                            mail_res["chess_email_check"] = c_res
                            mail_res["chess_email_verified"] = bool(c_res.get("verified"))
                            if not c_res.get("ok"):
                                mail_res["ok"] = False
                                mail_res["message"] = str(c_res.get("error") or "Échec vérification mail Chess.com")
                            else:
                                mail_res["message"] = f"{mail_res.get('message')} + Chess.com vérifié"
                            parent._notify_vault_change()
                    self._send_json(mail_res)
                elif path == "/api/eldorado/sync_orders":
                    self._send_json(parent.sync_eldorado_orders())
                elif path == "/api/eldorado/browser/open":
                    dest = str(body.get("dest") or "sell")
                    url = ELDORADO_SELLER_API_URL if dest == "seller-api" else ELDORADO_SELL_URL
                    res = parent.browser.open_browser(url)
                    self._send_json(res)
                elif path == "/api/eldorado/browser/swagger":
                    res = parent.browser.sync_swagger_via_browser()
                    self._send_json(res)
                elif path == "/api/eldorado/dedup_offers":
                    dry_run = bool(body.get("dry_run", True))
                    exp_ids = body.get("expected_offer_ids")
                    res = parent.api.cleanup_duplicate_offers(
                        game_id="547",
                        dry_run=dry_run,
                        expected_offer_ids=exp_ids if isinstance(exp_ids, list) else None,
                    )
                    if not dry_run and int(res.get("deleted_count") or 0) > 0:
                        parent._notify_vault_change()
                        parent._add_log(
                            f"Nettoyage doublons Eldorado : {res['deleted_count']} doublon(s) supprimé(s) sur {len(res.get('duplicate_groups') or [])} compte(s).",
                            "ok",
                        )
                    self._send_json(res)
                elif path == "/api/eldorado/publish_api":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    with parent._publish_lock:
                        if pid in parent._publish_inflight:
                            self._send_json({"ok": False, "duplicate": True, "error": "Publication déjà en cours pour ce compte (doublon bloqué)."})
                            return
                        parent._publish_inflight.add(pid)
                    try:
                        uname = str(prof.get("username") or "").strip().lower()
                        el = parent.vault.snapshot().get("eldorado", {})
                        v_acc = parent.vault.get_account(pid, uname)
                        cur_status = str(v_acc.get("status") or "").lower()
                        if v_acc.get("banned"):
                            self._send_json({"ok": False, "banned": True, "error": "Compte marqué banni — publication bloquée."})
                            return
                        if cur_status == "sold":
                            self._send_json({"ok": False, "duplicate": True, "error": "Compte déjà marqué Vendu — publication bloquée."})
                            return
                        if cur_status in ("refund_reserve", "refund_delivered"):
                            self._send_json({"ok": False, "locked": True, "error": "Compte verrouillé en réserve refund — publication Eldorado bloquée."})
                            return
                        g2g_lock = get_marketplace_lock_reason(v_acc, "eldorado")
                        if g2g_lock:
                            parent._add_log(f"Publication Eldorado bloquée ({uname or pid}) : {g2g_lock}", "warn")
                            self._send_json({"ok": False, "locked": True, "g2g_locked": True, "error": g2g_lock})
                            return
                        if cur_status == "listed" and not bool(body.get("allow_republish")):
                            oid_txt = f" (id={v_acc.get('offer_id')})" if v_acc.get("offer_id") else ""
                            self._send_json({
                                "ok": False,
                                "duplicate": True,
                                "offer_id": str(v_acc.get("offer_id") or ""),
                                "error": f"Compte déjà marqué En vente{oid_txt} — doublon bloqué.",
                            })
                            return

                        if not body.get("skip_mail_check"):
                            mail_res = verify_account_mail_ready(v_acc, reserve=parent.reserve, eldorado_cfg=el)
                            if not mail_res.get("ok"):
                                msg = str(mail_res.get("message") or "Vérification mail échouée")
                                parent._add_log(f"Publication bloquée ({uname or pid}) : {msg}", "error")
                                self._send_json({"ok": False, "error": msg, "mail_check": mail_res})
                                return
                            parent._add_log(f"Mail vérifié OK ({uname or pid}) : {mail_res.get('message')}", "ok")
                            if not v_acc.get("chess_email_verified") or not v_acc.get("chess_email_verify_proof"):
                                c_res = self._maybe_verify_chesscom_email(pid, prof, el)
                                if c_res is not None:
                                    if not c_res.get("ok"):
                                        err_c = str(c_res.get("error") or "E-mail Chess.com non vérifié")
                                        parent._add_log(f"Publication bloquée ({uname or pid}) : {err_c}", "error")
                                        self._send_json({"ok": False, "error": err_c, "chess_email_check": c_res})
                                        return
                                    parent._notify_vault_change()
                                    v_acc = parent.vault.get_account(pid, uname)

                        badge = parent._refresh_fresh_badge_for_account(pid, uname)
                        if badge.get("banned"):
                            if parent._set_ban_fn is not None:
                                parent._set_ban_fn(pid, True, "chesscom_closed")
                            else:
                                parent.vault.set_account_banned(pid, banned=True, reason="chesscom_closed")
                            parent._notify_vault_change()
                            parent._add_log(f"Publication bloquée ({uname or pid}) : compte banni sur Chess.com.", "warn")
                            self._send_json({"ok": False, "banned": True, "error": "Compte banni sur Chess.com — publication annulée."})
                            return

                        dup_chk = parent.api.find_existing_offer_for_account(
                            v_acc,
                            chess_login=str(v_acc.get("chess_login") or v_acc.get("chess_email") or ""),
                            username=uname,
                        )
                        if isinstance(dup_chk, dict):
                            if dup_chk.get("found") is True:
                                exist_oid = str(dup_chk.get("offer_id") or "")
                                exist_st = str(dup_chk.get("state") or "Active")
                                if exist_oid:
                                    parent.vault.save_account(pid, {
                                        "status": "listed",
                                        "offer_id": exist_oid,
                                        "last_listing_url": f"https://www.eldorado.gg/account-offers/{exist_oid}",
                                    })
                                    parent._notify_vault_change()
                                msg_dup = f"Offre déjà présente sur Eldorado (id={exist_oid or '?'}, état={exist_st}) — doublon bloqué."
                                parent._add_log(f"Doublon bloqué ({uname or pid}) : {msg_dup}", "warn")
                                self._send_json({"ok": False, "duplicate": True, "offer_id": exist_oid, "state": exist_st, "error": msg_dup})
                                return
                            if not dup_chk.get("ok") and not dup_chk.get("skipped"):
                                err_dup = f"Vérification anti-doublon Eldorado impossible : {dup_chk.get('error')}"
                                parent._add_log(f"Publication suspendue ({uname or pid}) : {err_dup}", "warn")
                                self._send_json({"ok": False, "error": err_dup})
                                return

                        rank_res = verify_account_ranks_ready(uname or pid, badge, v_acc)
                        if not rank_res.get("ok"):
                            err_rank = str(rank_res.get("message") or rank_res.get("error") or "Rangs Chess.com introuvables")
                            parent._add_log(f"Publication bloquée ({uname or pid}) : {err_rank}", "error")
                            self._send_json({"ok": False, "error": err_rank, "rank_check": rank_res})
                            return
                        parent._add_log(
                            rank_res["message"] + (f" (Attention : {'/'.join(rank_res['missing_modes'])} sans partie classée)" if rank_res.get("missing_modes") else ""),
                            "ok" if rank_res.get("calibrated") else "info",
                        )

                        draft = generate_offer_draft(
                            prof,
                            badge,
                            v_acc,
                            el,
                            force_auto_text=not bool(v_acc.get("manual_title_lock")),
                        )
                        canon_elo = int(draft.get("blitz_elo") or draft.get("best_elo") or 0)
                        is_fresh_m = bool(v_acc.get("fresh_account")) and int(v_acc.get("initial_elo") or 0) in (800, 1500)
                        is_ol_m = (not is_fresh_m) and bool(v_acc.get("allow_sub_2000_sell")) and canon_elo < 1600
                        use_ol_bundle = is_ol_m and hasattr(parent.api, "create_or_add_opening_loss_bundle_offer")
                        if use_ol_bundle:
                            draft_acc_m = dict(v_acc)
                            draft_acc_m["opening_loss_bundle"] = True
                            draft = generate_offer_draft(
                                prof,
                                badge,
                                draft_acc_m,
                                el,
                                force_auto_text=not bool(v_acc.get("manual_title_lock")),
                            )
                        if not v_acc.get("manual_price_lock") and (canon_elo >= 2000 or is_ol_m):
                            draft["price"] = float(suggest_price_for_elo(canon_elo, fresh=is_fresh_m, opening_loss=is_ol_m))
                        if use_ol_bundle:
                            res = parent.api.create_or_add_opening_loss_bundle_offer(draft, canon_elo)
                        else:
                            res = parent.api.create_account_offer(draft)
                        if res.get("ok"):
                            offer_id = str(res.get("offer_id") or extract_offer_id_from_response(res) or "")
                            detail_id = str(res.get("account_detail_id") or "")
                            now_iso = datetime.now().isoformat(timespec="seconds")
                            parent.vault.save_account(pid, {
                                "status": "listed",
                                "offer_id": offer_id,
                                "account_detail_id": detail_id,
                                "opening_loss_bundle": bool(use_ol_bundle and res.get("bundled")),
                                "title": str(draft.get("title") or ""),
                                "description": str(draft.get("description") or ""),
                                "price": float(draft.get("price") or 1.98),
                                "blitz_elo": canon_elo,
                                "bullet_elo": int(draft.get("bullet_elo") or rank_res.get("bullet") or 0),
                                "rapid_elo": int(draft.get("rapid_elo") or rank_res.get("rapid") or 0),
                                "ranks_verified_at": now_iso,
                                "last_listing_url": f"https://www.eldorado.gg/account-offers/{offer_id}" if offer_id else "",
                                "last_listed_at": now_iso,
                            })
                            parent._notify_vault_change()
                            parent._add_log(f"Offre créée via API Eldorado (id={offer_id or '?'}, {canon_elo} ELO, ${float(draft.get('price') or 0):.2f})", "ok")
                        else:
                            parent._add_log(f"Échec publication API : {res.get('error') or res.get('data')}", "error")
                        self._send_json(res)
                    finally:
                        with parent._publish_lock:
                            parent._publish_inflight.discard(pid)
                elif path == "/api/eldorado/publish":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    uname = str(prof.get("username") or "").strip().lower()
                    el = parent.vault.snapshot().get("eldorado", {})
                    v_acc = parent.vault.get_account(pid, uname)
                    if str(v_acc.get("status") or "").lower() == "sold":
                        self._send_json({"ok": False, "duplicate": True, "error": "Compte déjà marqué Vendu."})
                        return
                    if str(v_acc.get("status") or "").lower() in ("refund_reserve", "refund_delivered"):
                        self._send_json({"ok": False, "locked": True, "error": "Compte verrouillé en réserve refund — publication bloquée."})
                        return
                    g2g_lock = get_marketplace_lock_reason(v_acc, "eldorado")
                    if g2g_lock:
                        parent._add_log(f"Pré-remplissage Eldorado bloqué ({uname or pid}) : {g2g_lock}", "warn")
                        self._send_json({"ok": False, "locked": True, "g2g_locked": True, "error": g2g_lock})
                        return
                    badge = parent._refresh_fresh_badge_for_account(pid, uname)
                    rank_res = verify_account_ranks_ready(uname or pid, badge, v_acc)
                    if rank_res.get("ok"):
                        parent._add_log(rank_res["message"], "ok" if rank_res.get("calibrated") else "info")
                    elif rank_res.get("banned"):
                        parent._add_log(f"Pré-remplissage bloqué ({uname or pid}) : compte banni.", "warn")
                        self._send_json({"ok": False, "banned": True, "error": "Compte banni sur Chess.com."})
                        return
                    draft = generate_offer_draft(
                        prof,
                        badge,
                        v_acc,
                        el,
                        force_auto_text=not bool(v_acc.get("manual_title_lock")),
                    )
                    canon_elo = int(draft.get("blitz_elo") or draft.get("best_elo") or 0)
                    is_fresh_b = bool(v_acc.get("fresh_account")) and int(v_acc.get("initial_elo") or 0) in (800, 1500)
                    is_ol_b = (not is_fresh_b) and bool(v_acc.get("allow_sub_2000_sell")) and canon_elo < 1600
                    if not v_acc.get("manual_price_lock") and canon_elo > 0:
                        draft["price"] = float(suggest_price_for_elo(canon_elo, fresh=is_fresh_b, opening_loss=is_ol_b))
                    auto_pub = bool(body.get("auto_publish", el.get("auto_publish", False)))
                    logo = resolve_offer_logo_path(parent.base_dir)
                    res = parent.browser.publish_offer_via_browser(
                        draft,
                        logo_path=logo,
                        auto_publish=auto_pub,
                    )
                    if res.get("ok") and res.get("submitted"):
                        parent._pending_publish_pid = ""
                        parent.vault.save_account(pid, {
                            "status": "listed",
                            "last_listing_url": res.get("url", ""),
                            "last_listed_at": datetime.now().isoformat(timespec="seconds"),
                        })
                        if not el.get("cached_offer_image"):
                            try:
                                parent.api.fetch_my_offers_and_learn_image("547")
                            except Exception:
                                pass
                        parent._notify_vault_change()
                    elif res.get("ok"):
                        parent._pending_publish_pid = pid
                    self._send_json(res)
                elif path == "/api/eldorado/custom_image":
                    assets_dir = parent.base_dir / "assets"
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    if bool(body.get("reset")):
                        for ext in (".jpg", ".jpeg", ".png", ".webp"):
                            cand = assets_dir / f"{CUSTOM_OFFER_LOGO_STEM}{ext}"
                            if cand.is_file():
                                cand.unlink(missing_ok=True)
                        parent.vault.update_eldorado({"cached_offer_image": None})
                        parent._add_log("Logo des annonces réinitialisé sur l'image par défaut.", "info")
                        self._send_json({"ok": True, "has_custom_logo": False})
                        return
                    data_url = str(body.get("data_url") or "").strip()
                    if not data_url.startswith("data:image/") or ";base64," not in data_url:
                        self._send_json({"ok": False, "error": "Format d'image invalide (JPG, PNG ou WEBP attendu)."}, 400)
                        return
                    header, b64_data = data_url.split(";base64,", 1)
                    mime = header[5:].lower()
                    ext_map = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
                    ext = ext_map.get(mime)
                    if not ext:
                        self._send_json({"ok": False, "error": f"Type MIME non supporté : {mime}"}, 400)
                        return
                    try:
                        raw = base64.b64decode(b64_data, validate=True)
                    except Exception:
                        self._send_json({"ok": False, "error": "Données image base64 corrompues."}, 400)
                        return
                    if not raw or len(raw) > 5 * 1024 * 1024:
                        self._send_json({"ok": False, "error": "Image vide ou supérieure à 5 Mo."}, 400)
                        return
                    for old_ext in (".jpg", ".jpeg", ".png", ".webp"):
                        old_p = assets_dir / f"{CUSTOM_OFFER_LOGO_STEM}{old_ext}"
                        if old_p.is_file():
                            old_p.unlink(missing_ok=True)
                    target_p = assets_dir / f"{CUSTOM_OFFER_LOGO_STEM}{ext}"
                    target_p.write_bytes(raw)
                    # Clear cached Eldorado image object so next publish picks up the new custom image
                    parent.vault.update_eldorado({"cached_offer_image": None})
                    parent._add_log(f"Image d'annonce personnalisée enregistrée ({target_p.name}).", "ok")
                    self._send_json({"ok": True, "has_custom_logo": True, "filename": target_p.name})
                elif path == "/api/g2g/save":
                    patch = dict(body)
                    if "media_title" in patch:
                        patch["media_title"] = str(patch.get("media_title") or "").strip()[:80]
                    if "media_url" in patch:
                        mu = str(patch.get("media_url") or "").strip()
                        if mu and not mu.lower().startswith(("https://", "http://")):
                            self._send_json({"ok": False, "error": "L'URL média G2G doit commencer par https:// (Imgur, Postimages, Dropbox, Flickr ou 500px)."}, 400)
                            return
                        patch["media_url"] = mu
                    if "tier_offers" in patch and isinstance(patch["tier_offers"], dict):
                        cur_tiers = dict((parent.vault.snapshot().get("g2g") or {}).get("tier_offers") or {})
                        for tk, tv in patch["tier_offers"].items():
                            if tk not in G2G_TIER_MAP:
                                continue
                            clean_oid = str(tv or "").strip().upper()
                            if clean_oid and not G2G_OFFER_ID_RE.match(clean_oid):
                                self._send_json({"ok": False, "error": f"ID offre G2G invalide pour {tk} : {clean_oid} (attendu ex: G1798516898893QR)."}, 400)
                                return
                            if clean_oid:
                                cur_tiers[tk] = clean_oid
                            else:
                                cur_tiers.pop(tk, None)
                        patch["tier_offers"] = cur_tiers
                    if "csv_headers" in patch:
                        patch["csv_headers"] = parse_g2g_csv_headers(patch.get("csv_headers"))
                    g2g_saved = parent.vault.update_g2g(patch)
                    parent._add_log("Réglages G2G enregistrés.", "ok")
                    self._send_json({"ok": True, "g2g": g2g_saved})
                elif path == "/api/g2g/bulk/export":
                    scope = str(body.get("scope") or "reserved").strip().lower()
                    if scope not in ("reserved", "all_free"):
                        scope = "reserved"
                    raw_tiers = body.get("tiers")
                    tiers_list = [str(x).strip() for x in raw_tiers if str(x).strip()] if isinstance(raw_tiers, list) else None
                    try:
                        chunk_size = max(0, min(500, int(body.get("chunk_size") or 0)))
                    except Exception:
                        chunk_size = 0
                    custom_hdr = body.get("csv_headers")
                    if custom_hdr is not None:
                        hdr_cols = parse_g2g_csv_headers(custom_hdr)
                        parent.vault.update_g2g({"csv_headers": hdr_cols})
                    else:
                        hdr_cols = None
                    res = export_g2g_bulk_csvs(
                        parent.vault,
                        parent._get_profiles(),
                        parent._get_badges() or {},
                        parent.base_dir,
                        scope=scope,
                        tiers=tiers_list,
                        chunk_size=chunk_size,
                        custom_headers=hdr_cols,
                    )
                    if res.get("ok"):
                        parent._add_log(f"Export CSV G2G généré : {res['total_exported']} compte(s) dans {len(res['files'])} fichier(s) ({res['batch_id']}).", "ok")
                    self._send_json(res)
                elif path == "/api/g2g/bulk/mark_listed":
                    pids = body.get("profile_ids") if isinstance(body.get("profile_ids"), list) else []
                    oid = str(body.get("offer_id") or "").strip().upper()
                    fname = str(body.get("filename") or "").strip()
                    res = mark_g2g_batch_listed(parent.vault, pids, offer_id=oid)
                    if res.get("ok") and res.get("marked"):
                        last_p = (parent.base_dir / "exports" / "g2g_bulk" / "g2g_bulk_last.json").resolve()
                        if last_p.is_file():
                            try:
                                m = json.loads(last_p.read_text(encoding="utf-8"))
                                for fobj in m.get("files") or []:
                                    if (fname and fobj.get("filename") == fname) or (
                                        not fname and set(fobj.get("profile_ids") or []) and set(fobj.get("profile_ids") or []).issubset({str(x) for x in pids})
                                    ):
                                        fobj["marked_listed"] = True
                                last_p.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                            except Exception:
                                pass
                        parent._notify_vault_change()
                        parent._add_log(f"Lot G2G marqué En vente ({res['marked']} compte(s) verrouillé(s) hors Eldorado).", "ok")
                    self._send_json(res)
                elif path == "/api/g2g/bulk/open_folder":
                    last_m = load_last_g2g_bulk_export(parent.base_dir)
                    target = Path(str(last_m.get("folder") or (parent.base_dir / "exports" / "g2g_bulk"))).resolve()
                    exports_root = (parent.base_dir / "exports" / "g2g_bulk").resolve()
                    if not target.is_relative_to(exports_root):
                        target = exports_root
                    target.mkdir(parents=True, exist_ok=True)
                    opened = False
                    try:
                        if hasattr(os, "startfile"):
                            os.startfile(str(target))
                            opened = True
                    except Exception:
                        opened = False
                    self._send_json({"ok": True, "opened": opened, "folder": str(target)})
                elif path == "/api/g2g/account/save":
                    pid = str(body.get("profile_id") or "").strip()
                    if not pid:
                        self._send_json({"ok": False, "error": "profile_id manquant"}, 400)
                        return
                    prev_acc = parent.vault.get_account(pid)
                    allowed_g2g = {
                        k: v
                        for k, v in body.items()
                        if k.startswith("g2g_")
                    }
                    next_gst = str(allowed_g2g.get("g2g_status") or "").strip().lower()
                    if next_gst in ("listed", "sold"):
                        el_lock = get_marketplace_lock_reason(prev_acc, "g2g")
                        if el_lock:
                            self._send_json({"ok": False, "locked": True, "eldorado_locked": True, "error": el_lock})
                            return
                    if "g2g_description" in allowed_g2g:
                        allowed_g2g["g2g_description"] = sanitize_g2g_description(str(allowed_g2g["g2g_description"] or ""))
                    if "g2g_title" in allowed_g2g:
                        allowed_g2g["g2g_title"] = str(allowed_g2g["g2g_title"] or "").strip()[:128]
                    now_iso = datetime.now().isoformat(timespec="seconds")
                    if next_gst == "listed" and not prev_acc.get("g2g_listed_at") and not allowed_g2g.get("g2g_listed_at"):
                        allowed_g2g["g2g_listed_at"] = now_iso
                    if next_gst == "sold" and not prev_acc.get("g2g_sold_at") and not allowed_g2g.get("g2g_sold_at"):
                        allowed_g2g["g2g_sold_at"] = now_iso
                    saved = parent.vault.save_account(pid, allowed_g2g)
                    parent._notify_vault_change()
                    parent._add_log(f"Fiche G2G enregistrée pour {saved.get('username') or pid} ({next_gst or saved.get('g2g_status') or 'ready'})", "ok")
                    self._send_json({"ok": True, "g2g_status": str(saved.get("g2g_status") or "ready")})
                elif path == "/api/g2g/browser/open":
                    url = resolve_g2g_destination_url(str(body.get("dest") or "sell"))
                    res = parent.g2g_browser.open_browser(url)
                    self._send_json(res)
                elif path == "/api/g2g/publish":
                    pid = str(body.get("profile_id") or "").strip()
                    prof = next((p for p in parent._get_profiles() if p.get("id") == pid), None)
                    if not prof:
                        self._send_json({"ok": False, "error": "Profil introuvable"}, 404)
                        return
                    uname = str(prof.get("username") or "").strip().lower()
                    vault_snap = parent.vault.snapshot()
                    el = vault_snap.get("eldorado", {})
                    g2g_cfg = vault_snap.get("g2g", {})
                    v_acc = parent.vault.get_account(pid, uname)
                    g2g_lock = get_marketplace_lock_reason(v_acc, "g2g")
                    if g2g_lock:
                        parent._add_log(f"Publication G2G bloquée ({uname or pid}) : {g2g_lock}", "warn")
                        self._send_json({"ok": False, "locked": True, "eldorado_locked": True, "banned": bool(v_acc.get("banned")), "error": g2g_lock})
                        return
                    cur_gst = str(v_acc.get("g2g_status") or "ready").lower()
                    if cur_gst == "sold":
                        self._send_json({"ok": False, "duplicate": True, "error": "Compte déjà marqué Vendu sur G2G."})
                        return
                    if cur_gst == "listed" and not bool(body.get("allow_republish")):
                        self._send_json({"ok": False, "duplicate": True, "error": "Compte déjà En vente sur G2G (doublon bloqué)."})
                        return
                    if not (v_acc.get("chess_email") and v_acc.get("chess_password")):
                        self._send_json({"ok": False, "error": "Identifiants Chess/E-mail manquants sur ce compte — impossible de générer l'Auto-Delivery."})
                        return
                    has_form_fields = bool(
                        str(body.get("g2g_title") or "").strip()
                        and str(body.get("g2g_description") or "").strip()
                        and body.get("g2g_price") not in (None, "")
                    )
                    if has_form_fields and not bool(body.get("force_refresh")):
                        badges_map = parent._get_badges() or {}
                        badge = (badges_map.get(uname) if uname else None) or badges_map.get(pid.lower()) or {}
                    else:
                        badge = parent._refresh_fresh_badge_for_account(pid, uname)
                        rank_res = verify_account_ranks_ready(uname or pid, badge, v_acc)
                        if rank_res.get("banned"):
                            self._send_json({"ok": False, "banned": True, "error": "Compte banni sur Chess.com."})
                            return
                    draft = generate_offer_draft(prof, badge, v_acc, el, force_auto_text=not bool(v_acc.get("g2g_title")))
                    tier_key = resolve_g2g_tier_key({**draft, **v_acc, "g2g_tier": body.get("g2g_tier") or v_acc.get("g2g_tier")}, badge)
                    tier_tpl = build_g2g_tier_draft(tier_key)
                    draft["g2g_tier"] = tier_key
                    if body.get("g2g_title"):
                        draft["g2g_title"] = str(body["g2g_title"]).strip()[:128]
                    else:
                        draft["g2g_title"] = tier_tpl["g2g_title"]
                    if body.get("g2g_description"):
                        draft["g2g_description"] = sanitize_g2g_description(str(body["g2g_description"]))
                    else:
                        draft["g2g_description"] = tier_tpl["g2g_description"]
                    if body.get("g2g_price") not in (None, ""):
                        try:
                            draft["g2g_price"] = round(max(0.5, float(body["g2g_price"])), 2)
                        except Exception:
                            pass
                    else:
                        draft["g2g_price"] = tier_tpl["g2g_price"]
                    payload_txt = str(body.get("g2g_delivery_payload") or v_acc.get("g2g_delivery_payload") or "").strip()
                    if not payload_txt:
                        payload_txt = format_g2g_delivery_payload(draft)
                    m_title = sanitize_g2g_description(str(body.get("g2g_media_title") or g2g_cfg.get("media_title") or "Chesscom Account")).replace("\n", " ")[:80] or "Chesscom Account"
                    m_url = str(body.get("g2g_media_url") or g2g_cfg.get("media_url") or "").strip()
                    tier_offers = dict(g2g_cfg.get("tier_offers") or {})
                    saved_tier_oid = str(tier_offers.get(tier_key) or "").strip().upper()
                    force_create_step = bool(body.get("force_create_step"))
                    logo = parent.base_dir / "assets" / "g2g_chess_king.jpg"
                    if not logo.is_file():
                        logo = resolve_offer_logo_path(parent.base_dir)
                    res = parent.g2g_browser.prefill_offer_via_browser(
                        draft,
                        delivery_payload=payload_txt,
                        logo_path=logo,
                        auto_delivery=bool(g2g_cfg.get("auto_delivery", True)),
                        media_title=m_title,
                        media_url=m_url,
                        tier_offer_id=saved_tier_oid,
                        force_create_step=force_create_step,
                    )
                    # Auto-learn newly created G2G offer ID for this tier if G2G redirected to /offers/G.../stock/upload
                    # Never duplicate an offer ID already assigned to another tier!
                    found_oid = str(res.get("offer_id") or "").strip().upper()
                    if found_oid and G2G_OFFER_ID_RE.match(found_oid) and not saved_tier_oid:
                        if found_oid not in {str(x or "").strip().upper() for x in tier_offers.values()}:
                            tier_offers[tier_key] = found_oid
                            parent.vault.update_g2g({"tier_offers": tier_offers})
                            res["saved_tier_offer_id"] = found_oid
                            res["g2g_tier"] = tier_key
                    self._send_json(res)
                elif path == "/api/g2g/tier/prefill":
                    tier_key = str(body.get("tier_key") or "").strip()
                    if tier_key not in G2G_TIER_MAP:
                        self._send_json({"ok": False, "error": f"Palier G2G inconnu : {tier_key}"}, 400)
                        return
                    g2g_cfg = (parent.vault.snapshot() or {}).get("g2g") or {}
                    tier_tpl = build_g2g_tier_draft(tier_key)
                    if body.get("price") not in (None, ""):
                        try:
                            tier_tpl["g2g_price"] = round(max(0.5, float(body["price"])), 2)
                        except Exception:
                            pass
                    res = parent.g2g_browser.prefill_offer_via_browser(
                        tier_tpl,
                        delivery_payload="",
                        auto_delivery=bool(g2g_cfg.get("auto_delivery", True)),
                        media_title=sanitize_g2g_description(str(g2g_cfg.get("media_title") or "Chesscom Account")).replace("\n", " ")[:80] or "Chesscom Account",
                        media_url=str(g2g_cfg.get("media_url") or "").strip(),
                        force_create_step=True,
                    )
                    res["g2g_tier"] = tier_key
                    self._send_json(res)
                elif path == "/api/arbitrage/config":
                    cfg = parent.arbitrage.store.update_config(body)
                    self._send_json({"ok": True, "config": cfg})
                elif path == "/api/arbitrage/fx":
                    self._send_json(parent.arbitrage.refresh_fx_rate())
                elif path == "/api/arbitrage/scan":
                    self._send_json(parent.arbitrage.run_scan_cycle())
                elif path == "/api/arbitrage/chess/scan":
                    self._send_json(parent.arbitrage.run_chess_intel_scan())
                elif path == "/api/arbitrage/start":
                    self._send_json(parent.arbitrage.start_scanner())
                elif path == "/api/arbitrage/stop":
                    self._send_json(parent.arbitrage.stop_scanner())
                elif path == "/api/arbitrage/calc":
                    cfg = parent.arbitrage.store.snapshot()["config"]
                    buy_val = float(body.get("buy_price") or 0.0)
                    buy_curr = str(body.get("buy_currency") or "USD").upper()
                    buy_usd = buy_val * float(cfg.get("eur_to_usd") or 1.08) if buy_curr == "EUR" else buy_val
                    sell_usd = float(body.get("sell_price_usd") or 0.0)
                    src = str(body.get("source") or "z2u").lower()
                    min_p = float(body["min_profit_usd"]) if body.get("min_profit_usd") not in (None, "") else None
                    min_r = float(body["min_roi_pct"]) if body.get("min_roi_pct") not in (None, "") else None
                    econ = compute_economics(buy_usd, sell_usd, src, cfg, min_profit_usd=min_p, min_roi_pct=min_r)
                    self._send_json({"ok": True, "economics": econ})
                elif path == "/api/arbitrage/sku/save":
                    sku = parent.arbitrage.store.upsert_sku(body)
                    self._send_json({"ok": True, "sku": sku})
                elif path == "/api/arbitrage/sku/delete":
                    ok = parent.arbitrage.store.delete_sku(str(body.get("id") or ""))
                    self._send_json({"ok": ok})
                elif path == "/api/arbitrage/sku/toggle":
                    ok = parent.arbitrage.store.toggle_sku(str(body.get("id") or ""), bool(body.get("enabled", True)))
                    self._send_json({"ok": ok})
                elif path == "/api/arbitrage/sku/reset":
                    wl = parent.arbitrage.store.reset_watchlist_defaults()
                    self._send_json({"ok": True, "watchlist": wl})
                elif path == "/api/arbitrage/alert/dismiss":
                    ok = parent.arbitrage.store.dismiss_alert(str(body.get("id") or ""))
                    self._send_json({"ok": ok})
                elif path == "/api/arbitrage/alert/prune":
                    removed = parent.arbitrage.store.prune_stale_alerts()
                    self._send_json({"ok": True, "removed": removed})
                elif path == "/api/arbitrage/alert/clear":
                    parent.arbitrage.store.clear_alerts()
                    self._send_json({"ok": True})
                elif path == "/api/arbitrage/inventory/save":
                    item_payload = dict(body)
                    if not item_payload.get("title") and item_payload.get("game_name"):
                        item_payload["title"] = build_seo_title(item_payload)
                    if not item_payload.get("description") and item_payload.get("game_name"):
                        item_payload["description"] = build_seo_description(item_payload)
                    item = parent.arbitrage.store.upsert_inventory_item(item_payload)
                    self._send_json({"ok": True, "item": item})
                elif path == "/api/arbitrage/inventory/delete":
                    ok = parent.arbitrage.store.delete_inventory_item(str(body.get("id") or ""))
                    self._send_json({"ok": ok})
                elif path == "/api/arbitrage/inventory/publish":
                    self._send_json(parent.arbitrage.publish_inventory_item(str(body.get("id") or "")))
                elif path == "/api/arbitrage/reprice":
                    dr = body.get("dry_run")
                    self._send_json(parent.arbitrage.run_reprice_cycle(dry_run=bool(dr) if dr is not None else None))
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

            def _maybe_verify_chesscom_email(self, pid: str, prof: dict[str, Any], el_cfg: dict[str, Any]) -> Optional[dict[str, Any]]:
                """Run Chess.com email verification if the browser profile exists or is open on CDP."""
                rel_dir = str((prof or {}).get("dir") or ("browser_profile" if pid == "default" else f"browser_profiles/{pid}"))
                prof_dir = (parent.base_dir / rel_dir).resolve()
                if not (_find_cdp_port_owning_dir(prof_dir) or (prof_dir / "Default").is_dir()):
                    return None
                return ensure_chesscom_email_verified(
                    profile_id=pid,
                    vault=parent.vault,
                    reserve=parent.reserve,
                    base_dir=parent.base_dir,
                    profile_rel_dir=rel_dir,
                    profile_dir=prof_dir,
                    browser_automator=parent.browser,
                    eldorado_cfg=el_cfg,
                    timeout_sec=40.0,
                    launch_if_needed=True,
                    headless=True,
                    verify_mail_api=False,
                    force_browser_check=True,
                    log_fn=parent._add_log,
                )

        preferred = self._preferred_ui_port()
        httpd: Optional[ThreadingHTTPServer] = None
        if preferred:
            try:
                httpd = ThreadingHTTPServer(("127.0.0.1", preferred), Handler)
            except OSError:
                httpd = None
        if httpd is None:
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd = httpd
        self._port = int(self._httpd.server_address[1])
        self._remember_ui_port(self._port)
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
        self.arbitrage.stop_scanner()
        self.browser._close_ws()
        self.g2g_browser._close_ws()
