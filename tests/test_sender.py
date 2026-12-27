"""Tests for batch sending, retries, circuit breaker, dry-run, and test-send."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from pyoutbox.db import MailDatabase
from pyoutbox.models import (
    AppConfig,
    ImapConfig,
    Recipient,
    SenderIdentity,
    SmtpConfig,
)
from pyoutbox.sender import run_campaign_send, send_test_email
from pyoutbox.smtp_client import SmtpDeliveryError


class FakeTransport:
    """In-memory mock MailTransport recording sent messages and simulating errors."""

    sessions_opened = 0
    sent_messages: list[EmailMessage] = []

    def __init__(
        self,
        smtp_config: SmtpConfig,
        *,
        fail_map: dict[str, list[SmtpDeliveryError]] | None = None,
    ) -> None:
        self.smtp_config = smtp_config
        self.fail_map = fail_map or {}

    def __enter__(self) -> "FakeTransport":
        type(self).sessions_opened += 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        return None

    def send_message(self, message: EmailMessage) -> None:
        to_addr = str(message["To"])
        for target, queue in self.fail_map.items():
            if target in to_addr and queue:
                raise queue.pop(0)
        type(self).sent_messages.append(message)


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        smtp=SmtpConfig(host="smtp.example.com", port=587, username="u", password="p"),
        imap=ImapConfig(host="imap.example.com", port=993, username="u", password="p"),
        sender=SenderIdentity(
            from_name="Sender",
            from_email="news@example.com",
            reply_to="reply@example.com",
            unsubscribe_url="https://example.com/unsub?e={{email}}",
            unsubscribe_email="unsub@example.com",
        ),
        db_path=tmp_path / "mail.db",
    )


def _setup_campaign(tmp_path: Path, count: int) -> tuple[MailDatabase, AppConfig]:
    cfg = _config(tmp_path)
    tpl = tmp_path / "body.txt"
    tpl.write_text("Hi {{ name or email }},\nUnsubscribe: {{ unsubscribe_url }}", encoding="utf-8")

    db = MailDatabase(cfg.db_path)
    db.init_schema()
    db.create_campaign(
        campaign_id="c1",
        name="Test Campaign",
        subject_template="Update for {{ email }}",
        text_template_path=str(tpl),
    )
    db.add_recipients(
        "c1",
        [Recipient(email=f"u{i}@example.com", name=f"User {i}") for i in range(count)],
    )
    return db, cfg


def test_batch_send_reuses_connection_skips_suppressed_and_resumes(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []

    db, cfg = _setup_campaign(tmp_path, 5)
    db.add_suppression("u2@example.com", "unsubscribed")

    fail_map = {
        "u1@example.com": [SmtpDeliveryError("421 try again", transient=True)],
    }

    summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        batch_size=2,
        batch_delay_seconds=0.1,
        max_retries=1,
        transport_factory=lambda s: FakeTransport(s, fail_map=fail_map),
        sleep_fn=lambda _: None,
    )

    assert summary.total_pending == 5
    assert summary.suppressed_skipped == 1
    assert summary.sent == 4
    assert summary.failed == 0
    assert FakeTransport.sessions_opened == 3  # 5 items in batch_size=2 -> 3 batches
    assert len(FakeTransport.sent_messages) == 4

    # Re-running does not double-send already delivered recipients
    resumed = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        transport_factory=lambda s: FakeTransport(s),
        sleep_fn=lambda _: None,
    )
    assert resumed.total_pending == 0
    assert len(FakeTransport.sent_messages) == 4


def test_circuit_breaker_pauses_on_high_failure_rate(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []

    db, cfg = _setup_campaign(tmp_path, 6)
    fail_map = {
        f"u{i}@example.com": [SmtpDeliveryError("550 bounced", transient=False)]
        for i in range(6)
    }

    summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        batch_size=10,
        max_failure_rate=0.25,
        min_sample_for_breaker=3,
        transport_factory=lambda s: FakeTransport(s, fail_map=fail_map),
        sleep_fn=lambda _: None,
    )

    assert summary.paused_by_circuit_breaker is True
    assert summary.attempted == 3
    assert summary.failed == 3
    camp = db.get_campaign("c1")
    assert camp is not None and camp.status == "paused"
    stats = db.get_campaign_stats("c1")
    assert stats["pending"] == 3


def test_dry_run_does_not_open_smtp_or_mutate_db(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []
    db, cfg = _setup_campaign(tmp_path, 3)

    summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        dry_run=True,
        transport_factory=lambda s: FakeTransport(s),
    )
    assert summary.dry_run is True
    assert summary.sent == 3
    assert FakeTransport.sessions_opened == 0
    assert db.get_campaign_stats("c1")["pending"] == 3


def test_send_test_email_adds_prefix_and_unsubscribe_headers(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []
    cfg = _config(tmp_path)
    tpl = tmp_path / "msg.txt"
    tpl.write_text("Hello! Unsubscribe: {{ unsubscribe_url }}", encoding="utf-8")

    send_test_email(
        config=cfg,
        to_email="qa@example.com",
        subject_template="Monthly News",
        html_template_path=None,
        text_template_path=tpl,
        transport_factory=lambda s: FakeTransport(s),
    )

    assert len(FakeTransport.sent_messages) == 1
    msg = FakeTransport.sent_messages[0]
    assert msg["Subject"] == "[TEST] Monthly News"
    assert "mailto:unsub@example.com" in msg["List-Unsubscribe"]
    assert "https://example.com/unsub?e=qa@example.com" in msg["List-Unsubscribe"]
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_send_per_row_subject_body_and_attachments(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []

    cfg = _config(tmp_path)
    global_att = tmp_path / "terms.txt"
    global_att.write_text("Terms and conditions", encoding="utf-8")
    row_att = tmp_path / "receipt.pdf"
    row_att.write_bytes(b"%PDF-1.4 receipt")

    db = MailDatabase(cfg.db_path)
    db.init_schema()
    db.create_campaign(
        campaign_id="direct-1",
        name="Direct CSV",
        transactional=True,
        attachments=(str(global_att),),
    )
    db.add_recipients(
        "direct-1",
        [
            Recipient(
                email="buyer@example.com",
                subject="Your Receipt",
                body="Thank you for your purchase.",
                attachments=(str(row_att),),
            )
        ],
    )

    summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="direct-1",
        transport_factory=lambda s: FakeTransport(s),
        sleep_fn=lambda _: None,
    )
    assert summary.sent == 1
    assert len(FakeTransport.sent_messages) == 1
    msg = FakeTransport.sent_messages[0]
    assert msg["Subject"] == "Your Receipt"
    attached = [(part.get_filename(), part.get_payload(decode=True)) for part in msg.iter_attachments()]
    assert attached == [
        ("terms.txt", b"Terms and conditions"),
        ("receipt.pdf", b"%PDF-1.4 receipt"),
    ]


def test_build_mime_message_multi_to_header() -> None:
    from pyoutbox.smtp_client import build_mime_message
    from pyoutbox.templates import RenderedMessage

    msg = build_mime_message(
        sender=SenderIdentity(from_name="Pratik", from_email="p@example.com"),
        recipient=Recipient(email="rishab@rezifi.com, support@rezifi.com"),
        rendered=RenderedMessage(
            subject="Application",
            text_body="Hello",
            html_body=None,
            unsubscribe_url=None,
            unsubscribe_email=None,
        ),
    )
    assert msg["To"] == "rishab@rezifi.com, support@rezifi.com"


def test_run_campaign_draft_mode_marks_deliveries_drafted(tmp_path: Path) -> None:
    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []

    db, cfg = _setup_campaign(tmp_path, 2)
    summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        draft_mode=True,
        draft_transport_factory=lambda imap_cfg: FakeTransport(cfg.smtp),
        sleep_fn=lambda _: None,
    )

    assert summary.draft_mode is True
    assert summary.sent == 2
    assert db.get_campaign_stats("c1")["drafted"] == 2
    assert db.get_campaign_stats("c1")["sent"] == 0
    assert len(FakeTransport.sent_messages) == 2

    deleted_batches = []

    class CleanupImapTransport(FakeTransport):
        def delete_matching_drafts(self, targets):
            deleted_batches.append(list(targets))
            return len(targets)

    sent_summary = run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        drafted_only=True,
        cleanup_server_drafts=True,
        transport_factory=lambda smtp_cfg: FakeTransport(smtp_cfg),
        draft_transport_factory=lambda imap_cfg: CleanupImapTransport(cfg.smtp),
        sleep_fn=lambda _: None,
    )
    assert sent_summary.sent == 2
    assert db.get_campaign_stats("c1")["drafted"] == 0
    assert db.get_campaign_stats("c1")["sent"] == 2
    assert len(deleted_batches) == 1
    assert len(deleted_batches[0]) == 2
    assert deleted_batches[0][0][0] is not None


def test_attachment_cache_reads_file_once(tmp_path: Path, monkeypatch) -> None:
    from pyoutbox.smtp_client import build_mime_message
    from pyoutbox.templates import RenderedMessage

    att = tmp_path / "resume.pdf"
    att.write_bytes(b"%PDF-1.4 cached")
    read_calls = 0
    orig_read_bytes = Path.read_bytes

    def counting_read_bytes(self: Path) -> bytes:
        nonlocal read_calls
        if self == att:
            read_calls += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)

    cache: dict[str, tuple[str, str, str, bytes]] = {}
    rendered = RenderedMessage("Subj", "Body", None, None, None)
    sender = SenderIdentity("S", "s@example.com")
    for i in range(3):
        build_mime_message(
            sender=sender,
            recipient=Recipient(email=f"u{i}@example.com"),
            rendered=rendered,
            attachments=[att],
            attachment_cache=cache,
        )

    assert read_calls == 1


def test_build_mime_with_cc_bcc_and_inline_image(tmp_path: Path) -> None:
    from pyoutbox.smtp_client import build_mime_message
    from pyoutbox.templates import RenderedMessage

    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\n")

    msg = build_mime_message(
        sender=SenderIdentity("Pratik", "p@example.com"),
        recipient=Recipient(
            email="to@example.com",
            cc="cc@example.com",
            bcc="bcc@example.com",
        ),
        rendered=RenderedMessage(
            subject="Rich Mail",
            text_body="Hello",
            html_body='<p>Hello <img src="cid:logo.png"></p>',
            unsubscribe_url=None,
            unsubscribe_email=None,
        ),
        inline_images=[logo],
    )
    assert msg["Cc"] == "cc@example.com"
    assert msg["Bcc"] == "bcc@example.com"
    related_parts = [p for p in msg.walk() if p.get_content_disposition() == "inline"]
    assert len(related_parts) == 1
    assert related_parts[0]["Content-ID"] == "<logo.png>"


def test_send_quick_email_and_server_drafts(tmp_path: Path) -> None:
    from pyoutbox.sender import send_quick_email, send_server_drafts

    FakeTransport.sessions_opened = 0
    FakeTransport.sent_messages = []
    cfg = _config(tmp_path)
    att = tmp_path / "doc.txt"
    att.write_text("attachment", encoding="utf-8")

    msg = send_quick_email(
        config=cfg,
        to_email="a@example.com, b@example.com",
        cc="c@example.com",
        subject="Quick Note",
        body="Hello!",
        attachments=[att],
        transport_factory=lambda s: FakeTransport(s),
    )
    assert msg["To"] == "a@example.com, b@example.com"
    assert msg["Cc"] == "c@example.com"
    assert len(FakeTransport.sent_messages) == 1

    raw_draft = msg.as_bytes()
    deleted_uids: list[str] = []

    class FakeServerDraftsImap(FakeTransport):
        def fetch_raw_drafts(self, uids=None):
            return [("55", raw_draft)]

        def delete_drafts_by_uid(self, uids):
            deleted_uids.extend(uids)
            return len(uids)

    FakeTransport.sent_messages = []
    sent_cnt, err_cnt, errs = send_server_drafts(
        config=cfg,
        uids=["55"],
        transport_factory=lambda s: FakeTransport(s),
        draft_transport_factory=lambda i: FakeServerDraftsImap(cfg.smtp),
        sleep_fn=lambda _: None,
    )
    assert sent_cnt == 1
    assert err_cnt == 0
    assert errs == []
    assert deleted_uids == ["55"]
    assert len(FakeTransport.sent_messages) == 1


def test_reply_to_message_threading_reply_all_and_draft_mode(tmp_path: Path) -> None:
    from pyoutbox.imap_client import FullMailMessage
    from pyoutbox.sender import reply_to_message

    FakeTransport.sent_messages = []
    cfg = _config(tmp_path)
    original = FullMailMessage(
        uid="77",
        message_id="<orig-77@example.com>",
        references="<root-1@example.com>",
        from_addr="Partner <partner@example.com>",
        to="news@example.com, other@example.com",
        cc="lead@example.com, PARTNER@example.com",
        reply_to="",
        subject="Partnership Proposal",
        date="Sat, 12 Dec 2026 11:00:00 +0000",
        text_body="Would Tuesday work for a call?",
        html_body=None,
        attachments=(),
        is_read=False,
    )

    drafted_messages: list[EmailMessage] = []

    class FakeReplyImap(FakeTransport):
        def read_message(self, uid: str, *, folder: str = "INBOX", mark_read: bool = False):
            assert uid == "77"
            assert folder == "INBOX"
            return original

        def send_message(self, message: EmailMessage) -> None:
            drafted_messages.append(message)

    # Reply-all over SMTP: sets Re: subject, In-Reply-To/References, deduplicated Cc excluding self/primary.
    sent_reply = reply_to_message(
        config=cfg,
        uid="77",
        body="Tuesday at 3pm works great.",
        reply_all=True,
        include_quote=True,
        draft_mode=False,
        transport_factory=lambda s: FakeTransport(s),
        draft_transport_factory=lambda i: FakeReplyImap(cfg.smtp),
    )
    assert sent_reply["To"] == "partner@example.com"
    cc_addrs = [addr.strip().lower() for addr in (sent_reply.get("Cc") or "").split(",") if addr.strip()]
    assert "other@example.com" in cc_addrs
    assert "lead@example.com" in cc_addrs
    assert "news@example.com" not in cc_addrs
    assert "partner@example.com" not in cc_addrs
    assert sent_reply["Subject"] == "Re: Partnership Proposal"
    assert sent_reply["In-Reply-To"] == "<orig-77@example.com>"
    assert sent_reply["References"] == "<root-1@example.com> <orig-77@example.com>"
    body_text = sent_reply.get_body(preferencelist=("plain",)).get_content()
    assert "Tuesday at 3pm works great." in body_text
    assert "> Would Tuesday work for a call?" in body_text
    assert len(FakeTransport.sent_messages) == 1

    # Draft mode saves via IMAP instead of sending over SMTP.
    draft_reply = reply_to_message(
        config=cfg,
        uid="77",
        body="Following up in draft.",
        include_quote=False,
        draft_mode=True,
        transport_factory=lambda s: FakeTransport(s),
        draft_transport_factory=lambda i: FakeReplyImap(cfg.smtp),
    )
    assert draft_reply["Subject"] == "Re: Partnership Proposal"
    assert len(drafted_messages) == 1
    assert len(FakeTransport.sent_messages) == 1


def test_jitter_parsing_and_randomized_delays(tmp_path: Path) -> None:
    import random

    import pytest

    from pyoutbox.sender import parse_jitter, send_server_drafts

    assert parse_jitter(None) is None
    assert parse_jitter("  ") is None
    assert parse_jitter("0.5-2.0") == (0.5, 2.0)
    assert parse_jitter("1-3") == (1.0, 3.0)

    for bad in ("1.5", "3-1", "-1-2", "a-b"):
        with pytest.raises(ValueError):
            parse_jitter(bad)

    db, cfg = _setup_campaign(tmp_path, 3)
    sleeps: list[float] = []
    FakeTransport.sent_messages = []

    run_campaign_send(
        db=db,
        config=cfg,
        campaign_id="c1",
        batch_size=10,
        batch_delay_seconds=0.0,
        per_email_delay_seconds=0.0,
        jitter=(0.5, 1.5),
        transport_factory=lambda s: FakeTransport(s),
        sleep_fn=sleeps.append,
        rng=random.Random(42),
    )
    assert len(sleeps) == 2
    assert all(0.5 <= s <= 1.5 for s in sleeps)

    msg = EmailMessage()
    msg["From"] = "news@example.com"
    msg["To"] = "a@example.com"
    msg["Subject"] = "Draft"
    msg.set_content("Hi")
    raw = msg.as_bytes()

    class FakeDraftImap(FakeTransport):
        def fetch_raw_drafts(self, uids=None):
            return [("1", raw), ("2", raw)]

        def delete_drafts_by_uid(self, uids):
            return len(uids)

    draft_sleeps: list[float] = []
    sent_cnt, err_cnt, _ = send_server_drafts(
        config=cfg,
        uids=None,
        jitter=(0.2, 0.8),
        transport_factory=lambda s: FakeTransport(s),
        draft_transport_factory=lambda i: FakeDraftImap(cfg.smtp),
        sleep_fn=draft_sleeps.append,
        rng=random.Random(7),
    )
    assert sent_cnt == 2 and err_cnt == 0
    assert len(draft_sleeps) == 1
    assert 0.2 <= draft_sleeps[0] <= 0.8


def test_create_followup_campaign_drafts_and_deduplicates(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    from pyoutbox.sender import create_followup_campaign

    cfg = _config(tmp_path)
    db = MailDatabase(cfg.db_path)
    db.init_schema()
    db.create_campaign(campaign_id="wave1", name="Wave 1", subject_template="Intro", transactional=True)
    db.add_recipients(
        "wave1",
        [
            Recipient(email="a@example.com", name="Alice", subject="Hello Alice"),
            Recipient(email="b@example.com", name="Bob", subject="Re: Existing Thread"),
        ],
    )
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=9)).isoformat()
    for rec in db.get_deliveries_to_send("wave1"):
        db.mark_delivery_sent(rec.id)
    with db._connect() as conn:
        conn.execute("UPDATE deliveries SET sent_at = ?", (old_ts,))

    drafted: list[EmailMessage] = []

    class FakeDraftImap(FakeTransport):
        def send_message(self, message: EmailMessage) -> None:
            drafted.append(message)

    # Dry-run does not create a campaign or send drafts
    _, dry_cands, dry_sum = create_followup_campaign(
        db=db,
        config=cfg,
        source_campaign_id="wave1",
        body="Just checking in, {{ name }}!",
        after_days=7,
        dry_run=True,
        now=now,
        draft_transport_factory=lambda i: FakeDraftImap(cfg.smtp),
    )
    assert len(dry_cands) == 2
    assert dry_sum is not None and dry_sum.dry_run is True
    assert drafted == []
    assert len(db.list_campaigns()) == 1

    # Draft creation threads subjects properly without double "Re:"
    fu_id, cands, summary = create_followup_campaign(
        db=db,
        config=cfg,
        source_campaign_id="wave1",
        body="Just checking in, {{ name }}!",
        after_days=7,
        draft_mode=True,
        now=now,
        draft_transport_factory=lambda i: FakeDraftImap(cfg.smtp),
    )
    assert len(cands) == 2
    assert summary is not None and summary.sent == 2 and summary.draft_mode is True
    assert [str(m["Subject"]) for m in drafted] == ["Re: Hello Alice", "Re: Existing Thread"]
    assert fu_id.startswith("wave1-followup-")

    # Second run skips already-followed-up recipients
    _, second_cands, second_sum = create_followup_campaign(
        db=db,
        config=cfg,
        source_campaign_id="wave1",
        body="Second ping",
        after_days=7,
        now=now,
        draft_transport_factory=lambda i: FakeDraftImap(cfg.smtp),
    )
    assert second_cands == []
    assert second_sum is None
