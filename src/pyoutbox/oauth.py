"""Optional OAuth2 / XOAUTH2 helpers (requires `pip install 'pyoutbox[oauth]'` for browser login)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

DEFAULT_GMAIL_SCOPES: tuple[str, ...] = ("https://mail.google.com/",)
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"


class OAuthTokenError(RuntimeError):
    """Raised when OAuth2 setup, optional dependencies, or token refresh fails."""


@dataclass(frozen=True)
class OAuthCredentials:
    """OAuth2 tokens and client metadata persisted for automatic silent refresh."""

    access_token: str
    refresh_token: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    token_uri: str = GOOGLE_TOKEN_URI
    expiry: str | None = None


def format_xoauth2_string(username: str, access_token: str) -> bytes:
    """Format an RFC-compliant SASL XOAUTH2 authentication string."""
    clean_user = username.strip()
    clean_token = access_token.strip()
    if not clean_user:
        raise OAuthTokenError("Username is required for XOAUTH2 authentication.")
    if not clean_token:
        raise OAuthTokenError("Access token is required for XOAUTH2 authentication.")
    if any(ch in clean_user for ch in ("\x01", "\r", "\n")):
        raise OAuthTokenError("Username contains invalid control characters for XOAUTH2.")
    if any(ch in clean_token for ch in ("\x01", "\r", "\n")):
        raise OAuthTokenError("Access token contains invalid control characters for XOAUTH2.")
    return f"user={clean_user}\x01auth=Bearer {clean_token}\x01\x01".encode("utf-8")


def is_token_expired(
    expiry_iso: str | None,
    *,
    skew_seconds: int = 120,
    now: datetime | None = None,
) -> bool:
    """Return True if expiry_iso is missing, unparseable, or within skew_seconds of now."""
    if not expiry_iso:
        return True
    try:
        expiry_dt = datetime.fromisoformat(expiry_iso)
        if expiry_dt.tzinfo is None:
            expiry_dt = expiry_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    reference = now or datetime.now(timezone.utc)
    return expiry_dt <= (reference + timedelta(seconds=skew_seconds))


def _default_form_post(url: str, form_data: dict[str, str]) -> dict[str, object]:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise OAuthTokenError(f"OAuth2 token refresh failed (HTTP {exc.code}).") from exc
    except (OSError, TimeoutError) as exc:
        raise OAuthTokenError(f"OAuth2 token refresh network error: {exc}") from exc
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise OAuthTokenError(f"OAuth2 token endpoint returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise OAuthTokenError("OAuth2 token endpoint returned unexpected payload.")
    return parsed


def refresh_google_access_token(
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str,
    token_uri: str = GOOGLE_TOKEN_URI,
    post_fn: Callable[[str, dict[str, str]], dict[str, object]] | None = None,
    now: datetime | None = None,
) -> tuple[str, str | None]:
    """Exchange a saved OAuth2 refresh token for a fresh access token using stdlib HTTP."""
    if not (refresh_token and client_id and client_secret):
        raise OAuthTokenError(
            "Refresh token, client_id, and client_secret are required for token refresh."
        )
    poster = post_fn or _default_form_post
    data = poster(
        token_uri or GOOGLE_TOKEN_URI,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
    )
    token = data.get("access_token")
    if not token or not isinstance(token, str):
        err_desc = data.get("error_description") or data.get("error") or "missing access_token"
        raise OAuthTokenError(f"OAuth2 token refresh failed: {err_desc}")

    expiry_iso: str | None = None
    expires_in = data.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        ref = now or datetime.now(timezone.utc)
        expiry_iso = (ref + timedelta(seconds=float(expires_in))).replace(microsecond=0).isoformat()
    return token, expiry_iso


def run_google_oauth_flow(
    client_secrets_file: Path,
    *,
    scopes: tuple[str, ...] = DEFAULT_GMAIL_SCOPES,
    open_browser: bool = True,
) -> OAuthCredentials:
    """Run an interactive browser OAuth2 login for Gmail and return persistable credentials."""
    if not client_secrets_file.is_file():
        raise OAuthTokenError(f"OAuth client secrets file not found: {client_secrets_file}")
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OAuthTokenError(
            "Google OAuth2 requires optional dependency 'google-auth-oauthlib'. "
            "Install with: pip install 'pyoutbox[oauth]'"
        ) from exc

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets_file), list(scopes))
    creds = flow.run_local_server(
        port=0,
        open_browser=open_browser,
        access_type="offline",
        prompt="consent",
        authorization_prompt_message=(
            "\nOpen this link in your browser to authorize PyOutbox:\n{url}\n"
        ),
    )
    token = getattr(creds, "token", None)
    if not token:
        raise OAuthTokenError("OAuth2 flow completed without returning an access token.")

    expiry = getattr(creds, "expiry", None)
    expiry_iso: str | None = None
    if isinstance(expiry, datetime):
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        expiry_iso = expiry.replace(microsecond=0).isoformat()

    return OAuthCredentials(
        access_token=str(token),
        refresh_token=str(creds.refresh_token) if getattr(creds, "refresh_token", None) else None,
        client_id=str(creds.client_id) if getattr(creds, "client_id", None) else None,
        client_secret=str(creds.client_secret) if getattr(creds, "client_secret", None) else None,
        token_uri=str(getattr(creds, "token_uri", None) or GOOGLE_TOKEN_URI),
        expiry=expiry_iso,
    )
