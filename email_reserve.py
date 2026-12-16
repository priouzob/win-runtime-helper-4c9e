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
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

from config import BASE_DIR

DEFAULT_RESERVE_DB = BASE_DIR / "email_reserve.db"

STATUS_AVAILABLE = "available"
STATUS_IN_PROGRESS = "in_progress"
STATUS_CREATED = "created"
STATUS_FAILED = "failed"
STATUS_DELIVERED = "delivered_eldorado"

VALID_STATUSES = (
    STATUS_AVAILABLE,
    STATUS_IN_PROGRESS,
    STATUS_CREATED,
    STATUS_FAILED,
    STATUS_DELIVERED,
)

_EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def infer_mail_provider_url(email: str) -> str:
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


def normalize_email(raw: str) -> str:
    """Return trimmed lowercased email if syntactically valid, else empty string."""
    norm = str(raw or "").strip().lower()
    if not _EMAIL_RE.match(norm):
        return ""
    return norm


def parse_reserve_entries(raw_text: str) -> list[dict[str, str]]:
    """Parse JSON list, CSV (with or without header), or line-delimited email:password text."""
    txt = str(raw_text or "").strip()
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
                em = str(item.get("email") or item.get("chess_email") or "").strip()
                pw = str(item.get("email_password") or item.get("mail_password") or item.get("password") or "").strip()
                prov = str(item.get("mail_provider_url") or item.get("provider_url") or "").strip()
                notes = str(item.get("notes") or "").strip()
                out.append({"email": em, "email_password": pw, "mail_provider_url": prov, "notes": notes})
            if out:
                return out
        except Exception:
            pass

    entries: list[dict[str, str]] = []
    for raw_line in txt.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        lower_first = line.lower().replace(" ", "")
        if lower_first.startswith("email,") or lower_first.startswith("email;"):
            continue
        parts: list[str] = []
        for sep in ("\t", ";", "|", ",", ":"):
            if sep == ":" and "://" in line:
                # Split on the first colon between email and password (before any URL)
                left, _, rest = line.partition(":")
                if "@" in left:
                    parts = [left, rest]
                    break
                continue
            if sep in line:
                parts = [p.strip() for p in line.split(sep)]
                break
        if not parts:
            parts = line.split()
        email_val = parts[0].strip() if len(parts) >= 1 else ""
        pw_val = parts[1].strip() if len(parts) >= 2 else ""
        prov_val = parts[2].strip() if len(parts) >= 3 else ""
        notes_val = parts[3].strip() if len(parts) >= 4 else ""
        entries.append({
            "email": email_val,
            "email_password": pw_val,
            "mail_provider_url": prov_val,
            "notes": notes_val,
        })
    return entries


class EmailReserveStore:
    """Thread-safe SQLite store guaranteeing strict single-use reservation of reserve emails."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or DEFAULT_RESERVE_DB)
        self._lock = threading.RLock()
        self._init_db()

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
                        mail_provider_url TEXT NOT NULL DEFAULT '',
                        status TEXT NOT NULL DEFAULT 'available',
                        profile_id TEXT NOT NULL DEFAULT '',
                        chess_username TEXT NOT NULL DEFAULT '',
                        chess_password TEXT NOT NULL DEFAULT '',
                        failure_reason TEXT NOT NULL DEFAULT '',
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        reserved_at TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL DEFAULT '',
                        eldorado_sent_at TEXT NOT NULL DEFAULT '',
                        eldorado_order_id TEXT NOT NULL DEFAULT '',
                        notes TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_email_accounts_status ON email_accounts(status, id)"
                )
            finally:
                conn.close()

    @staticmethod
    def _row_to_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        d["delivery_block"] = "\n".join(
            [
                f"Chess.com Username: {d.get('chess_username') or ''}",
                f"Chess.com Login: {d.get('email') or ''}",
                f"Chess.com Email: {d.get('email') or ''}",
                f"Chess.com Password: {d.get('chess_password') or ''}",
                f"Email Password: {d.get('email_password') or ''}",
                f"Email Provider: {d.get('mail_provider_url') or infer_mail_provider_url(d.get('email', ''))}",
            ]
        ).strip()
        return d

    def add_emails(
        self,
        entries: Iterable[dict[str, Any]],
        existing_used_emails: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        """Insert validated emails into reserve with strict case-insensitive uniqueness."""
        external_norm = {
            norm for raw in (existing_used_emails or ()) if (norm := normalize_email(raw))
        }
        added = 0
        skipped_duplicate = 0
        skipped_invalid = 0
        added_emails: list[str] = []

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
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
                    if norm in external_norm:
                        skipped_duplicate += 1
                        continue
                    prov = str(item.get("mail_provider_url") or "").strip() or infer_mail_provider_url(norm)
                    notes = str(item.get("notes") or "").strip()
                    try:
                        conn.execute(
                            """
                            INSERT INTO email_accounts (
                                email, email_norm, email_password, mail_provider_url,
                                status, notes, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (raw_email, norm, pw, prov, STATUS_AVAILABLE, notes, now),
                        )
                        added += 1
                        added_emails.append(raw_email)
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
            "added_emails": added_emails,
        }

    def import_text(
        self,
        raw_text: str,
        existing_used_emails: Optional[Iterable[str]] = None,
    ) -> dict[str, Any]:
        entries = parse_reserve_entries(raw_text)
        res = self.add_emails(entries, existing_used_emails=existing_used_emails)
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
    ) -> bool:
        """Record an already-existing account (e.g. from seller_vault.json) so its email cannot be reused."""
        norm = normalize_email(email)
        if not norm:
            return False
        if status not in VALID_STATUSES or status == STATUS_AVAILABLE:
            status = STATUS_CREATED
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
                        email, email_norm, email_password, mail_provider_url,
                        status, profile_id, chess_username, chess_password,
                        attempt_count, reserved_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        email.strip(),
                        norm,
                        str(email_password or ""),
                        infer_mail_provider_url(norm),
                        status,
                        str(profile_id or ""),
                        str(chess_username or ""),
                        str(chess_password or ""),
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

    def reserve_next(self, profile_id: str = "") -> Optional[dict[str, Any]]:
        """Atomically claim the next available email and immediately mark it in_progress."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT id FROM email_accounts WHERE status = ? ORDER BY id ASC LIMIT 1",
                    (STATUS_AVAILABLE,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                entry_id = int(row["id"])
                now = _now_iso()
                cur = conn.execute(
                    """
                    UPDATE email_accounts
                    SET status = ?,
                        profile_id = CASE WHEN ? != '' THEN ? ELSE profile_id END,
                        attempt_count = attempt_count + 1,
                        reserved_at = ?,
                        failure_reason = '',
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
                        str(chess_password or ""),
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
                        eldorado_sent_at = ?,
                        eldorado_order_id = CASE WHEN ? != '' THEN ? ELSE eldorado_order_id END,
                        updated_at = ?
                    WHERE {where_col} = ?
                    """,
                    (STATUS_DELIVERED, now, str(order_id or "").strip(), str(order_id or "").strip(), now, where_val),
                )
                row = conn.execute(f"SELECT * FROM email_accounts WHERE {where_col} = ?", (where_val,)).fetchone()
                conn.execute("COMMIT")
                return self._row_to_dict(row)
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

    def stats(self) -> dict[str, int]:
        counts = {s: 0 for s in VALID_STATUSES}
        counts["total"] = 0
        with self._lock:
            conn = self._connect()
            try:
                for row in conn.execute("SELECT status, COUNT(*) AS cnt FROM email_accounts GROUP BY status").fetchall():
                    st = str(row["status"])
                    cnt = int(row["cnt"])
                    counts["total"] += cnt
                    if st in counts:
                        counts[st] = cnt
            finally:
                conn.close()
        return counts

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
                    "mail_provider_url": item["mail_provider_url"],
                    "chess_username": item["chess_username"],
                    "chess_password": item["chess_password"],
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
                "mail_provider_url",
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
                    item["mail_provider_url"],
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
