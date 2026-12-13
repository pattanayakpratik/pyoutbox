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
from pyoutbox.imap_client import ImapDraftTransport, ServerDraftSummary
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
    run_campaign_send,
    send_quick_email,
    send_server_drafts,
    send_test_email,
)
from pyoutbox.single_mail import ParsedSingleMail, SingleMailParseError, load_single_mail_file
from pyoutbox.smtp_client import SmtpDeliveryError, SmtpTransport, build_mime_message

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "AccountProfile",
    "AppConfig",
    "Campaign",
    "CampaignSendError",
    "ConfigError",
    "DeliveryRecord",
    "ImapConfig",
    "ImapDraftTransport",
    "ImportReport",
    "MailDatabase",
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
    "export_recipients",
    "get_account",
    "list_accounts",
    "load_config",
    "load_recipients",
    "load_single_mail_file",
    "remove_account",
    "run_campaign_send",
    "send_quick_email",
    "send_server_drafts",
    "send_test_email",
    "set_default_account",
    "upsert_account",
]
