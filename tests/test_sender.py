"""Tests for batch sending, retries, circuit breaker, dry-run, and test-send."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path

from mail_automation.db import MailDatabase
from mail_automation.models import (
    AppConfig,
    ImapConfig,
    Recipient,
    SenderIdentity,
    SmtpConfig,
)
from mail_automation.sender import run_campaign_send, send_test_email
from mail_automation.smtp_client import SmtpDeliveryError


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
    from mail_automation.smtp_client import build_mime_message
    from mail_automation.templates import RenderedMessage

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
    from mail_automation.smtp_client import build_mime_message
    from mail_automation.templates import RenderedMessage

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
    from mail_automation.smtp_client import build_mime_message
    from mail_automation.templates import RenderedMessage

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
    from mail_automation.sender import send_quick_email, send_server_drafts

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
