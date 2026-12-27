"""CLI end-to-end smoke tests using Typer CliRunner."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from pyoutbox.cli import app

runner = CliRunner()


def test_cli_version_flag() -> None:
    res = runner.invoke(app, ["--version"])
    assert res.exit_code == 0
    assert "pyoutbox " in res.stdout


def test_cli_workflow_init_import_preview_dry_run_and_suppress(tmp_path: Path) -> None:
    db_path = tmp_path / "cli.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_FROM_NAME=Acme\n"
        "PYOUTBOX_FROM_EMAIL=news@acme.example\n"
        "PYOUTBOX_UNSUBSCRIBE_URL=https://acme.example/unsub?e={{email}}\n",
        encoding="utf-8",
    )
    recipients_csv = tmp_path / "recipients.csv"
    recipients_csv.write_text(
        "email,name,consent_source\n"
        "alice@example.com,Alice,web\n"
        "bob@example.com,Bob,web\n",
        encoding="utf-8",
    )
    text_tpl = tmp_path / "body.txt"
    text_tpl.write_text("Hello {{ name }}\nUnsubscribe: {{ unsubscribe_url }}", encoding="utf-8")

    res_init = runner.invoke(app, ["init", "--db", str(db_path), "--env-file", str(env_path)])
    assert res_init.exit_code == 0

    res_sup = runner.invoke(
        app,
        ["suppress", "add", "bob@example.com", "--reason", "unsubscribed", "--db", str(db_path)],
    )
    assert res_sup.exit_code == 0

    res_import = runner.invoke(
        app,
        [
            "import-list",
            str(recipients_csv),
            "--campaign",
            "dec-2026",
            "--subject",
            "Hi {{ name }}",
            "--text",
            str(text_tpl),
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_import.exit_code == 0
    assert "Queued 1 new recipients" in res_import.stdout

    res_preview = runner.invoke(
        app,
        ["preview", "--campaign", "dec-2026", "--db", str(db_path), "--env-file", str(env_path)],
    )
    assert res_preview.exit_code == 0
    assert "Hi Alice" in res_preview.stdout

    res_dry = runner.invoke(
        app,
        [
            "send",
            "--campaign",
            "dec-2026",
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_dry.exit_code == 0

    res_status = runner.invoke(
        app,
        ["status", "--campaign", "dec-2026", "--db", str(db_path), "--env-file", str(env_path)],
    )
    assert res_status.exit_code == 0
    assert "dec-2026" in res_status.stdout


def test_cli_direct_csv_mail_id_subject_body_attachment(tmp_path: Path) -> None:
    db_path = tmp_path / "direct.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_FROM_NAME=Acme\nPYOUTBOX_FROM_EMAIL=news@acme.example\n",
        encoding="utf-8",
    )
    att_file = tmp_path / "guide.txt"
    att_file.write_text("Guide content", encoding="utf-8")

    csv_file = tmp_path / "direct.csv"
    csv_file.write_text(
        "mail id,Subject,body,attachment\n"
        f"user1@example.com,Welcome Guide,Hello from Acme,{att_file}\n",
        encoding="utf-8",
    )

    res_import = runner.invoke(
        app,
        [
            "import-list",
            str(csv_file),
            "--campaign",
            "direct-camp",
            "--transactional",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_import.exit_code == 0
    assert "Queued 1 new recipients" in res_import.stdout

    res_preview = runner.invoke(
        app,
        ["preview", "--campaign", "direct-camp", "--db", str(db_path), "--env-file", str(env_path)],
    )
    assert res_preview.exit_code == 0
    assert "Welcome Guide" in res_preview.stdout
    assert "guide.txt" in res_preview.stdout

    res_dry = runner.invoke(
        app,
        ["send", "--campaign", "direct-camp", "--dry-run", "--db", str(db_path), "--env-file", str(env_path)],
    )
    assert res_dry.exit_code == 0


def test_cli_send_csv_with_shared_resume_dry_run_and_send(
    tmp_path: Path, monkeypatch
) -> None:
    db_path = tmp_path / "jobs.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.example.com\n"
        "PYOUTBOX_FROM_NAME=Candidate\n"
        "PYOUTBOX_FROM_EMAIL=candidate@example.com\n",
        encoding="utf-8",
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 my-resume")

    jobs_csv = tmp_path / "jobs.csv"
    jobs_csv.write_text(
        "mail id,Subject,body\n"
        'hr@company1.example,Backend Role,"Hi Company 1,\nAttached is my resume."\n'
        'jobs@company2.example,Platform Role,"Hi Company 2,\nPlease see attached."\n',
        encoding="utf-8",
    )

    res_dry = runner.invoke(
        app,
        [
            "send-csv",
            str(jobs_csv),
            "--resume",
            str(resume),
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_dry.exit_code == 0
    assert "Backend Role" in res_dry.stdout
    assert "resume.pdf" in res_dry.stdout

    sent_messages = []

    class DummyTransport:
        def __init__(self, smtp_cfg):
            self.smtp_cfg = smtp_cfg

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def send_message(self, msg):
            sent_messages.append(msg)

    import pyoutbox.sender as sender_mod

    monkeypatch.setattr(sender_mod, "SmtpTransport", DummyTransport)
    monkeypatch.setattr(
        "pyoutbox.cli.run_campaign_send",
        lambda **kwargs: sender_mod.run_campaign_send(
            **{**kwargs, "transport_factory": DummyTransport, "sleep_fn": lambda _: None}
        ),
    )

    res_send = runner.invoke(
        app,
        [
            "send-csv",
            str(jobs_csv),
            "--resume",
            str(resume),
            "--campaign",
            "job-batch-1",
            "--yes",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_send.exit_code == 0
    assert len(sent_messages) == 2
    assert [m["To"] for m in sent_messages] == [
        "hr@company1.example",
        "jobs@company2.example",
    ]
    assert [m["Subject"] for m in sent_messages] == ["Backend Role", "Platform Role"]
    for msg in sent_messages:
        assert msg["List-Unsubscribe"] is None
        atts = [(p.get_filename(), p.get_payload(decode=True)) for p in msg.iter_attachments()]
        assert atts == [("resume.pdf", b"%PDF-1.4 my-resume")]


def test_cli_drafts_csv_creates_drafts_without_sending(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "drafts.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.gmail.com\n"
        "PYOUTBOX_SMTP_USERNAME=candidate@gmail.com\n"
        "PYOUTBOX_SMTP_PASSWORD=secret\n"
        "PYOUTBOX_FROM_NAME=Candidate\n"
        "PYOUTBOX_FROM_EMAIL=candidate@gmail.com\n",
        encoding="utf-8",
    )
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 resume")
    jobs_csv = tmp_path / "jobs.csv"
    jobs_csv.write_text(
        "mail id,Subject,body\n"
        'hr@company1.example,Role 1,"Hi team,\nResume attached."\n',
        encoding="utf-8",
    )

    drafted_messages = []

    class DummyImapTransport:
        def __init__(self, imap_cfg):
            self.imap_cfg = imap_cfg

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def send_message(self, msg):
            drafted_messages.append(msg)

    import pyoutbox.sender as sender_mod

    monkeypatch.setattr(
        "pyoutbox.cli.run_campaign_send",
        lambda **kwargs: sender_mod.run_campaign_send(
            **{
                **kwargs,
                "draft_transport_factory": DummyImapTransport,
                "sleep_fn": lambda _: None,
            }
        ),
    )

    res = runner.invoke(
        app,
        [
            "drafts-csv",
            str(jobs_csv),
            "--resume",
            str(resume),
            "--campaign",
            "draft-batch-1",
            "--yes",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res.exit_code == 0
    assert "Saved as drafts" in res.stdout
    assert len(drafted_messages) == 1
    assert drafted_messages[0]["Subject"] == "Role 1"

    sent_after_draft = []

    class DummySmtpTransport:
        def __init__(self, smtp_cfg):
            self.smtp_cfg = smtp_cfg

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def send_message(self, msg):
            sent_after_draft.append(msg)

    monkeypatch.setattr(
        "pyoutbox.cli.run_campaign_send",
        lambda **kwargs: sender_mod.run_campaign_send(
            **{
                **kwargs,
                "transport_factory": DummySmtpTransport,
                "draft_transport_factory": DummyImapTransport,
                "sleep_fn": lambda _: None,
            }
        ),
    )

    res_send_drafts = runner.invoke(
        app,
        [
            "send-drafts",
            "--yes",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_send_drafts.exit_code == 0
    assert "draft-batch-1" in res_send_drafts.stdout
    assert len(sent_after_draft) == 1
    assert sent_after_draft[0]["Subject"] == "Role 1"


def test_cli_fast_flag_zeroes_delays(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "fast.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.gmail.com\n"
        "PYOUTBOX_FROM_EMAIL=candidate@gmail.com\n",
        encoding="utf-8",
    )
    csv_file = tmp_path / "jobs.csv"
    csv_file.write_text("mail id,Subject,body\nhr@x.com,Role,Hi\n", encoding="utf-8")

    captured: dict[str, object] = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        from pyoutbox.models import SendSummary

        return SendSummary("c", 1, 1, 1, 0, 0, False, False, False)

    monkeypatch.setattr("pyoutbox.cli.run_campaign_send", fake_run)

    res = runner.invoke(
        app,
        [
            "send-csv",
            str(csv_file),
            "--fast",
            "--yes",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res.exit_code == 0
    assert captured["batch_delay_seconds"] == 0.0
    assert captured["per_email_delay_seconds"] == 0.0


def test_cli_quick_send_and_server_drafts(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.gmail.com\n"
        "PYOUTBOX_SMTP_USERNAME=me@gmail.com\n"
        "PYOUTBOX_SMTP_PASSWORD=pw\n"
        "PYOUTBOX_FROM_NAME=Me\n"
        "PYOUTBOX_FROM_EMAIL=me@gmail.com\n",
        encoding="utf-8",
    )
    att = tmp_path / "resume.pdf"
    att.write_bytes(b"%PDF-1.4")

    res_dry = runner.invoke(
        app,
        [
            "quick-send",
            "--to",
            "one@example.com, two@example.com",
            "--cc",
            "cc@example.com",
            "--subject",
            "Quick Hello",
            "--body",
            "Hi there",
            "--attach",
            str(att),
            "--dry-run",
            "--env-file",
            str(env_path),
        ],
    )
    assert res_dry.exit_code == 0
    assert "Quick Hello" in res_dry.stdout
    assert "cc@example.com" in res_dry.stdout

    from pyoutbox.imap_client import ServerDraftSummary

    class FakeImapCli:
        def __init__(self, cfg):
            self.cfg = cfg

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def list_server_drafts(self, limit=30):
            return [
                ServerDraftSummary(
                    uid="77",
                    message_id="<77@gmail.com>",
                    to="boss@example.com",
                    cc="",
                    subject="Manual Gmail Draft",
                    date="Sat, 12 Dec 2026",
                )
            ]

    monkeypatch.setattr("pyoutbox.cli.ImapDraftTransport", FakeImapCli)
    res_list = runner.invoke(app, ["drafts", "list", "--env-file", str(env_path)])
    assert res_list.exit_code == 0
    assert "Manual Gmail Draft" in res_list.stdout

    monkeypatch.setattr(
        "pyoutbox.cli.send_server_drafts",
        lambda **kwargs: (1, 0, []),
    )
    res_send = runner.invoke(
        app, ["drafts", "send", "--all", "--yes", "--env-file", str(env_path)]
    )
    assert res_send.exit_code == 0
    assert "Sent 1 server draft(s)" in res_send.stdout


def test_cli_account_import_env_and_list(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.gmail.com\n"
        "PYOUTBOX_SMTP_USERNAME=me@gmail.com\n"
        "PYOUTBOX_SMTP_PASSWORD=pw\n"
        "PYOUTBOX_FROM_NAME=Me\n"
        "PYOUTBOX_FROM_EMAIL=me@gmail.com\n",
        encoding="utf-8",
    )
    accounts_path = tmp_path / "accounts.json"
    monkeypatch.setattr("pyoutbox.accounts.DEFAULT_ACCOUNTS_PATH", accounts_path)
    monkeypatch.setattr("pyoutbox.config.DEFAULT_ACCOUNTS_PATH", accounts_path)
    monkeypatch.chdir(tmp_path)

    res_list_before = runner.invoke(app, ["account", "list"])
    assert res_list_before.exit_code == 0
    assert "me@gmail.com" in res_list_before.stdout

    res_import = runner.invoke(
        app, ["account", "import-env", "personal", "--env-file", str(env_path)]
    )
    assert res_import.exit_code == 0
    assert "Imported .env account into profile 'personal'" in res_import.stdout

    res_list_after = runner.invoke(app, ["account", "list"])
    assert res_list_after.exit_code == 0
    assert "personal" in res_list_after.stdout
    assert "me@gmail.com" in res_list_after.stdout


def test_cli_send_file_and_quick_send_from_txt(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "PYOUTBOX_SMTP_HOST=smtp.gmail.com\n"
        "PYOUTBOX_FROM_EMAIL=me@gmail.com\n",
        encoding="utf-8",
    )
    att = tmp_path / "resume.pdf"
    att.write_bytes(b"%PDF-1.4")
    txt_file = tmp_path / "email.txt"
    txt_file.write_text(
        "To: hr@company.com\n"
        "Subject: Application via TXT\n"
        f"Attach: {att}\n\n"
        "Hello from a txt file!\n",
        encoding="utf-8",
    )

    res_send_file = runner.invoke(
        app, ["send-file", str(txt_file), "--dry-run", "--env-file", str(env_path)]
    )
    assert res_send_file.exit_code == 0
    assert "hr@company.com" in res_send_file.stdout
    assert "Application via TXT" in res_send_file.stdout
    assert "Attachments: 1" in res_send_file.stdout

    body_only = tmp_path / "body.txt"
    body_only.write_text("Plain body only", encoding="utf-8")
    res_quick = runner.invoke(
        app,
        [
            "quick-send",
            "--file",
            str(body_only),
            "--to",
            "other@company.com",
            "--subject",
            "Override Subject",
            "--dry-run",
            "--env-file",
            str(env_path),
        ],
    )
    assert res_quick.exit_code == 0
    assert "other@company.com" in res_quick.stdout
    assert "Override Subject" in res_quick.stdout


def test_python_module_entrypoint_and_public_api() -> None:
    import subprocess
    import sys

    import pyoutbox

    assert pyoutbox.__version__
    assert callable(pyoutbox.send_quick_email)
    assert callable(pyoutbox.run_campaign_send)
    assert callable(pyoutbox.load_recipients)

    proc = subprocess.run(
        [sys.executable, "-m", "pyoutbox", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert f"pyoutbox {pyoutbox.__version__}" in proc.stdout


def test_cli_inbox_commands(tmp_path: Path, monkeypatch) -> None:
    from email.message import EmailMessage

    from pyoutbox.imap_client import FullMailMessage, MailAttachment, MailFolder, MailSummary

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PYOUTBOX_SMTP_HOST=smtp.example.com",
                "PYOUTBOX_SMTP_PORT=587",
                "PYOUTBOX_SMTP_SECURITY=starttls",
                "PYOUTBOX_SMTP_USERNAME=me@example.com",
                "PYOUTBOX_SMTP_PASSWORD=app-pass-placeholder",
                "PYOUTBOX_FROM_NAME=Tester",
                "PYOUTBOX_FROM_EMAIL=me@example.com",
                "PYOUTBOX_IMAP_HOST=imap.example.com",
                "PYOUTBOX_IMAP_PORT=993",
                "PYOUTBOX_IMAP_USERNAME=me@example.com",
                "PYOUTBOX_IMAP_PASSWORD=app-pass-placeholder",
            ]
        ),
        encoding="utf-8",
    )

    sample_msg = FullMailMessage(
        uid="91",
        message_id="<msg-91@example.com>",
        references="",
        from_addr="partner@example.com",
        to="me@example.com",
        cc="",
        reply_to="",
        subject="Meeting Notes",
        date="Sat, 12 Dec 2026 12:00:00 +0000",
        text_body="Attached are the notes.",
        html_body=None,
        attachments=(MailAttachment("notes.txt", "text/plain", 5, b"hello"),),
        is_read=False,
    )

    class FakeInboxTransport:
        def __init__(self, config) -> None:
            self.config = config

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def list_folders(self):
            return [MailFolder("INBOX", ("\\HasNoChildren",)), MailFolder("Archive", ())]

        def list_messages(self, **kwargs):
            return [
                MailSummary(
                    uid="91",
                    message_id="<msg-91@example.com>",
                    from_addr="partner@example.com",
                    to="me@example.com",
                    cc="",
                    subject="Meeting Notes",
                    date="Sat, 12 Dec 2026 12:00:00 +0000",
                    is_read=False,
                )
            ]

        def read_message(self, uid: str, *, folder: str = "INBOX", mark_read: bool = False):
            return sample_msg

        def save_attachments(self, message: FullMailMessage, dest_dir: Path):
            dest_dir.mkdir(parents=True, exist_ok=True)
            out = dest_dir / "notes.txt"
            out.write_bytes(b"hello")
            return [out]

        def set_read_status(self, uid: str, *, seen: bool, folder: str = "INBOX") -> bool:
            return True

    monkeypatch.setattr("pyoutbox.cli.ImapDraftTransport", FakeInboxTransport)

    res_folders = runner.invoke(app, ["inbox", "folders", "--env-file", str(env_path)])
    assert res_folders.exit_code == 0, res_folders.output
    assert "INBOX" in res_folders.output
    assert "Archive" in res_folders.output

    res_list = runner.invoke(app, ["inbox", "list", "--unread", "--env-file", str(env_path)])
    assert res_list.exit_code == 0, res_list.output
    assert "91" in res_list.output
    assert "Meeting Notes" in res_list.output

    att_out = tmp_path / "dl"
    res_read = runner.invoke(
        app,
        ["inbox", "read", "91", "--save-attachments", str(att_out), "--env-file", str(env_path)],
    )
    assert res_read.exit_code == 0, res_read.output
    assert "Attached are the notes." in res_read.output
    assert (att_out / "notes.txt").read_bytes() == b"hello"

    res_mark = runner.invoke(app, ["inbox", "mark", "91", "--unread", "--env-file", str(env_path)])
    assert res_mark.exit_code == 0, res_mark.output
    assert "Marked UID 91 as unread." in res_mark.output

    fake_reply = EmailMessage()
    fake_reply["To"] = "partner@example.com"
    fake_reply["Subject"] = "Re: Meeting Notes"
    fake_reply["In-Reply-To"] = "<msg-91@example.com>"
    monkeypatch.setattr("pyoutbox.cli.reply_to_message", lambda **kwargs: fake_reply)

    res_dry = runner.invoke(
        app,
        ["inbox", "reply", "91", "--body", "Thanks!", "--dry-run", "--env-file", str(env_path)],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "Reply Dry Run" in res_dry.output
    assert "Re: Meeting Notes" in res_dry.output

    res_send = runner.invoke(
        app,
        ["inbox", "reply", "91", "--body", "Thanks!", "--yes", "--env-file", str(env_path)],
    )
    assert res_send.exit_code == 0, res_send.output
    assert "Sent reply to partner@example.com" in res_send.output


def test_cli_drafts_show_and_delete(tmp_path: Path, monkeypatch) -> None:
    from pyoutbox.imap_client import FullMailMessage, MailAttachment, ServerDraftSummary

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PYOUTBOX_SMTP_HOST=smtp.example.com",
                "PYOUTBOX_SMTP_PORT=587",
                "PYOUTBOX_SMTP_SECURITY=starttls",
                "PYOUTBOX_SMTP_USERNAME=me@example.com",
                "PYOUTBOX_SMTP_PASSWORD=app-pass-placeholder",
                "PYOUTBOX_FROM_NAME=Tester",
                "PYOUTBOX_FROM_EMAIL=me@example.com",
                "PYOUTBOX_IMAP_HOST=imap.example.com",
                "PYOUTBOX_IMAP_PORT=993",
                "PYOUTBOX_IMAP_USERNAME=me@example.com",
                "PYOUTBOX_IMAP_PASSWORD=app-pass-placeholder",
            ]
        ),
        encoding="utf-8",
    )

    sample_draft = FullMailMessage(
        uid="105",
        message_id="<draft-105@example.com>",
        references="",
        from_addr="me@example.com",
        to="client@example.com",
        cc="ops@example.com",
        reply_to="",
        subject="Proposal Draft",
        date="Sat, 19 Dec 2026 10:00:00 +0000",
        text_body="Draft content for review.",
        html_body=None,
        attachments=(MailAttachment("proposal.txt", "text/plain", 7, b"content"),),
        is_read=False,
    )

    deleted_calls: list[list[str]] = []
    server_drafts: list[ServerDraftSummary] = [
        ServerDraftSummary("105", "<draft-105@example.com>", "client@example.com", "", "Proposal Draft", ""),
        ServerDraftSummary("106", "<draft-106@example.com>", "other@example.com", "", "Second Draft", ""),
    ]

    class FakeDraftsTransport:
        def __init__(self, config) -> None:
            self.config = config

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def read_draft(self, uid: str) -> FullMailMessage:
            assert uid == "105"
            return sample_draft

        def save_attachments(self, message: FullMailMessage, dest_dir: Path) -> list[Path]:
            dest_dir.mkdir(parents=True, exist_ok=True)
            out = dest_dir / "proposal.txt"
            out.write_bytes(b"content")
            return [out]

        def list_server_drafts(self, *, limit: int = 50):
            return list(server_drafts)

        def delete_drafts_by_uid(self, uids):
            deleted_calls.append(list(uids))
            return len(uids)

    monkeypatch.setattr("pyoutbox.cli.ImapDraftTransport", FakeDraftsTransport)

    # Show draft with attachment download
    att_out = tmp_path / "draft_att"
    res_show = runner.invoke(
        app,
        ["drafts", "show", "105", "--save-attachments", str(att_out), "--env-file", str(env_path)],
    )
    assert res_show.exit_code == 0, res_show.output
    assert "Proposal Draft" in res_show.output
    assert "Draft content for review." in res_show.output
    assert "client@example.com" in res_show.output
    assert (att_out / "proposal.txt").read_bytes() == b"content"

    # Missing or conflicting selectors fail cleanly
    res_missing = runner.invoke(app, ["drafts", "delete", "--env-file", str(env_path)])
    assert res_missing.exit_code == 1
    res_both = runner.invoke(
        app, ["drafts", "delete", "--uid", "105", "--all", "--env-file", str(env_path)]
    )
    assert res_both.exit_code == 1

    # Dry-run shows target UIDs without deleting
    res_dry = runner.invoke(
        app, ["drafts", "delete", "--uid", "105", "--dry-run", "--env-file", str(env_path)]
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "105" in res_dry.output
    assert deleted_calls == []

    # Delete specific UIDs with --yes
    res_del = runner.invoke(
        app, ["drafts", "delete", "--uid", "105", "--yes", "--env-file", str(env_path)]
    )
    assert res_del.exit_code == 0, res_del.output
    assert "Deleted 1 server draft(s)." in res_del.output
    assert deleted_calls[-1] == ["105"]

    # Delete all drafts with --yes
    res_del_all = runner.invoke(
        app, ["drafts", "delete", "--all", "--yes", "--env-file", str(env_path)]
    )
    assert res_del_all.exit_code == 0, res_del_all.output
    assert "Deleted 2 server draft(s)." in res_del_all.output
    assert deleted_calls[-1] == ["105", "106"]

    # Delete all when server drafts are empty
    server_drafts.clear()
    res_empty = runner.invoke(
        app, ["drafts", "delete", "--all", "--yes", "--env-file", str(env_path)]
    )
    assert res_empty.exit_code == 0, res_empty.output
    assert "No matching drafts found" in res_empty.output


def test_cli_skip_previously_sent_jitter_and_followup(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone

    from pyoutbox.db import MailDatabase
    from pyoutbox.models import Recipient

    db_path = tmp_path / "m3.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join(
            [
                "PYOUTBOX_SMTP_HOST=smtp.example.com",
                "PYOUTBOX_SMTP_PORT=587",
                "PYOUTBOX_SMTP_SECURITY=starttls",
                "PYOUTBOX_SMTP_USERNAME=me@example.com",
                "PYOUTBOX_SMTP_PASSWORD=app-pass-placeholder",
                "PYOUTBOX_FROM_NAME=Tester",
                "PYOUTBOX_FROM_EMAIL=me@example.com",
                "PYOUTBOX_IMAP_HOST=imap.example.com",
                "PYOUTBOX_IMAP_PORT=993",
                "PYOUTBOX_IMAP_USERNAME=me@example.com",
                "PYOUTBOX_IMAP_PASSWORD=app-pass-placeholder",
            ]
        ),
        encoding="utf-8",
    )

    db = MailDatabase(db_path)
    db.init_schema()
    db.create_campaign(campaign_id="prev", name="Previous", subject_template="Hi", transactional=True)
    db.add_recipients(
        "prev",
        [
            Recipient(email="already@example.com", name="Alice", subject="Intro"),
            Recipient(email="recent@example.com", name="Bob", subject="Intro"),
        ],
    )
    recs = {r.email: r for r in db.get_deliveries_to_send("prev")}
    db.mark_delivery_sent(recs["already@example.com"].id)
    db.mark_delivery_sent(recs["recent@example.com"].id)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with db._connect() as conn:
        conn.execute("UPDATE deliveries SET sent_at = ? WHERE email = ?", (old_ts, "already@example.com"))
        conn.execute("UPDATE deliveries SET sent_at = ? WHERE email = ?", (recent_ts, "recent@example.com"))

    csv_file = tmp_path / "new.csv"
    csv_file.write_text(
        "email,subject,body\n"
        "already@example.com,Hello,Body\n"
        "fresh@example.com,Hello,Body\n",
        encoding="utf-8",
    )

    # send-csv --skip-previously-sent skips already@example.com
    res_skip = runner.invoke(
        app,
        [
            "send-csv",
            str(csv_file),
            "--skip-previously-sent",
            "--jitter",
            "0.2-0.5",
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_skip.exit_code == 0, res_skip.output
    assert "Cross-campaign guard:" in res_skip.output
    assert "fresh@example.com" in res_skip.output

    # Negative --after-days and missing --text fail with clean errors (no traceback)
    res_neg_days = runner.invoke(
        app,
        [
            "follow-up",
            "--campaign",
            "prev",
            "--after-days",
            "-1",
            "--body",
            "Hi",
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_neg_days.exit_code == 1
    assert "Invalid follow-up filter" in res_neg_days.output

    res_missing_tpl = runner.invoke(
        app,
        [
            "follow-up",
            "--campaign",
            "prev",
            "--text",
            str(tmp_path / "does-not-exist.txt"),
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_missing_tpl.exit_code == 1
    assert "Follow-up template error" in res_missing_tpl.output

    # send validates --jitter before prompting for confirmation
    db.create_campaign(campaign_id="pending-camp", name="Pending", subject_template="Hi", transactional=True)
    db.add_recipients("pending-camp", [Recipient(email="p@example.com", subject="Hi", body="Hello")])
    res_send_jitter = runner.invoke(
        app,
        [
            "send",
            "--campaign",
            "pending-camp",
            "--jitter",
            "9-1",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
        input="",
    )
    assert res_send_jitter.exit_code == 1
    assert "Invalid jitter" in res_send_jitter.output

    # Invalid jitter fails cleanly
    res_bad_jitter = runner.invoke(
        app,
        [
            "send-csv",
            str(csv_file),
            "--jitter",
            "5-1",
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_bad_jitter.exit_code == 1
    assert "Invalid jitter" in res_bad_jitter.output

    # follow-up dry-run finds only the 10-day-old sent delivery
    res_fu_dry = runner.invoke(
        app,
        [
            "follow-up",
            "--campaign",
            "prev",
            "--after-days",
            "7",
            "--body",
            "Following up!",
            "--dry-run",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_fu_dry.exit_code == 0, res_fu_dry.output
    assert "1 follow-up draft(s) ready" in res_fu_dry.output

    # follow-up draft execution (mocked IMAP draft transport)
    saved_drafts: list[object] = []

    class FakeDraftImap:
        def __init__(self, config) -> None:
            self.config = config

        def __enter__(self):
            return self

        def __exit__(self, *args) -> None:
            return None

        def send_message(self, message) -> None:
            saved_drafts.append(message)

    from pyoutbox.sender import create_followup_campaign as real_create_followup

    monkeypatch.setattr(
        "pyoutbox.cli.create_followup_campaign",
        lambda **kwargs: real_create_followup(draft_transport_factory=FakeDraftImap, **kwargs),
    )
    res_fu = runner.invoke(
        app,
        [
            "follow-up",
            "--campaign",
            "prev",
            "--after-days",
            "7",
            "--body",
            "Following up!",
            "--yes",
            "--db",
            str(db_path),
            "--env-file",
            str(env_path),
        ],
    )
    assert res_fu.exit_code == 0, res_fu.output
    assert len(saved_drafts) == 1
