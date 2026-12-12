"""Tests for configuration loading and .env fallback resolution."""

from __future__ import annotations

from pathlib import Path

from mail_automation.config import load_config, resolve_env_file


def test_resolve_env_file_prefers_explicit_then_cwd_then_fallbacks(
    tmp_path: Path, monkeypatch
) -> None:
    explicit = tmp_path / "custom.env"
    assert resolve_env_file(explicit) == explicit

    cwd_dir = tmp_path / "work"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)

    global_env = tmp_path / "global.env"
    global_env.write_text("MAILAUTO_FROM_EMAIL=global@example.com\n", encoding="utf-8")
    project_env = tmp_path / "project.env"
    project_env.write_text("MAILAUTO_FROM_EMAIL=project@example.com\n", encoding="utf-8")

    monkeypatch.setattr("mail_automation.config.GLOBAL_ENV_PATH", global_env)
    monkeypatch.setattr("mail_automation.config.PROJECT_ENV_PATH", project_env)

    assert resolve_env_file(None) == global_env
    cfg = load_config(environ={})
    assert cfg.sender.from_email == "global@example.com"

    local_env = cwd_dir / ".env"
    local_env.write_text("MAILAUTO_FROM_EMAIL=local@example.com\n", encoding="utf-8")
    assert resolve_env_file(None) == Path(".env")
    cfg_local = load_config(environ={})
    assert cfg_local.sender.from_email == "local@example.com"


def test_imap_config_derived_from_smtp(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "MAILAUTO_SMTP_HOST=smtp.gmail.com\n"
        "MAILAUTO_SMTP_USERNAME=user@gmail.com\n"
        "MAILAUTO_SMTP_PASSWORD=app-pass\n"
        "MAILAUTO_FROM_EMAIL=user@gmail.com\n",
        encoding="utf-8",
    )
    cfg = load_config(env_file=env_file, environ={}, require_imap=True)
    assert cfg.imap.host == "imap.gmail.com"
    assert cfg.imap.port == 993
    assert cfg.imap.username == "user@gmail.com"
    assert cfg.imap.password == "app-pass"
