"""CLI end-to-end smoke tests using Typer CliRunner."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from mail_automation.cli import app

runner = CliRunner()


def test_cli_workflow_init_import_preview_dry_run_and_suppress(tmp_path: Path) -> None:
    db_path = tmp_path / "cli.db"
    env_path = tmp_path / ".env"
    env_path.write_text(
        "MAILAUTO_FROM_NAME=Acme\n"
        "MAILAUTO_FROM_EMAIL=news@acme.example\n"
        "MAILAUTO_UNSUBSCRIBE_URL=https://acme.example/unsub?e={{email}}\n",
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
        "MAILAUTO_FROM_NAME=Acme\nMAILAUTO_FROM_EMAIL=news@acme.example\n",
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
