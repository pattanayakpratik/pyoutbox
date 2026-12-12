"""Standard SMTP transport and MIME email construction."""

from __future__ import annotations

import mimetypes
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from types import TracebackType
from typing import Protocol, Sequence

from mail_automation.models import Recipient, SenderIdentity, SmtpConfig
from mail_automation.templates import RenderedMessage


class SmtpDeliveryError(RuntimeError):
    """Base error for SMTP delivery failures."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class MailTransport(Protocol):
    """Protocol for SMTP or test mail transports."""

    def __enter__(self) -> "MailTransport": ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

    def send_message(self, message: EmailMessage) -> None: ...


def build_mime_message(
    *,
    sender: SenderIdentity,
    recipient: Recipient,
    rendered: RenderedMessage,
    attachments: Sequence[Path | str] = (),
    attachment_cache: dict[str, tuple[str, str, str, bytes]] | None = None,
) -> EmailMessage:
    """Construct a standards-compliant MIME message with unsubscribe headers and attachments."""
    msg = EmailMessage()
    msg["From"] = (
        formataddr((sender.from_name, sender.from_email))
        if sender.from_name
        else sender.from_email
    )
    if "," in recipient.email:
        msg["To"] = recipient.email
    else:
        msg["To"] = (
            formataddr((recipient.name, recipient.email))
            if recipient.name
            else recipient.email
        )
    msg["Subject"] = rendered.subject
    if sender.reply_to:
        msg["Reply-To"] = sender.reply_to
    msg["Date"] = formatdate(localtime=True)
    domain = sender.from_email.partition("@")[2] or None
    msg["Message-ID"] = make_msgid(domain=domain)

    unsub_parts: list[str] = []
    if rendered.unsubscribe_email:
        unsub_parts.append(f"<mailto:{rendered.unsubscribe_email}>")
    if rendered.unsubscribe_url:
        unsub_parts.append(f"<{rendered.unsubscribe_url}>")
    if unsub_parts:
        msg["List-Unsubscribe"] = ", ".join(unsub_parts)
    if rendered.unsubscribe_url:
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

    msg.set_content(rendered.text_body, subtype="plain", charset="utf-8")
    if rendered.html_body is not None:
        msg.add_alternative(rendered.html_body, subtype="html", charset="utf-8")

    seen_paths: set[str] = set()
    for raw_path in attachments:
        path = Path(raw_path)
        key = str(path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        cached = attachment_cache.get(key) if attachment_cache is not None else None
        if cached is not None:
            filename, maintype, subtype, data = cached
        else:
            if not path.is_file():
                raise SmtpDeliveryError(
                    f"Attachment file not found: {path}", transient=False
                )
            mime_type, _ = mimetypes.guess_type(path.name)
            if mime_type and "/" in mime_type:
                maintype, subtype = mime_type.split("/", 1)
            else:
                maintype, subtype = "application", "octet-stream"
            filename = path.name
            data = path.read_bytes()
            if attachment_cache is not None:
                attachment_cache[key] = (filename, maintype, subtype, data)
        msg.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype,
            filename=filename,
        )

    return msg


def _is_transient_smtp_code(code: int) -> bool:
    return 400 <= code < 500


class SmtpTransport:
    """Context-managed SMTP client supporting STARTTLS, SSL, and plain connections."""

    def __init__(self, config: SmtpConfig) -> None:
        self.config = config
        self._client: smtplib.SMTP | None = None

    def __enter__(self) -> "SmtpTransport":
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def connect(self) -> None:
        """Open and authenticate the SMTP session."""
        if self._client is not None:
            return
        tls_context = ssl.create_default_context()
        try:
            if self.config.security == "ssl":
                client: smtplib.SMTP = smtplib.SMTP_SSL(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout_seconds,
                    context=tls_context,
                )
            else:
                client = smtplib.SMTP(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout_seconds,
                )
                client.ehlo()
                if self.config.security == "starttls":
                    client.starttls(context=tls_context)
                    client.ehlo()

            if self.config.username:
                client.login(self.config.username, self.config.password)
            self._client = client
        except smtplib.SMTPAuthenticationError as exc:
            raise SmtpDeliveryError(
                f"SMTP authentication failed for user {self.config.username!r} "
                f"(code {exc.smtp_code}).",
                transient=False,
            ) from exc
        except smtplib.SMTPResponseException as exc:
            raise SmtpDeliveryError(
                f"SMTP connection error (code {exc.smtp_code}): {exc.smtp_error!r}",
                transient=_is_transient_smtp_code(exc.smtp_code),
            ) from exc
        except (OSError, smtplib.SMTPException) as exc:
            raise SmtpDeliveryError(
                f"SMTP connection failed to {self.config.host}:{self.config.port}: {exc}",
                transient=True,
            ) from exc

    def close(self) -> None:
        """Close the active SMTP session cleanly."""
        if self._client is not None:
            try:
                self._client.quit()
            except Exception:
                try:
                    self._client.close()
                except Exception:
                    pass
            finally:
                self._client = None

    def send_message(self, message: EmailMessage) -> None:
        """Send a single MIME message over the active SMTP connection."""
        if self._client is None:
            self.connect()
        assert self._client is not None
        try:
            self._client.send_message(message)
        except smtplib.SMTPRecipientsRefused as exc:
            details = "; ".join(
                f"{addr}: {code}" for addr, (code, _) in exc.recipients.items()
            )
            transient = all(_is_transient_smtp_code(code) for code, _ in exc.recipients.values())
            raise SmtpDeliveryError(
                f"Recipient refused ({details})", transient=transient
            ) from exc
        except smtplib.SMTPResponseException as exc:
            raise SmtpDeliveryError(
                f"SMTP error (code {exc.smtp_code}): {exc.smtp_error!r}",
                transient=_is_transient_smtp_code(exc.smtp_code),
            ) from exc
        except (smtplib.SMTPServerDisconnected, OSError, TimeoutError) as exc:
            self.close()
            raise SmtpDeliveryError(
                f"Transient SMTP transport error: {exc}", transient=True
            ) from exc
        except smtplib.SMTPException as exc:
            raise SmtpDeliveryError(f"SMTP error: {exc}", transient=False) from exc
