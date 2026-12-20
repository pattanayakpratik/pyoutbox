"""SQLite persistence layer for campaigns, deliveries, and suppression lists."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from pyoutbox.models import (
    Campaign,
    CampaignStatus,
    DeliveryRecord,
    Recipient,
    SuppressionEntry,
    SuppressionReason,
)

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    subject_template TEXT NOT NULL,
    html_template_path TEXT,
    text_template_path TEXT,
    transactional INTEGER NOT NULL DEFAULT 0,
    approved_by TEXT,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    inline_images_json TEXT NOT NULL DEFAULT '[]',
    followup_of TEXT,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft'
);

CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    email TEXT NOT NULL,
    name TEXT,
    consent_source TEXT,
    opted_in_at TEXT,
    subject TEXT,
    body TEXT,
    html_body TEXT,
    cc TEXT,
    bcc TEXT,
    attachments_json TEXT NOT NULL DEFAULT '[]',
    inline_images_json TEXT NOT NULL DEFAULT '[]',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT,
    draft_message_id TEXT,
    UNIQUE(campaign_id, email),
    FOREIGN KEY(campaign_id) REFERENCES campaigns(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_deliveries_campaign_status
    ON deliveries(campaign_id, status);

CREATE TABLE IF NOT EXISTS suppressions (
    email TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    source TEXT,
    created_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_email(email: str) -> str:
    return email.strip().lower()


class MailDatabase:
    """Manages SQLite state for campaigns, delivery logs, and suppressions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_schema(self) -> None:
        """Create tables and indexes if they do not exist, and apply column migrations."""
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._ensure_column(conn, "campaigns", "attachments_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "campaigns", "inline_images_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "campaigns", "followup_of", "TEXT")
            self._ensure_column(conn, "deliveries", "subject", "TEXT")
            self._ensure_column(conn, "deliveries", "body", "TEXT")
            self._ensure_column(conn, "deliveries", "html_body", "TEXT")
            self._ensure_column(conn, "deliveries", "cc", "TEXT")
            self._ensure_column(conn, "deliveries", "bcc", "TEXT")
            self._ensure_column(conn, "deliveries", "attachments_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "deliveries", "inline_images_json", "TEXT NOT NULL DEFAULT '[]'")
            self._ensure_column(conn, "deliveries", "draft_message_id", "TEXT")

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        existing = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def create_campaign(
        self,
        *,
        campaign_id: str,
        name: str,
        subject_template: str = "",
        html_template_path: str | None = None,
        text_template_path: str | None = None,
        transactional: bool = False,
        approved_by: str | None = None,
        attachments: tuple[str, ...] = (),
        inline_images: tuple[str, ...] = (),
        followup_of: str | None = None,
    ) -> Campaign:
        """Insert a new campaign record."""
        created_at = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO campaigns (
                    id, name, subject_template, html_template_path,
                    text_template_path, transactional, approved_by, attachments_json,
                    inline_images_json, followup_of, created_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft')
                """,
                (
                    campaign_id,
                    name,
                    subject_template,
                    html_template_path,
                    text_template_path,
                    1 if transactional else 0,
                    approved_by,
                    json.dumps(list(attachments)),
                    json.dumps(list(inline_images)),
                    followup_of,
                    created_at,
                ),
            )
        return Campaign(
            id=campaign_id,
            name=name,
            subject_template=subject_template,
            html_template_path=html_template_path,
            text_template_path=text_template_path,
            transactional=transactional,
            approved_by=approved_by,
            created_at=created_at,
            status="draft",
            attachments=attachments,
            inline_images=inline_images,
        )

    def get_campaign(self, campaign_id: str) -> Campaign | None:
        """Fetch a single campaign by ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
        if row is None:
            return None
        return self._row_to_campaign(row)

    def list_campaigns(self) -> list[Campaign]:
        """List all campaigns ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaigns ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_campaign(r) for r in rows]

    def update_campaign_status(self, campaign_id: str, status: CampaignStatus) -> None:
        """Update the lifecycle status of a campaign."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE campaigns SET status = ? WHERE id = ?",
                (status, campaign_id),
            )

    def add_recipients(self, campaign_id: str, recipients: Iterable[Recipient]) -> int:
        """Insert pending deliveries for a campaign, ignoring existing emails."""
        rows = [
            (
                campaign_id,
                _normalize_email(r.email),
                r.name,
                r.consent_source,
                r.opted_in_at,
                r.subject,
                r.body,
                r.html_body,
                r.cc,
                r.bcc,
                json.dumps(list(r.attachments)),
                json.dumps(list(r.inline_images)),
                json.dumps(r.attributes, sort_keys=True),
            )
            for r in recipients
        ]
        if not rows:
            return 0
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO deliveries (
                    campaign_id, email, name, consent_source, opted_in_at,
                    subject, body, html_body, cc, bcc,
                    attachments_json, inline_images_json, attributes_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            return conn.total_changes - before

    def get_previously_sent_emails(
        self,
        *,
        exclude_campaign_id: str | None = None,
        include_drafted: bool = False,
    ) -> set[str]:
        """Return normalized recipient addresses previously sent (or drafted) across campaigns."""
        statuses = ("sent", "drafted") if include_drafted else ("sent",)
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as conn:
            if exclude_campaign_id:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT email FROM deliveries
                    WHERE status IN ({placeholders}) AND campaign_id != ?
                    """,
                    (*statuses, exclude_campaign_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT DISTINCT email FROM deliveries WHERE status IN ({placeholders})",
                    statuses,
                ).fetchall()
        emails: set[str] = set()
        for row in rows:
            raw = row["email"]
            if not raw:
                continue
            norm_full = _normalize_email(raw)
            if norm_full:
                emails.add(norm_full)
            for part in re.split(r"[,;]", raw):
                norm_part = _normalize_email(part)
                if norm_part:
                    emails.add(norm_part)
        return emails

    def get_followup_candidates(
        self,
        campaign_id: str,
        *,
        after_days: float = 7.0,
        now: datetime | None = None,
    ) -> list[DeliveryRecord]:
        """Return sent deliveries older than after_days with no suppression or prior follow-up."""
        if after_days < 0:
            raise ValueError("after_days cannot be negative.")
        reference = now or datetime.now(timezone.utc)
        cutoff = reference - timedelta(days=after_days)
        suppressed = set(self.get_suppressed_map().keys())

        with self._connect() as conn:
            followed_rows = conn.execute(
                """
                SELECT DISTINCT d.email
                FROM deliveries d
                JOIN campaigns c ON c.id = d.campaign_id
                WHERE c.followup_of = ?
                  AND d.status IN ('pending', 'drafted', 'sent')
                """,
                (campaign_id,),
            ).fetchall()
            already_followed = {_normalize_email(r["email"]) for r in followed_rows if r["email"]}

            rows = conn.execute(
                """
                SELECT * FROM deliveries
                WHERE campaign_id = ? AND status = 'sent' AND sent_at IS NOT NULL
                ORDER BY id ASC
                """,
                (campaign_id,),
            ).fetchall()

        candidates: list[DeliveryRecord] = []
        for row in rows:
            email_norm = _normalize_email(row["email"])
            if email_norm in suppressed or email_norm in already_followed:
                continue
            try:
                sent_dt = datetime.fromisoformat(row["sent_at"])
                if sent_dt.tzinfo is None:
                    sent_dt = sent_dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if sent_dt <= cutoff:
                candidates.append(self._row_to_delivery(row))
        return candidates

    def get_latest_drafted_campaign(self) -> Campaign | None:
        """Return the newest campaign that still has drafted deliveries."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.* FROM campaigns c
                WHERE EXISTS (
                    SELECT 1 FROM deliveries d
                    WHERE d.campaign_id = c.id AND d.status = 'drafted'
                )
                ORDER BY c.created_at DESC
                LIMIT 1
                """
            ).fetchone()
        return self._row_to_campaign(row) if row is not None else None

    def get_deliveries_to_send(
        self,
        campaign_id: str,
        *,
        include_failed: bool = False,
        include_drafted: bool = False,
        drafted_only: bool = False,
    ) -> list[DeliveryRecord]:
        """Return deliveries eligible for sending in deterministic order."""
        if drafted_only:
            statuses: list[str] = ["drafted"]
        else:
            statuses = ["pending"]
            if include_drafted:
                statuses.append("drafted")
            if include_failed:
                statuses.append("failed")
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM deliveries
                WHERE campaign_id = ? AND status IN ({placeholders})
                ORDER BY id ASC
                """,
                (campaign_id, *statuses),
            ).fetchall()
        return [self._row_to_delivery(r) for r in rows]

    def get_campaign_stats(self, campaign_id: str) -> dict[str, int]:
        """Return delivery counts grouped by status for a campaign."""
        stats = {
            "pending": 0,
            "sent": 0,
            "drafted": 0,
            "failed": 0,
            "suppressed": 0,
            "total": 0,
        }
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM deliveries
                WHERE campaign_id = ?
                GROUP BY status
                """,
                (campaign_id,),
            ).fetchall()
        for row in rows:
            status = row["status"]
            count = int(row["cnt"])
            if status in stats:
                stats[status] = count
            stats["total"] += count
        return stats

    def get_recent_failures(
        self, campaign_id: str, *, limit: int = 10
    ) -> list[DeliveryRecord]:
        """Return recent failed delivery records for diagnostics."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM deliveries
                WHERE campaign_id = ? AND status = 'failed'
                ORDER BY id DESC
                LIMIT ?
                """,
                (campaign_id, limit),
            ).fetchall()
        return [self._row_to_delivery(r) for r in rows]

    def mark_delivery_sent(self, delivery_id: int) -> None:
        """Mark a delivery as successfully sent."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'sent', attempts = attempts + 1, last_error = NULL, sent_at = ?
                WHERE id = ?
                """,
                (utc_now_iso(), delivery_id),
            )

    def mark_delivery_drafted(
        self, delivery_id: int, *, draft_message_id: str | None = None
    ) -> None:
        """Mark a delivery as saved to the mail server's Drafts folder."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'drafted', attempts = attempts + 1, last_error = NULL,
                    sent_at = ?, draft_message_id = COALESCE(?, draft_message_id)
                WHERE id = ?
                """,
                (utc_now_iso(), draft_message_id, delivery_id),
            )

    def mark_delivery_failed(self, delivery_id: int, error: str) -> None:
        """Mark a delivery as failed with the latest error message."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'failed', attempts = attempts + 1, last_error = ?
                WHERE id = ?
                """,
                (error[:1000], delivery_id),
            )

    def mark_delivery_suppressed(self, delivery_id: int, reason: str) -> None:
        """Mark a delivery as skipped because the address is suppressed."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE deliveries
                SET status = 'suppressed', last_error = ?
                WHERE id = ?
                """,
                (f"suppressed: {reason}", delivery_id),
            )

    def add_suppression(
        self, email: str, reason: SuppressionReason, *, source: str | None = None
    ) -> None:
        """Add or update an address in the global suppression list."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO suppressions (email, reason, source, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    reason = excluded.reason,
                    source = COALESCE(excluded.source, suppressions.source),
                    created_at = excluded.created_at
                """,
                (_normalize_email(email), reason, source, utc_now_iso()),
            )

    def add_suppressions_bulk(
        self, entries: Iterable[tuple[str, SuppressionReason, str | None]]
    ) -> int:
        """Bulk insert/update suppression entries, returning count processed."""
        now = utc_now_iso()
        rows = [(_normalize_email(e), r, s, now) for e, r, s in entries if e.strip()]
        if not rows:
            return 0
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO suppressions (email, reason, source, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    reason = excluded.reason,
                    source = COALESCE(excluded.source, suppressions.source),
                    created_at = excluded.created_at
                """,
                rows,
            )
        return len(rows)

    def remove_suppression(self, email: str) -> bool:
        """Remove an address from the suppression list. Returns True if removed."""
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM suppressions WHERE email = ?",
                (_normalize_email(email),),
            )
            return cur.rowcount > 0

    def list_suppressions(
        self, *, reason: SuppressionReason | None = None
    ) -> list[SuppressionEntry]:
        """List suppressed addresses, optionally filtered by reason."""
        with self._connect() as conn:
            if reason:
                rows = conn.execute(
                    "SELECT * FROM suppressions WHERE reason = ? ORDER BY created_at DESC",
                    (reason,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM suppressions ORDER BY created_at DESC"
                ).fetchall()
        return [
            SuppressionEntry(
                email=r["email"],
                reason=r["reason"],
                source=r["source"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def get_suppressed_map(self) -> dict[str, SuppressionReason]:
        """Return a mapping of normalized suppressed emails to reasons."""
        with self._connect() as conn:
            rows = conn.execute("SELECT email, reason FROM suppressions").fetchall()
        return {row["email"]: row["reason"] for row in rows}

    def is_suppressed(self, email: str) -> SuppressionEntry | None:
        """Return the suppression entry for an email if suppressed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM suppressions WHERE email = ?",
                (_normalize_email(email),),
            ).fetchone()
        if row is None:
            return None
        return SuppressionEntry(
            email=row["email"],
            reason=row["reason"],
            source=row["source"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_campaign(row: sqlite3.Row) -> Campaign:
        return Campaign(
            id=row["id"],
            name=row["name"],
            subject_template=row["subject_template"],
            html_template_path=row["html_template_path"],
            text_template_path=row["text_template_path"],
            transactional=bool(row["transactional"]),
            approved_by=row["approved_by"],
            created_at=row["created_at"],
            status=row["status"],
            attachments=tuple(json.loads(row["attachments_json"] or "[]")),
            inline_images=tuple(
                json.loads(row["inline_images_json"] or "[]")
                if "inline_images_json" in row.keys()
                else []
            ),
        )

    @staticmethod
    def _row_to_delivery(row: sqlite3.Row) -> DeliveryRecord:
        keys = row.keys()
        return DeliveryRecord(
            id=row["id"],
            campaign_id=row["campaign_id"],
            email=row["email"],
            name=row["name"],
            consent_source=row["consent_source"],
            opted_in_at=row["opted_in_at"],
            subject=row["subject"],
            body=row["body"],
            html_body=row["html_body"] if "html_body" in keys else None,
            cc=row["cc"] if "cc" in keys else None,
            bcc=row["bcc"] if "bcc" in keys else None,
            attachments=tuple(json.loads(row["attachments_json"] or "[]")),
            inline_images=tuple(
                json.loads(row["inline_images_json"] or "[]")
                if "inline_images_json" in keys
                else []
            ),
            attributes=json.loads(row["attributes_json"] or "{}"),
            status=row["status"],
            attempts=int(row["attempts"]),
            last_error=row["last_error"],
            sent_at=row["sent_at"],
            draft_message_id=row["draft_message_id"] if "draft_message_id" in keys else None,
        )
