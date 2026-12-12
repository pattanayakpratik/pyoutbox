"""Configuration loading and validation from environment variables and .env files."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

from dotenv import dotenv_values

from mail_automation.models import AppConfig, ImapConfig, SecurityMode, SenderIdentity, SmtpConfig

DEFAULT_DB_PATH = Path("mailauto.db")
GLOBAL_ENV_PATH = Path.home() / ".mailauto" / ".env"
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


def _read_env_sources(env_file: Path | None, environ: Mapping[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    target_env = resolve_env_file(env_file)
    if target_env.exists():
        for key, value in dotenv_values(target_env).items():
            if value is not None:
                merged[key] = value
    source = os.environ if environ is None else environ
    for key, value in source.items():
        merged[key] = value
    return merged


def _derive_imap_host(smtp_host: str) -> str:
    if smtp_host.lower().startswith("smtp."):
        return "imap." + smtp_host[5:]
    return smtp_host


def load_config(
    *,
    env_file: Path | None = None,
    db_path_override: Path | None = None,
    environ: Mapping[str, str] | None = None,
    require_smtp: bool = False,
    require_imap: bool = False,
    require_sender: bool = False,
) -> AppConfig:
    """Load application config from .env and environment variables."""
    env = _read_env_sources(env_file, environ)

    raw_db = env.get("MAILAUTO_DB_PATH", "").strip()
    db_path = db_path_override or (Path(raw_db) if raw_db else DEFAULT_DB_PATH)

    host = env.get("MAILAUTO_SMTP_HOST", "").strip()
    raw_port = env.get("MAILAUTO_SMTP_PORT", "587").strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ConfigError(f"Invalid MAILAUTO_SMTP_PORT: {raw_port!r}") from exc
    if not (1 <= port <= 65535):
        raise ConfigError(f"MAILAUTO_SMTP_PORT out of range (1-65535): {port}")

    raw_security = env.get("MAILAUTO_SMTP_SECURITY", "starttls").strip().lower()
    if raw_security not in VALID_SECURITY_MODES:
        raise ConfigError(
            f"Invalid MAILAUTO_SMTP_SECURITY: {raw_security!r}. "
            f"Expected one of: {', '.join(VALID_SECURITY_MODES)}."
        )
    security: SecurityMode = raw_security  # type: ignore[assignment]

    raw_timeout = env.get("MAILAUTO_SMTP_TIMEOUT", "30").strip()
    try:
        timeout = float(raw_timeout)
    except ValueError as exc:
        raise ConfigError(f"Invalid MAILAUTO_SMTP_TIMEOUT: {raw_timeout!r}") from exc
    if timeout <= 0:
        raise ConfigError("MAILAUTO_SMTP_TIMEOUT must be positive.")

    username = env.get("MAILAUTO_SMTP_USERNAME", "").strip()
    password = env.get("MAILAUTO_SMTP_PASSWORD", "")

    if require_smtp and not host:
        raise ConfigError("MAILAUTO_SMTP_HOST is required for sending email.")

    from_name = env.get("MAILAUTO_FROM_NAME", "").strip()
    from_email = env.get("MAILAUTO_FROM_EMAIL", "").strip()
    reply_to = env.get("MAILAUTO_REPLY_TO", "").strip() or None
    unsubscribe_url = env.get("MAILAUTO_UNSUBSCRIBE_URL", "").strip() or None
    unsubscribe_email = env.get("MAILAUTO_UNSUBSCRIBE_EMAIL", "").strip() or None

    if require_sender and not from_email:
        raise ConfigError("MAILAUTO_FROM_EMAIL is required to identify the sender.")

    imap_host = env.get("MAILAUTO_IMAP_HOST", "").strip() or _derive_imap_host(host)
    raw_imap_port = env.get("MAILAUTO_IMAP_PORT", "993").strip()
    try:
        imap_port = int(raw_imap_port)
    except ValueError as exc:
        raise ConfigError(f"Invalid MAILAUTO_IMAP_PORT: {raw_imap_port!r}") from exc
    if not (1 <= imap_port <= 65535):
        raise ConfigError(f"MAILAUTO_IMAP_PORT out of range (1-65535): {imap_port}")

    imap_username = env.get("MAILAUTO_IMAP_USERNAME", "").strip() or username
    imap_password = env.get("MAILAUTO_IMAP_PASSWORD", "") or password
    imap_drafts_mailbox = env.get("MAILAUTO_IMAP_DRAFTS_MAILBOX", "").strip() or None

    if require_imap and not imap_host:
        raise ConfigError("MAILAUTO_IMAP_HOST (or MAILAUTO_SMTP_HOST) is required for saving drafts.")

    return AppConfig(
        smtp=SmtpConfig(
            host=host,
            port=port,
            username=username,
            password=password,
            security=security,
            timeout_seconds=timeout,
        ),
        imap=ImapConfig(
            host=imap_host,
            port=imap_port,
            username=imap_username,
            password=imap_password,
            drafts_mailbox=imap_drafts_mailbox,
            timeout_seconds=timeout,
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
