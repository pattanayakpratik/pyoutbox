"""Tests for single-mail parsing across .txt, .md, .html, .json, and .eml."""

from __future__ import annotations

import json
from email.message import EmailMessage
from pathlib import Path

import pytest

from mail_automation.single_mail import SingleMailParseError, load_single_mail_file


def test_parse_txt_with_headers_and_body_only(tmp_path: Path) -> None:
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4")

    txt_hdr = tmp_path / "mail.txt"
    txt_hdr.write_text(
        "To: hr@acme.com, lead@acme.com\n"
        "Cc: cc@acme.com\n"
        "Subject: Python Engineer Application\n"
        f"Resume: {resume}\n\n"
        "Hi Team,\nPlease find my resume attached.\n",
        encoding="utf-8",
    )
    parsed = load_single_mail_file(txt_hdr)
    assert parsed.to == "hr@acme.com, lead@acme.com"
    assert parsed.cc == "cc@acme.com"
    assert parsed.subject == "Python Engineer Application"
    assert parsed.attachments == (str(resume),)
    assert parsed.body == "Hi Team,\nPlease find my resume attached."

    plain_only = tmp_path / "plain.txt"
    plain_only.write_text("Hi John,\nJust plain body text.", encoding="utf-8")
    parsed_plain = load_single_mail_file(plain_only)
    assert parsed_plain.to is None
    assert parsed_plain.subject is None
    assert parsed_plain.body == "Hi John,\nJust plain body text."


def test_parse_markdown_frontmatter_and_html_file(tmp_path: Path) -> None:
    md_file = tmp_path / "note.md"
    md_file.write_text(
        "---\n"
        "To: dev@example.com\n"
        "Subject: Markdown Update\n"
        "---\n"
        "Hello **Team**, check [Portfolio](https://example.com).\n",
        encoding="utf-8",
    )
    parsed_md = load_single_mail_file(md_file)
    assert parsed_md.to == "dev@example.com"
    assert parsed_md.subject == "Markdown Update"
    assert parsed_md.html_body is not None
    assert "<strong>Team</strong>" in parsed_md.html_body
    assert '<a href="https://example.com">Portfolio</a>' in parsed_md.html_body

    html_file = tmp_path / "invite.html"
    html_file.write_text(
        "<html><head><title>HTML Title Subject</title></head><body><p>Hi</p></body></html>",
        encoding="utf-8",
    )
    parsed_html = load_single_mail_file(html_file)
    assert parsed_html.subject == "HTML Title Subject"
    assert parsed_html.html_body is not None


def test_parse_json_and_eml_files(tmp_path: Path) -> None:
    json_file = tmp_path / "mail.json"
    json_file.write_text(
        json.dumps(
            {
                "to": ["a@example.com", "b@example.com"],
                "bcc": "audit@example.com",
                "subject": "JSON Mail",
                "body": "Hello from JSON",
            }
        ),
        encoding="utf-8",
    )
    parsed_json = load_single_mail_file(json_file)
    assert parsed_json.to == "a@example.com, b@example.com"
    assert parsed_json.bcc == "audit@example.com"
    assert parsed_json.subject == "JSON Mail"
    assert parsed_json.body == "Hello from JSON"

    eml = EmailMessage()
    eml["To"] = "eml@example.com"
    eml["Subject"] = "EML Draft"
    eml.set_content("EML body")
    eml_file = tmp_path / "draft.eml"
    eml_file.write_bytes(eml.as_bytes())

    parsed_eml = load_single_mail_file(eml_file)
    assert parsed_eml.to == "eml@example.com"
    assert parsed_eml.subject == "EML Draft"
    assert parsed_eml.raw_eml_message is not None


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(SingleMailParseError):
        load_single_mail_file(tmp_path / "nope.txt")
