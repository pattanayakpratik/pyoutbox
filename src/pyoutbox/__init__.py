"""PyOutbox — CLI and Python library for single/bulk emails, profiles, and IMAP drafts."""

from pyoutbox.accounts import (
    AccountProfile,
    build_account_profile,
    get_account,
    list_accounts,
    remove_account,
    set_default_account,
    upsert_account,
)
from pyoutbox.config import ConfigError, load_config
from pyoutbox.db import MailDatabase
from pyoutbox.diagnostics import (
    CheckResult,
    extract_bounced_emails,
    run_doctor,
    sync_bounces_from_imap,
)
from pyoutbox.oauth import (
    OAuthCredentials,
    OAuthTokenError,
    format_xoauth2_string,
    is_token_expired,
    refresh_google_access_token,
)
from pyoutbox.imap_client import (
    FullMailMessage,
    ImapClient,
    ImapDraftTransport,
    MailAttachment,
    MailFolder,
    MailSummary,
    ServerDraftSummary,
)
from pyoutbox.models import (
    AppConfig,
    Campaign,
    DeliveryRecord,
    ImapConfig,
    ImportReport,
    Recipient,
    SendSummary,
    SenderIdentity,
    SmtpConfig,
)
from pyoutbox.recipients import export_recipients, load_recipients
from pyoutbox.sender import (
    CampaignSendError,
    create_followup_campaign,
    parse_jitter,
    reply_to_message,
    run_campaign_send,
    send_quick_email,
    send_server_drafts,
    send_test_email,
)
from pyoutbox.single_mail import ParsedSingleMail, SingleMailParseError, load_single_mail_file
from pyoutbox.smtp_client import SmtpDeliveryError, SmtpTransport, build_mime_message

__version__ = "0.1.4"

__all__ = [
    "__version__",
    "AccountProfile",
    "AppConfig",
    "Campaign",
    "CampaignSendError",
    "CheckResult",
    "ConfigError",
    "DeliveryRecord",
    "FullMailMessage",
    "ImapClient",
    "ImapConfig",
    "ImapDraftTransport",
    "ImportReport",
    "MailAttachment",
    "MailDatabase",
    "MailFolder",
    "MailSummary",
    "OAuthCredentials",
    "OAuthTokenError",
    "ParsedSingleMail",
    "Recipient",
    "SendSummary",
    "SenderIdentity",
    "ServerDraftSummary",
    "SingleMailParseError",
    "SmtpConfig",
    "SmtpDeliveryError",
    "SmtpTransport",
    "build_account_profile",
    "build_mime_message",
    "create_followup_campaign",
    "export_recipients",
    "extract_bounced_emails",
    "format_xoauth2_string",
    "get_account",
    "is_token_expired",
    "list_accounts",
    "load_config",
    "load_recipients",
    "load_single_mail_file",
    "parse_jitter",
    "refresh_google_access_token",
    "remove_account",
    "reply_to_message",
    "run_campaign_send",
    "run_doctor",
    "send_quick_email",
    "send_server_drafts",
    "send_test_email",
    "set_default_account",
    "sync_bounces_from_imap",
    "upsert_account",
]
