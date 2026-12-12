"""Tests for recipient import, validation, deduplication, and export."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mail_automation.recipients import (
    RecipientImportError,
    export_recipients,
    is_valid_email,
    load_recipients,
)


def test_is_valid_email() -> None:
    assert is_valid_email("user@example.com")
    assert is_valid_email("first.last+tag@sub.example.co.uk")
    assert not is_valid_email("")
    assert not is_valid_email("not-an-email")
    assert not is_valid_email("user..name@example.com")
    assert not is_valid_email("user@localhost")


def test_load_csv_deduplicates_and_filters_suppressed(tmp_path: Path) -> None:
    csv_file = tmp_path / "list.csv"
    csv_file.write_text(
        "Email,Name,consent_source,opted_in_at,tier\n"
        "Alice@Example.com,Alice,signup_form,2026-01-01,pro\n"
        "alice@example.com,Alice Dup,signup_form,2026-01-01,pro\n"
        "bob@example.com,Bob,signup_form,2026-01-02,free\n"
        "bad-address,Bad,signup_form,2026-01-02,free\n",
        encoding="utf-8",
    )

    report = load_recipients(csv_file, suppressed_emails={"bob@example.com"})
    assert report.total_rows == 4
    assert len(report.valid) == 1
    assert report.valid[0].email == "alice@example.com"
    assert report.valid[0].attributes == {"tier": "pro"}
    assert report.duplicate_count == 1
    assert report.suppressed_count == 1
    assert len(report.invalid_rows) == 1
    assert report.invalid_rows[0]["reason"] == "invalid_email_syntax"


def test_load_json_with_consent_and_mx_checks(tmp_path: Path) -> None:
    json_file = tmp_path / "list.json"
    json_file.write_text(
        json.dumps(
            [
                {
                    "email": "ok@valid.org",
                    "name": "OK",
                    "consent_source": "web",
                },
                {
                    "email": "noconsent@valid.org",
                    "name": "Missing Consent",
                },
                {
                    "email": "nomx@dead.invalid",
                    "name": "No MX",
                    "consent_source": "web",
                },
            ]
        ),
        encoding="utf-8",
    )

    report = load_recipients(
        json_file,
        require_consent=True,
        check_mx=True,
        mx_checker=lambda domain: domain == "valid.org",
    )
    assert [r.email for r in report.valid] == ["ok@valid.org"]
    reasons = {item["email"]: item["reason"] for item in report.invalid_rows}
    assert reasons["noconsent@valid.org"] == "missing_opt_in_consent_metadata"
    assert reasons["nomx@dead.invalid"] == "no_mx_record"


def test_export_roundtrip_csv_and_json(tmp_path: Path) -> None:
    src = tmp_path / "src.csv"
    src.write_text("email,name,plan\na@example.com,Alice,pro\n", encoding="utf-8")
    report = load_recipients(src)

    out_csv = tmp_path / "clean.csv"
    out_json = tmp_path / "clean.json"
    assert export_recipients(report.valid, out_csv) == 1
    assert export_recipients(report.valid, out_json) == 1

    reloaded = load_recipients(out_json)
    assert len(reloaded.valid) == 1
    assert reloaded.valid[0].attributes == {"plan": "pro"}


def test_missing_email_column_raises(tmp_path: Path) -> None:
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("name,phone\nAlice,123\n", encoding="utf-8")
    with pytest.raises(RecipientImportError):
        load_recipients(bad_csv)


def test_load_csv_with_mail_id_subject_body_and_attachments(tmp_path: Path) -> None:
    att1 = tmp_path / "invoice.pdf"
    att1.write_bytes(b"%PDF-1.4 sample")
    att2 = tmp_path / "notes.txt"
    att2.write_text("hello", encoding="utf-8")

    csv_file = tmp_path / "direct.csv"
    csv_file.write_text(
        "mail id,Subject,body,attachment\n"
        f"alice@example.com,Invoice 1,Please see attached.,{att1};{att2}\n"
        "bob@example.com,Invoice 2,Missing file row,/does/not/exist.pdf\n",
        encoding="utf-8",
    )

    report = load_recipients(csv_file)
    assert len(report.valid) == 1
    assert report.valid[0].email == "alice@example.com"
    assert report.valid[0].subject == "Invoice 1"
    assert report.valid[0].body == "Please see attached."
    assert report.valid[0].attachments == (str(att1), str(att2))
    assert len(report.invalid_rows) == 1
    assert report.invalid_rows[0]["reason"].startswith("missing_attachment:")


def test_load_csv_supports_multi_recipient_cell(tmp_path: Path) -> None:
    csv_file = tmp_path / "multi.csv"
    csv_file.write_text(
        "mail id ,Subject,body\n"
        '"rishab@rezifi.com, support@rezifi.com",Gen AI Engineer,"Hi team"\n'
        '"bad@example.com, not-valid",Broken,"Hi"\n',
        encoding="utf-8",
    )

    report = load_recipients(csv_file, suppressed_emails={"support@rezifi.com"})
    assert len(report.valid) == 1
    assert report.valid[0].email == "rishab@rezifi.com"
    assert len(report.invalid_rows) == 1

    report_both = load_recipients(csv_file)
    assert report_both.valid[0].email == "rishab@rezifi.com, support@rezifi.com"


def test_load_csv_supports_cc_bcc_html_and_inline_images(tmp_path: Path) -> None:
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\n")
    csv_file = tmp_path / "rich.csv"
    csv_file.write_text(
        "email,subject,body,html_body,cc,bcc,inline\n"
        f'to@example.com,Hello,Plain,"<p>Hi <img src=""cid:logo.png""></p>","cc1@example.com, cc2@example.com",bcc@example.com,{logo}\n'
        "badcc@example.com,Hello,Plain,,not-valid,,\n",
        encoding="utf-8",
    )

    report = load_recipients(csv_file)
    assert len(report.valid) == 1
    row = report.valid[0]
    assert row.cc == "cc1@example.com, cc2@example.com"
    assert row.bcc == "bcc@example.com"
    assert row.html_body == '<p>Hi <img src="cid:logo.png"></p>'
    assert row.inline_images == (str(logo),)
    assert len(report.invalid_rows) == 1
    assert report.invalid_rows[0]["reason"] == "invalid_cc_syntax"
