"""IMAP transport for saving rendered emails as drafts (e.g., Gmail Drafts)."""

from __future__ import annotations

import email.policy
import imaplib
import re
import time
from email.message import EmailMessage
from types import TracebackType

from mail_automation.models import ImapConfig
from mail_automation.smtp_client import SmtpDeliveryError

_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')


def _unquote_mailbox(raw_name: str) -> str:
    stripped = raw_name.strip()
    if len(stripped) >= 2 and stripped.startswith('"') and stripped.endswith('"'):
        return stripped[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return stripped


def _quote_mailbox(name: str) -> str:
    if name.startswith('"') and name.endswith('"'):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def parse_drafts_mailbox(list_entries: list[bytes | str], *, host: str = "") -> str:
    """Select the Drafts mailbox from IMAP LIST responses using RFC 6154 \\Drafts."""
    parsed: list[tuple[set[str], str]] = []
    for raw in list_entries:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        match = _LIST_LINE_RE.match(line.strip())
        if not match:
            continue
        flags = {flag.lower() for flag in match.group("flags").split()}
        name = _unquote_mailbox(match.group("name"))
        parsed.append((flags, name))

    for flags, name in parsed:
        if "\\drafts" in flags:
            return name

    for _, name in parsed:
        lowered = name.lower()
        if lowered == "drafts" or lowered.endswith("/drafts") or lowered.endswith(".drafts"):
            return name

    return "[Gmail]/Drafts" if "gmail" in host.lower() else "Drafts"


class ImapDraftTransport:
    """Context-managed IMAP client that saves MIME messages to the Drafts folder."""

    def __init__(self, config: ImapConfig) -> None:
        self.config = config
        self._client: imaplib.IMAP4_SSL | None = None
        self._drafts_mailbox: str | None = config.drafts_mailbox

    def __enter__(self) -> "ImapDraftTransport":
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
        """Connect over TLS, authenticate, and resolve the Drafts mailbox."""
        if self._client is not None:
            return
        try:
            client = imaplib.IMAP4_SSL(
                self.config.host,
                self.config.port,
                timeout=self.config.timeout_seconds,
            )
            if self.config.username:
                client.login(self.config.username, self.config.password)

            if not self._drafts_mailbox:
                typ, entries = client.list()
                if typ == "OK" and entries:
                    self._drafts_mailbox = parse_drafts_mailbox(
                        [e for e in entries if e is not None],
                        host=self.config.host,
                    )
                else:
                    self._drafts_mailbox = (
                        "[Gmail]/Drafts"
                        if "gmail" in self.config.host.lower()
                        else "Drafts"
                    )
            self._client = client
        except imaplib.IMAP4.error as exc:
            raise SmtpDeliveryError(
                f"IMAP authentication or setup failed for {self.config.username!r}: {exc}",
                transient=False,
            ) from exc
        except (OSError, TimeoutError) as exc:
            raise SmtpDeliveryError(
                f"IMAP connection failed to {self.config.host}:{self.config.port}: {exc}",
                transient=True,
            ) from exc

    def close(self) -> None:
        """Close the IMAP session cleanly."""
        if self._client is not None:
            try:
                self._client.logout()
            except Exception:
                pass
            finally:
                self._client = None

    def send_message(self, message: EmailMessage) -> None:
        """Append the MIME message as a Draft in the user's Drafts mailbox."""
        if self._client is None:
            self.connect()
        assert self._client is not None
        assert self._drafts_mailbox is not None

        payload = message.as_bytes(policy=email.policy.SMTP)
        mailbox = _quote_mailbox(self._drafts_mailbox)
        try:
            typ, resp = self._client.append(
                mailbox,
                "(\\Draft)",
                imaplib.Time2Internaldate(time.time()),
                payload,
            )
            if typ != "OK":
                raise SmtpDeliveryError(
                    f"IMAP APPEND to {self._drafts_mailbox!r} failed: {resp!r}",
                    transient=False,
                )
        except imaplib.IMAP4.abort as exc:
            self.close()
            raise SmtpDeliveryError(
                f"Transient IMAP connection abort: {exc}", transient=True
            ) from exc
        except (OSError, TimeoutError) as exc:
            self.close()
            raise SmtpDeliveryError(
                f"Transient IMAP transport error: {exc}", transient=True
            ) from exc
        except imaplib.IMAP4.error as exc:
            raise SmtpDeliveryError(f"IMAP error: {exc}", transient=False) from exc
