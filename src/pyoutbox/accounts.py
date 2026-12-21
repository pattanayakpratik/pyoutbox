"""Named email account profile management stored in ~/.pyoutbox/accounts.json."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyoutbox.models import SecurityMode
from pyoutbox.providers import detect_provider, get_provider_preset

DEFAULT_ACCOUNTS_PATH = Path.home() / ".pyoutbox" / "accounts.json"


class AccountStoreError(ValueError):
    """Raised when reading, writing, or resolving account profiles fails."""


@dataclass(frozen=True)
class AccountProfile:
    """Saved email account configuration."""

    name: str
    email: str
    from_name: str
    username: str
    password: str
    provider: str
    smtp_host: str
    smtp_port: int
    smtp_security: SecurityMode
    imap_host: str
    imap_port: int
    reply_to: str | None = None
    drafts_mailbox: str | None = None
    unsubscribe_url: str | None = None
    unsubscribe_email: str | None = None
    oauth_access_token: str | None = None
    oauth_refresh_token: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    oauth_token_uri: str | None = None
    oauth_token_expiry: str | None = None

    def to_env_dict(self) -> dict[str, str]:
        """Convert profile fields into PYOUTBOX_* key-value pairs."""
        data = {
            "PYOUTBOX_SMTP_HOST": self.smtp_host,
            "PYOUTBOX_SMTP_PORT": str(self.smtp_port),
            "PYOUTBOX_SMTP_USERNAME": self.username,
            "PYOUTBOX_SMTP_PASSWORD": self.password,
            "PYOUTBOX_SMTP_SECURITY": self.smtp_security,
            "PYOUTBOX_IMAP_HOST": self.imap_host,
            "PYOUTBOX_IMAP_PORT": str(self.imap_port),
            "PYOUTBOX_IMAP_USERNAME": self.username,
            "PYOUTBOX_IMAP_PASSWORD": self.password,
            "PYOUTBOX_FROM_NAME": self.from_name,
            "PYOUTBOX_FROM_EMAIL": self.email,
        }
        if self.reply_to:
            data["PYOUTBOX_REPLY_TO"] = self.reply_to
        if self.drafts_mailbox:
            data["PYOUTBOX_IMAP_DRAFTS_MAILBOX"] = self.drafts_mailbox
        if self.unsubscribe_url:
            data["PYOUTBOX_UNSUBSCRIBE_URL"] = self.unsubscribe_url
        if self.unsubscribe_email:
            data["PYOUTBOX_UNSUBSCRIBE_EMAIL"] = self.unsubscribe_email
        if self.oauth_access_token:
            data["PYOUTBOX_OAUTH_ACCESS_TOKEN"] = self.oauth_access_token
        return data

    def to_dict(self) -> dict[str, Any]:
        return {
            "email": self.email,
            "from_name": self.from_name,
            "username": self.username,
            "password": self.password,
            "provider": self.provider,
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "smtp_security": self.smtp_security,
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "reply_to": self.reply_to,
            "drafts_mailbox": self.drafts_mailbox,
            "unsubscribe_url": self.unsubscribe_url,
            "unsubscribe_email": self.unsubscribe_email,
            "oauth_access_token": self.oauth_access_token,
            "oauth_refresh_token": self.oauth_refresh_token,
            "oauth_client_id": self.oauth_client_id,
            "oauth_client_secret": self.oauth_client_secret,
            "oauth_token_uri": self.oauth_token_uri,
            "oauth_token_expiry": self.oauth_token_expiry,
        }

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> "AccountProfile":
        if not isinstance(raw, dict):
            raise AccountStoreError(f"Invalid profile entry for {name!r}.")
        try:
            email_val = str(raw["email"])
            smtp_host_val = str(raw["smtp_host"])
            smtp_port_val = int(raw.get("smtp_port", 587))
            imap_port_val = int(raw.get("imap_port", 993))
        except (KeyError, TypeError, ValueError) as exc:
            raise AccountStoreError(f"Corrupt profile entry for {name!r}: {exc}") from exc
        return cls(
            name=name,
            email=email_val,
            from_name=str(raw.get("from_name") or email_val),
            username=str(raw.get("username") or email_val),
            password=str(raw.get("password") or ""),
            provider=str(raw.get("provider") or "custom"),
            smtp_host=smtp_host_val,
            smtp_port=smtp_port_val,
            smtp_security=raw.get("smtp_security", "starttls"),
            imap_host=str(raw.get("imap_host") or ""),
            imap_port=imap_port_val,
            reply_to=raw.get("reply_to"),
            drafts_mailbox=raw.get("drafts_mailbox"),
            unsubscribe_url=raw.get("unsubscribe_url"),
            unsubscribe_email=raw.get("unsubscribe_email"),
            oauth_access_token=raw.get("oauth_access_token"),
            oauth_refresh_token=raw.get("oauth_refresh_token"),
            oauth_client_id=raw.get("oauth_client_id"),
            oauth_client_secret=raw.get("oauth_client_secret"),
            oauth_token_uri=raw.get("oauth_token_uri"),
            oauth_token_expiry=raw.get("oauth_token_expiry"),
        )


def _read_store(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"default": None, "accounts": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AccountStoreError(f"Corrupt accounts file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise AccountStoreError(f"Invalid accounts file format: {path}")
    data.setdefault("default", None)
    data.setdefault("accounts", {})
    return data


def _write_store(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def build_account_profile(
    *,
    name: str,
    email: str,
    password: str,
    provider: str | None = None,
    from_name: str | None = None,
    username: str | None = None,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_security: SecurityMode | None = None,
    imap_host: str | None = None,
    imap_port: int | None = None,
    drafts_mailbox: str | None = None,
    reply_to: str | None = None,
    unsubscribe_url: str | None = None,
    unsubscribe_email: str | None = None,
    oauth_access_token: str | None = None,
    oauth_refresh_token: str | None = None,
    oauth_client_id: str | None = None,
    oauth_client_secret: str | None = None,
    oauth_token_uri: str | None = None,
    oauth_token_expiry: str | None = None,
) -> AccountProfile:
    """Resolve provider defaults + custom overrides into an AccountProfile."""
    resolved_provider = (provider or detect_provider(email) or "custom").lower()
    if resolved_provider != "custom":
        preset = get_provider_preset(resolved_provider)
        resolved_smtp_host = smtp_host or preset.smtp_host
        resolved_smtp_port = smtp_port or preset.smtp_port
        resolved_smtp_sec: SecurityMode = smtp_security or preset.smtp_security
        resolved_imap_host = imap_host or preset.imap_host
        resolved_imap_port = imap_port or preset.imap_port
        resolved_drafts = drafts_mailbox or preset.drafts_mailbox
    else:
        if not smtp_host:
            raise AccountStoreError(
                f"Could not infer SMTP host for {email}. Pass --provider or --smtp-host."
            )
        resolved_smtp_host = smtp_host
        resolved_smtp_port = smtp_port or 587
        resolved_smtp_sec = smtp_security or "starttls"
        resolved_imap_host = imap_host or (
            "imap." + smtp_host[5:] if smtp_host.lower().startswith("smtp.") else smtp_host
        )
        resolved_imap_port = imap_port or 993
        resolved_drafts = drafts_mailbox

    clean_email = email.strip()
    return AccountProfile(
        name=name.strip(),
        email=clean_email,
        from_name=(from_name or clean_email).strip(),
        username=(username or clean_email).strip(),
        password=password,
        provider=resolved_provider,
        smtp_host=resolved_smtp_host,
        smtp_port=resolved_smtp_port,
        smtp_security=resolved_smtp_sec,
        imap_host=resolved_imap_host,
        imap_port=resolved_imap_port,
        reply_to=reply_to.strip() if reply_to else clean_email,
        drafts_mailbox=resolved_drafts,
        unsubscribe_url=unsubscribe_url,
        unsubscribe_email=unsubscribe_email,
        oauth_access_token=oauth_access_token,
        oauth_refresh_token=oauth_refresh_token,
        oauth_client_id=oauth_client_id,
        oauth_client_secret=oauth_client_secret,
        oauth_token_uri=oauth_token_uri,
        oauth_token_expiry=oauth_token_expiry,
    )


def upsert_account(
    profile: AccountProfile,
    *,
    set_default: bool = False,
    path: Path | None = None,
) -> None:
    """Save or update an account profile."""
    target_path = path or DEFAULT_ACCOUNTS_PATH
    store = _read_store(target_path)
    store["accounts"][profile.name] = profile.to_dict()
    if set_default or not store.get("default"):
        store["default"] = profile.name
    _write_store(target_path, store)


def list_accounts(
    path: Path | None = None,
) -> tuple[str | None, list[AccountProfile]]:
    """Return (default_name, profiles)."""
    store = _read_store(path or DEFAULT_ACCOUNTS_PATH)
    default_name = store.get("default")
    profiles = [
        AccountProfile.from_dict(name, raw)
        for name, raw in sorted(store.get("accounts", {}).items())
    ]
    return default_name, profiles


def get_account(
    name: str | None = None,
    *,
    path: Path | None = None,
) -> AccountProfile | None:
    """Fetch a named account profile, or the default account if name is None."""
    store = _read_store(path or DEFAULT_ACCOUNTS_PATH)
    accounts = store.get("accounts", {})
    target = name or store.get("default")
    if not target:
        return None
    if target not in accounts:
        if name is not None:
            raise AccountStoreError(f"Account profile not found: {name!r}")
        return None
    return AccountProfile.from_dict(target, accounts[target])


def set_default_account(name: str, *, path: Path | None = None) -> None:
    """Set an existing account profile as the default."""
    target_path = path or DEFAULT_ACCOUNTS_PATH
    store = _read_store(target_path)
    if name not in store.get("accounts", {}):
        raise AccountStoreError(f"Account profile not found: {name!r}")
    store["default"] = name
    _write_store(target_path, store)


def remove_account(name: str, *, path: Path | None = None) -> bool:
    """Remove a saved account profile."""
    target_path = path or DEFAULT_ACCOUNTS_PATH
    store = _read_store(target_path)
    accounts = store.get("accounts", {})
    if name not in accounts:
        return False
    del accounts[name]
    if store.get("default") == name:
        store["default"] = next(iter(sorted(accounts)), None)
    _write_store(target_path, store)
    return True
