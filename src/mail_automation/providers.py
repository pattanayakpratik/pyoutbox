"""Built-in SMTP and IMAP presets for common email providers."""

from __future__ import annotations

from dataclasses import dataclass

from mail_automation.models import SecurityMode


@dataclass(frozen=True)
class ProviderPreset:
    """Default SMTP and IMAP settings for an email provider."""

    name: str
    smtp_host: str
    smtp_port: int
    smtp_security: SecurityMode
    imap_host: str
    imap_port: int
    drafts_mailbox: str | None = None


PROVIDERS: dict[str, ProviderPreset] = {
    "gmail": ProviderPreset(
        name="gmail",
        smtp_host="smtp.gmail.com",
        smtp_port=587,
        smtp_security="starttls",
        imap_host="imap.gmail.com",
        imap_port=993,
        drafts_mailbox="[Gmail]/Drafts",
    ),
    "outlook": ProviderPreset(
        name="outlook",
        smtp_host="smtp.office365.com",
        smtp_port=587,
        smtp_security="starttls",
        imap_host="outlook.office365.com",
        imap_port=993,
        drafts_mailbox="Drafts",
    ),
    "yahoo": ProviderPreset(
        name="yahoo",
        smtp_host="smtp.mail.yahoo.com",
        smtp_port=465,
        smtp_security="ssl",
        imap_host="imap.mail.yahoo.com",
        imap_port=993,
        drafts_mailbox="Draft",
    ),
    "zoho": ProviderPreset(
        name="zoho",
        smtp_host="smtp.zoho.com",
        smtp_port=587,
        smtp_security="starttls",
        imap_host="imap.zoho.com",
        imap_port=993,
        drafts_mailbox="Drafts",
    ),
    "icloud": ProviderPreset(
        name="icloud",
        smtp_host="smtp.mail.me.com",
        smtp_port=587,
        smtp_security="starttls",
        imap_host="imap.mail.me.com",
        imap_port=993,
        drafts_mailbox="Drafts",
    ),
}

_DOMAIN_MAP: dict[str, str] = {
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "outlook.com": "outlook",
    "hotmail.com": "outlook",
    "live.com": "outlook",
    "msn.com": "outlook",
    "office365.com": "outlook",
    "yahoo.com": "yahoo",
    "ymail.com": "yahoo",
    "yahoo.co.in": "yahoo",
    "zoho.com": "zoho",
    "zohomail.com": "zoho",
    "zohomail.in": "zoho",
    "icloud.com": "icloud",
    "me.com": "icloud",
    "mac.com": "icloud",
}


def detect_provider(email_address: str) -> str | None:
    """Infer provider preset name from an email domain if recognized."""
    _, _, domain = email_address.strip().lower().partition("@")
    return _DOMAIN_MAP.get(domain)


def get_provider_preset(name: str) -> ProviderPreset:
    """Return a known ProviderPreset or raise ValueError."""
    key = name.strip().lower()
    if key not in PROVIDERS:
        supported = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"Unknown provider {name!r}. Supported presets: {supported}, custom")
    return PROVIDERS[key]
