"""Tests for email provider presets and multi-account profiles."""

from __future__ import annotations

from pathlib import Path

import pytest

from mail_automation.accounts import (
    AccountStoreError,
    build_account_profile,
    list_accounts,
    remove_account,
    set_default_account,
    upsert_account,
)
from mail_automation.config import load_config
from mail_automation.providers import detect_provider, get_provider_preset


def test_provider_detection_and_presets() -> None:
    assert detect_provider("user@gmail.com") == "gmail"
    assert detect_provider("user@outlook.com") == "outlook"
    assert detect_provider("user@yahoo.co.in") == "yahoo"
    assert detect_provider("user@zoho.com") == "zoho"
    assert detect_provider("user@icloud.com") == "icloud"
    assert detect_provider("admin@mycompany.io") is None

    outlook = get_provider_preset("outlook")
    assert outlook.smtp_host == "smtp.office365.com"
    assert outlook.imap_host == "outlook.office365.com"


def test_account_profile_crud_and_load_config_switching(tmp_path: Path) -> None:
    accounts_path = tmp_path / "accounts.json"

    p1 = build_account_profile(
        name="personal",
        email="me@gmail.com",
        password="g-pw",
        from_name="Me Gmail",
    )
    p2 = build_account_profile(
        name="work",
        email="me@outlook.com",
        password="o-pw",
        from_name="Me Work",
    )
    upsert_account(p1, set_default=True, path=accounts_path)
    upsert_account(p2, path=accounts_path)

    default_name, profiles = list_accounts(path=accounts_path)
    assert default_name == "personal"
    assert [p.name for p in profiles] == ["personal", "work"]

    cfg_default = load_config(accounts_file=accounts_path, environ={})
    assert cfg_default.sender.from_email == "me@gmail.com"
    assert cfg_default.smtp.host == "smtp.gmail.com"
    assert cfg_default.imap.host == "imap.gmail.com"

    cfg_work = load_config(profile="work", accounts_file=accounts_path, environ={})
    assert cfg_work.sender.from_email == "me@outlook.com"
    assert cfg_work.smtp.host == "smtp.office365.com"
    assert cfg_work.imap.host == "outlook.office365.com"

    set_default_account("work", path=accounts_path)
    cfg_switched = load_config(accounts_file=accounts_path, environ={})
    assert cfg_switched.sender.from_email == "me@outlook.com"

    assert remove_account("work", path=accounts_path) is True
    assert remove_account("missing", path=accounts_path) is False

    with pytest.raises(AccountStoreError):
        build_account_profile(name="bad", email="me@custom.dev", password="pw")
