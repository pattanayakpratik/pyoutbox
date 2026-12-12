"""IMAP transport for saving rendered emails as drafts (e.g., Gmail Drafts)."""

from __future__ import annotations

import email
import email.header
import email.policy
import imaplib
import re
import time
from email.message import EmailMessage
from types import TracebackType
from typing import Sequence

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

    @staticmethod
    def _decode_header_text(raw_value: str | None) -> str:
        if not raw_value:
            return ""
        parts: list[str] = []
        for chunk, charset in email.header.decode_header(raw_value):
            if isinstance(chunk, bytes):
                parts.append(chunk.decode(charset or "utf-8", errors="replace"))
            else:
                parts.append(chunk)
        return "".join(parts).strip()

    def delete_matching_drafts(
        self, targets: Sequence[tuple[str | None, str, str]]
    ) -> int:
        """Delete matching drafts from the Drafts mailbox by Message-ID or (To, Subject)."""
        if not targets:
            return 0
        if self._client is None:
            self.connect()
        assert self._client is not None
        assert self._drafts_mailbox is not None

        mailbox = _quote_mailbox(self._drafts_mailbox)
        typ, count_data = self._client.select(mailbox, readonly=False)
        if typ != "OK":
            return 0
        total_msgs = int((count_data[0] or b"0").decode("ascii", errors="ignore") or 0)
        if total_msgs <= 0:
            return 0

        typ, fetched = self._client.fetch(
            f"1:{total_msgs}", "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT TO)])"
        )
        if typ != "OK" or not fetched:
            return 0

        msg_ids = {m_id.strip() for m_id, _, _ in targets if m_id}
        to_subject_pairs = {
            (to_addr.strip().lower(), subj.strip()) for _, to_addr, subj in targets if to_addr and subj
        }

        seq_to_delete: list[str] = []
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("ascii", errors="ignore")
            seq_match = re.match(r"^(\d+)\s", meta.strip())
            if not seq_match:
                continue
            seq_num = seq_match.group(1)
            hdr_msg = email.message_from_bytes(item[1])
            hdr_id = (hdr_msg.get("Message-ID") or "").strip()
            hdr_subj = self._decode_header_text(hdr_msg.get("Subject"))
            hdr_to = self._decode_header_text(hdr_msg.get("To")).lower()

            matched = bool(hdr_id and hdr_id in msg_ids) or any(
                (t_email in hdr_to) and (t_subj == hdr_subj)
                for t_email, t_subj in to_subject_pairs
            )
            if matched:
                seq_to_delete.append(seq_num)

        for seq_num in seq_to_delete:
            self._client.store(seq_num, "+FLAGS", "(\\Deleted)")
        if seq_to_delete:
            self._client.expunge()
        return len(seq_to_delete)
