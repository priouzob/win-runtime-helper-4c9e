# Chess Assistant Pro - g2g_browser.py
"""Isolated Chrome CDP helper (:9235) for G2G.com account listing & Auto-Delivery prep."""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from websockets.sync.client import connect as ws_connect

from board_reader import ChessComReader, _find_cdp_port_owning_dir, close_cdp_browser
from config import BASE_DIR
from eldorado_api import SellerVault, sanitize_g2g_description

G2G_CDP_PORT = 9235
G2G_HOME_URL = "https://www.g2g.com/"
G2G_WIZARD_URL = "https://www.g2g.com/sell/index"
G2G_CHESS_CREATE_URL = (
    "https://www.g2g.com/offers/v1/create"
    "?service_id=f6a1aba5-473a-4044-836a-8968bbab16d7"
    "&brand_id=lgc_game_36378"
    "&root_id=a23150a5-7657-4a21-8ccc-47649768ddf9"
    "&cat_id=4a5ede9e-be38-4ca2-b3a9-253cc8274ebe"
    "&cat_path=a23150a5-7657-4a21-8ccc-47649768ddf9%23b31af411-1c79-497b-a9df-aa374402ab44%234a5ede9e-be38-4ca2-b3a9-253cc8274ebe"
    "&relation_id=e79fe509-79df-4577-84e0-c1ae29848eff"
)
G2G_SELL_URL = G2G_CHESS_CREATE_URL
G2G_SECURITY_URL = "https://www.g2g.com/user/account/security"
G2G_ORDERS_URL = "https://www.g2g.com/order/sell-order"

G2G_OFFER_ID_RE = re.compile(r"^G\d+[A-Z0-9]+$", re.IGNORECASE)
G2G_URL_OFFER_ID_RE = re.compile(r"/offers/(G\d+[A-Z0-9]+)(?:/|$)", re.IGNORECASE)

# 8 isolated G2G multi-stock bundle tiers (never shared with Eldorado)
# Balanced mid-tier G2G pricing: ~2.5-3x Eldorado margin while undercutting competitors (Instant delivery)
G2G_TIER_SPECS: tuple[dict[str, Any], ...] = (
    {"key": "fresh_800", "label": "800 ELO Fresh", "default_price": 0.99, "title": "Chesscom 800 ELO Fresh Account · Full Email Access", "kind": "fresh", "min_elo": 800},
    {"key": "fresh_1500", "label": "1500 ELO Fresh", "default_price": 1.49, "title": "Chesscom 1500 ELO Fresh Account · Full Email Access", "kind": "fresh", "min_elo": 1500},
    {"key": "1300", "label": "1300+ Blitz", "default_price": 2.99, "title": "Chesscom 1300+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 1300},
    {"key": "2000", "label": "2000+ Blitz", "default_price": 4.99, "title": "Chesscom 2000+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 2000},
    {"key": "2100", "label": "2100+ Blitz", "default_price": 5.99, "title": "Chesscom 2100+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 2100},
    {"key": "2200", "label": "2200+ Blitz", "default_price": 7.99, "title": "Chesscom 2200+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 2200},
    {"key": "2300", "label": "2300+ Blitz", "default_price": 11.99, "title": "Chesscom 2300+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 2300},
    {"key": "2400", "label": "2400+ Blitz", "default_price": 19.99, "title": "Chesscom 2400+ Blitz ELO Account · Full Email Access", "kind": "blitz", "min_elo": 2400},
)
G2G_TIER_MAP: dict[str, dict[str, Any]] = {t["key"]: t for t in G2G_TIER_SPECS}


def extract_g2g_offer_id(url: str) -> str:
    m = G2G_URL_OFFER_ID_RE.search(str(url or ""))
    return m.group(1).upper() if m else ""


def build_g2g_tier_description(tier_key: str) -> str:
    """Return a clean, URL-free generic description suitable for multi-account G2G stock."""
    spec = G2G_TIER_MAP.get(str(tier_key or "").strip()) or G2G_TIER_MAP["2000"]
    if spec["kind"] == "fresh":
        elo = int(spec["min_elo"])
        return (
            f"Chesscom {elo} ELO Fresh Account\n\n"
            f"- Starting rating: {elo} Elo (brand new account)\n"
            "- Clean history - No bans or warnings\n"
            "- Original email included (Full mailbox access)\n"
            "- Instant automatic delivery - 24/7\n\n"
            "Included:\n"
            "- Chesscom login and password\n"
            "- Original email login and password (full access)\n\n"
            "After purchase:\n"
            "1. Log into Chesscom and the email, then change both passwords.\n"
            "2. You can play right away in any mode.\n\n"
            "Important (Buyer protection):\n"
            "Please record your screen from before purchase until you are logged in (required in case of any dispute).\n\n"
            "Thank you for your purchase!"
        )
    elo = int(spec["min_elo"])
    return (
        f"Chesscom {elo}+ Blitz ELO Account\n\n"
        f"- Blitz rating: {elo}+ Elo (guaranteed minimum {elo})\n"
        "- Clean history - No bans or warnings\n"
        "- Original email included (Full mailbox access)\n"
        "- Instant automatic delivery - 24/7\n\n"
        "Included:\n"
        "- Chesscom login and password\n"
        "- Original email login and password (full access)\n\n"
        "After purchase:\n"
        "1. Log into Chesscom and the email, then change both passwords.\n"
        "2. Avoid changing VPN or country during a game in the first 30 to 40 minutes.\n\n"
        "Important (Buyer protection):\n"
        "Please record your screen from before purchase until you are logged in (required in case of any dispute).\n\n"
        "Thank you for your purchase!"
    )


def resolve_g2g_tier_key(acc_or_draft: dict[str, Any], badge: Optional[dict[str, Any]] = None) -> str:
    """Classify an account into one of the 8 fixed G2G Blitz / Fresh bundle tiers realistically."""
    src = acc_or_draft if isinstance(acc_or_draft, dict) else {}
    b = badge if isinstance(badge, dict) else {}
    ratings = b.get("ratings") if isinstance(b.get("ratings"), dict) else {}
    game_counts = b.get("game_counts") if isinstance(b.get("game_counts"), dict) else {}
    no_badge_games = sum(int(v or 0) for v in game_counts.values()) == 0
    blitz = int(ratings.get("blitz") or src.get("blitz_elo") or src.get("elo") or src.get("best_elo") or 0)
    bullet = int(ratings.get("bullet") or src.get("bullet_elo") or 0)
    rapid = int(ratings.get("rapid") or src.get("rapid_elo") or 0)
    is_fresh = bool(src.get("fresh_account") or src.get("fresh_bundle") or src.get("unplayed_fresh"))
    init_elo = int(src.get("initial_elo") or src.get("fresh_elo") or 0)
    is_unplayed_init = (
        not bool(src.get("allow_sub_2000_sell"))
        and not ratings
        and no_badge_games
        and init_elo in (800, 1500)
        and blitz in (0, init_elo)
        and bullet in (0, init_elo)
        and rapid in (0, init_elo)
    )
    explicit = str(src.get("g2g_tier") or "").strip()
    if explicit in G2G_TIER_MAP:
        # Guard against stale misclassified fresh_800 when starting rating is actually 1500
        if explicit == "fresh_800" and init_elo >= 1200 and blitz in (0, init_elo):
            return "fresh_1500"
        return explicit
    # Unplayed accounts keep their real Chess.com starting rating (1500 vs 800) instead of defaulting to 800 or 1300
    if (blitz == 0 and bullet == 0 and rapid == 0 and init_elo > 0) or is_unplayed_init:
        return "fresh_1500" if init_elo >= 1200 else "fresh_800"
    if is_fresh and blitz < 1600:
        return "fresh_1500" if (init_elo >= 1200 or blitz >= 1200) else "fresh_800"
    if blitz >= 2400:
        return "2400"
    if blitz >= 2300:
        return "2300"
    if blitz >= 2200:
        return "2200"
    if blitz >= 2100:
        return "2100"
    if blitz >= 2000:
        return "2000"
    if blitz >= 1200:
        return "1300"
    return "fresh_1500" if init_elo >= 1200 else "fresh_800"


def build_g2g_tier_draft(tier_key: str) -> dict[str, Any]:
    spec = G2G_TIER_MAP.get(str(tier_key or "").strip()) or G2G_TIER_MAP["2000"]
    return {
        "g2g_tier": spec["key"],
        "g2g_title": spec["title"],
        "g2g_description": build_g2g_tier_description(spec["key"]),
        "g2g_price": float(spec["default_price"]),
    }


def format_g2g_delivery_payload(draft: dict[str, Any]) -> str:
    """Build the Auto-Delivery credentials block pasted into G2G Instant Delivery."""
    username = str(draft.get("username") or "").strip()
    chess_email = str(draft.get("chess_email") or "").strip()
    chess_login = str(draft.get("chess_login") or "").strip() or chess_email or username
    chess_pw = str(draft.get("chess_password") or "")
    mail_pw = str(draft.get("mail_password") or "") or chess_pw
    mail_url = str(draft.get("mail_provider_url") or draft.get("email_provider_url") or "").strip()
    orig_email = str(draft.get("original_email") or "Yes").strip() or "Yes"
    lines = [
        f"Chess.com Username: {username}",
        f"Chess.com Login: {chess_login}",
        f"Chess.com Password: {chess_pw}",
        f"Email: {chess_email}",
        f"Email Password: {mail_pw}",
        f"Webmail: {mail_url}",
        f"Original Email: {orig_email}",
    ]
    return "\n".join(lines).strip()


def resolve_g2g_destination_url(dest: str = "sell") -> str:
    d = str(dest or "sell").strip().lower()
    if d in ("security", "2fa", "mfa"):
        return G2G_SECURITY_URL
    if d in ("orders", "sold", "sales"):
        return G2G_ORDERS_URL
    if d in ("home", "index"):
        return G2G_HOME_URL
    if d in ("wizard", "categories"):
        return G2G_WIZARD_URL
    return G2G_CHESS_CREATE_URL


# Official G2G Game Accounts Bulk Upload CSV headers (support.g2g.com)
G2G_BULK_CSV_DEFAULT_HEADERS: tuple[str, ...] = (
    "Account ID",
    "Password",
    "Account Email",
    "Email Password",
    "Character ID",
    "Secret Question",
    "Secret Answer",
    "First Name",
    "Last Name",
    "Account Country",
    "Date of Birth",
    "Additional Note",
)

_G2G_BLOCKED_EL_STATUSES = frozenset({"listed", "sold", "refund_reserve", "refund_delivered"})


def parse_g2g_csv_headers(raw: Any) -> list[str]:
    """Parse a user-supplied G2G CSV template header line (comma, semicolon, or tab separated)."""
    if isinstance(raw, (list, tuple)):
        cols = [str(x or "").strip() for x in raw if str(x or "").strip()]
        return cols if cols else list(G2G_BULK_CSV_DEFAULT_HEADERS)
    txt = str(raw or "").strip().lstrip("\ufeff")
    if not txt:
        return list(G2G_BULK_CSV_DEFAULT_HEADERS)
    first_line = txt.splitlines()[0].strip()
    if not first_line:
        return list(G2G_BULK_CSV_DEFAULT_HEADERS)
    delim = ";" if (";" in first_line and "," not in first_line) else ("\t" if "\t" in first_line else ",")
    try:
        parsed = next(csv.reader([first_line], delimiter=delim))
    except Exception:
        parsed = first_line.split(delim)
    cols = [c.strip() for c in parsed if c.strip()]
    return cols if len(cols) >= 4 else list(G2G_BULK_CSV_DEFAULT_HEADERS)


def _g2g_field_value_for_header(header_name: str, acc: dict[str, Any]) -> str:
    """Map one G2G CSV column name cleanly to the corresponding Chess account field."""
    h = re.sub(r"[^a-z0-9]+", " ", str(header_name or "").lower()).strip()
    username = str(acc.get("username") or "").strip()
    chess_email = str(acc.get("chess_email") or "").strip()
    chess_login = str(acc.get("chess_login") or "").strip() or chess_email or username
    chess_pw = str(acc.get("chess_password") or "")
    mail_pw = str(acc.get("mail_password") or "") or chess_pw
    mail_url = str(acc.get("mail_provider_url") or acc.get("email_provider_url") or "").strip()
    note_lines = [
        f"Chess.com Username: {username}" if username else "",
        f"Webmail: {mail_url}" if mail_url else "",
        "Original Email: Yes (Full access)",
        "Please change both passwords after login and record your screen for buyer protection.",
    ]
    note = " | ".join([x for x in note_lines if x])

    if h in ("account id", "login", "username", "chess login", "account login", "user id"):
        return chess_login
    if h in ("password", "account password", "chess password", "game password"):
        return chess_pw
    if h in ("account email", "email", "mail", "email address", "original email"):
        return chess_email
    if h in ("email password", "mail password", "email pass", "mail pass"):
        return mail_pw
    if h in ("character id", "char id", "nickname", "in game name", "ign"):
        return username
    if h in ("additional note", "additional notes", "note", "notes", "remarks", "comment"):
        return note
    return ""


def collect_g2g_bulk_candidates(
    vault: SellerVault,
    profiles: list[dict[str, Any]],
    badges: dict[str, Any],
    *,
    scope: str = "reserved",
    tiers: Optional[list[str]] = None,
    profile_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Return deduplicated G2G-eligible accounts grouped by the 8 fixed G2G tiers.

    Never includes banned accounts, Eldorado listed/sold/refund accounts, G2G listed/sold accounts,
    or accounts missing required Chess/email credentials.
    """
    snap = vault.snapshot() or {}
    accs = snap.get("accounts") or {}
    badges_map = badges if isinstance(badges, dict) else {}
    prof_map = {str(p.get("id") or ""): p for p in (profiles or []) if isinstance(p, dict)}
    wanted_pids = {str(x).strip() for x in (profile_ids or []) if str(x).strip()}
    wanted_tiers = {str(x).strip() for x in (tiers or []) if str(x).strip() in G2G_TIER_MAP}
    use_reserved_only = str(scope or "reserved").strip().lower() == "reserved" and not wanted_pids

    grouped: dict[str, list[dict[str, Any]]] = {t["key"]: [] for t in G2G_TIER_SPECS}
    counts_by_tier: dict[str, int] = {t["key"]: 0 for t in G2G_TIER_SPECS}
    seen_logins: set[str] = set()
    seen_emails: set[str] = set()
    skipped: list[dict[str, str]] = []

    # Pre-seed used logins/emails from accounts already listed/sold on G2G or Eldorado
    # so a duplicate row can never leak into a subsequent batch and trigger G2G's duplicate error.
    for _pid, _rec in accs.items():
        if not isinstance(_rec, dict):
            continue
        _el = str(_rec.get("status") or "").strip().lower()
        _gs = str(_rec.get("g2g_status") or "").strip().lower()
        if _gs in ("listed", "sold") or _el in _G2G_BLOCKED_EL_STATUSES:
            _em = str(_rec.get("chess_email") or "").strip().lower()
            _un = str(_rec.get("username") or "").strip()
            _lg = (str(_rec.get("chess_login") or "").strip() or _em or _un).lower()
            if _lg:
                seen_logins.add(_lg)
            if _em:
                seen_emails.add(_em)

    all_pids = sorted(set(accs.keys()) | ({p for p in wanted_pids if p in accs}))
    for pid in all_pids:
        if pid == "default":
            continue
        if wanted_pids and pid not in wanted_pids:
            continue
        rec = accs.get(pid)
        if not isinstance(rec, dict):
            continue
        prof = prof_map.get(pid) or {}
        uname = str(rec.get("username") or prof.get("username") or "").strip()
        if rec.get("banned"):
            skipped.append({"profile_id": pid, "reason": "banned"})
            continue
        el_st = str(rec.get("status") or "").strip().lower()
        if el_st in _G2G_BLOCKED_EL_STATUSES:
            skipped.append({"profile_id": pid, "reason": f"eldorado_{el_st}"})
            continue
        g_st = str(rec.get("g2g_status") or "").strip().lower()
        if g_st in ("listed", "sold"):
            skipped.append({"profile_id": pid, "reason": f"g2g_{g_st}"})
            continue
        if use_reserved_only and not (bool(rec.get("g2g_reserved")) or g_st == "ready"):
            continue
        chess_email = str(rec.get("chess_email") or "").strip()
        chess_login = str(rec.get("chess_login") or "").strip() or chess_email or uname
        chess_pw = str(rec.get("chess_password") or "")
        mail_pw = str(rec.get("mail_password") or "") or chess_pw
        if not (chess_login and chess_pw and chess_email and mail_pw):
            skipped.append({"profile_id": pid, "reason": "missing_credentials"})
            continue
        login_k = chess_login.lower()
        email_k = chess_email.lower()
        if login_k in seen_logins or email_k in seen_emails:
            skipped.append({"profile_id": pid, "reason": "duplicate"})
            continue

        b_info = (badges_map.get(uname.lower()) if uname else None) or badges_map.get(pid.lower()) or {}
        tier_key = resolve_g2g_tier_key({**rec, "username": uname}, b_info)
        if wanted_tiers and tier_key not in wanted_tiers:
            continue

        seen_logins.add(login_k)
        seen_emails.add(email_k)
        item = {**rec, "profile_id": pid, "username": uname, "chess_login": chess_login, "chess_email": chess_email, "chess_password": chess_pw, "mail_password": mail_pw, "g2g_tier": tier_key}
        grouped.setdefault(tier_key, []).append(item)
        counts_by_tier[tier_key] = counts_by_tier.get(tier_key, 0) + 1

    return {
        "grouped": grouped,
        "counts_by_tier": counts_by_tier,
        "total_eligible": sum(counts_by_tier.values()),
        "skipped": skipped,
    }


def export_g2g_bulk_csvs(
    vault: SellerVault,
    profiles: list[dict[str, Any]],
    badges: dict[str, Any],
    base_dir: Path,
    *,
    scope: str = "reserved",
    tiers: Optional[list[str]] = None,
    chunk_size: int = 0,
    custom_headers: Any = None,
    profile_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Export G2G-ready accounts into clean per-tier CSV batch files under exports/g2g_bulk/<batch_id>/."""
    snap = vault.snapshot() or {}
    g2g_cfg = snap.get("g2g") or {}
    tier_offers = dict(g2g_cfg.get("tier_offers") or {})
    headers = parse_g2g_csv_headers(custom_headers if custom_headers is not None else g2g_cfg.get("csv_headers"))

    coll = collect_g2g_bulk_candidates(
        vault,
        profiles,
        badges,
        scope=scope,
        tiers=tiers,
        profile_ids=profile_ids,
    )
    if coll["total_eligible"] <= 0:
        return {
            "ok": False,
            "error": "Aucun compte éligible trouvé pour G2G (vérifie le filtre, les identifiants ou la réservation G2G).",
            "counts_by_tier": coll["counts_by_tier"],
            "skipped_count": len(coll["skipped"]),
        }

    try:
        cs = max(0, min(500, int(chunk_size or 0)))
    except Exception:
        cs = 0

    batch_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    exports_root = (Path(base_dir) / "exports" / "g2g_bulk").resolve()
    batch_dir = exports_root / batch_id
    batch_dir.mkdir(parents=True, exist_ok=True)

    files_out: list[dict[str, Any]] = []
    summary_lines = [
        f"G2G Bulk CSV Export — {batch_id}",
        f"Scope: {scope} | Chunk size: {cs or 'all'} | Headers: {', '.join(headers)}",
        "",
    ]

    for spec in G2G_TIER_SPECS:
        tkey = spec["key"]
        rows = coll["grouped"].get(tkey) or []
        if not rows:
            continue
        oid = str(tier_offers.get(tkey) or "").strip().upper()
        upload_url = f"https://www.g2g.com/offers/{oid}/stock/upload" if oid else G2G_CHESS_CREATE_URL
        chunks = [rows[i : i + cs] for i in range(0, len(rows), cs)] if (cs > 0 and len(rows) > cs) else [rows]
        for idx, ch in enumerate(chunks, start=1):
            suffix = f"_part{idx}" if len(chunks) > 1 else ""
            fname = f"g2g_{tkey}{suffix}_{len(ch)}accs.csv"
            fpath = batch_dir / fname
            buf = io.StringIO()
            w = csv.writer(buf, delimiter=",", quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
            w.writerow(headers)
            for acc in ch:
                w.writerow([_g2g_field_value_for_header(h, acc) for h in headers])
            fpath.write_text(buf.getvalue(), encoding="utf-8")
            pids = [str(a["profile_id"]) for a in ch]
            files_out.append({
                "filename": fname,
                "tier": tkey,
                "label": spec["label"],
                "part": idx,
                "parts_total": len(chunks),
                "count": len(ch),
                "offer_id": oid,
                "upload_url": upload_url,
                "profile_ids": pids,
                "marked_listed": False,
            })
            summary_lines.append(f"- {fname} | {spec['label']} ({len(ch)} compte(s)) | {upload_url}")

    (batch_dir / "SUMMARY.txt").write_text("\n".join(summary_lines) + "\n", encoding="utf-8")

    manifest: dict[str, Any] = {
        "ok": True,
        "batch_id": batch_id,
        "folder": str(batch_dir),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "scope": scope,
        "chunk_size": cs,
        "headers": headers,
        "total_exported": coll["total_eligible"],
        "counts_by_tier": coll["counts_by_tier"],
        "skipped_count": len(coll["skipped"]),
        "files": files_out,
    }
    try:
        (exports_root / "g2g_bulk_last.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return manifest


def load_last_g2g_bulk_export(base_dir: Path) -> dict[str, Any]:
    p = (Path(base_dir) / "exports" / "g2g_bulk" / "g2g_bulk_last.json").resolve()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def mark_g2g_batch_listed(vault: SellerVault, profile_ids: list[str], *, offer_id: str = "") -> dict[str, Any]:
    """Safely mark exported accounts as Listed on G2G so Eldorado will never double-list them."""
    clean_pids = [str(x or "").strip() for x in (profile_ids or []) if str(x or "").strip()]
    if not clean_pids:
        return {"ok": False, "error": "Aucun compte sélectionné."}
    now_iso = datetime.now().isoformat(timespec="seconds")
    oid = str(offer_id or "").strip().upper()
    marked = 0
    skipped: list[dict[str, str]] = []
    for pid in clean_pids:
        rec = vault.get_account(pid)
        if not rec:
            skipped.append({"profile_id": pid, "reason": "not_found"})
            continue
        if rec.get("banned"):
            skipped.append({"profile_id": pid, "reason": "banned"})
            continue
        el_st = str(rec.get("status") or "").strip().lower()
        if el_st in _G2G_BLOCKED_EL_STATUSES:
            skipped.append({"profile_id": pid, "reason": f"eldorado_{el_st}"})
            continue
        patch: dict[str, Any] = {
            "g2g_status": "listed",
            "g2g_reserved": True,
            "g2g_listed_at": str(rec.get("g2g_listed_at") or now_iso),
        }
        if oid and G2G_OFFER_ID_RE.match(oid):
            patch["g2g_offer_id"] = oid
        vault.save_account(pid, patch)
        marked += 1
    return {"ok": True, "marked": marked, "skipped": skipped}


class G2GBrowserAutomator:
    """Persistent Chrome CDP helper (:9235, browser_profiles/g2g_seller) independent from Eldorado (:9233)."""

    def __init__(
        self,
        vault: SellerVault,
        base_dir: Path = BASE_DIR,
        log_fn: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.vault = vault
        self.base_dir = base_dir
        self.profile_dir = (base_dir / "browser_profiles" / "g2g_seller").resolve()
        self.cdp_port = G2G_CDP_PORT
        self.cdp_url = f"http://127.0.0.1:{self.cdp_port}"
        self._log_cb = log_fn
        self._lock = threading.RLock()
        self._ws = None
        self._msg_id = 0

    def _log(self, msg: str, kind: str = "info") -> None:
        logging.info("G2GCDP: %s", msg)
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

    def _attach_tab(self, domain_hint: str = "g2g.com", open_url: Optional[str] = None) -> None:
        self._close_ws()
        resp = requests.get(f"{self.cdp_url}/json", timeout=0.9)
        resp.raise_for_status()
        pages = [t for t in (resp.json() or []) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        if not pages:
            raise RuntimeError(f"Aucun onglet Chrome ouvert sur :{self.cdp_port}")
        chosen = next((p for p in pages if domain_hint in (p.get("url") or "").lower()), None)
        if chosen is None and open_url:
            try:
                created = requests.put(
                    f"{self.cdp_url}/json/new?{urllib.parse.quote(open_url, safe=':/?=&')}",
                    timeout=2.0,
                ).json()
                if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
                    chosen = created
            except Exception:
                pass
        if chosen is None:
            chosen = pages[0]
        self._ws = ws_connect(chosen["webSocketDebuggerUrl"], open_timeout=2.0, close_timeout=1.0)

    def _send_cdp(self, method: str, params: Optional[dict] = None, timeout: float = 5.0) -> dict:
        if self._ws is None:
            self._attach_tab("g2g.com")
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

    def open_browser(self, target_url: str = G2G_CHESS_CREATE_URL) -> dict[str, Any]:
        with self._lock:
            self._close_ws()
            reader = ChessComReader()
            try:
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
                self._attach_tab("g2g.com", open_url=target_url)
                cur_url = str(self._eval_js("window.location.href") or "")
                cur_low = cur_url.lower()
                is_already_target = (
                    target_url == G2G_CHESS_CREATE_URL
                    and "/offers/v1/create" in cur_low
                    and "lgc_game_36378" in cur_low
                ) or (target_url != G2G_CHESS_CREATE_URL and target_url.lower() in cur_low)
                if not is_already_target and "/login" not in cur_low and "passport.g2g" not in cur_low:
                    self._send_cdp("Page.navigate", {"url": target_url})
                self._send_cdp("Page.bringToFront")
                self._log(f"Navigateur G2G ouvert ({ch}, :{self.cdp_port})", "ok")
                return {"ok": True, "browser": ch, "url": cur_url if is_already_target else target_url, "port": self.cdp_port}
            except Exception as exc:
                self._log(f"Impossible d'ouvrir G2G dans Chrome : {exc}", "error")
                return {"ok": False, "error": str(exc)}

    def inspect_status(self) -> dict[str, Any]:
        with self._lock:
            try:
                ver = requests.get(f"{self.cdp_url}/json/version", timeout=0.35)
                if not ver.ok:
                    return {"connected": False, "logged_in": False, "url": "", "port": self.cdp_port}
                self._attach_tab("g2g.com")
                info = self._eval_js(
                    """(() => {
                      const url = window.location.href || '';
                      const low = url.toLowerCase();
                      const txt = (document.body && document.body.innerText || '').toLowerCase();
                      const onAuth = low.includes('/login') || low.includes('/signin') || low.includes('passport.g2g') || low.includes('/register');
                      const has2faPrompt = txt.includes('two-factor') || txt.includes('2fa') || txt.includes('authenticator') || !!document.querySelector('input[autocomplete="one-time-code"], input[name*="otp" i], input[name*="2fa" i]');
                      const loggedIn = low.includes('g2g.com') && !onAuth && (
                        low.includes('/sell') || low.includes('/order') || low.includes('/user') ||
                        txt.includes('sell') || txt.includes('my listings') || txt.includes('wallet') || txt.includes('logout')
                      );
                      return {
                        url,
                        loggedIn,
                        onAuth,
                        has2faPrompt,
                        fileInputs: document.querySelectorAll('input[type="file"]').length,
                        title: document.title || '',
                      };
                    })()""",
                    timeout=2.5,
                )
                if isinstance(info, dict):
                    return {
                        "connected": True,
                        "logged_in": bool(info.get("loggedIn")),
                        "on_auth": bool(info.get("onAuth")),
                        "has_2fa_prompt": bool(info.get("has2faPrompt")),
                        "url": str(info.get("url") or ""),
                        "file_inputs": int(info.get("fileInputs") or 0),
                        "port": self.cdp_port,
                    }
            except Exception:
                pass
            self._close_ws()
            return {"connected": False, "logged_in": False, "url": "", "port": self.cdp_port}

    def inspect_dom_snapshot(self) -> dict[str, Any]:
        """Inspect G2G sell/2FA form structure safely on :9235 without reading sensitive cookies."""
        with self._lock:
            try:
                self._attach_tab("g2g.com")
                snap = self._eval_js(
                    """(() => {
                      const clean = (s) => String(s || '').replace(/\\s+/g, ' ').trim().slice(0, 90);
                      const fields = Array.from(document.querySelectorAll('input, textarea, select')).slice(0, 50).map((el) => ({
                        tag: el.tagName.toLowerCase(),
                        type: el.type || '',
                        id: el.id || '',
                        name: el.name || '',
                        placeholder: clean(el.placeholder),
                        ariaLabel: clean(el.getAttribute('aria-label')),
                        role: el.getAttribute('role') || '',
                      }));
                      const buttons = Array.from(document.querySelectorAll('button, [role="button"], a.btn')).slice(0, 40)
                        .map((b) => clean(b.innerText || b.textContent))
                        .filter(Boolean);
                      const headings = Array.from(document.querySelectorAll('h1, h2, h3, label')).slice(0, 40)
                        .map((h) => clean(h.innerText || h.textContent))
                        .filter(Boolean);
                      return { ok: true, url: window.location.href || '', title: document.title || '', fields, buttons, headings };
                    })()""",
                    timeout=3.5,
                )
                return snap if isinstance(snap, dict) else {"ok": False, "error": "DOM G2G vide"}
            except Exception as exc:
                return {"ok": False, "error": f"Chrome G2G (:{self.cdp_port}) non connecté : {exc}"}

    def prefill_offer_via_browser(
        self,
        draft: dict[str, Any],
        delivery_payload: str = "",
        logo_path: Optional[Path] = None,
        auto_delivery: bool = True,
        media_title: str = "",
        media_url: str = "",
        tier_offer_id: str = "",
        force_create_step: bool = False,
    ) -> dict[str, Any]:
        """Open G2G Chrome (:9235) on Chess creation (or saved bundle /stock/upload) and prefill cleanly."""
        clean_tier_oid = str(tier_offer_id or "").strip().upper()
        if clean_tier_oid and not G2G_OFFER_ID_RE.match(clean_tier_oid):
            clean_tier_oid = ""
        target_start_url = (
            f"https://www.g2g.com/offers/{clean_tier_oid}/stock/upload"
            if (clean_tier_oid and not force_create_step)
            else G2G_CHESS_CREATE_URL
        )
        with self._lock:
            connected = False
            on_auth = False
            cur_url = ""
            try:
                self._attach_tab("g2g.com", open_url=target_start_url)
                cur_url = str(self._eval_js("window.location.href || ''", timeout=2.5) or "")
                connected = bool(cur_url)
                low_u = cur_url.lower()
                on_auth = any(tok in low_u for tok in ("/login", "/signin", "passport.g2g", "/register"))
            except Exception:
                connected = False

            if not connected:
                opened = self.open_browser(target_start_url)
                if not opened.get("ok"):
                    return opened
                time.sleep(1.5)
                try:
                    self._attach_tab("g2g.com", open_url=target_start_url)
                    cur_url = str(self._eval_js("window.location.href || ''", timeout=2.5) or "")
                    low_u = cur_url.lower()
                    on_auth = any(tok in low_u for tok in ("/login", "/signin", "passport.g2g", "/register"))
                except Exception:
                    pass

            if on_auth:
                msg = "Connecte-toi à ton compte G2G dans Chrome (:9235) puis valide la 2FA avant de pré-remplir."
                self._log(msg, "warn")
                return {"ok": False, "needs_login": True, "url": cur_url, "error": msg}

            payload_txt = delivery_payload or format_g2g_delivery_payload(draft)
            raw_title = str(draft.get("g2g_title") or draft.get("title") or "").strip()
            raw_title = sanitize_g2g_description(raw_title).replace("\n", " ")[:128]
            raw_desc = sanitize_g2g_description(str(draft.get("g2g_description") or draft.get("description") or ""))
            raw_price = draft.get("g2g_price") or draft.get("price") or ""
            try:
                price_str = f"{float(str(raw_price).replace(',', '.')):.2f}" if raw_price not in (None, "") else ""
            except Exception:
                price_str = str(raw_price or "").replace(",", ".")
            clean_media_url = str(media_url or "").strip()
            if clean_media_url and not clean_media_url.lower().startswith(("https://", "http://")):
                clean_media_url = ""
            clean_media_title = sanitize_g2g_description(str(media_title or "").strip()).replace("\n", " ")[:80] or "Chesscom Account"

            # Derive clean per-field credentials from draft + delivery payload fallback
            _kv: dict[str, str] = {}
            for _ln in payload_txt.splitlines():
                if ":" in _ln:
                    _k, _v = _ln.split(":", 1)
                    _kv[_k.strip().lower()] = _v.strip()
            _chess_email = str(draft.get("chess_email") or _kv.get("email") or "").strip()
            _chess_login = str(draft.get("chess_login") or _kv.get("chess.com login") or _chess_email).strip()
            _chess_pw = str(draft.get("chess_password") or _kv.get("chess.com password") or "")
            _mail_pw = str(draft.get("mail_password") or _kv.get("email password") or "")

            # Keep Additional Note minimal & strictly safe: NO passwords, NO emails, NO URLs/domains
            # (All credentials go exclusively into G2G's dedicated masked Account ID / Password / Email / Email Password fields.)
            _uname_note = str(draft.get("username") or _kv.get("chess.com username") or "").strip()
            _orig_note = str(draft.get("original_email") or _kv.get("original email") or "Yes").strip() or "Yes"
            _wm_raw = str(
                draft.get("mail_provider_url")
                or draft.get("email_provider_url")
                or _kv.get("webmail")
                or _chess_email
            ).lower()
            _prov_lbl = (
                "FirstMail" if any(k in _wm_raw for k in ("firstmail", "fmze", "otpzmail", "durovmail"))
                else "Outlook" if any(k in _wm_raw for k in ("outlook", "live.com", "hotmail"))
                else "Proton" if "proton" in _wm_raw
                else "Gmail" if "gmail" in _wm_raw
                else "Yahoo" if "yahoo" in _wm_raw
                else "iCloud" if "icloud" in _wm_raw
                else "GMX" if "gmx" in _wm_raw
                else "Webmail"
            )
            _note_lines = []
            if _uname_note:
                _note_lines.append(f"Username: {_uname_note}")
            _note_lines.append(f"Webmail: {_prov_lbl}")
            _note_lines.append(f"Original Email: {_orig_note}")
            _safe_note = "\n".join(_note_lines).strip()

            data_js = json.dumps({
                "title": raw_title,
                "description": raw_desc,
                "price": price_str,
                "delivery": _safe_note,
                "auto_delivery": bool(auto_delivery),
                "media_title": clean_media_title,
                "media_url": clean_media_url,
                "username": str(draft.get("username") or _kv.get("chess.com username") or ""),
                "chess_email": _chess_email,
                "chess_login": _chess_login,
                "chess_password": _chess_pw,
                "mail_password": _mail_pw,
                "mail_url": str(draft.get("mail_provider_url") or draft.get("email_provider_url") or _kv.get("webmail") or ""),
            })
            try:
                cur_low = cur_url.lower()
                # If this tier already has a saved G2G bundle offer ID, jump directly to its /stock/upload page!
                if clean_tier_oid and not force_create_step:
                    desired_stock = f"https://www.g2g.com/offers/{clean_tier_oid}/stock/upload"
                    if f"/offers/{clean_tier_oid.lower()}/stock/upload" not in cur_low:
                        self._send_cdp("Page.navigate", {"url": desired_stock})
                        deadline = time.monotonic() + 7.5
                        while time.monotonic() < deadline:
                            time.sleep(0.18)
                            u_now = str(self._eval_js("window.location.href || ''", timeout=1.5) or "").lower()
                            if "/stock/upload" in u_now:
                                cur_url = u_now
                                cur_low = u_now
                                if self._eval_js(
                                    "Boolean(document.querySelector('button, [role=\"tab\"]') && /ajouter accounts|add accounts|télécharger plus|upload more|téléchargement manuel|manual upload/i.test(document.body.innerText || ''))",
                                    timeout=1.5,
                                ):
                                    break
                is_inventory_step = any(tok in cur_low for tok in ("/inventory", "/stock", "/upload", "/delivery"))
                is_chess_create = "/offers/v1/create" in cur_low and "lgc_game_36378" in cur_low
                if force_create_step and not is_chess_create:
                    is_inventory_step = False
                    self._send_cdp("Page.navigate", {"url": G2G_CHESS_CREATE_URL})
                elif is_inventory_step:
                    # Fully hands-free Step 2 (/stock/upload):
                    # 1. Switch to "Téléchargement manuel" / "Manual Upload" tab if present
                    # 2. Click "Télécharger plus" / "Upload more" if returning from a completed upload
                    # 3. Click "+ Ajouter Accounts" / "Add Accounts" to open the modal
                    # 4. Wait for all 5 fields to mount
                    modal_ready_js = (
                        "Boolean(document.querySelector('textarea') && "
                        "document.querySelectorAll('input:not([type=\"hidden\"]):not([type=\"file\"]):not([type=\"checkbox\"]):not([type=\"radio\"])').length >= 4)"
                    )
                    if not self._eval_js(modal_ready_js, timeout=1.5):
                        self._eval_js(
                            """(() => {
                              const tab = [...document.querySelectorAll('[role="tab"], .q-tab, button, a, div')].find(el => {
                                const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                                return /^t[ée]l[ée]chargement manuel$|^manual upload$/i.test(t) && el.children.length <= 2;
                              });
                              if (tab) { tab.click(); return true; }
                              return false;
                            })()""",
                            timeout=1.5,
                        )
                        time.sleep(0.2)
                        clicked_more = self._eval_js(
                            """(() => {
                              const btn = [...document.querySelectorAll('button, a, div, span')].find(el => {
                                const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                                return /t[ée]l[ée]charger plus|upload more/i.test(t) && t.length <= 28 && el.children.length <= 2;
                              });
                              if (btn) { btn.click(); return true; }
                              return false;
                            })()""",
                            timeout=2.0,
                        )
                        if clicked_more:
                            deadline = time.monotonic() + 3.0
                            while time.monotonic() < deadline:
                                time.sleep(0.15)
                                has_add = self._eval_js(
                                    """Boolean([...document.querySelectorAll('button, a, div, span')].find(el => {
                                      const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                                      return /ajouter accounts|add accounts|ajouter un compte|add account/i.test(t) && t.length <= 32 && el.children.length <= 2;
                                    }))""",
                                    timeout=1.5,
                                )
                                if has_add or self._eval_js(modal_ready_js, timeout=1.5):
                                    break
                        if not self._eval_js(modal_ready_js, timeout=1.5):
                            deadline_add = time.monotonic() + 3.5
                            clicked_add = False
                            while time.monotonic() < deadline_add and not clicked_add:
                                clicked_add = bool(self._eval_js(
                                    """(() => {
                                      const btn = [...document.querySelectorAll('button, a, div, span')].find(el => {
                                        const t = (el.textContent || '').replace(/\\s+/g, ' ').trim();
                                        return /ajouter accounts|add accounts|ajouter un compte|add account/i.test(t) && t.length <= 32 && el.children.length <= 2;
                                      });
                                      if (btn) { btn.click(); return true; }
                                      return false;
                                    })()""",
                                    timeout=2.0,
                                ))
                                if not clicked_add:
                                    time.sleep(0.2)
                            if clicked_add:
                                deadline = time.monotonic() + 4.5
                                while time.monotonic() < deadline:
                                    time.sleep(0.15)
                                    if self._eval_js(modal_ready_js, timeout=1.5):
                                        break
                elif not is_chess_create:
                    self._send_cdp("Page.navigate", {"url": G2G_CHESS_CREATE_URL})
                if not is_inventory_step:
                    wait_expr = """Boolean(
                      document.querySelector('input[placeholder*="Titre" i], input[placeholder*="Title" i]')
                      && document.querySelector('.g-select-text-input input:not([type="hidden"])')
                      && document.querySelector('input[placeholder*="https://" i]')
                      && document.querySelectorAll('[role="radio"]').length >= 3
                      && [...document.querySelectorAll('div.full-width')].some(el => {
                        const v = el.__vue__;
                        if (!v) return false;
                        return (Array.isArray(v.options) && v.options.length > 0) || (Array.isArray(v.fdOptions) && v.fdOptions.length > 0);
                      })
                    )"""
                    if not self._eval_js(wait_expr, timeout=1.5):
                        deadline = time.monotonic() + (7.5 if not is_chess_create else 4.0)
                        while time.monotonic() < deadline:
                            time.sleep(0.18)
                            if self._eval_js(wait_expr, timeout=1.5):
                                break

                fill_js = f"""(() => {{
                      const d = {data_js};
                      const matched = [];
                      const urlLow = (window.location.href || '').toLowerCase();
                      const isCreateStep = urlLow.includes('/offers/v1/create');
                      const isInventoryStep = !isCreateStep && (
                        urlLow.includes('/inventory') || urlLow.includes('/stock') ||
                        urlLow.includes('/upload') || urlLow.includes('/delivery')
                      );

                      const setNative = (el, val) => {{
                        if (!el || val == null || val === '') return false;
                        try {{ el.focus(); }} catch (e) {{}}
                        const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                        const desc = Object.getOwnPropertyDescriptor(proto, 'value');
                        if (desc && desc.set) desc.set.call(el, String(val));
                        else el.value = String(val);
                        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        const qv = el.closest('.q-field')?.__vue__;
                        if (qv && typeof qv.$emit === 'function') qv.$emit('input', String(val));
                        try {{ el.dispatchEvent(new Event('blur', {{ bubbles: true }})); }} catch (e) {{}}
                        return true;
                      }};

                      if (isInventoryStep) {{
                        // Step 2 (/stock/upload "Ajouter Accounts" modal): match every field cleanly by sibling label
                        const getLabel = (el) => {{
                          let node = el.closest('.q-field') || el;
                          for (let i = 0; i < 4 && node; i++) {{
                            if (node.previousElementSibling) {{
                              const t = (node.previousElementSibling.textContent || '').replace(/\\s+/g, ' ').trim();
                              if (t && !/visibility/i.test(t) && t.length < 50) return t.toLowerCase();
                            }}
                            node = node.parentElement;
                          }}
                          return ((el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                        }};
                        const all = [...document.querySelectorAll('input:not([type="hidden"]):not([type="file"]):not([type="checkbox"]):not([type="radio"]), textarea')];
                        for (const el of all) {{
                          const lbl = getLabel(el);
                          if (el.tagName === 'TEXTAREA' || lbl.includes('additional note')) {{
                            if (setNative(el, d.delivery) && !matched.includes('additional_note')) matched.push('additional_note');
                          }} else if (lbl === 'account id' || (lbl.includes('account id') && !lbl.includes('character'))) {{
                            if (d.chess_login && setNative(el, d.chess_login) && !matched.includes('account_id')) matched.push('account_id');
                          }} else if (lbl === 'password' || (lbl.includes('password') && !lbl.includes('email') && !lbl.includes('mail'))) {{
                            if (d.chess_password && setNative(el, d.chess_password) && !matched.includes('password')) matched.push('password');
                          }} else if (lbl.includes('account email')) {{
                            if (d.chess_email && setNative(el, d.chess_email) && !matched.includes('account_email')) matched.push('account_email');
                          }} else if (lbl.includes('email password')) {{
                            if (d.mail_password && setNative(el, d.mail_password) && !matched.includes('email_password')) matched.push('email_password');
                          }}
                        }}
                        return {{
                          ok: true,
                          step: 'inventory_upload',
                          url: window.location.href || '',
                          matched,
                          currency: '',
                          needs_2fa: (document.body.innerText || '').toLowerCase().includes('2fa') || !!document.querySelector('input[autocomplete="one-time-code"]'),
                        }};
                      }}

                      // Step 1: /offers/v1/create Quasar/Vue 2 Chess Accounts form
                      // 1. Platform dropdown -> "All Platform" (supports EN "Platform" & FR "Plateforme", checks value/label/name/text)
                      const optText = (o) => String((o && (o.value || o.label || o.name || o.text || o.title)) || o || '').toLowerCase();
                      const findPlatformVueEl = () => {{
                        const rows = [...document.querySelectorAll('.row')];
                        for (const row of rows) {{
                          const lbl = [...row.querySelectorAll('.text-secondary, label, div, span')].find(
                            x => x.children.length === 0 && /^(platform|plateforme)$/i.test((x.textContent || '').trim())
                          );
                          if (lbl) {{
                            const vEl = [...row.querySelectorAll('*')].find(
                              c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                            );
                            if (vEl) return vEl;
                          }}
                        }}
                        const allDrop = [...document.querySelectorAll('div.full-width, .q-select, .g-select')].filter(
                          c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                        );
                        const getOpts = (v) => (Array.isArray(v.options) && v.options.length ? v.options : null)
                          || (Array.isArray(v.fdOptions) && v.fdOptions.length ? v.fdOptions : null) || [];
                        const byOpt = allDrop.find(c =>
                          getOpts(c.__vue__).some(o => optText(o).includes('all platform') || optText(o).includes('toutes'))
                        );
                        return byOpt || document.querySelector('div[data-v-2bf69b2f].full-width') || allDrop[0] || null;
                      }};
                      try {{
                        const platComp = findPlatformVueEl();
                        const pv = platComp && platComp.__vue__;
                        if (pv) {{
                          const opts = (Array.isArray(pv.options) && pv.options.length ? pv.options : null)
                            || (Array.isArray(pv.fdOptions) && pv.fdOptions.length ? pv.fdOptions : null) || [];
                          const chosen = opts.find(o => optText(o).includes('all platform') || optText(o).includes('toutes')) || opts[0];
                          const curVal = String((pv.value && (pv.value.value || pv.value.label)) || pv.value || (pv.selected && (pv.selected.value || pv.selected.label)) || '').toLowerCase();
                          if (chosen && !curVal.includes('all platform') && !curVal.includes('toutes')) {{
                            if (typeof pv.onClickItem === 'function') pv.onClickItem(chosen);
                            else if (typeof pv.onClickSingle === 'function') pv.onClickSingle(chosen);
                            else if (typeof pv.select === 'function') pv.select(chosen);
                            else if (typeof pv.$emit === 'function') pv.$emit('input', chosen);
                            if (typeof pv.close === 'function') pv.close();
                          }}
                          const afterVal = String((pv.value && (pv.value.value || pv.value.label)) || pv.value || (pv.selected && (pv.selected.value || pv.selected.label)) || (platComp.innerText || '')).toLowerCase();
                          if (afterVal.includes('all platform') || afterVal.includes('toutes')) matched.push('platform');
                        }}
                      }} catch (e) {{}}

                      // 2. Title (<= 128 chars)
                      const titleEl = [...document.querySelectorAll('input:not([type="hidden"])')].find(el =>
                        /titre|title|offer name/i.test((el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || ''))
                      );
                      if (titleEl && setNative(titleEl, d.title)) matched.push('title');

                      // 3. Public Offer Description (strictly sanitized — NEVER put credentials here)
                      const descEl = document.querySelector('textarea[placeholder*="description" i]') || document.querySelector('textarea');
                      if (descEl && setNative(descEl, d.description)) matched.push('description');

                      // 4. Media gallery (optional HTTPS link supported by G2G: Imgur, Postimages, Dropbox, Flickr, 500px)
                      if (d.media_url) {{
                        const mTitleEl = document.querySelector('input[placeholder*="Titre du média" i], input[placeholder*="Media title" i]');
                        const mUrlEl = document.querySelector('input[placeholder="https://"], input[placeholder*="https://" i]');
                        let mediaOk = false;
                        if (mTitleEl && setNative(mTitleEl, d.media_title || 'Chesscom Account')) mediaOk = true;
                        if (mUrlEl && setNative(mUrlEl, d.media_url)) mediaOk = true;
                        if (mediaOk) matched.push('media');
                      }}

                      // 5. Price input (dot decimal strictly, e.g. "1.49" — try .g-select-text-input, label row, decimal input)
                      let currency = '';
                      let priceInp = null;
                      const priceBox = document.querySelector('.g-select-text-input');
                      if (priceBox) {{
                        const curHidden = priceBox.querySelector('input[type="hidden"]');
                        currency = curHidden ? String(curHidden.value || '') : '';
                        priceInp = [...priceBox.querySelectorAll('input:not([type="hidden"])')].find(el =>
                          !/filtrer|filter/i.test(el.placeholder || '')
                        ) || null;
                      }}
                      if (!priceInp) {{
                        for (const row of document.querySelectorAll('.row')) {{
                          const lbl = [...row.querySelectorAll('.text-secondary, label, div, span')].find(
                            x => x.children.length === 0 && /^(prix|price|prix unitaire|unit price)/i.test((x.textContent || '').trim())
                          );
                          if (lbl) {{
                            priceInp = [...row.querySelectorAll('input:not([type="hidden"])')].find(el =>
                              !/filtrer|filter/i.test(el.placeholder || '') && el.offsetParent !== null
                            ) || null;
                            if (priceInp) break;
                          }}
                        }}
                      }}
                      if (!priceInp) {{
                        priceInp = document.querySelector('input[inputmode="decimal"], input[placeholder*="0.00"], input[placeholder*="0,00"]');
                      }}
                      const cleanPriceDot = String(d.price || '').trim().replace(',', '.');
                      if (priceInp && cleanPriceDot) {{
                        priceInp.setAttribute('data-cap-price-target', '1');
                        setNative(priceInp, cleanPriceDot);
                        const got = String(priceInp.value || '').trim().replace(',', '.');
                        if (got && parseFloat(got) === parseFloat(cleanPriceDot)) matched.push('price');
                      }}

                      // 6. Minimum purchase quantity -> 1
                      const minContainer = document.querySelector('.input-container input:not([type="hidden"])');
                      if (minContainer && String(minContainer.value || '').trim() !== '1') {{
                        if (setNative(minContainer, '1')) matched.push('min_qty');
                      }}

                      // 7. Delivery Method (Livraison automatique / Automatic) + Instant Delivery + Global region
                      const radios = [...document.querySelectorAll('[role="radio"]')];
                      if (d.auto_delivery) {{
                        const autoRad = radios.find(r => /livraison automatique|automatic delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (autoRad) {{
                          if (autoRad.getAttribute('aria-checked') !== 'true') autoRad.click();
                          matched.push('auto_delivery');
                        }}
                        const instRad = radios.find(r => /livraison instantan|instant delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (instRad) {{
                          if (instRad.getAttribute('aria-checked') !== 'true') instRad.click();
                          matched.push('instant_delivery');
                        }}
                      }} else {{
                        const manRad = radios.find(r => /livraison manuelle|manual delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                        if (manRad) {{
                          if (manRad.getAttribute('aria-checked') !== 'true') manRad.click();
                          matched.push('manual_delivery');
                        }}
                      }}
                      const globRad = radios.find(r => /^global$/i.test((r.innerText || '').trim()));
                      if (globRad && globRad.getAttribute('aria-checked') !== 'true') {{
                        globRad.click();
                        matched.push('region_global');
                      }}

                      return {{
                        ok: true,
                        step: 'create_form',
                        url: window.location.href || '',
                        matched,
                        currency,
                        needs_2fa: (document.body.innerText || '').toLowerCase().includes('2fa') || !!document.querySelector('input[autocomplete="one-time-code"]'),
                      }};
                    }})()"""
                res = self._eval_js(fill_js, timeout=6.0)
                matched = list((res or {}).get("matched") or []) if isinstance(res, dict) else []
                step = str((res or {}).get("step") or "create_form") if isinstance(res, dict) else "create_form"

                # Pass 2 (short Vue reactivity confirmation for Instant Delivery & Platform)
                if step == "create_form":
                    time.sleep(0.25)
                    confirm = self._eval_js(
                        f"""(() => {{
                          const d = {data_js};
                          const fixed = [];
                          const radios = [...document.querySelectorAll('[role="radio"]')];
                          if (d.auto_delivery) {{
                            const autoRad = radios.find(r => /livraison automatique|automatic delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                            if (autoRad && autoRad.getAttribute('aria-checked') !== 'true') {{ autoRad.click(); fixed.push('auto_delivery'); }}
                            const instRad = radios.find(r => /livraison instantan|instant delivery/i.test((r.getAttribute('aria-label') || '') + ' ' + (r.innerText || '')));
                            if (instRad && instRad.getAttribute('aria-checked') !== 'true') {{ instRad.click(); fixed.push('instant_delivery'); }}
                          }}
                          // Confirm Platform actually displays "All Platform" (EN/FR); else open & click DOM option
                          const rows = [...document.querySelectorAll('.row')];
                          for (const row of rows) {{
                            const lbl = [...row.querySelectorAll('.text-secondary, label, div, span')].find(
                              x => x.children.length === 0 && /^(platform|plateforme)$/i.test((x.textContent || '').trim())
                            );
                            if (lbl) {{
                              const vEl = [...row.querySelectorAll('*')].find(
                                c => c.__vue__ && (Array.isArray(c.__vue__.options) || Array.isArray(c.__vue__.fdOptions))
                              );
                              const targetClick = vEl || row.querySelector('.q-field__control, .q-select, [role="listbox"], button');
                              if (targetClick) {{
                                const valNow = String((vEl && vEl.__vue__ && vEl.__vue__.value && (vEl.__vue__.value.value || vEl.__vue__.value.label)) || targetClick.innerText || '').toLowerCase();
                                if (!valNow.includes('all platform') && !valNow.includes('toutes')) {{
                                  if (vEl && vEl.__vue__ && typeof vEl.__vue__.open === 'function') vEl.__vue__.open();
                                  else {{
                                    targetClick.dispatchEvent(new MouseEvent('mousedown', {{ bubbles: true }}));
                                    targetClick.click();
                                  }}
                                  fixed.push('platform_open');
                                }}
                              }}
                              break;
                            }}
                          }}
                          return fixed;
                        }})()""",
                        timeout=3.0,
                    )
                    if isinstance(confirm, list) and "platform_open" in confirm:
                        time.sleep(0.28)
                        clicked_opt = self._eval_js(
                            """(() => {
                              const opt = [...document.querySelectorAll('.q-menu .q-item, .g-menu .q-item, [role="option"], .q-item__label, div, span')].find(
                                el => el.children.length === 0 && /^(all platform|toutes les plateformes)$/i.test((el.textContent || '').trim()) && el.offsetParent !== null
                              );
                              if (opt) {
                                opt.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
                                opt.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
                                opt.click();
                                return true;
                              }
                              return false;
                            })()""",
                            timeout=2.0,
                        )
                        if clicked_opt and "platform" not in matched:
                            matched.append("platform")
                    # Confirm price via real CDP keyboard replacement if Vue/Quasar rejected setNative
                    if "price" not in matched and price_str:
                        focused = bool(self._eval_js(
                            """(() => {
                              const el = document.querySelector('input[data-cap-price-target="1"]')
                                || document.querySelector('.g-select-text-input input:not([type="hidden"])')
                                || document.querySelector('input[inputmode="decimal"]');
                              if (!el) return false;
                              el.focus();
                              try { el.select(); } catch (e) {}
                              return true;
                            })()""",
                            timeout=1.5,
                        ))
                        if focused:
                            try:
                                self._send_cdp("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 2, "windowsVirtualKeyCode": 65})
                                self._send_cdp("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 2, "windowsVirtualKeyCode": 65})
                                self._send_cdp("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
                                self._send_cdp("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
                                self._send_cdp("Input.insertText", {"text": price_str})
                                time.sleep(0.1)
                                self._eval_js(
                                    """(() => {
                                      const el = document.querySelector('input[data-cap-price-target="1"]') || document.activeElement;
                                      if (el) { el.dispatchEvent(new Event('change', { bubbles: true })); el.blur(); }
                                    })()""",
                                    timeout=1.5,
                                )
                                matched.append("price")
                            except Exception:
                                pass
                    if isinstance(confirm, list):
                        for f in confirm:
                            if f != "platform_open" and f not in matched:
                                matched.append(f)
                self._send_cdp("Page.bringToFront")
                self._log(
                    f"G2G pré-rempli ({step}, {len(matched)} champ(s) : {', '.join(matched) or 'aucun'})",
                    "ok" if matched else "info",
                )
                out_url = str((res or {}).get("url") or G2G_CHESS_CREATE_URL)
                return {
                    "ok": True,
                    "step": step,
                    "url": out_url,
                    "offer_id": extract_g2g_offer_id(out_url),
                    "matched_fields": matched,
                    "currency": str((res or {}).get("currency") or ""),
                    "uploaded_image": "media" in matched,
                    "delivery_payload": payload_txt,
                    "needs_2fa": bool((res or {}).get("needs_2fa")),
                }
            except Exception as exc:
                self._log(f"Erreur pré-remplissage G2G : {exc}", "error")
                return {"ok": False, "error": str(exc)}
