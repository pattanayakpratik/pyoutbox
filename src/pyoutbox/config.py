"""Configuration loading and validation from environment variables and .env files."""

from __future__ import annotations

import math
import os
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values

from pyoutbox.accounts import (
    DEFAULT_ACCOUNTS_PATH,
    AccountProfile,
    AccountStoreError,
    get_account,
    upsert_account,
)
from pyoutbox.models import AppConfig, ImapConfig, SecurityMode, SenderIdentity, SmtpConfig
from pyoutbox.oauth import (
    GOOGLE_TOKEN_URI,
    OAuthTokenError,
    is_token_expired,
    refresh_google_access_token,
)
from pyoutbox.providers import detect_provider, get_provider_preset

DEFAULT_DB_PATH = Path("pyoutbox.db")
DEFAULT_USER_DB_PATH = Path.home() / ".pyoutbox" / "pyoutbox.db"
GLOBAL_ENV_PATH = Path.home() / ".pyoutbox" / ".env"
PROJECT_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"
VALID_SECURITY_MODES: tuple[SecurityMode, ...] = ("starttls", "ssl", "none")


class ConfigError(ValueError):
    """Raised when required configuration values are missing or invalid."""


def resolve_env_file(env_file: Path | None) -> Path:
    """Resolve explicit .env path or fall back to local, user-global, then project .env."""
    if env_file is not None:
        return env_file
    for candidate in (Path(".env"), GLOBAL_ENV_PATH, PROJECT_ENV_PATH):
        if candidate.is_file():
            return candidate
    return Path(".env")


def _ensure_fresh_oauth_profile(
    acct: AccountProfile, *, accounts_path: Path
) -> AccountProfile:
    if not (acct.oauth_refresh_token and acct.oauth_client_id and acct.oauth_client_secret):
        return acct
    if acct.oauth_access_token and not is_token_expired(acct.oauth_token_expiry):
        return acct
    try:
        new_token, new_expiry = refresh_google_access_token(
            refresh_token=acct.oauth_refresh_token,
            client_id=acct.oauth_client_id,
            client_secret=acct.oauth_client_secret,
            token_uri=acct.oauth_token_uri or GOOGLE_TOKEN_URI,
        )
    except OAuthTokenError as exc:
        raise ConfigError(str(exc)) from exc
    updated = replace(
        acct,
        oauth_access_token=new_token,
        oauth_token_expiry=new_expiry,
    )
    try:
        upsert_account(updated, path=accounts_path)
    except AccountStoreError:
        pass
    return updated


def _read_env_sources(
    env_file: Path | None,
    environ: Mapping[str, str] | None,
    *,
    profile: str | None = None,
    accounts_file: Path | None = None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    target_accounts = accounts_file or DEFAULT_ACCOUNTS_PATH

    if profile is not None:
        try:
            acct = get_account(profile, path=target_accounts)
        except AccountStoreError as exc:
            raise ConfigError(str(exc)) from exc
        assert acct is not None
        acct = _ensure_fresh_oauth_profile(acct, accounts_path=target_accounts)
        # Still honor PYOUTBOX_DB_PATH from .env if present
        fallback_env = resolve_env_file(env_file)
        if fallback_env.exists():
            db_val = dotenv_values(fallback_env).get("PYOUTBOX_DB_PATH")
            if db_val:
                merged["PYOUTBOX_DB_PATH"] = db_val
        merged.update(acct.to_env_dict())
    elif env_file is not None:
        if env_file.exists():
            for key, value in dotenv_values(env_file).items():
                if value is not None:
                    merged[key] = value
    else:
        default_acct = None
        if environ is None or accounts_file is not None:
            try:
                default_acct = get_account(None, path=target_accounts)
            except AccountStoreError as exc:
                raise ConfigError(str(exc)) from exc
        if default_acct is not None:
            default_acct = _ensure_fresh_oauth_profile(
                default_acct, accounts_path=target_accounts
            )
            fallback_env = resolve_env_file(None)
            if fallback_env.exists():
                db_val = dotenv_values(fallback_env).get("PYOUTBOX_DB_PATH")
                if db_val:
                    merged["PYOUTBOX_DB_PATH"] = db_val
            merged.update(default_acct.to_env_dict())
        else:
            target_env = resolve_env_file(None)
            if target_env.exists():
                for key, value in dotenv_values(target_env).items():
                    if value is not None:
                        merged[key] = value

    source = os.environ if environ is None else environ
    for key, value in source.items():
        merged[key] = value
    return merged


def _derive_imap_host(smtp_host: str) -> str:
    lowered = smtp_host.lower()
    if lowered == "smtp.office365.com":
        return "outlook.office365.com"
    if lowered.startswith("smtp."):
        return "imap." + smtp_host[5:]
    return smtp_host


def load_config(
    *,
    env_file: Path | None = None,
    db_path_override: Path | None = None,
    environ: Mapping[str, str] | None = None,
    profile: str | None = None,
    accounts_file: Path | None = None,
    require_smtp: bool = False,
    require_imap: bool = False,
    require_sender: bool = False,
) -> AppConfig:
    """Load application config from account profiles, .env, and environment variables."""
    env = _read_env_sources(
        env_file, environ, profile=profile, accounts_file=accounts_file
    )

    raw_db = env.get("PYOUTBOX_DB_PATH", "").strip()
    db_path = db_path_override or (Path(raw_db) if raw_db else DEFAULT_DB_PATH)

    from_name = env.get("PYOUTBOX_FROM_NAME", "").strip()
    from_email = env.get("PYOUTBOX_FROM_EMAIL", "").strip()
    reply_to = env.get("PYOUTBOX_REPLY_TO", "").strip() or None
    unsubscribe_url = env.get("PYOUTBOX_UNSUBSCRIBE_URL", "").strip() or None
    unsubscribe_email = env.get("PYOUTBOX_UNSUBSCRIBE_EMAIL", "").strip() or None

    detected_provider = detect_provider(from_email) if from_email else None
    preset = get_provider_preset(detected_provider) if detected_provider else None

    host = env.get("PYOUTBOX_SMTP_HOST", "").strip() or (preset.smtp_host if preset else "")
    raw_port = env.get("PYOUTBOX_SMTP_PORT", "").strip() or (
        str(preset.smtp_port) if preset else "587"
    )
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError(f"Invalid PYOUTBOX_SMTP_PORT: {raw_port!r}") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"PYOUTBOX_SMTP_PORT out of range (1-65535): {port}")

    raw_security = (
        env.get("PYOUTBOX_SMTP_SECURITY", "").strip().lower()
        or (preset.smtp_security if preset else "starttls")
    )
    if raw_security not in VALID_SECURITY_MODES:
        raise ConfigError(
            f"Invalid PYOUTBOX_SMTP_SECURITY: {raw_security!r}. "
            f"Expected one of: {', '.join(VALID_SECURITY_MODES)}."
        )
    security: SecurityMode = raw_security  # type: ignore[assignment]

    raw_timeout = env.get("PYOUTBOX_SMTP_TIMEOUT", "30").strip()
    try:
        timeout = float(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"Invalid PYOUTBOX_SMTP_TIMEOUT: {raw_timeout!r}") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError("PYOUTBOX_SMTP_TIMEOUT must be a finite positive number.")

    username = env.get("PYOUTBOX_SMTP_USERNAME", "").strip() or from_email
    password = env.get("PYOUTBOX_SMTP_PASSWORD", "")
    oauth_token = env.get("PYOUTBOX_OAUTH_ACCESS_TOKEN", "").strip() or None

    if require_smtp and not host:
        raise ConfigError("PYOUTBOX_SMTP_HOST is required for sending email.")

    if require_sender and not from_email:
        raise ConfigError("PYOUTBOX_FROM_EMAIL is required to identify the sender.")

    imap_host = (
        env.get("PYOUTBOX_IMAP_HOST", "").strip()
        or (preset.imap_host if preset else "")
        or _derive_imap_host(host)
    )
    raw_imap_port = env.get("PYOUTBOX_IMAP_PORT", "").strip() or (
        str(preset.imap_port) if preset else "993"
    )
    try:
        imap_port = int(raw_imap_port)
    except ValueError as exc:
        raise ConfigError(f"Invalid PYOUTBOX_IMAP_PORT: {raw_imap_port!r}") from exc
    if not (1 <= imap_port <= 65535):
        raise ConfigError(f"PYOUTBOX_IMAP_PORT out of range (1-65535): {imap_port}")

    imap_username = env.get("PYOUTBOX_IMAP_USERNAME", "").strip() or username
    imap_password = env.get("PYOUTBOX_IMAP_PASSWORD", "") or password
    imap_drafts_mailbox = env.get("PYOUTBOX_IMAP_DRAFTS_MAILBOX", "").strip() or None

    if require_imap and not imap_host:
        raise ConfigError("PYOUTBOX_IMAP_HOST (or PYOUTBOX_SMTP_HOST) is required for saving drafts.")

    return AppConfig(
        smtp=SmtpConfig(
            host=host,
            port=port,
            username=username,
            password=password,
            security=security,
            timeout_seconds=timeout,
            oauth_token=oauth_token,
        ),
        imap=ImapConfig(
            host=imap_host,
            port=imap_port,
            username=imap_username,
            password=imap_password,
            drafts_mailbox=imap_drafts_mailbox,
            timeout_seconds=timeout,
            oauth_token=oauth_token,
        ),
        sender=SenderIdentity(
            from_name=from_name or from_email,
            from_email=from_email,
            reply_to=reply_to,
            unsubscribe_url=unsubscribe_url,
            unsubscribe_email=unsubscribe_email,
        ),
        db_path=db_path,
    )
