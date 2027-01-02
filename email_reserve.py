# Chess Assistant Pro - email_reserve.py
"""Atomic persistent email reserve, strict anti-duplicate locking, and Eldorado export."""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

from config import BASE_DIR
from crypto_store import is_protected, protect_secret, unprotect_secret
from mail_providers import (
    infer_mail_provider,
    infer_mail_provider_url,
    resolve_mail_provider_info,
)

DEFAULT_RESERVE_DB = BASE_DIR / "email_reserve.db"
# Chess.com closed accounts on this disposable domain; keep leftover stock out of creation.
BUILTIN_BLOCKED_DOMAINS = ("flytellablitz.com",)

STATUS_AVAILABLE = "available"
STATUS_IN_PROGRESS = "in_progress"
STATUS_CREATED = "created"
STATUS_FAILED = "failed"
STATUS_DELIVERED = "delivered_eldorado"
STATUS_REFUND_RESERVE = "refund_reserve"
STATUS_REFUND_DELIVERED = "refund_delivered"

VALID_STATUSES = (
    STATUS_AVAILABLE,
    STATUS_IN_PROGRESS,
    STATUS_CREATED,
    STATUS_FAILED,
    STATUS_DELIVERED,
    STATUS_REFUND_RESERVE,
    STATUS_REFUND_DELIVERED,
)

_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")
_UUID_OR_CLIENT_RE = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[A-Za-z0-9][A-Za-z0-9._\-]{3,127})$"
)

QUEUE_IDLE = "idle"
QUEUE_QUEUED = "queued"
QUEUE_COOLDOWN = "cooldown"
QUEUE_RUNNING = "running"
QUEUE_RELOGIN = "relogin"
QUEUE_GOAL_REACHED = "goal_reached"
QUEUE_DELIVERED = "delivered_eldorado"
QUEUE_REFUND_RESERVE = "refund_reserve"
QUEUE_REFUND_DELIVERED = "refund_delivered"
QUEUE_BANNED = "banned"
QUEUE_FAILED = "failed"


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_email(raw: str) -> str:
    """Return trimmed lowercased email if syntactically valid, else empty string."""
    norm = str(raw or "").strip().lower()
    if not _EMAIL_RE.match(norm):
        return ""
    return norm


def _parse_colon_reserve_line(line: str) -> Optional[dict[str, str]]:
    """
    Parse 2-field (`email:password`) or 4-field (`email:password:token_or_auth:uuid_or_client_id`)
    colon-delimited reserve lines without blindly breaking if `auth_token` contains `:`.
    """
    left, sep, rest1 = line.partition(":")
    if not sep or not normalize_email(left):
        return None
    email_val = left.strip()
    if ":" not in rest1:
        return {
            "email": email_val,
            "email_password": rest1.strip(),
            "auth_token": "",
            "uuid_or_client_id": "",
            "mail_provider_url": "",
            "additional_info": "",
            "notes": "",
        }
    pw_part, _, tail = rest1.partition(":")
    pw_val = pw_part.strip()
    tail = tail.strip()
    if tail.lower().startswith(("http://", "https://")):
        return {
            "email": email_val,
            "email_password": pw_val,
            "auth_token": "",
            "uuid_or_client_id": "",
            "mail_provider_url": tail,
            "additional_info": tail,
            "notes": "",
        }
    auth_token = ""
    uuid_val = ""
    if ":" in tail:
        tok_part, last_part = tail.rsplit(":", 1)
        cand_last = last_part.strip()
        if _UUID_OR_CLIENT_RE.match(cand_last):
            auth_token = tok_part.strip()
            uuid_val = cand_last
        else:
            auth_token = tail
    else:
        auth_token = tail
    return {
        "email": email_val,
        "email_password": pw_val,
        "auth_token": auth_token,
        "uuid_or_client_id": uuid_val,
        "mail_provider_url": "",
        "additional_info": "",
        "notes": "",
    }


def parse_blocklist_entries(raw_text: str) -> list[tuple[str, str]]:
    """Parse emails, email:pw lines, or @domain entries into unique `(pattern_norm, kind)` pairs."""
    txt = str(raw_text or "").strip()
    if not txt:
        return []
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ('"', "'"):
        txt = txt[1:-1].strip()
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for raw_line in txt.splitlines():
        line = raw_line.strip().strip('"').strip("'").strip()
        if not line or line.startswith("#"):
            continue
        for tok in re.split(r"[\t,;| ]+", line):
            cand = tok.strip().strip('"').strip("'").lower()
            if not cand or cand in ("email", "blocklist"):
                continue
            if ":" in cand:
                cand = cand.split(":", 1)[0].strip()
            if normalize_email(cand):
                norm = normalize_email(cand)
                if norm not in seen:
                    seen.add(norm)
                    out.append((norm, "email"))
            elif cand.startswith("@") and "." in cand[1:] and len(cand) >= 4:
                dom = cand.lstrip("@").strip()
                if dom and dom not in seen:
                    seen.add(dom)
                    out.append((dom, "domain"))
            elif "." in cand and "@" not in cand and re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", cand):
                if cand not in seen:
                    seen.add(cand)
                    out.append((cand, "domain"))
    return out


def _extract_provider_hint(text: str) -> tuple[str, str]:
    """Return `(provider_id, webmail_url)` inferred from a URL or CSV remark note."""
    raw = str(text or "").strip()
    low = raw.lower()
    if "firstmail.ltd" in low or "firstmail" in low:
        return "firstmail", "https://firstmail.ltd/webmail/"
    m_url = re.search(r"https?://[^\s,;\"']+", raw, flags=re.IGNORECASE)
    if m_url:
        url = m_url.group(0).rstrip(".,)")
        return "", url
    return "", ""


def _parse_structured_csv_reserve(txt: str) -> Optional[list[dict[str, str]]]:
    """Parse headered multi-column CSV exports (including G2G email CSVs with Remark/apostrophes)."""
    lines = [
        ln for ln in txt.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#") and ln.strip().strip('"').strip("'").strip()
    ]
    if not lines:
        return None
    head = lines[0]
    sep = ";" if (head.count(";") > head.count(",") and ";" in head) else ","
    if sep not in head:
        return None
    try:
        first_cols = next(csv.reader([head], delimiter=sep))
    except Exception:
        return None
    norm_cols = [c.strip().strip('"').strip("'").lower() for c in first_cols]
    header_markers = {
        "email", "e-mail", "mail", "chess_email", "email_address", "email address",
        "user id / email address", "g2g code id", "password", "email_password",
        "mail_password", "mdp", "remark",
    }
    if not any(col in header_markers or ("email" in col and "@" not in col) for col in norm_cols):
        return None

    reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=sep)
    entries: list[dict[str, str]] = []
    for row in reader:
        if not isinstance(row, dict):
            continue
        norm_row = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items() if k is not None}

        def _pick(*keys: str) -> str:
            for k in keys:
                val = norm_row.get(k, "").strip()
                if val:
                    return val
            return ""

        raw_em = _pick("user id / email address", "email", "e-mail", "chess_email", "email_address", "email address", "mail", "login", "adresse")
        em = raw_em.strip().strip('"').lstrip("'").strip("'").strip()
        pw = _pick("password", "email_password", "mail_password", "pass", "mdp")
        tok = _pick("auth_token", "token_or_auth", "refresh_token", "token")
        uid = _pick("uuid_or_client_id", "client_id", "uuid")
        remark = _pick("remark", "notes", "note", "additional_info")
        prov_id = _pick("mail_provider", "provider").lower()
        prov_url = _pick("email_provider_url", "mail_provider_url", "provider_url", "webmail")

        # Fallback: extract `email ;password` from G2G Remark when primary columns are blank
        if (not em or "@" not in em or not pw) and remark:
            m_pair = re.search(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\s*[;:]\s*([^\s,;]+)", remark)
            if m_pair:
                if not em or "@" not in em:
                    em = m_pair.group(1).strip()
                if not pw:
                    pw = m_pair.group(2).strip()

        hint_pid, hint_url = _extract_provider_hint(f"{prov_url} {remark}")
        if not prov_id and hint_pid:
            prov_id = hint_pid
        if not prov_url and hint_url:
            prov_url = hint_url
        if not prov_id and em:
            inferred = infer_mail_provider(em)
            if inferred and inferred != "custom":
                prov_id = inferred
        if not prov_url and em:
            prov_url = infer_mail_provider_url(em, explicit_provider=prov_id)

        entries.append({
            "email": em,
            "email_password": pw,
            "auth_token": tok,
            "uuid_or_client_id": uid,
            "mail_provider": prov_id,
            "mail_provider_url": prov_url,
            "additional_info": prov_url,
            "notes": remark[:240] if remark else "",
        })
    return entries


def parse_reserve_entries(raw_text: str) -> list[dict[str, str]]:
    """Parse JSON list, CSV (including G2G multi-column CSV with headers), 2-field `email:password`, or 4-field `email:pw:token:uuid` text."""
    txt = str(raw_text or "").lstrip("\ufeff").strip()
    if not txt:
        return []

    if txt.startswith("[") or txt.startswith("{"):
        try:
            parsed = json.loads(txt)
            items = parsed if isinstance(parsed, list) else parsed.get("entries", [])
            out: list[dict[str, str]] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                em = str(item.get("email") or item.get("chess_email") or "").strip().lstrip("'").strip()
                pw = str(item.get("email_password") or item.get("mail_password") or item.get("password") or "").strip()
                tok = str(item.get("auth_token") or item.get("token_or_auth") or item.get("refresh_token") or item.get("token") or "").strip()
                uid = str(item.get("uuid_or_client_id") or item.get("client_id") or item.get("uuid") or "").strip()
                prov = str(item.get("email_provider_url") or item.get("mail_provider_url") or item.get("provider_url") or "").strip()
                add_info = str(item.get("additional_info") or prov).strip()
                notes = str(item.get("notes") or "").strip()
                out.append({
                    "email": em,
                    "email_password": pw,
                    "auth_token": tok,
                    "uuid_or_client_id": uid,
                    "mail_provider": str(item.get("mail_provider") or "").strip(),
                    "mail_provider_url": prov,
                    "additional_info": add_info,
                    "notes": notes,
                })
            if out:
                return out
        except Exception:
            pass

    stripped_txt = txt
    if len(stripped_txt) >= 2 and stripped_txt[0] == stripped_txt[-1] and stripped_txt[0] in ('"', "'"):
        stripped_txt = stripped_txt[1:-1].strip()

    csv_entries = _parse_structured_csv_reserve(stripped_txt)
    if csv_entries is not None:
        return csv_entries

    entries: list[dict[str, str]] = []
    for raw_line in stripped_txt.splitlines():
        line = raw_line.strip().strip('"').strip("'").strip()
        if not line or line.startswith("#"):
            continue
        lower_first = line.lower().replace(" ", "")
        if lower_first.startswith("email,") or lower_first.startswith("email;") or lower_first.startswith("email:"):
            continue

        # Prefer structured colon format when the first segment before ':' is a valid email
        if not any(s in line.split(":", 1)[0] for s in ("\t", ";", "|", ",")):
            colon_entry = _parse_colon_reserve_line(line)
            if colon_entry is not None:
                entries.append(colon_entry)
                continue

        parts: list[str] = []
        for sep in ("\t", ";", "|", ","):
            if sep in line:
                parts = [p.strip().strip('"').strip("'").strip() for p in line.split(sep)]
                break
        if not parts:
            parts = line.split()
        email_val = parts[0].strip() if len(parts) >= 1 else ""
        pw_val = parts[1].strip() if len(parts) >= 2 else ""
        tok_val = ""
        uuid_val = ""
        prov_val = ""
        notes_val = ""
        if email_val and not normalize_email(email_val):
            em_idx = next((idx for idx, p in enumerate(parts) if normalize_email(p)), -1)
            if em_idx >= 0:
                email_val = parts[em_idx]
                pw_val = next((p for p in parts[em_idx + 1:] if p and not p.lower().startswith(("http://", "https://"))), "")
                prov_val = next((p for p in parts if p.lower().startswith(("http://", "https://"))), "")
                rem = " ".join(p for p in parts if "@" not in p and p != pw_val and p != prov_val and len(p) > 8)
                if rem and not prov_val:
                    _, prov_val = _extract_provider_hint(rem)
                entries.append({
                    "email": email_val,
                    "email_password": pw_val,
                    "auth_token": "",
                    "uuid_or_client_id": "",
                    "mail_provider_url": prov_val,
                    "additional_info": prov_val,
                    "notes": rem[:240] if rem else "",
                })
                continue
        if len(parts) >= 4:
            p2, p3 = parts[2].strip(), parts[3].strip()
            if p2.lower().startswith(("http://", "https://")):
                prov_val = p2
                notes_val = p3
            else:
                tok_val = p2
                uuid_val = p3
                if len(parts) >= 5:
                    p4 = parts[4].strip()
                    if p4.lower().startswith(("http://", "https://")):
                        prov_val = p4
                    else:
                        notes_val = p4
        elif len(parts) == 3:
            p2 = parts[2].strip()
            if p2.lower().startswith(("http://", "https://")):
                prov_val = p2
            else:
                tok_val = p2
        entries.append({
            "email": email_val,
            "email_password": pw_val,
            "auth_token": tok_val,
            "uuid_or_client_id": uuid_val,
            "mail_provider_url": prov_val,
            "additional_info": prov_val,
            "notes": notes_val,
        })
    return entries


class EmailReserveStore:
    """Thread-safe SQLite store guaranteeing strict single-use reservation of reserve emails."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or DEFAULT_RESERVE_DB)
        self._lock = threading.RLock()
        self._init_db()
        self._protect_legacy_rows()
        self.recover_stale_in_progress(stale_after_minutes=30)
        self._ensure_builtin_blocklist()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS email_accounts (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        email TEXT NOT NULL,
                        email_norm TEXT NOT NULL UNIQUE,
                        email_password TEXT NOT NULL,
                        auth_token TEXT NOT NULL DEFAULT '',
                        uuid_or_client_id TEXT NOT NULL DEFAULT '',
                        mail_provider TEXT NOT NULL DEFAULT '',
                        mail_provider_url TEXT NOT NULL DEFAULT '',
                        email_provider_url TEXT NOT NULL DEFAULT '',
                        additional_info TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'available',
                        queue_state TEXT NOT NULL DEFAULT 'idle',
                        profile_id TEXT NOT NULL DEFAULT '',
                        chess_username TEXT NOT NULL DEFAULT '',
                        chess_password TEXT NOT NULL DEFAULT '',
                        target_elo INTEGER NOT NULL DEFAULT 2000,
                        current_elo INTEGER NOT NULL DEFAULT 0,
                        games_played INTEGER NOT NULL DEFAULT 0,
                        target_games INTEGER NOT NULL DEFAULT 15,
                        goal_reached_at TEXT NOT NULL DEFAULT '',
                        failure_reason TEXT NOT NULL DEFAULT '',
                        banned_reason TEXT NOT NULL DEFAULT '',
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        reserved_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL DEFAULT '',
                        eldorado_sent_at TEXT NOT NULL DEFAULT '',
                        eldorado_order_id TEXT NOT NULL DEFAULT '',
                        elo_tier TEXT NOT NULL DEFAULT '',
                        refund_note TEXT NOT NULL DEFAULT '',
                        refund_delivered_at TEXT NOT NULL DEFAULT '',
                        notes TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                existing_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(email_accounts)").fetchall()
                }
                migrations = (
                    ("auth_token", "TEXT NOT NULL DEFAULT ''"),
                    ("uuid_or_client_id", "TEXT NOT NULL DEFAULT ''"),
                    ("mail_provider", "TEXT NOT NULL DEFAULT ''"),
                    ("email_provider_url", "TEXT NOT NULL DEFAULT ''"),
                    ("additional_info", "TEXT NOT NULL DEFAULT ''"),
                    ("queue_state", "TEXT NOT NULL DEFAULT 'idle'"),
                    ("target_elo", "INTEGER NOT NULL DEFAULT 2000"),
                    ("current_elo", "INTEGER NOT NULL DEFAULT 0"),
                    ("games_played", "INTEGER NOT NULL DEFAULT 0"),
                    ("target_games", "INTEGER NOT NULL DEFAULT 15"),
                    ("goal_reached_at", "TEXT NOT NULL DEFAULT ''"),
                    ("banned_reason", "TEXT NOT NULL DEFAULT ''"),
                    ("retry_after", "TEXT NOT NULL DEFAULT ''"),
                    ("elo_tier", "TEXT NOT NULL DEFAULT ''"),
                    ("refund_note", "TEXT NOT NULL DEFAULT ''"),
                    ("refund_delivered_at", "TEXT NOT NULL DEFAULT ''"),
                )
                for col_name, col_def in migrations:
                    if col_name not in existing_cols:
                        conn.execute(f"ALTER TABLE email_accounts ADD COLUMN {col_name} {col_def}")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_email_accounts_status ON email_accounts(status, id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_email_accounts_queue ON email_accounts(queue_state, id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_email_accounts_tier_status ON email_accounts(status, elo_tier, id)"
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS email_blocklist (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        pattern_norm TEXT NOT NULL UNIQUE,
                        kind TEXT NOT NULL DEFAULT 'email',
                        created_at TEXT NOT NULL
                    )
                    """
                )
            finally:
                conn.close()

    @staticmethod
    def _row_to_dict(row: Optional[sqlite3.Row], decrypt_secrets: bool = True) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        raw_email_pw = str(d.get("email_password") or "")
        raw_chess_pw = str(d.get("chess_password") or "")
        raw_token = str(d.get("auth_token") or "")
        d["has_email_password"] = bool(raw_email_pw.strip())
        d["has_chess_password"] = bool(raw_chess_pw.strip())
        if decrypt_secrets:
            d["email_password"] = unprotect_secret(raw_email_pw)
            d["chess_password"] = unprotect_secret(raw_chess_pw)
            d["auth_token"] = unprotect_secret(raw_token)
        else:
            d["email_password"] = ""
            d["chess_password"] = ""
            d["auth_token"] = ""
        resolved = resolve_mail_provider_info(
            email=d.get("email", ""),
            stored_provider=d.get("mail_provider", ""),
            stored_url=d.get("email_provider_url") or d.get("mail_provider_url") or "",
        )
        d["mail_provider"] = resolved["mail_provider"]
        d["mail_provider_url"] = resolved["mail_provider_url"]
        d["email_provider_url"] = resolved["mail_provider_url"]
        d["additional_info"] = str(d.get("additional_info") or "").strip() or resolved["mail_provider_url"]
        if decrypt_secrets:
            d["delivery_block"] = "\n".join(
                [
                    f"Chess.com Username: {d.get('chess_username') or ''}",
                    f"Chess.com Login: {d.get('email') or ''}",
                    f"Chess.com Email: {d.get('email') or ''}",
                    f"Chess.com Password: {d.get('chess_password') or ''}",
                    f"Email Password: {d.get('email_password') or ''}",
                    f"Email Provider: {d['mail_provider_url']}",
                    f"Additional Info: {d['additional_info']}",
                ]
            ).strip()
        else:
            d["delivery_block"] = ""
        return d

    def _protect_legacy_rows(self) -> int:
        """Encrypt any plaintext password or token columns left in SQLite on disk."""
        updated = 0
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT id, email_password, chess_password, auth_token FROM email_accounts"
                ).fetchall()
                to_fix: list[tuple[str, str, str, int]] = []
                for r in rows:
                    ep = str(r["email_password"] or "")
                    cp = str(r["chess_password"] or "")
                    at = str(r["auth_token"] or "")
                    new_ep = protect_secret(ep) if ep and not is_protected(ep) else ep
                    new_cp = protect_secret(cp) if cp and not is_protected(cp) else cp
                    new_at = protect_secret(at) if at and not is_protected(at) else at
                    if new_ep != ep or new_cp != cp or new_at != at:
                        to_fix.append((new_ep, new_cp, new_at, int(r["id"])))
                if to_fix:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany(
                        "UPDATE email_accounts SET email_password = ?, chess_password = ?, auth_token = ? WHERE id = ?",
                        to_fix,
                    )
                    conn.execute("COMMIT")
                    updated = len(to_fix)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            finally:
                conn.close()
        return updated

    def recover_stale_in_progress(self, stale_after_minutes: int = 30) -> list[dict[str, Any]]:
        """Transition abandoned in_progress entries past timeout to failed so they are never silently reused."""
        cutoff = datetime.now() - timedelta(minutes=max(1, int(stale_after_minutes)))
        recovered: list[dict[str, Any]] = []
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT id, reserved_at, updated_at FROM email_accounts WHERE status = ?",
                    (STATUS_IN_PROGRESS,),
                ).fetchall()
                now_str = _now_iso()
                for r in rows:
                    ts_raw = str(r["reserved_at"] or r["updated_at"] or "").strip()
                    is_stale = False
                    if ts_raw:
                        try:
                            if datetime.fromisoformat(ts_raw) < cutoff:
                                is_stale = True
                        except Exception:
                            is_stale = True
                    else:
                        is_stale = True
                    if not is_stale:
                        continue
                    eid = int(r["id"])
                    conn.execute(
                        """
                        UPDATE email_accounts
                        SET status = ?,
                            failure_reason = CASE WHEN failure_reason = '' THEN 'stale_in_progress_timeout' ELSE failure_reason END,
                            updated_at = ?
                        WHERE id = ? AND status = ?
                        """,
                        (STATUS_FAILED, now_str, eid, STATUS_IN_PROGRESS),
                    )
                    row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (eid,)).fetchone()
                    d = self._row_to_dict(row)
                    if d is not None:
                        recovered.append(d)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            finally:
                conn.close()
        return recovered

    @staticmethod
    def _load_blocklist_sets(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
        emails: set[str] = set()
        domains: set[str] = set()
        for r in conn.execute("SELECT pattern_norm, kind FROM email_blocklist").fetchall():
            pat = str(r["pattern_norm"] or "").strip().lower()
            if not pat:
                continue
            if str(r["kind"] or "") == "domain":
                domains.add(pat)
            else:
                emails.add(pat)
        return emails, domains

    @staticmethod
    def _is_blocklisted(email_norm: str, blocked_emails: set[str], blocked_domains: set[str]) -> bool:
        if not email_norm:
            return False
        if email_norm in blocked_emails:
            return True
        if "@" in email_norm and blocked_domains:
            dom = email_norm.split("@", 1)[1].strip().lower()
            if dom in blocked_domains:
                return True
        return False

    def _ensure_builtin_blocklist(self) -> None:
        """Keep burned creation domains blocked and quarantine matching available rows."""
        if not BUILTIN_BLOCKED_DOMAINS:
            return
        self.add_blocklist("\n".join(f"@{dom}" for dom in BUILTIN_BLOCKED_DOMAINS))

    def add_blocklist(self, raw_text: str) -> dict[str, Any]:
        """Persist excluded emails/domains and quarantine matching available reserve rows."""
        parsed = parse_blocklist_entries(raw_text)
        added = 0
        quarantined = 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                for pat, kind in parsed:
                    try:
                        conn.execute(
                            "INSERT INTO email_blocklist (pattern_norm, kind, created_at) VALUES (?, ?, ?)",
                            (pat, kind, now),
                        )
                        added += 1
                    except sqlite3.IntegrityError:
                        pass
                blk_emails, blk_domains = self._load_blocklist_sets(conn)
                if blk_emails or blk_domains:
                    avail_rows = conn.execute(
                        "SELECT id, email_norm FROM email_accounts WHERE status = ?",
                        (STATUS_AVAILABLE,),
                    ).fetchall()
                    for r in avail_rows:
                        if self._is_blocklisted(str(r["email_norm"] or "").lower(), blk_emails, blk_domains):
                            conn.execute(
                                "UPDATE email_accounts SET status = ?, failure_reason = 'blocklist_excluded', updated_at = ? WHERE id = ?",
                                (STATUS_FAILED, now, int(r["id"])),
                            )
                            quarantined += 1
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()
        return {"parsed": len(parsed), "added": added, "quarantined_available": quarantined}

    def list_blocklist(self) -> list[dict[str, str]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT pattern_norm, kind, created_at FROM email_blocklist ORDER BY id DESC").fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def add_emails(
        self,
        entries: Iterable[dict[str, Any]],
        existing_used_emails: Optional[Iterable[str]] = None,
        blocklist_text: str = "",
    ) -> dict[str, Any]:
        """Insert validated emails into reserve with strict case-insensitive uniqueness and blocklist filtering."""
        if str(blocklist_text or "").strip():
            self.add_blocklist(blocklist_text)
        external_norm = {
            norm for raw in (existing_used_emails or ()) if (norm := normalize_email(raw))
        }
        added = 0
        skipped_duplicate = 0
        skipped_invalid = 0
        skipped_blocklist = 0
        added_emails: list[str] = []
        added_ids: list[int] = []
        seen_batch: set[str] = set()

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                blk_emails, blk_domains = self._load_blocklist_sets(conn)
                now = _now_iso()
                for item in entries:
                    if not isinstance(item, dict):
                        skipped_invalid += 1
                        continue
                    raw_email = str(item.get("email") or "").strip()
                    norm = normalize_email(raw_email)
                    pw = str(item.get("email_password") or item.get("password") or "").strip()
                    if not norm or not pw:
                        skipped_invalid += 1
                        continue
                    if norm in seen_batch or norm in external_norm:
                        skipped_duplicate += 1
                        continue
                    if self._is_blocklisted(norm, blk_emails, blk_domains):
                        skipped_blocklist += 1
                        continue
                    seen_batch.add(norm)
                    prov_info = resolve_mail_provider_info(
                        email=raw_email,
                        stored_provider=str(item.get("mail_provider") or "").strip(),
                        stored_url=str(item.get("email_provider_url") or item.get("mail_provider_url") or "").strip(),
                    )
                    prov_id = prov_info["mail_provider"]
                    prov_url = prov_info["mail_provider_url"]
                    add_info = str(item.get("additional_info") or "").strip() or prov_url
                    auth_tok = str(item.get("auth_token") or "").strip()
                    uuid_val = str(item.get("uuid_or_client_id") or "").strip()
                    notes = str(item.get("notes") or "").strip()
                    try:
                        cur = conn.execute(
                            """
                            INSERT INTO email_accounts (
                                email, email_norm, email_password, auth_token, uuid_or_client_id,
                                mail_provider, mail_provider_url, email_provider_url, additional_info,
                                status, queue_state, notes, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                raw_email,
                                norm,
                                protect_secret(pw),
                                protect_secret(auth_tok),
                                uuid_val,
                                prov_id,
                                prov_url,
                                prov_url,
                                add_info,
                                STATUS_AVAILABLE,
                                QUEUE_IDLE,
                                notes,
                                now,
                            ),
                        )
                        added += 1
                        added_emails.append(raw_email)
                        if cur.lastrowid:
                            added_ids.append(int(cur.lastrowid))
                    except sqlite3.IntegrityError:
                        skipped_duplicate += 1
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

        return {
            "added": added,
            "skipped_duplicate": skipped_duplicate,
            "skipped_invalid": skipped_invalid,
            "skipped_blocklist": skipped_blocklist,
            "added_emails": added_emails,
            "added_ids": added_ids,
        }

    def import_text(
        self,
        raw_text: str,
        existing_used_emails: Optional[Iterable[str]] = None,
        blocklist_text: str = "",
    ) -> dict[str, Any]:
        entries = parse_reserve_entries(raw_text)
        res = self.add_emails(
            entries,
            existing_used_emails=existing_used_emails,
            blocklist_text=blocklist_text,
        )
        res["parsed"] = len(entries)
        return res

    def register_existing_account(
        self,
        email: str,
        email_password: str = "",
        chess_username: str = "",
        chess_password: str = "",
        profile_id: str = "",
        status: str = STATUS_CREATED,
        created_at: str = "",
        auth_token: str = "",
        uuid_or_client_id: str = "",
        mail_provider: str = "",
        mail_provider_url: str = "",
        additional_info: str = "",
        queue_state: str = "",
    ) -> bool:
        """Record an already-existing account (e.g. from seller_vault.json) so its email cannot be reused."""
        norm = normalize_email(email)
        if not norm:
            return False
        if status not in VALID_STATUSES or status == STATUS_AVAILABLE:
            status = STATUS_CREATED
        prov_info = resolve_mail_provider_info(
            email=norm,
            stored_provider=mail_provider,
            stored_url=mail_provider_url,
        )
        eff_provider = prov_info["provider"]
        eff_url = prov_info["provider_url"]
        eff_info = str(additional_info or "").strip() or eff_url
        eff_qstate = str(queue_state or "").strip() or (
            QUEUE_DELIVERED if status == STATUS_DELIVERED else QUEUE_IDLE
        )
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT id FROM email_accounts WHERE email_norm = ?", (norm,)).fetchone()
                if row is not None:
                    conn.execute("COMMIT")
                    return False
                now = _now_iso()
                conn.execute(
                    """
                    INSERT INTO email_accounts (
                        email, email_norm, email_password, auth_token, uuid_or_client_id,
                        mail_provider, mail_provider_url, email_provider_url, additional_info,
                        status, queue_state, profile_id, chess_username, chess_password,
                        attempt_count, reserved_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        email.strip(),
                        norm,
                        protect_secret(str(email_password or "")),
                        protect_secret(str(auth_token or "").strip()) if auth_token else "",
                        str(uuid_or_client_id or "").strip(),
                        eff_provider,
                        eff_url,
                        eff_url,
                        eff_info,
                        status,
                        eff_qstate,
                        str(profile_id or ""),
                        str(chess_username or ""),
                        protect_secret(str(chess_password or "")),
                        created_at or now,
                        created_at or now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                return True
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return False
            finally:
                conn.close()

    def unlink_profile(self, profile_id: str) -> None:
        """Detach a deleted profile ID while preserving anti-duplicate and failure state."""
        pid = str(profile_id or "").strip()
        if not pid:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = CASE WHEN status = ? THEN ? ELSE status END,
                        failure_reason = CASE WHEN status = ? AND failure_reason = '' THEN 'profile_deleted' ELSE failure_reason END,
                        profile_id = '',
                        updated_at = ?
                    WHERE profile_id = ?
                    """,
                    (STATUS_IN_PROGRESS, STATUS_FAILED, STATUS_IN_PROGRESS, now, pid),
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
            finally:
                conn.close()

    def reserve_next(self, profile_id: str = "") -> Optional[dict[str, Any]]:
        """Atomically claim the next ready available email (respecting retry_after cooldowns)."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                row = conn.execute(
                    """
                    SELECT id FROM email_accounts
                    WHERE status = ? AND (COALESCE(retry_after, '') = '' OR retry_after <= ?)
                    ORDER BY CASE WHEN COALESCE(retry_after, '') = '' THEN 0 ELSE 1 END ASC, id ASC
                    LIMIT 1
                    """,
                    (STATUS_AVAILABLE, now),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                entry_id = int(row["id"])
                cur = conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        profile_id = CASE WHEN ? != '' THEN ? ELSE profile_id END,
                        attempt_count = attempt_count + 1,
                        reserved_at = ?,
                        failure_reason = '',
                        retry_after = '',
                        updated_at = ?
                    WHERE id = ? AND status = ?
                    """,
                    (STATUS_IN_PROGRESS, profile_id, profile_id, now, now, entry_id, STATUS_AVAILABLE),
                )
                if cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    return None
                updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (entry_id,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def reserve_specific(self, email_or_id: int | str, profile_id: str = "") -> Optional[dict[str, Any]]:
        """Atomically claim a specific available email by numeric ID or normalized address."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if isinstance(email_or_id, int) or str(email_or_id).isdigit():
                    where_col, where_val = "id", int(email_or_id)
                else:
                    where_col, where_val = "email_norm", normalize_email(str(email_or_id))
                if not where_val:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                cur = conn.execute(
                    f"""
                    UPDATE email_accounts
                    SET status = ?,
                        profile_id = CASE WHEN ? != '' THEN ? ELSE profile_id END,
                        attempt_count = attempt_count + 1,
                        reserved_at = ?,
                        failure_reason = '',
                        retry_after = '',
                        updated_at = ?
                    WHERE {where_col} = ? AND status = ?
                    """,
                    (STATUS_IN_PROGRESS, profile_id, profile_id, now, now, where_val, STATUS_AVAILABLE),
                )
                if cur.rowcount != 1:
                    conn.execute("COMMIT")
                    return None
                updated = conn.execute(f"SELECT * FROM email_accounts WHERE {where_col} = ?", (where_val,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    def mark_created(
        self,
        entry_id: int,
        chess_username: str,
        chess_password: str,
        profile_id: str = "",
    ) -> Optional[dict[str, Any]]:
        """Record successful Chess.com account creation while keeping original email_password intact."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        chess_username = ?,
                        chess_password = ?,
                        profile_id = CASE WHEN ? != '' THEN ? ELSE profile_id END,
                        created_at = CASE WHEN created_at = '' THEN ? ELSE created_at END,
                        failure_reason = '',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        STATUS_CREATED,
                        str(chess_username or "").strip(),
                        protect_secret(str(chess_password or "")),
                        profile_id,
                        profile_id,
                        now,
                        now,
                        int(entry_id),
                    ),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def set_reserved_chess_password(self, entry_id: int, chess_password: str, profile_id: str = "") -> Optional[dict[str, Any]]:
        """Persist generated Chess.com password immediately upon reservation without overwriting email_password/tokens."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET chess_password = ?,
                        profile_id = CASE WHEN ? != '' THEN ? ELSE profile_id END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (protect_secret(str(chess_password or "")), profile_id, profile_id, now, int(entry_id)),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def update_queue_progress(
        self,
        profile_id: str = "",
        chess_username: str = "",
        queue_state: str = "",
        current_elo: Optional[int] = None,
        target_elo: Optional[int] = None,
        games_played: Optional[int] = None,
        target_games: Optional[int] = None,
        banned_reason: str = "",
    ) -> Optional[dict[str, Any]]:
        """Update queue/goal/ban telemetry on the matching reserve row if linked."""
        pid = str(profile_id or "").strip()
        uname = str(chess_username or "").strip().lower()
        if not pid and not uname:
            return None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = None
                if pid:
                    row = conn.execute("SELECT * FROM email_accounts WHERE profile_id = ? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
                if row is None and uname:
                    row = conn.execute("SELECT * FROM email_accounts WHERE LOWER(chess_username) = ? ORDER BY id DESC LIMIT 1", (uname,)).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                sets = ["updated_at = ?"]
                vals: list[Any] = [now]
                if queue_state:
                    sets.append("queue_state = ?")
                    vals.append(queue_state)
                    if queue_state == QUEUE_GOAL_REACHED and not row["goal_reached_at"]:
                        sets.append("goal_reached_at = ?")
                        vals.append(now)
                if current_elo is not None:
                    sets.append("current_elo = ?")
                    vals.append(int(current_elo))
                if target_elo is not None:
                    sets.append("target_elo = ?")
                    vals.append(int(target_elo))
                if games_played is not None:
                    sets.append("games_played = ?")
                    vals.append(int(games_played))
                if target_games is not None:
                    sets.append("target_games = ?")
                    vals.append(int(target_games))
                if banned_reason:
                    sets.append("banned_reason = ?")
                    vals.append(banned_reason[:300])
                vals.append(int(row["id"]))
                conn.execute(f"UPDATE email_accounts SET {', '.join(sets)} WHERE id = ?", vals)
                updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(row["id"]),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            finally:
                conn.close()

    def get_entry_by_profile_or_username(self, profile_id: str = "", chess_username: str = "") -> Optional[dict[str, Any]]:
        pid = str(profile_id or "").strip()
        uname = str(chess_username or "").strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                row = None
                if pid:
                    row = conn.execute("SELECT * FROM email_accounts WHERE profile_id = ? ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
                if row is None and uname:
                    row = conn.execute("SELECT * FROM email_accounts WHERE LOWER(chess_username) = ? ORDER BY id DESC LIMIT 1", (uname,)).fetchone()
                return self._row_to_dict(row)
            finally:
                conn.close()

    def mark_banned(
        self,
        profile_id: str = "",
        chess_username: str = "",
        banned: bool = True,
        reason: str = "banned",
    ) -> Optional[dict[str, Any]]:
        """Flag or unflag the linked reserve row as banned cleanly."""
        return self.update_queue_progress(
            profile_id=profile_id,
            chess_username=chess_username,
            queue_state=QUEUE_BANNED if banned else QUEUE_IDLE,
            banned_reason=(reason or "manual_ban") if banned else "",
        )

    def mark_failed(self, entry_id: int, reason: str) -> Optional[dict[str, Any]]:
        """Mark an attempt as permanently failed with explicit reason (never returns to available)."""
        clean_reason = str(reason or "unknown_error").strip()[:500]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        failure_reason = ?,
                        retry_after = '',
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (STATUS_FAILED, clean_reason, now, int(entry_id)),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def defer_available(self, entry_id: int, reason: str, delay_minutes: int = 10) -> Optional[dict[str, Any]]:
        """Keep an uncreated email in 'available' with a cooldown (`retry_after`) for transient signup errors."""
        clean_reason = str(reason or "register_error").strip()[:500]
        delay_m = max(1, min(60, int(delay_minutes or 10)))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now_dt = datetime.now()
                now = now_dt.isoformat(timespec="seconds")
                until = (now_dt + timedelta(minutes=delay_m)).isoformat(timespec="seconds")
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        profile_id = '',
                        reserved_at = '',
                        failure_reason = ?,
                        retry_after = ?,
                        updated_at = ?
                    WHERE id = ? AND COALESCE(chess_username, '') = ''
                    """,
                    (STATUS_AVAILABLE, clean_reason, until, now, int(entry_id)),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def has_ready_available(self) -> tuple[bool, int]:
        """Return `(has_ready_now, seconds_until_next_ready)` across `available` rows."""
        with self._lock:
            conn = self._connect()
            try:
                now_dt = datetime.now()
                now = now_dt.isoformat(timespec="seconds")
                ready_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM email_accounts
                    WHERE status = ? AND (COALESCE(retry_after, '') = '' OR retry_after <= ?)
                    """,
                    (STATUS_AVAILABLE, now),
                ).fetchone()
                if ready_row and int(ready_row["cnt"] or 0) > 0:
                    return True, 0
                next_row = conn.execute(
                    """
                    SELECT MIN(retry_after) AS nxt FROM email_accounts
                    WHERE status = ? AND COALESCE(retry_after, '') > ?
                    """,
                    (STATUS_AVAILABLE, now),
                ).fetchone()
                nxt_iso = str((next_row["nxt"] if next_row else "") or "").strip()
                if nxt_iso:
                    try:
                        rem = int(max(1.0, (datetime.fromisoformat(nxt_iso) - now_dt).total_seconds()))
                        return False, rem
                    except Exception:
                        return False, 60
                return False, 0
            finally:
                conn.close()

    def release_unstarted(self, entry_id: int) -> Optional[dict[str, Any]]:
        """Roll back an unstarted in_progress claim back to available before Chrome launches."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        profile_id = '',
                        reserved_at = '',
                        attempt_count = CASE WHEN attempt_count > 0 THEN attempt_count - 1 ELSE 0 END,
                        updated_at = ?
                    WHERE id = ? AND status = ? AND chess_username = ''
                    """,
                    (STATUS_AVAILABLE, now, int(entry_id), STATUS_IN_PROGRESS),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def mark_delivered_eldorado(self, entry_id_or_email: int | str, order_id: str = "") -> Optional[dict[str, Any]]:
        """Mark a created account as delivered on Eldorado with timestamp and optional order ID."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if isinstance(entry_id_or_email, int) or str(entry_id_or_email).isdigit():
                    where_col, where_val = "id", int(entry_id_or_email)
                else:
                    where_col, where_val = "email_norm", normalize_email(str(entry_id_or_email))
                if not where_val:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                conn.execute(
                    f"""
                    UPDATE email_accounts
                    SET status = ?,
                        queue_state = ?,
                        eldorado_sent_at = ?,
                        eldorado_order_id = CASE WHEN ? != '' THEN ? ELSE eldorado_order_id END,
                        updated_at = ?
                    WHERE {where_col} = ?
                    """,
                    (STATUS_DELIVERED, QUEUE_DELIVERED, now, str(order_id or "").strip(), str(order_id or "").strip(), now, where_val),
                )
                row = conn.execute(f"SELECT * FROM email_accounts WHERE {where_col} = ?", (where_val,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def revert_cancelled_delivery(self, entry_id_or_email: int | str, order_id: str = "") -> Optional[dict[str, Any]]:
        """Revert a delivered Eldorado entry back to created/goal_reached when its order is cancelled."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if isinstance(entry_id_or_email, int) or str(entry_id_or_email).isdigit():
                    where_col, where_val = "id", int(entry_id_or_email)
                else:
                    where_col, where_val = "email_norm", normalize_email(str(entry_id_or_email))
                if not where_val:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                clean_oid = str(order_id or "").strip()
                set_clause = f"""
                    UPDATE email_accounts
                    SET status = ?,
                        queue_state = CASE WHEN COALESCE(goal_reached_at, '') != '' THEN ? ELSE ? END,
                        eldorado_sent_at = '',
                        eldorado_order_id = '',
                        updated_at = ?
                    WHERE {where_col} = ?
                      AND status = ?
                """
                params: list[Any] = [STATUS_CREATED, QUEUE_GOAL_REACHED, QUEUE_IDLE, now, where_val, STATUS_DELIVERED]
                if clean_oid:
                    set_clause += " AND COALESCE(eldorado_order_id, '') = ?"
                    params.append(clean_oid)
                conn.execute(set_clause, tuple(params))
                row = conn.execute(f"SELECT * FROM email_accounts WHERE {where_col} = ?", (where_val,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def _find_row_locked(
        self,
        conn: sqlite3.Connection,
        entry_ref: int | str = "",
        *,
        profile_id: str = "",
        chess_username: str = "",
    ) -> Optional[sqlite3.Row]:
        """Locate reserve row by numeric ID, normalized email, profile_id, or Chess.com username."""
        if entry_ref not in ("", None):
            if isinstance(entry_ref, int) or str(entry_ref).isdigit():
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_ref),)).fetchone()
                if row is not None:
                    return row
            else:
                norm = normalize_email(str(entry_ref))
                if norm:
                    row = conn.execute("SELECT * FROM email_accounts WHERE email_norm = ?", (norm,)).fetchone()
                    if row is not None:
                        return row
        pid = str(profile_id or "").strip()
        if pid:
            row = conn.execute(
                "SELECT * FROM email_accounts WHERE profile_id = ? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if row is not None:
                return row
        uname = str(chess_username or "").strip().lower()
        if uname:
            row = conn.execute(
                "SELECT * FROM email_accounts WHERE LOWER(chess_username) = ? ORDER BY id DESC LIMIT 1",
                (uname,),
            ).fetchone()
            if row is not None:
                return row
        return None

    def mark_refund_reserve(
        self,
        entry_ref: int | str = "",
        *,
        profile_id: str = "",
        chess_username: str = "",
        elo_tier: str = "",
        current_elo: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Lock an account into dedicated `refund_reserve` status so normal sales/exports skip it."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._find_row_locked(conn, entry_ref, profile_id=profile_id, chess_username=chess_username)
                if row is None:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                tier_val = str(elo_tier or row["elo_tier"] or "").strip()
                cur_val = int(current_elo) if current_elo is not None else int(row["current_elo"] or 0)
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        queue_state = ?,
                        elo_tier = ?,
                        current_elo = ?,
                        goal_reached_at = CASE WHEN COALESCE(goal_reached_at, '') = '' THEN ? ELSE goal_reached_at END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (STATUS_REFUND_RESERVE, QUEUE_REFUND_RESERVE, tier_val, cur_val, now, now, int(row["id"])),
                )
                updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(row["id"]),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            finally:
                conn.close()

    def mark_refund_delivered(
        self,
        entry_ref: int | str = "",
        *,
        profile_id: str = "",
        chess_username: str = "",
        refund_note: str = "",
    ) -> Optional[dict[str, Any]]:
        """Transition a `refund_reserve` account to `refund_delivered` with timestamp and note."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = self._find_row_locked(conn, entry_ref, profile_id=profile_id, chess_username=chess_username)
                if row is None:
                    conn.execute("COMMIT")
                    return None
                now = _now_iso()
                clean_note = str(refund_note or "").strip()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        queue_state = ?,
                        refund_delivered_at = ?,
                        refund_note = CASE WHEN ? != '' THEN ? ELSE refund_note END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (STATUS_REFUND_DELIVERED, QUEUE_REFUND_DELIVERED, now, clean_note, clean_note, now, int(row["id"])),
                )
                updated = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(row["id"]),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(updated)
            finally:
                conn.close()

    def list_refund_reserve(self) -> list[dict[str, Any]]:
        """Return all accounts currently locked in the refund reserve."""
        return self.list_entries(status=STATUS_REFUND_RESERVE)

    def refund_reserve_counts_by_tier(self) -> dict[str, int]:
        """Return count of non-banned `refund_reserve` accounts grouped by `elo_tier`."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT COALESCE(elo_tier, '') AS tier, COUNT(*) AS c
                    FROM email_accounts
                    WHERE status = ? AND COALESCE(banned_reason, '') = ''
                    GROUP BY COALESCE(elo_tier, '')
                    """,
                    (STATUS_REFUND_RESERVE,),
                ).fetchall()
                return {str(r["tier"] or ""): int(r["c"] or 0) for r in rows if str(r["tier"] or "").strip()}
            finally:
                conn.close()

    def get_entry(self, entry_id_or_email: int | str) -> Optional[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if isinstance(entry_id_or_email, int) or str(entry_id_or_email).isdigit():
                    row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id_or_email),)).fetchone()
                else:
                    norm = normalize_email(str(entry_id_or_email))
                    if not norm:
                        return None
                    row = conn.execute("SELECT * FROM email_accounts WHERE email_norm = ?", (norm,)).fetchone()
                return self._row_to_dict(row)
            finally:
                conn.close()

    def get_entry_by_email(self, email: str) -> Optional[dict[str, Any]]:
        norm = normalize_email(email)
        if not norm:
            return None
        return self.get_entry(norm)

    def list_entries(self, status: str = "") -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if status and status in VALID_STATUSES:
                    rows = conn.execute(
                        "SELECT * FROM email_accounts WHERE status = ? ORDER BY id DESC",
                        (status,),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM email_accounts ORDER BY id DESC").fetchall()
                return [d for r in rows if (d := self._row_to_dict(r)) is not None]
            finally:
                conn.close()

    def list_email_norms(self) -> set[str]:
        """Return stored normalized emails without decrypting secrets."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT email_norm FROM email_accounts").fetchall()
                return {str(r[0]) for r in rows if r and r[0]}
            finally:
                conn.close()

    def list_snapshot_entries(self, available_limit: int = 80, decrypt_secrets: bool = True) -> list[dict[str, Any]]:
        """Return UI rows only: in-progress, history, then the next available emails."""
        limit = max(1, min(200, int(available_limit or 80)))
        with self._lock:
            conn = self._connect()
            try:
                in_prog = conn.execute(
                    "SELECT * FROM email_accounts WHERE status = ? ORDER BY id DESC",
                    (STATUS_IN_PROGRESS,),
                ).fetchall()
                history = conn.execute(
                    "SELECT * FROM email_accounts WHERE status NOT IN (?, ?) ORDER BY id DESC",
                    (STATUS_AVAILABLE, STATUS_IN_PROGRESS),
                ).fetchall()
                avail = conn.execute(
                    "SELECT * FROM email_accounts WHERE status = ? ORDER BY id ASC LIMIT ?",
                    (STATUS_AVAILABLE, limit),
                ).fetchall()
                rows = list(in_prog) + list(history) + list(avail)
                return [d for r in rows if (d := self._row_to_dict(r, decrypt_secrets=decrypt_secrets)) is not None]
            finally:
                conn.close()

    def stats(self) -> dict[str, int]:
        counts = {s: 0 for s in VALID_STATUSES}
        counts["total"] = 0
        counts["blocklist"] = 0
        with self._lock:
            conn = self._connect()
            try:
                for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM email_accounts GROUP BY status").fetchall():
                    st = str(row["status"])
                    cnt = int(row["cnt"])
                    counts["total"] += cnt
                    if st in counts:
                        counts[st] = cnt
                counts["blocklist"] = int(conn.execute("SELECT COUNT(*) FROM email_blocklist").fetchone()[0])
            finally:
                conn.close()
        return counts

    def restore_verified_entry(self, entry_id: int) -> Optional[dict[str, Any]]:
        """Restore a recoverable failed entry (blocked mail check or register_error) back to ready available."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                now = _now_iso()
                conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        failure_reason = '',
                        retry_after = '',
                        profile_id = '',
                        reserved_at = '',
                        updated_at = ?
                    WHERE id = ?
                      AND status = ?
                      AND (
                        failure_reason LIKE 'mail_token_blocked%'
                        OR failure_reason LIKE 'mail_web_login_blocked%'
                        OR failure_reason LIKE 'mail_imap_blocked%'
                        OR failure_reason = 'register_error'
                      )
                      AND COALESCE(chess_username, '') = ''
                    """,
                    (STATUS_AVAILABLE, now, int(entry_id), STATUS_FAILED),
                )
                row = conn.execute("SELECT * FROM email_accounts WHERE id = ?", (int(entry_id),)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
            finally:
                conn.close()

    def list_ready_for_eldorado(self) -> list[dict[str, Any]]:
        """List all created accounts awaiting delivery on Eldorado with email & Chess.com passwords."""
        return self.list_entries(status=STATUS_CREATED)

    def export_eldorado_ready(self, format_kind: str = "text") -> str:
        """Format ready-to-deliver accounts cleanly without ever omitting email_password."""
        ready = self.list_ready_for_eldorado()
        fmt = str(format_kind or "text").strip().lower()
        if fmt == "json":
            payload = [
                {
                    "id": item["id"],
                    "email": item["email"],
                    "email_password": item["email_password"],
                    "auth_token": item.get("auth_token", ""),
                    "uuid_or_client_id": item.get("uuid_or_client_id", ""),
                    "mail_provider": item.get("mail_provider", ""),
                    "mail_provider_url": item["mail_provider_url"],
                    "email_provider_url": item.get("email_provider_url", item["mail_provider_url"]),
                    "additional_info": item.get("additional_info", item["mail_provider_url"]),
                    "chess_username": item["chess_username"],
                    "chess_password": item["chess_password"],
                    "queue_state": item.get("queue_state", QUEUE_IDLE),
                    "created_at": item["created_at"],
                    "status": item["status"],
                    "profile_id": item["profile_id"],
                }
                for item in ready
            ]
            return json.dumps(payload, indent=2, ensure_ascii=False)

        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow([
                "id",
                "email",
                "email_password",
                "auth_token",
                "uuid_or_client_id",
                "mail_provider",
                "mail_provider_url",
                "additional_info",
                "chess_username",
                "chess_password",
                "created_at",
                "status",
                "profile_id",
            ])
            for item in ready:
                writer.writerow([
                    item["id"],
                    item["email"],
                    item["email_password"],
                    item.get("auth_token", ""),
                    item.get("uuid_or_client_id", ""),
                    item.get("mail_provider", ""),
                    item["mail_provider_url"],
                    item.get("additional_info", item["mail_provider_url"]),
                    item["chess_username"],
                    item["chess_password"],
                    item["created_at"],
                    item["status"],
                    item["profile_id"],
                ])
            return buf.getvalue()

        if not ready:
            return "Aucun compte prêt à livrer (statut 'created')."
        blocks: list[str] = []
        for idx, item in enumerate(ready, 1):
            blocks.append(
                f"=== Compte #{idx} (Reserve ID {item['id']} · Créé le {item['created_at']}) ===\n"
                f"{item['delivery_block']}"
            )
        return "\n\n".join(blocks)
