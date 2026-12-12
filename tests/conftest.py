"""Shared pytest fixtures isolating tests from user-home config files."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_home_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolated_accounts = tmp_path / "_isolated_home" / "accounts.json"
    isolated_global_env = tmp_path / "_isolated_home" / ".env"
    monkeypatch.setattr("mail_automation.accounts.DEFAULT_ACCOUNTS_PATH", isolated_accounts)
    monkeypatch.setattr("mail_automation.config.DEFAULT_ACCOUNTS_PATH", isolated_accounts)
    monkeypatch.setattr("mail_automation.config.GLOBAL_ENV_PATH", isolated_global_env)
