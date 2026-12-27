"""Batch sending orchestration with throttling, retries, and circuit breaker."""

from __future__ import annotations

import email
import email.policy
import random
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Callable, Sequence

from pyoutbox.db import MailDatabase
from pyoutbox.imap_client import ImapDraftTransport
from pyoutbox.models import (
    AppConfig,
    CampaignStatus,
    DeliveryRecord,
    ImapConfig,
    Recipient,
    SendSummary,
    SmtpConfig,
)
from pyoutbox.smtp_client import (
    MailTransport,
    SmtpDeliveryError,
    SmtpTransport,
    _load_media,
    build_mime_message,
)
from pyoutbox.templates import load_template_text, render_campaign_message

TransportFactory = Callable[[SmtpConfig], MailTransport]
DraftTransportFactory = Callable[[ImapConfig], MailTransport]
ProgressCallback = Callable[[DeliveryRecord, str], None]


class CampaignSendError(RuntimeError):
    """Raised when pre-flight checks fail before sending begins."""


def parse_jitter(value: str | None) -> tuple[float, float] | None:
    """Parse a 'MIN-MAX' jitter specification (in seconds) into (min_s, max_s)."""
    if value is None or not value.strip():
        return None
    raw = value.strip()
    if "-" not in raw:
        raise ValueError(
            f"Invalid --jitter value {value!r}. Expected 'MIN-MAX' (e.g. 0.5-2.0)."
        )
    parts = raw.split("-", 1)
    try:
        min_s = float(parts[0].strip())
        max_s = float(parts[1].strip())
    except ValueError as exc:
        raise ValueError(
            f"Invalid --jitter value {value!r}. Expected numeric 'MIN-MAX' (e.g. 0.5-2.0)."
        ) from exc
    _validate_jitter((min_s, max_s))
    return (min_s, max_s)


def _validate_jitter(jitter: tuple[float, float] | None) -> None:
    if jitter is None:
        return
    min_s, max_s = jitter
    if min_s < 0 or max_s < 0:
        raise ValueError("Jitter bounds cannot be negative.")
    if min_s > max_s:
        raise ValueError(f"Jitter minimum ({min_s}) cannot exceed maximum ({max_s}).")


def _resolve_delay(
    fixed_delay: float, jitter: tuple[float, float] | None, rng: random.Random
) -> float:
    if jitter is not None:
        return rng.uniform(jitter[0], jitter[1])
    return fixed_delay


def _record_to_recipient(record: DeliveryRecord) -> Recipient:
    return Recipient(
        email=record.email,
        name=record.name,
        consent_source=record.consent_source,
        opted_in_at=record.opted_in_at,
        subject=record.subject,
        body=record.body,
        html_body=record.html_body,
        cc=record.cc,
        bcc=record.bcc,
        attachments=record.attachments,
        inline_images=record.inline_images,
        attributes=record.attributes,
    )


def _chunked(items: list[DeliveryRecord], size: int) -> list[list[DeliveryRecord]]:
    return [items[idx : idx + size] for idx in range(0, len(items), size)]


def _should_trip_breaker(
    attempted: int, failed: int, min_sample: int, max_failure_rate: float
) -> bool:
    return attempted >= min_sample and (failed / attempted) > max_failure_rate


def _merge_attachments(*groups: Sequence[Path | str]) -> list[Path]:
    merged: list[Path] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = str(item)
            if key not in seen:
                seen.add(key)
                merged.append(Path(item))
    return merged


def send_test_email(
    *,
    config: AppConfig,
    to_email: str,
    subject_template: str,
    html_template_path: Path | None,
    text_template_path: Path | None,
    transactional: bool = False,
    to_name: str | None = "Test Recipient",
    sample_subject: str | None = None,
    sample_body: str | None = None,
    sample_html_body: str | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: Sequence[Path | str] = (),
    inline_images: Sequence[Path | str] = (),
    prefix_subject: bool = True,
    transport_factory: TransportFactory = SmtpTransport,
) -> None:
    """Render and send a single test email via SMTP."""
    if not config.sender.from_email:
        raise CampaignSendError("PYOUTBOX_FROM_EMAIL must be configured.")
    if not config.smtp.host:
        raise CampaignSendError("PYOUTBOX_SMTP_HOST must be configured.")

    html_tpl = load_template_text(html_template_path, "HTML")
    text_tpl = load_template_text(text_template_path, "text")
    recipient = Recipient(
        email=to_email.strip().lower(),
        name=to_name,
        consent_source="test_send",
        subject=sample_subject,
        body=sample_body,
        html_body=sample_html_body,
        cc=cc,
        bcc=bcc,
    )
    rendered = render_campaign_message(
        subject_template=f"[TEST] {subject_template}" if (prefix_subject and subject_template) else subject_template,
        html_template=html_tpl,
        text_template=text_tpl,
        recipient=recipient,
        sender=config.sender,
        transactional=transactional,
    )
    if prefix_subject and sample_subject and not rendered.subject.startswith("[TEST] "):
        from pyoutbox.templates import RenderedMessage

        rendered = RenderedMessage(
            subject=f"[TEST] {rendered.subject}",
            text_body=rendered.text_body,
            html_body=rendered.html_body,
            unsubscribe_url=rendered.unsubscribe_url,
            unsubscribe_email=rendered.unsubscribe_email,
        )
    mime_msg = build_mime_message(
        sender=config.sender,
        recipient=recipient,
        rendered=rendered,
        attachments=attachments,
        inline_images=inline_images,
    )
    with transport_factory(config.smtp) as transport:
        transport.send_message(mime_msg)


def send_quick_email(
    *,
    config: AppConfig,
    to_email: str,
    subject: str,
    body: str | None = None,
    html_body: str | None = None,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: Sequence[Path | str] = (),
    inline_images: Sequence[Path | str] = (),
    pre_built_message: EmailMessage | None = None,
    draft_mode: bool = False,
    dry_run: bool = False,
    transport_factory: TransportFactory = SmtpTransport,
    draft_transport_factory: DraftTransportFactory = ImapDraftTransport,
) -> EmailMessage:
    """Build and send (or save as draft) a single ad-hoc email without a CSV."""
    if not config.sender.from_email:
        raise CampaignSendError("PYOUTBOX_FROM_EMAIL must be configured.")
    if not dry_run:
        if draft_mode and not config.imap.host:
            raise CampaignSendError("PYOUTBOX_IMAP_HOST (or PYOUTBOX_SMTP_HOST) must be configured.")
        if not draft_mode and not config.smtp.host:
            raise CampaignSendError("PYOUTBOX_SMTP_HOST must be configured.")

    if pre_built_message is not None:
        mime_msg = pre_built_message
        if not mime_msg.get("From"):
            mime_msg["From"] = config.sender.from_email
        for hdr, val in (("To", to_email), ("Subject", subject), ("Cc", cc), ("Bcc", bcc)):
            if val:
                if hdr in mime_msg:
                    mime_msg.replace_header(hdr, val)
                else:
                    mime_msg[hdr] = val
        for att_path in attachments:
            filename, maintype, subtype, data = _load_media(att_path, None)
            mime_msg.add_attachment(
                data, maintype=maintype, subtype=subtype, filename=filename
            )
    else:
        recipient = Recipient(
            email=to_email.strip().lower(),
            subject=subject,
            body=body,
            html_body=html_body,
            cc=cc,
            bcc=bcc,
        )
        rendered = render_campaign_message(
            subject_template=subject,
            html_template=None,
            text_template=None,
            recipient=recipient,
            sender=config.sender,
            transactional=True,
        )
        mime_msg = build_mime_message(
            sender=config.sender,
            recipient=recipient,
            rendered=rendered,
            attachments=attachments,
            inline_images=inline_images,
        )
    if dry_run:
        return mime_msg

    if draft_mode:
        with draft_transport_factory(config.imap) as draft_transport:
            draft_transport.send_message(mime_msg)
    else:
        with transport_factory(config.smtp) as transport:
            transport.send_message(mime_msg)
    return mime_msg


def send_server_drafts(
    *,
    config: AppConfig,
    uids: Sequence[str] | None = None,
    keep_server_drafts: bool = False,
    per_email_delay_seconds: float = 0.25,
    jitter: tuple[float, float] | None = None,
    dry_run: bool = False,
    transport_factory: TransportFactory = SmtpTransport,
    draft_transport_factory: DraftTransportFactory = ImapDraftTransport,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
) -> tuple[int, int, list[str]]:
    """Fetch any existing drafts from IMAP Drafts, send them via SMTP, and delete sent UIDs."""
    _validate_jitter(jitter)
    if not config.imap.host:
        raise CampaignSendError("PYOUTBOX_IMAP_HOST (or PYOUTBOX_SMTP_HOST) must be configured.")
    if not dry_run and not config.smtp.host:
        raise CampaignSendError("PYOUTBOX_SMTP_HOST must be configured.")

    with draft_transport_factory(config.imap) as imap_transport:
        raw_drafts = imap_transport.fetch_raw_drafts(uids)  # type: ignore[attr-defined]

    if not raw_drafts:
        return 0, 0, []

    if dry_run:
        return len(raw_drafts), 0, []

    sent_uids: list[str] = []
    errors: list[str] = []
    rand = rng or random.Random()
    with transport_factory(config.smtp) as smtp_transport:
        for idx, (uid, raw_bytes) in enumerate(raw_drafts):
            msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            if not msg.get("From") and config.sender.from_email:
                msg["From"] = config.sender.from_email
            if not any(msg.get(hdr) for hdr in ("To", "Cc", "Bcc")):
                errors.append(f"UID {uid}: draft has no To/Cc/Bcc recipient.")
                continue
            try:
                smtp_transport.send_message(msg)  # type: ignore[arg-type]
                sent_uids.append(uid)
            except Exception as exc:
                errors.append(f"UID {uid}: {exc}")
            if (per_email_delay_seconds > 0 or jitter is not None) and idx < len(raw_drafts) - 1:
                delay = _resolve_delay(per_email_delay_seconds, jitter, rand)
                if delay > 0:
                    sleep_fn(delay)

    if sent_uids and not keep_server_drafts:
        try:
            with draft_transport_factory(config.imap) as imap_transport:
                imap_transport.delete_drafts_by_uid(sent_uids)  # type: ignore[attr-defined]
        except Exception:
            pass

    return len(sent_uids), len(errors), errors


def run_campaign_send(
    *,
    db: MailDatabase,
    config: AppConfig,
    campaign_id: str,
    batch_size: int = 50,
    batch_delay_seconds: float = 2.0,
    per_email_delay_seconds: float = 0.0,
    jitter: tuple[float, float] | None = None,
    max_retries: int = 2,
    max_failure_rate: float = 0.05,
    min_sample_for_breaker: int = 10,
    include_failed: bool = False,
    include_drafted: bool = False,
    drafted_only: bool = False,
    cleanup_server_drafts: bool = False,
    dry_run: bool = False,
    draft_mode: bool = False,
    extra_attachments: Sequence[Path | str] = (),
    extra_inline_images: Sequence[Path | str] = (),
    transport_factory: TransportFactory = SmtpTransport,
    draft_transport_factory: DraftTransportFactory = ImapDraftTransport,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    on_progress: ProgressCallback | None = None,
) -> SendSummary:
    """Execute or resume a campaign in rate-limited batches (SMTP send or IMAP drafts)."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1.")
    if batch_delay_seconds < 0 or per_email_delay_seconds < 0:
        raise ValueError("Delays cannot be negative.")
    _validate_jitter(jitter)
    if not (0.0 <= max_failure_rate <= 1.0):
        raise ValueError("max_failure_rate must be between 0.0 and 1.0.")
    rand = rng or random.Random()

    campaign = db.get_campaign(campaign_id)
    if campaign is None:
        raise CampaignSendError(f"Campaign not found: {campaign_id}")

    if not config.sender.from_email:
        raise CampaignSendError("PYOUTBOX_FROM_EMAIL must be configured.")
    if not dry_run:
        if draft_mode and not config.imap.host:
            raise CampaignSendError("PYOUTBOX_IMAP_HOST (or PYOUTBOX_SMTP_HOST) must be configured.")
        if not draft_mode and not config.smtp.host:
            raise CampaignSendError("PYOUTBOX_SMTP_HOST must be configured.")

    html_tpl = load_template_text(
        Path(campaign.html_template_path) if campaign.html_template_path else None,
        "HTML",
    )
    text_tpl = load_template_text(
        Path(campaign.text_template_path) if campaign.text_template_path else None,
        "text",
    )
    campaign_attachments = _merge_attachments(campaign.attachments, extra_attachments)
    campaign_inline = _merge_attachments(campaign.inline_images, extra_inline_images)
    for path in (*campaign_attachments, *campaign_inline):
        if not path.is_file():
            raise CampaignSendError(f"Campaign attachment file not found: {path}")

    deliveries = db.get_deliveries_to_send(
        campaign_id,
        include_failed=include_failed,
        include_drafted=include_drafted,
        drafted_only=drafted_only,
    )
    total_pending = len(deliveries)
    if total_pending == 0:
        return SendSummary(
            campaign_id=campaign_id,
            total_pending=0,
            attempted=0,
            sent=0,
            failed=0,
            suppressed_skipped=0,
            paused_by_circuit_breaker=False,
            dry_run=dry_run,
            draft_mode=draft_mode,
        )

    suppressed_map = db.get_suppressed_map()
    if not dry_run:
        db.update_campaign_status(campaign_id, "sending")

    attempted = 0
    sent = 0
    failed = 0
    suppressed_skipped = 0
    paused_by_breaker = False
    sent_draft_targets: list[tuple[str | None, str, str]] = []
    attachment_cache: dict[str, tuple[str, str, str, bytes]] = {}

    batches = _chunked(deliveries, batch_size)
    for batch_index, batch in enumerate(batches):
        if paused_by_breaker:
            break

        if dry_run:
            for record in batch:
                reason = suppressed_map.get(record.email)
                if reason is not None:
                    suppressed_skipped += 1
                    if on_progress:
                        on_progress(record, f"suppressed ({reason})")
                    continue
                recipient = _record_to_recipient(record)
                row_attachments = _merge_attachments(campaign_attachments, record.attachments)
                row_inline = _merge_attachments(campaign_inline, record.inline_images)
                for att in (*row_attachments, *row_inline):
                    if not att.is_file():
                        raise CampaignSendError(f"Attachment file not found: {att}")
                render_campaign_message(
                    subject_template=campaign.subject_template,
                    html_template=html_tpl,
                    text_template=text_tpl,
                    recipient=recipient,
                    sender=config.sender,
                    transactional=campaign.transactional,
                )
                attempted += 1
                sent += 1
                if on_progress:
                    on_progress(record, "dry-run-ok")
            continue

        active_transport = (
            draft_transport_factory(config.imap)
            if draft_mode
            else transport_factory(config.smtp)
        )
        with active_transport as transport:
            for item_index, record in enumerate(batch):
                reason = suppressed_map.get(record.email)
                if reason is not None:
                    db.mark_delivery_suppressed(record.id, reason)
                    suppressed_skipped += 1
                    if on_progress:
                        on_progress(record, f"suppressed ({reason})")
                    continue

                recipient = _record_to_recipient(record)
                row_attachments = _merge_attachments(campaign_attachments, record.attachments)
                row_inline = _merge_attachments(campaign_inline, record.inline_images)
                try:
                    rendered = render_campaign_message(
                        subject_template=campaign.subject_template,
                        html_template=html_tpl,
                        text_template=text_tpl,
                        recipient=recipient,
                        sender=config.sender,
                        transactional=campaign.transactional,
                    )
                    mime_msg = build_mime_message(
                        sender=config.sender,
                        recipient=recipient,
                        rendered=rendered,
                        attachments=row_attachments,
                        inline_images=row_inline,
                        attachment_cache=attachment_cache,
                    )
                except Exception as exc:
                    db.mark_delivery_failed(record.id, str(exc))
                    attempted += 1
                    failed += 1
                    if on_progress:
                        on_progress(record, f"failed ({exc})")
                    if _should_trip_breaker(
                        attempted, failed, min_sample_for_breaker, max_failure_rate
                    ):
                        paused_by_breaker = True
                        break
                    continue

                last_err: str | None = None
                delivered = False
                for attempt in range(max_retries + 1):
                    try:
                        transport.send_message(mime_msg)
                        delivered = True
                        break
                    except SmtpDeliveryError as exc:
                        last_err = str(exc)
                        if not exc.transient or attempt >= max_retries:
                            break
                        sleep_fn(min(2.0 ** attempt, 8.0))
                    except Exception as exc:
                        last_err = str(exc)
                        break

                attempted += 1
                if delivered:
                    if draft_mode:
                        db.mark_delivery_drafted(
                            record.id, draft_message_id=mime_msg.get("Message-ID")
                        )
                    else:
                        db.mark_delivery_sent(record.id)
                        if record.status == "drafted":
                            sent_draft_targets.append(
                                (record.draft_message_id, record.email, rendered.subject)
                            )
                    sent += 1
                    if on_progress:
                        on_progress(record, "drafted" if draft_mode else "sent")
                else:
                    db.mark_delivery_failed(record.id, last_err or "Unknown transport error")
                    failed += 1
                    if on_progress:
                        on_progress(record, f"failed ({last_err})")

                if _should_trip_breaker(
                    attempted, failed, min_sample_for_breaker, max_failure_rate
                ):
                    paused_by_breaker = True
                    break

                if (per_email_delay_seconds > 0 or jitter is not None) and item_index < len(batch) - 1:
                    delay = _resolve_delay(per_email_delay_seconds, jitter, rand)
                    if delay > 0:
                        sleep_fn(delay)

        if (
            not paused_by_breaker
            and batch_delay_seconds > 0
            and batch_index < len(batches) - 1
        ):
            sleep_fn(batch_delay_seconds)

    if not dry_run and cleanup_server_drafts and sent_draft_targets and config.imap.host:
        try:
            with draft_transport_factory(config.imap) as draft_transport:
                deleter = getattr(draft_transport, "delete_matching_drafts", None)
                if callable(deleter):
                    deleter(sent_draft_targets)
        except Exception:
            pass

    if not dry_run:
        if paused_by_breaker:
            db.update_campaign_status(campaign_id, "paused")
        else:
            stats = db.get_campaign_stats(campaign_id)
            next_status: CampaignStatus = (
                "completed"
                if stats["pending"] == 0 and (draft_mode or stats["drafted"] == 0)
                else "paused"
            )
            db.update_campaign_status(campaign_id, next_status)

    return SendSummary(
        campaign_id=campaign_id,
        total_pending=total_pending,
        attempted=attempted,
        sent=sent,
        failed=failed,
        suppressed_skipped=suppressed_skipped,
        paused_by_circuit_breaker=paused_by_breaker,
        dry_run=dry_run,
        draft_mode=draft_mode,
    )


def reply_to_message(
    *,
    config: AppConfig,
    uid: str,
    body: str,
    folder: str = "INBOX",
    reply_all: bool = False,
    include_quote: bool = True,
    attachments: Sequence[Path | str] = (),
    draft_mode: bool = False,
    dry_run: bool = False,
    transport_factory: TransportFactory = SmtpTransport,
    draft_transport_factory: DraftTransportFactory = ImapDraftTransport,
) -> EmailMessage:
    """Reply (or save a reply draft) to an existing IMAP message with proper threading headers."""
    if not config.imap.host:
        raise CampaignSendError("PYOUTBOX_IMAP_HOST (or PYOUTBOX_SMTP_HOST) must be configured.")
    if not config.sender.from_email:
        raise CampaignSendError("PYOUTBOX_FROM_EMAIL must be configured.")
    if not dry_run and not draft_mode and not config.smtp.host:
        raise CampaignSendError("PYOUTBOX_SMTP_HOST must be configured.")

    with draft_transport_factory(config.imap) as imap_transport:
        orig = imap_transport.read_message(uid, folder=folder, mark_read=False)  # type: ignore[attr-defined]

    _, primary_addr = parseaddr(orig.reply_to or orig.from_addr)
    if not primary_addr:
        raise CampaignSendError(f"Original message UID {uid} has no valid sender address.")

    cc_header: str | None = None
    if reply_all:
        self_email = config.sender.from_email.strip().lower()
        seen = {primary_addr.strip().lower(), self_email}
        cc_list: list[str] = []
        for _, addr in getaddresses([orig.to, orig.cc]):
            norm = addr.strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                cc_list.append(norm)
        if cc_list:
            cc_header = ", ".join(cc_list)

    orig_subj = orig.subject.strip() or "(no subject)"
    reply_subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"

    full_body = body.strip()
    if include_quote and orig.text_body:
        quoted = "\n".join(f"> {line}" for line in orig.text_body.splitlines())
        header_line = f"On {orig.date}, {orig.from_addr} wrote:" if orig.date else f"{orig.from_addr} wrote:"
        full_body = f"{full_body}\n\n{header_line}\n{quoted}"

    recipient = Recipient(
        email=primary_addr.strip().lower(),
        subject=reply_subj,
        body=full_body,
        cc=cc_header,
    )
    rendered = render_campaign_message(
        subject_template=reply_subj,
        html_template=None,
        text_template=None,
        recipient=recipient,
        sender=config.sender,
        transactional=True,
    )
    mime_msg = build_mime_message(
        sender=config.sender,
        recipient=recipient,
        rendered=rendered,
        attachments=attachments,
    )
    if orig.message_id:
        mime_msg["In-Reply-To"] = orig.message_id
        refs = f"{orig.references} {orig.message_id}".strip() if orig.references else orig.message_id
        mime_msg["References"] = refs

    if dry_run:
        return mime_msg

    if draft_mode:
        with draft_transport_factory(config.imap) as draft_transport:
            draft_transport.send_message(mime_msg)
    else:
        with transport_factory(config.smtp) as smtp_transport:
            smtp_transport.send_message(mime_msg)
    return mime_msg


def create_followup_campaign(
    *,
    db: MailDatabase,
    config: AppConfig,
    source_campaign_id: str,
    body: str,
    html_body: str | None = None,
    after_days: float = 7.0,
    followup_campaign_id: str | None = None,
    draft_mode: bool = True,
    dry_run: bool = False,
    batch_size: int = 25,
    batch_delay_seconds: float = 0.0,
    per_email_delay_seconds: float = 0.0,
    jitter: tuple[float, float] | None = None,
    max_failure_rate: float = 0.25,
    extra_attachments: Sequence[Path | str] = (),
    now: datetime | None = None,
    transport_factory: TransportFactory = SmtpTransport,
    draft_transport_factory: DraftTransportFactory = ImapDraftTransport,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    on_progress: ProgressCallback | None = None,
) -> tuple[str, list[DeliveryRecord], SendSummary | None]:
    """Generate follow-up drafts (or sends) for eligible prior sent deliveries of a campaign."""
    source_camp = db.get_campaign(source_campaign_id)
    if source_camp is None:
        raise CampaignSendError(f"Campaign not found: {source_campaign_id}")
    _validate_jitter(jitter)

    candidates = db.get_followup_candidates(
        source_campaign_id, after_days=after_days, now=now
    )
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    target_id = followup_campaign_id or f"{source_campaign_id}-followup-{stamp}"

    if not candidates:
        return target_id, [], None

    recipients: list[Recipient] = []
    for rec in candidates:
        orig_subj = (rec.subject or source_camp.subject_template or "").strip()
        if orig_subj:
            fu_subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
        else:
            fu_subject = "Follow-up"
        recipients.append(
            Recipient(
                email=rec.email,
                name=rec.name,
                consent_source=rec.consent_source,
                opted_in_at=rec.opted_in_at,
                subject=fu_subject,
                body=body,
                html_body=html_body,
                cc=rec.cc,
                bcc=rec.bcc,
                attachments=rec.attachments,
                attributes=dict(rec.attributes),
            )
        )

    if dry_run:
        summary = SendSummary(
            campaign_id=target_id,
            total_pending=len(recipients),
            attempted=0,
            sent=0,
            failed=0,
            suppressed_skipped=0,
            paused_by_circuit_breaker=False,
            dry_run=True,
            draft_mode=draft_mode,
        )
        return target_id, candidates, summary

    db.create_campaign(
        campaign_id=target_id,
        name=f"Follow-up: {source_camp.name}",
        subject_template="",
        transactional=True,
        attachments=tuple(str(p) for p in extra_attachments),
        followup_of=source_campaign_id,
    )
    db.add_recipients(target_id, recipients)
    summary = run_campaign_send(
        db=db,
        config=config,
        campaign_id=target_id,
        batch_size=batch_size,
        batch_delay_seconds=batch_delay_seconds,
        per_email_delay_seconds=per_email_delay_seconds,
        jitter=jitter,
        max_failure_rate=max_failure_rate,
        dry_run=False,
        draft_mode=draft_mode,
        transport_factory=transport_factory,
        draft_transport_factory=draft_transport_factory,
        sleep_fn=sleep_fn,
        rng=rng,
        on_progress=on_progress,
    )
    return target_id, candidates, summary
