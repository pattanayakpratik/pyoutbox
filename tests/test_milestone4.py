"""Tests for Milestone 4: doctor diagnostics, bounce sync, and XOAUTH2 helpers."""

from __future__ import annotations

import base64
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from pyoutbox.cli import app
from pyoutbox.db import MailDatabase
from pyoutbox.diagnostics import (
    CheckResult,
    extract_bounced_emails,
    run_doctor,
    sync_bounces_from_imap,
)
from pyoutbox.imap_client import ImapDraftTransport
from pyoutbox.models import AppConfig, ImapConfig, SenderIdentity, SmtpConfig
from pyoutbox.oauth import OAuthTokenError, format_xoauth2_string, run_google_oauth_flow
from pyoutbox.smtp_client import SmtpTransport

runner = CliRunner()


def _cfg(tmp_path: Path, *, oauth_token: str | None = None) -> AppConfig:
    return AppConfig(
        smtp=SmtpConfig(
            host="smtp.example.com",
            port=587,
            username="me@example.com",
            password="placeholder-value" if not oauth_token else "",
            oauth_token=oauth_token,
        ),
        imap=ImapConfig(
            host="imap.example.com",
            port=993,
            username="me@example.com",
            password="placeholder-value" if not oauth_token else "",
            oauth_token=oauth_token,
        ),
        sender=SenderIdentity(from_name="Tester", from_email="me@example.com"),
        db_path=tmp_path / "m4.db",
    )


def test_format_xoauth2_string_and_validation() -> None:
    raw = format_xoauth2_string("me@example.com", "synthetic-access-token")
    assert raw == b"user=me@example.com\x01auth=Bearer synthetic-access-token\x01\x01"

    for user, tok in (("", "tok"), ("me@example.com", ""), ("a\x01b", "tok"), ("a@b.com", "t\nk")):
        with pytest.raises(OAuthTokenError):
            format_xoauth2_string(user, tok)


def test_run_google_oauth_flow_missing_secrets_raises(tmp_path: Path) -> None:
    with pytest.raises(OAuthTokenError, match="not found"):
        run_google_oauth_flow(tmp_path / "missing_secret.json")


def test_smtp_and_imap_xoauth2_auth(monkeypatch, tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, oauth_token="synthetic-oauth-token")

    fake_smtp = MagicMock()
    fake_smtp.docmd.return_value = (235, b"2.7.0 Accepted")
    monkeypatch.setattr("smtplib.SMTP", lambda host, port, timeout: fake_smtp)

    with SmtpTransport(cfg.smtp):
        pass

    expected_b64 = base64.b64encode(
        format_xoauth2_string("me@example.com", "synthetic-oauth-token")
    ).decode("ascii")
    fake_smtp.docmd.assert_called_once_with("AUTH", f"XOAUTH2 {expected_b64}")
    fake_smtp.login.assert_not_called()

    fake_imap = MagicMock()
    fake_imap.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "[Gmail]/Drafts"'])
    auth_payloads: list[bytes] = []

    def fake_authenticate(mechanism, callback):
        assert mechanism == "XOAUTH2"
        auth_payloads.append(callback(b""))
        return ("OK", [b"Success"])

    fake_imap.authenticate.side_effect = fake_authenticate
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_imap)

    with ImapDraftTransport(cfg.imap):
        pass

    assert auth_payloads == [format_xoauth2_string("me@example.com", "synthetic-oauth-token")]
    fake_imap.login.assert_not_called()


def test_extract_bounced_emails_dsn_and_body_fallback() -> None:
    # Structured RFC 3464 DSN message
    dsn_raw = (
        b"From: Mailer-Daemon <mailer-daemon@example.com>\r\n"
        b"To: me@example.com\r\n"
        b"Subject: Delivery Status Notification (Failure)\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="bnd"\r\n'
        b"\r\n"
        b"--bnd\r\n"
        b"Content-Type: text/plain\r\n\r\n"
        b"Your message could not be delivered.\r\n"
        b"--bnd\r\n"
        b"Content-Type: message/delivery-status\r\n\r\n"
        b"Reporting-MTA: dns; mail.example.com\r\n\r\n"
        b"Final-Recipient: rfc822; Gone.User@Company.Example\r\n"
        b"Action: failed\r\n"
        b"Status: 5.1.1\r\n"
        b"--bnd--\r\n"
    )
    assert extract_bounced_emails(dsn_raw, exclude_addresses={"me@example.com"}) == [
        "gone.user@company.example"
    ]

    # Plain-text 550 bounce fallback
    plain_bounce = EmailMessage()
    plain_bounce["From"] = "postmaster@remote.example"
    plain_bounce["To"] = "me@example.com"
    plain_bounce["Subject"] = "Undelivered Mail Returned to Sender"
    plain_bounce.set_content(
        "Delivery failed for bad.addr@remote.example: 550 5.1.1 user unknown\n"
        "Please contact mailer-daemon@remote.example if needed."
    )
    assert extract_bounced_emails(
        plain_bounce.as_bytes(), exclude_addresses={"me@example.com"}
    ) == ["bad.addr@remote.example"]


def test_run_doctor_and_sync_bounces_from_imap(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)

    class FakeOkSmtp:
        def __init__(self, smtp_cfg) -> None:
            self.smtp_cfg = smtp_cfg

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

    class FakeOkImap:
        def __init__(self, imap_cfg) -> None:
            self.imap_cfg = imap_cfg

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def verify_access(self) -> tuple[bool, bool, str]:
            return True, True, "[Gmail]/Drafts"

        def fetch_bounce_messages(self, *, folder: str = "INBOX", limit: int = 100):
            bounce = EmailMessage()
            bounce["From"] = "mailer-daemon@example.com"
            bounce["Subject"] = "Mail delivery failed"
            bounce.set_content("550 mailbox unavailable: invalid@domain.example")
            return 12, [bounce.as_bytes()]

    results = run_doctor(cfg, smtp_factory=FakeOkSmtp, imap_factory=FakeOkImap)
    assert all(r.passed for r in results)
    assert "placeholder-value" not in " ".join(r.detail for r in results)

    db = MailDatabase(cfg.db_path)
    db.init_schema()
    scanned, found = sync_bounces_from_imap(
        db, cfg, dry_run=True, imap_factory=FakeOkImap
    )
    assert scanned == 12
    assert found == ["invalid@domain.example"]
    assert db.is_suppressed("invalid@domain.example") is None

    scanned, found = sync_bounces_from_imap(
        db, cfg, dry_run=False, imap_factory=FakeOkImap
    )
    assert found == ["invalid@domain.example"]
    entry = db.is_suppressed("invalid@domain.example")
    assert entry is not None and entry.reason == "bounced"


def test_imap_fetch_bounce_messages_uses_body_peek(monkeypatch) -> None:
    hdr_bounce = (
        b"From: Mailer-Daemon <mailer-daemon@example.com>\r\n"
        b"Subject: Delivery Status Notification\r\n"
        b"Content-Type: text/plain\r\n\r\n"
    )
    hdr_normal = (
        b"From: Alice <alice@example.com>\r\n"
        b"Subject: Weekly Update\r\n"
        b"Content-Type: text/plain\r\n\r\n"
    )
    raw_bounce = hdr_bounce + b"550 user unknown: dropped@example.com\r\n"
    fetched_calls: list[tuple[object, ...]] = []

    fake_client = MagicMock()
    fake_client.list.return_value = ("OK", [b'(\\HasNoChildren \\Drafts) "/" "Drafts"'])
    fake_client.select.return_value = ("OK", [b"2"])

    def fake_uid(cmd, *args):
        if cmd == "search":
            return ("OK", [b"1 2"])
        if cmd == "fetch":
            fetched_calls.append(args)
            if "HEADER.FIELDS" in args[1]:
                return (
                    "OK",
                    [
                        (b"1 (UID 1 BODY[HEADER.FIELDS (...)] {100}", hdr_bounce),
                        b")",
                        (b"2 (UID 2 BODY[HEADER.FIELDS (...)] {100}", hdr_normal),
                        b")",
                    ],
                )
            return ("OK", [(b"1 (UID 1 BODY[] {120}", raw_bounce), b")"])
        return ("NO", [])

    fake_client.uid.side_effect = fake_uid
    monkeypatch.setattr("imaplib.IMAP4_SSL", lambda host, port, timeout: fake_client)

    cfg = ImapConfig(host="imap.example.com", port=993, username="me@example.com", password="pw")
    with ImapDraftTransport(cfg) as transport:
        scanned, bounces = transport.fetch_bounce_messages(folder="INBOX", limit=20)
    assert scanned == 2
    assert bounces == [raw_bounce]
    assert fetched_calls[-1] == ("1", "(BODY.PEEK[])")


def test_cli_doctor_account_test_sync_bounces_and_login_google(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "cli_m4.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PYOUTBOX_SMTP_HOST=smtp.example.com",
                "PYOUTBOX_SMTP_PORT=587",
                "PYOUTBOX_SMTP_USERNAME=me@example.com",
                "PYOUTBOX_SMTP_PASSWORD=placeholder-value",
                "PYOUTBOX_FROM_EMAIL=me@example.com",
                "PYOUTBOX_IMAP_HOST=imap.example.com",
            ]
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "pyoutbox.cli.run_doctor",
        lambda config, **kwargs: [CheckResult("SMTP Auth & TLS", True, "Connected")],
    )
    res_doc = runner.invoke(app, ["doctor", "--env-file", str(env_path), "--db", str(db_path)])
    assert res_doc.exit_code == 0, res_doc.output
    assert "PASS" in res_doc.output

    res_acct = runner.invoke(
        app, ["account", "test", "--env-file", str(env_path), "--db", str(db_path)]
    )
    assert res_acct.exit_code == 0, res_acct.output

    monkeypatch.setattr(
        "pyoutbox.cli.run_doctor",
        lambda config, **kwargs: [CheckResult("SMTP Auth & TLS", False, "Auth failed")],
    )
    res_fail = runner.invoke(app, ["doctor", "--env-file", str(env_path), "--db", str(db_path)])
    assert res_fail.exit_code == 1
    assert "FAIL" in res_fail.output

    monkeypatch.setattr(
        "pyoutbox.cli.sync_bounces_from_imap",
        lambda db, config, **kwargs: (5, ["bounced@example.com"]),
    )
    res_sync = runner.invoke(
        app,
        ["suppress", "sync-bounces", "--dry-run", "--env-file", str(env_path), "--db", str(db_path)],
    )
    assert res_sync.exit_code == 0, res_sync.output
    assert "bounced@example.com" in res_sync.output

    res_oauth = runner.invoke(
        app, ["account", "login-google", "--client-secrets", str(tmp_path / "missing.json")]
    )
    assert res_oauth.exit_code == 1
    assert "not found" in res_oauth.output


def test_oauth_token_expiry_refresh_and_login_save(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    from pyoutbox.accounts import build_account_profile, get_account, upsert_account
    from pyoutbox.config import load_config
    from pyoutbox.oauth import (
        OAuthCredentials,
        is_token_expired,
        refresh_google_access_token,
    )

    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    assert is_token_expired(None, now=now) is True
    assert is_token_expired("not-a-date", now=now) is True
    assert is_token_expired((now - timedelta(seconds=1)).isoformat(), now=now) is True
    assert is_token_expired((now + timedelta(seconds=60)).isoformat(), skew_seconds=120, now=now) is True
    assert is_token_expired((now + timedelta(minutes=30)).isoformat(), skew_seconds=120, now=now) is False

    token, exp = refresh_google_access_token(
        refresh_token="synthetic-refresh",
        client_id="synthetic-cid",
        client_secret="synthetic-csec",
        post_fn=lambda url, data: {"access_token": "fresh-tok", "expires_in": 3600},
        now=now,
    )
    assert token == "fresh-tok"
    assert exp == (now + timedelta(seconds=3600)).isoformat()

    with pytest.raises(OAuthTokenError, match="invalid_grant"):
        refresh_google_access_token(
            refresh_token="bad-refresh",
            client_id="synthetic-cid",
            client_secret="synthetic-csec",
            post_fn=lambda url, data: {"error": "invalid_grant"},
        )

    # load_config auto-refreshes expired OAuth profile and persists new token to accounts.json
    accts_file = tmp_path / "accounts.json"
    expired_profile = build_account_profile(
        name="g-oauth",
        email="user@gmail.com",
        password="",
        provider="gmail",
        oauth_access_token="stale-tok",
        oauth_refresh_token="synthetic-refresh",
        oauth_client_id="synthetic-cid",
        oauth_client_secret="synthetic-csec",
        oauth_token_expiry=(now - timedelta(hours=1)).isoformat(),
    )
    upsert_account(expired_profile, set_default=True, path=accts_file)

    monkeypatch.setattr(
        "pyoutbox.config.refresh_google_access_token",
        lambda **kwargs: ("auto-refreshed-tok", (now + timedelta(hours=1)).isoformat()),
    )
    cfg = load_config(accounts_file=accts_file, environ={})
    assert cfg.smtp.oauth_token == "auto-refreshed-tok"
    assert cfg.imap.oauth_token == "auto-refreshed-tok"

    saved_acct = get_account("g-oauth", path=accts_file)
    assert saved_acct is not None
    assert saved_acct.oauth_access_token == "auto-refreshed-tok"

    # CLI account login-google persists profile with refresh token and zero password
    fake_secret = tmp_path / "client_secret.json"
    fake_secret.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        "pyoutbox.cli.run_google_oauth_flow",
        lambda path, open_browser=True: OAuthCredentials(
            access_token="cli-access-tok",
            refresh_token="cli-refresh-tok",
            client_id="cli-cid",
            client_secret="cli-csec",
            expiry=(now + timedelta(hours=1)).isoformat(),
        ),
    )
    res_login = runner.invoke(
        app,
        [
            "account",
            "login-google",
            "--client-secrets",
            str(fake_secret),
            "--email",
            "me@gmail.com",
            "--name",
            "my-gmail",
            "--no-browser",
        ],
    )
    assert res_login.exit_code == 0, res_login.output
    assert "Signed in and saved OAuth2 profile" in res_login.output
    assert "auto-refresh silently" in res_login.output
    assert "cli-access-tok" not in res_login.output  # token not printed by default
