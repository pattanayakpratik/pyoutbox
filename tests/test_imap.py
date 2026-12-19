"""Tests for IMAP Drafts folder discovery and draft appending."""

from __future__ import annotations

from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock

from pyoutbox.imap_client import (
    ImapDraftTransport,
    parse_drafts_mailbox,
    parse_list_folders,
)
from pyoutbox.models import ImapConfig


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


def test_imap_list_fetch_and_delete_server_drafts_by_uid(monkeypatch) -> None:
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )
    fake_client.select.return_value = ("OK", [b"2"])

    raw_msg = (
        b"From: me@gmail.com\r\n"
        b"To: hr@company.com\r\n"
        b"Subject: Manual Draft\r\n"
        b"Message-ID: <manual-1@gmail.com>\r\n"
        b"Date: Sat, 12 Dec 2026 22:00:00 +0530\r\n\r\n"
        b"Written in Gmail web UI.\r\n"
    )

    def fake_uid(cmd, *args):
        if cmd == "search":
            return ("OK", [b"101 102"])
        if cmd == "fetch" and "HEADER.FIELDS" in args[1]:
            return (
                "OK",
                [
                    (b"1 (UID 101 BODY[HEADER.FIELDS (MESSAGE-ID TO CC SUBJECT DATE)] {120}", raw_msg),
                    b")",
                ],
            )
        if cmd == "fetch" and args[1] == "(BODY.PEEK[])":
            return ("OK", [(b"1 (UID 101 BODY[] {150}", raw_msg), b")"])
        if cmd == "store":
            return ("OK", [b""])
        return ("NO", [])

    fake_client.uid.side_effect = fake_uid
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="me@gmail.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        listed = transport.list_server_drafts()
        assert len(listed) == 1
        assert listed[0].uid == "101"
        assert listed[0].subject == "Manual Draft"

        fetched = transport.fetch_raw_drafts(["101"])
        assert fetched == [("101", raw_msg)]

        deleted = transport.delete_drafts_by_uid(["101"])
        assert deleted == 1
        fake_client.expunge.assert_called_once()


def test_imap_inbox_folders_list_and_non_ascii_fallback(monkeypatch) -> None:
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
        ],
    )
    fake_client.select.return_value = ("OK", [b"2"])

    raw_ascii = (
        b"From: alice@example.com\r\n"
        b"To: me@gmail.com\r\n"
        b"Subject: Quarterly Sync\r\n"
        b"Message-ID: <m-1@example.com>\r\n"
        b"Date: Sat, 12 Dec 2026 10:00:00 +0530\r\n\r\n"
        b"Hello\r\n"
    )
    utf_msg = EmailMessage()
    utf_msg["From"] = "claire@example.com"
    utf_msg["To"] = "me@gmail.com"
    utf_msg["Subject"] = "Café Schedule"
    utf_msg["Message-ID"] = "<m-2@example.com>"
    utf_msg.set_content("See you soon.")
    raw_utf = utf_msg.as_bytes()

    search_calls: list[tuple[object, ...]] = []

    def fake_uid(cmd, *args):
        if cmd == "search":
            search_calls.append(args)
            return ("OK", [b"11 12"])
        if cmd == "fetch" and "HEADER.FIELDS" in args[1]:
            return (
                "OK",
                [
                    (b"1 (UID 11 FLAGS () BODY[HEADER.FIELDS (...)] {100}", raw_ascii),
                    b")",
                    (b"2 (UID 12 FLAGS (\\Seen) BODY[HEADER.FIELDS (...)] {100}", raw_utf),
                    b")",
                ],
            )
        return ("NO", [])

    fake_client.uid.side_effect = fake_uid
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="me@gmail.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        folders = transport.list_folders()
        assert [f.name for f in folders] == ["INBOX", "[Gmail]/Sent Mail"]
        assert folders[1].flags == ("\\HasNoChildren", "\\Sent")

        msgs = transport.list_messages(
            folder="INBOX", unread_only=True, from_filter="alice", limit=10
        )
        assert search_calls[-1] == (None, "UNSEEN", "FROM", '"alice"')
        assert len(msgs) == 2
        assert msgs[0].uid == "12"
        assert msgs[0].is_read is True
        assert msgs[1].uid == "11"
        assert msgs[1].is_read is False

        # Non-ASCII filter falls back to ALL + Python-side matching without raising UnicodeEncodeError.
        filtered = transport.list_messages(folder="INBOX", subject_filter="Café")
        assert search_calls[-1] == (None, "ALL")
        assert [m.uid for m in filtered] == ["12"]


def test_imap_read_message_html_fallback_peek_mark_and_save_attachments(
    monkeypatch, tmp_path: Path
) -> None:
    msg = EmailMessage()
    msg["From"] = "sender@example.com"
    msg["To"] = "me@gmail.com"
    msg["Cc"] = "team@example.com"
    msg["Subject"] = "Project Report"
    msg["Message-ID"] = "<report-1@example.com>"
    msg.add_alternative("<html><body><p>Hello&nbsp;World</p><br>Done</body></html>", subtype="html")
    msg.add_attachment(
        b"pdf-bytes-1",
        maintype="application",
        subtype="pdf",
        filename="../../evil/report.pdf",
    )
    msg.add_attachment(
        b"pdf-bytes-2",
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
    )
    raw_bytes = msg.as_bytes()

    store_calls: list[tuple[object, ...]] = []
    select_calls: list[tuple[str, bool]] = []

    fake_client = MagicMock()
    fake_client.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'])

    def fake_select(mailbox, readonly=False):
        select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def fake_uid(cmd, *args):
        if cmd == "fetch" and args[1] == "(FLAGS BODY.PEEK[])":
            return ("OK", [(b"1 (UID 42 FLAGS () BODY[] {500}", raw_bytes), b")"])
        if cmd == "store":
            store_calls.append(args)
            return ("OK", [b""])
        return ("NO", [])

    fake_client.select.side_effect = fake_select
    fake_client.uid.side_effect = fake_uid
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="me@gmail.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        # Default read uses readonly=True and BODY.PEEK[], preserving unread status.
        peeked = transport.read_message("42", folder="INBOX", mark_read=False)
        assert peeked.uid == "42"
        assert peeked.is_read is False
        assert "Hello" in peeked.text_body and "World" in peeked.text_body
        assert peeked.html_body is not None
        assert len(peeked.attachments) == 2
        assert peeked.attachments[0].filename == "report.pdf"
        assert select_calls[-1][1] is True
        assert store_calls == []

        # mark_read=True selects writable folder and sets \Seen flag.
        marked = transport.read_message("42", folder="INBOX", mark_read=True)
        assert marked.is_read is True
        assert select_calls[-1][1] is False
        assert store_calls[-1] == ("42", "+FLAGS", "(\\Seen)")

        # Explicit unread toggle.
        assert transport.set_read_status("42", seen=False, folder="INBOX") is True
        assert store_calls[-1] == ("42", "-FLAGS", "(\\Seen)")

        # Saving attachments sanitizes traversal and resolves collisions.
        out_dir = tmp_path / "attachments"
        saved = transport.save_attachments(peeked, out_dir)
        assert len(saved) == 2
        assert saved[0].parent == out_dir
        assert saved[0].name == "report.pdf"
        assert saved[1].name == "report_1.pdf"
        assert saved[0].read_bytes() == b"pdf-bytes-1"
        assert saved[1].read_bytes() == b"pdf-bytes-2"


def test_imap_read_draft_uses_resolved_drafts_mailbox(monkeypatch) -> None:
    draft_msg = EmailMessage()
    draft_msg["From"] = "me@gmail.com"
    draft_msg["To"] = "partner@example.com"
    draft_msg["Cc"] = "team@example.com"
    draft_msg["Subject"] = "Draft Proposal"
    draft_msg.set_content("Draft body text.")
    draft_msg.add_attachment(
        b"deck-bytes",
        maintype="application",
        subtype="octet-stream",
        filename="proposal.bin",
    )
    raw_bytes = draft_msg.as_bytes()

    select_calls: list[tuple[str, bool]] = []
    fake_client = MagicMock()
    fake_client.list.return_value = (
        "OK",
        [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'],
    )

    def fake_select(mailbox, readonly=False):
        select_calls.append((mailbox, readonly))
        return ("OK", [b"1"])

    def fake_uid(cmd, *args):
        if cmd == "fetch" and args[1] == "(FLAGS BODY.PEEK[])":
            return ("OK", [(b"1 (UID 202 FLAGS () BODY[] {300}", raw_bytes), b")"])
        return ("NO", [])

    fake_client.select.side_effect = fake_select
    fake_client.uid.side_effect = fake_uid
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.gmail.com", port=993, username="me@gmail.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        draft = transport.read_draft("202")
        assert draft.uid == "202"
        assert draft.to == "partner@example.com"
        assert draft.cc == "team@example.com"
        assert draft.subject == "Draft Proposal"
        assert "Draft body text." in draft.text_body
        assert len(draft.attachments) == 1
        assert draft.attachments[0].filename == "proposal.bin"
        assert select_calls[-1] == ('"[Gmail]/Drafts"', True)
