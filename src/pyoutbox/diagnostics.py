"""Account health diagnostics (`doctor`) and IMAP bounce notice parsing/sync."""

from __future__ import annotations

import email
import email.policy
import re
from dataclasses import dataclass
from typing import Callable

from pyoutbox.db import MailDatabase
from pyoutbox.imap_client import ImapDraftTransport
from pyoutbox.models import AppConfig, ImapConfig, SmtpConfig
from pyoutbox.recipients import is_valid_email, normalize_email
from pyoutbox.smtp_client import SmtpTransport

_DSN_RECIPIENT_RE = re.compile(
    r"^(?:final-recipient|original-recipient)\s*:\s*(?:rfc822\s*;\s*)?<?([^\s<>;,]+)>?",
    re.IGNORECASE | re.MULTILINE,
)
_BOUNCE_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+"
)
_SYSTEM_LOCAL_PARTS = {"mailer-daemon", "postmaster", "noreply", "no-reply"}
_BOUNCE_BODY_MARKERS = (
    "550",
    "5.1.1",
    "user unknown",
    "address not found",
    "does not exist",
    "mailbox unavailable",
    "undeliverable",
    "delivery failed",
    "permanently failed",
)


@dataclass(frozen=True)
class CheckResult:
    """Single diagnostic check outcome (never contains secrets)."""

    name: str
    passed: bool
    detail: str


def run_doctor(
    config: AppConfig,
    *,
    check_smtp: bool = True,
    check_imap: bool = True,
    smtp_factory: Callable[[SmtpConfig], SmtpTransport] = SmtpTransport,
    imap_factory: Callable[[ImapConfig], ImapDraftTransport] = ImapDraftTransport,
) -> list[CheckResult]:
    """Run configuration, SMTP, and IMAP connectivity diagnostics without exposing secrets."""
    results: list[CheckResult] = []

    sender_ok = bool(config.sender.from_email)
    results.append(
        CheckResult(
            name="Sender Identity",
            passed=sender_ok,
            detail=config.sender.from_email or "PYOUTBOX_FROM_EMAIL is not configured",
        )
    )

    if check_smtp:
        if not config.smtp.host:
            results.append(
                CheckResult("SMTP Config", False, "PYOUTBOX_SMTP_HOST is not configured")
            )
        else:
            auth_mode = "XOAUTH2" if config.smtp.oauth_token else "password"
            results.append(
                CheckResult(
                    "SMTP Config",
                    True,
                    f"{config.smtp.host}:{config.smtp.port} ({config.smtp.security}, auth={auth_mode})",
                )
            )
            try:
                with smtp_factory(config.smtp):
                    pass
                results.append(CheckResult("SMTP Auth & TLS", True, "Connected and authenticated"))
            except Exception as exc:
                results.append(CheckResult("SMTP Auth & TLS", False, str(exc)))

    if check_imap:
        if not config.imap.host:
            results.append(
                CheckResult("IMAP Config", False, "PYOUTBOX_IMAP_HOST is not configured")
            )
        else:
            auth_mode = "XOAUTH2" if config.imap.oauth_token else "password"
            results.append(
                CheckResult(
                    "IMAP Config",
                    True,
                    f"{config.imap.host}:{config.imap.port} (auth={auth_mode})",
                )
            )
            try:
                with imap_factory(config.imap) as imap:
                    inbox_ok, drafts_ok, drafts_name = imap.verify_access()
                results.append(
                    CheckResult(
                        "IMAP INBOX Access",
                        inbox_ok,
                        "Selectable (read-only)" if inbox_ok else "Could not select INBOX",
                    )
                )
                results.append(
                    CheckResult(
                        "IMAP Drafts Access",
                        drafts_ok,
                        f"Selectable ({drafts_name})" if drafts_ok else f"Unavailable ({drafts_name or 'unknown'})",
                    )
                )
            except Exception as exc:
                results.append(CheckResult("IMAP Auth & Folders", False, str(exc)))

    return results


def _is_system_address(addr: str) -> bool:
    local = addr.partition("@")[0].lower()
    return local in _SYSTEM_LOCAL_PARTS


def extract_bounced_emails(
    raw_message: bytes,
    *,
    exclude_addresses: set[str] | None = None,
) -> list[str]:
    """Extract bounced recipient email addresses from a DSN or bounce notification."""
    excluded = {normalize_email(a) for a in (exclude_addresses or set()) if a}
    msg = email.message_from_bytes(raw_message, policy=email.policy.default)

    found: list[str] = []
    seen: set[str] = set()

    def _record(candidate: str) -> None:
        norm = normalize_email(candidate.strip("<>.,;:()[]\"'"))
        if not norm or norm in seen or norm in excluded:
            return
        if _is_system_address(norm) or not is_valid_email(norm):
            return
        seen.add(norm)
        found.append(norm)

    # 1. Structured RFC 3464 delivery-status parts (highest precision)
    parts = msg.walk() if msg.is_multipart() else [msg]
    text_chunks: list[str] = []
    for part in parts:
        ctype = part.get_content_type().lower()
        payload = part.get_payload(decode=True)
        if ctype == "message/delivery-status":
            subparts = part.get_payload()
            if isinstance(subparts, list):
                for sub in subparts:
                    raw_sub = sub if isinstance(sub, str) else sub.as_string()
                    for match in _DSN_RECIPIENT_RE.finditer(raw_sub):
                        _record(match.group(1))
            elif isinstance(payload, bytes):
                text = payload.decode("utf-8", errors="replace")
                for match in _DSN_RECIPIENT_RE.finditer(text):
                    _record(match.group(1))
        elif ctype == "text/plain" and isinstance(payload, bytes):
            charset = part.get_content_charset() or "utf-8"
            text_chunks.append(payload.decode(charset, errors="replace"))

    if found:
        return found

    # 2. Conservative fallback on plain-text bounce body lines containing 550/failure markers
    for chunk in text_chunks:
        for line in chunk.splitlines():
            lowered = line.lower()
            if any(marker in lowered for marker in _BOUNCE_BODY_MARKERS):
                for match in _BOUNCE_EMAIL_RE.finditer(line):
                    _record(match.group(0))
    return found


def sync_bounces_from_imap(
    db: MailDatabase,
    config: AppConfig,
    *,
    folder: str = "INBOX",
    limit: int = 100,
    dry_run: bool = False,
    imap_factory: Callable[[ImapConfig], ImapDraftTransport] = ImapDraftTransport,
) -> tuple[int, list[str]]:
    """Scan an IMAP folder for bounce notices and add extracted addresses to suppressions."""
    with imap_factory(config.imap) as imap:
        scanned, raw_messages = imap.fetch_bounce_messages(folder=folder, limit=limit)

    excluded = {
        addr
        for addr in (config.sender.from_email, config.imap.username, config.smtp.username)
        if addr
    }
    bounced: list[str] = []
    seen: set[str] = set()
    for raw in raw_messages:
        for addr in extract_bounced_emails(raw, exclude_addresses=excluded):
            if addr not in seen:
                seen.add(addr)
                bounced.append(addr)

    if bounced and not dry_run:
        db.add_suppressions_bulk([(addr, "bounced", "imap_bounce_sync") for addr in bounced])
    return scanned, bounced
