"""Tests for IMAP Drafts folder discovery and draft appending."""

from __future__ import annotations

from email.message import EmailMessage
from unittest.mock import MagicMock

from mail_automation.imap_client import ImapDraftTransport, parse_drafts_mailbox
from mail_automation.models import ImapConfig


def test_parse_drafts_mailbox_uses_special_use_flag() -> None:
    entries = [
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"',
        b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
    ]
    assert parse_drafts_mailbox(entries, host="imap.gmail.com") == "[Gmail]/Drafts"


def test_imap_draft_transport_appends_crlf_draft(monkeypatch) -> None:
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )
    fake_client.append.return_value = ("OK", [b"[APPENDUID 1 42]"])

    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    msg = EmailMessage()
    msg["From"] = "p@example.com"
    msg["To"] = "hr@example.com"
    msg["Subject"] = "Application"
    msg.set_content("Hello team")

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="p@example.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        transport.send_message(msg)

    fake_client.login.assert_called_once_with("p@example.com", "pw")
    assert fake_client.append.call_count == 1
    mailbox, flags, _date, payload = fake_client.append.call_args[0]
    assert mailbox == '"[Gmail]/Drafts"'
    assert flags == "(\\Draft)"
    assert b"\r\n" in payload
