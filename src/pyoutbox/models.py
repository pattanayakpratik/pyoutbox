"""Domain models for campaigns, recipients, suppressions, and configuration."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

SecurityMode = Literal["starttls", "ssl", "none"]
DeliveryStatus = Literal["pending", "sent", "drafted", "failed", "suppressed"]
SuppressionReason = Literal["unsubscribed", "bounced", "complained", "manual"]
CampaignStatus = Literal["draft", "sending", "paused", "completed"]


@dataclass(frozen=True)
class SmtpConfig:
    """SMTP transport settings loaded from environment or CLI overrides."""

    host: str
    port: int = 587
    username: str = ""
    password: str = ""
    security: SecurityMode = "starttls"
    timeout_seconds: float = 30.0
    oauth_token: str | None = None


@dataclass(frozen=True)
class ImapConfig:
    """IMAP transport settings used to save messages as server drafts."""

    host: str
    port: int = 993
    username: str = ""
    password: str = ""
    drafts_mailbox: str | None = None
    timeout_seconds: float = 30.0
    oauth_token: str | None = None


@dataclass(frozen=True)
class SenderIdentity:
    """Verified sender identity and unsubscribe configuration."""

    from_name: str
    from_email: str
    reply_to: str | None = None
    unsubscribe_url: str | None = None
    unsubscribe_email: str | None = None


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration."""

    smtp: SmtpConfig
    sender: SenderIdentity
    db_path: Path
    imap: ImapConfig = field(default_factory=lambda: ImapConfig(host=""))


@dataclass(frozen=True)
class Recipient:
    """Validated opt-in recipient parsed from CSV or JSON."""

    email: str
    name: str | None = None
    consent_source: str | None = None
    opted_in_at: str | None = None
    subject: str | None = None
    body: str | None = None
    html_body: str | None = None
    cc: str | None = None
    bcc: str | None = None
    attachments: tuple[str, ...] = ()
    inline_images: tuple[str, ...] = ()
    attributes: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportReport:
    """Summary of recipient import, validation, deduplication, and suppression."""

    total_rows: int
    valid: list[Recipient]
    invalid_rows: list[dict[str, str]]
    duplicate_count: int
    suppressed_count: int


@dataclass(frozen=True)
class Campaign:
    """Stored bulk email campaign metadata."""

    id: str
    name: str
    subject_template: str
    html_template_path: str | None
    text_template_path: str | None
    transactional: bool
    approved_by: str | None
    created_at: str
    status: CampaignStatus
    attachments: tuple[str, ...] = ()
    inline_images: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeliveryRecord:
    """Per-recipient delivery state inside a campaign."""

    id: int
    campaign_id: str
    email: str
    name: str | None
    consent_source: str | None
    opted_in_at: str | None
    subject: str | None
    body: str | None
    attachments: tuple[str, ...]
    attributes: dict[str, Any]
    status: DeliveryStatus
    attempts: int
    last_error: str | None
    sent_at: str | None
    draft_message_id: str | None = None
    html_body: str | None = None
    cc: str | None = None
    bcc: str | None = None
    inline_images: tuple[str, ...] = ()


@dataclass(frozen=True)
class SuppressionEntry:
    """Suppressed email address record."""

    email: str
    reason: SuppressionReason
    source: str | None
    created_at: str


@dataclass(frozen=True)
class SendSummary:
    """Outcome summary returned by the batch sender."""

    campaign_id: str
    total_pending: int
    attempted: int
    sent: int
    failed: int
    suppressed_skipped: int
    paused_by_circuit_breaker: bool
    dry_run: bool
    draft_mode: bool = False
