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


def test_imap_delete_matching_drafts_handles_utf8_subject(monkeypatch) -> None:
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )
    fake_client.select.return_value = ("OK", [b"2"])

    hdr1 = (
        b"Message-ID: <id-1@gmail.com>\r\n"
        b"To: a@example.com\r\n"
        b"Subject: =?utf-8?b?QXBwbGljYXRpb24g4oCTIFJvbGU=?=\r\n\r\n"
    )
    hdr2 = (
        b"Message-ID: <id-2@gmail.com>\r\n"
        b"To: keep@example.com\r\n"
        b"Subject: Keep Me\r\n\r\n"
    )
    fake_client.fetch.return_value = (
        "OK",
        [(b"1 (BODY[HEADER.FIELDS (MESSAGE-ID SUBJECT TO)] {80}", hdr1), b")",
         (b"2 (BODY[HEADER.FIELDS (MESSAGE-ID SUBJECT TO)] {60}", hdr2), b")"],
    )

    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="p@example.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        deleted = transport.delete_matching_drafts(
            [
                (None, "a@example.com", "Application \u2013 Role"),
                ("<id-2@gmail.com>", "keep@example.com", "Keep Me"),
            ]
        )

    assert deleted == 2
    fake_client.store.assert_called_once_with("1,2", "+FLAGS", "(\\Deleted)")
    fake_client.expunge.assert_called_once()


def test_imap_delete_matching_drafts_handles_folded_rfc2047_subject(monkeypatch) -> None:
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )
    fake_client.select.return_value = ("OK", [b"1"])

    folded_hdr = (
        b"To: sheetal.k@inspironlabs.com\r\n"
        b"Subject: Application for Python & Generative AI Engineer =?utf-8?b?KDDigJMy?=\r\n"
        b" Years) =?utf-8?b?4oCT?= Pratik Pattanayak\r\n"
        b"Message-ID: <folded@gmail.com>\r\n\r\n"
    )
    fake_client.fetch.return_value = (
        "OK",
        [(b"1 (BODY[HEADER.FIELDS (MESSAGE-ID SUBJECT TO)] {180}", folded_hdr), b")"],
    )

    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="p@example.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        deleted = transport.delete_matching_drafts(
            [
                (
                    None,
                    "sheetal.k@inspironlabs.com",
                    "Application for Python & Generative AI Engineer (0\u20132 Years) \u2013 Pratik Pattanayak",
                )
            ]
        )

    assert deleted == 1
    fake_client.store.assert_called_once_with("1", "+FLAGS", "(\\Deleted)")
    fake_client.expunge.assert_called_once()
