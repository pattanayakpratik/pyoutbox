"""IMAP transport for saving rendered emails as drafts (e.g., Gmail Drafts)."""

from __future__ import annotations

import email
import email.policy
import imaplib
import re
import time
from dataclasses import dataclass
from email.message import EmailMessage
from types import TracebackType
from typing import Sequence

from mail_automation.models import ImapConfig
from mail_automation.smtp_client import SmtpDeliveryError

_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(r"\bUID\s+(\d+)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ServerDraftSummary:
    """Metadata for a draft stored in the mail server's Drafts folder."""

    uid: str
    message_id: str
    to: str
    cc: str
    subject: str
    date: str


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
            hdr_msg = email.message_from_bytes(item[1], policy=email.policy.default)
            hdr_id = str(hdr_msg.get("Message-ID") or "").strip()
            hdr_subj = str(hdr_msg.get("Subject") or "").strip()
            hdr_to = str(hdr_msg.get("To") or "").strip().lower()

            matched = bool(hdr_id and hdr_id in msg_ids) or any(
                (t_email in hdr_to) and (t_subj == hdr_subj)
                for t_email, t_subj in to_subject_pairs
            )
            if matched:
                seq_to_delete.append(seq_num)

        if seq_to_delete:
            self._client.store(",".join(seq_to_delete), "+FLAGS", "(\\Deleted)")
            self._client.expunge()
        return len(seq_to_delete)

    def _search_all_uids(self, *, readonly: bool = True) -> list[str]:
        if self._client is None:
            self.connect()
        assert self._client is not None
        assert self._drafts_mailbox is not None
        mailbox = _quote_mailbox(self._drafts_mailbox)
        typ, _ = self._client.select(mailbox, readonly=readonly)
        if typ != "OK":
            return []
        typ, data = self._client.uid("search", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return []
        return [u for u in data[0].decode("ascii", errors="ignore").split() if u]

    def list_server_drafts(self, *, limit: int = 50) -> list[ServerDraftSummary]:
        """List drafts currently stored in the server Drafts folder (newest first)."""
        uids = self._search_all_uids(readonly=True)
        if not uids:
            return []
        selected = uids[-limit:] if limit > 0 else uids
        assert self._client is not None
        typ, fetched = self._client.uid(
            "fetch",
            ",".join(selected),
            "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID TO CC SUBJECT DATE)])",
        )
        if typ != "OK" or not fetched:
            return []

        results: list[ServerDraftSummary] = []
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("ascii", errors="ignore")
            uid_match = _UID_RE.search(meta)
            if not uid_match:
                continue
            hdr = email.message_from_bytes(item[1], policy=email.policy.default)
            results.append(
                ServerDraftSummary(
                    uid=uid_match.group(1),
                    message_id=str(hdr.get("Message-ID") or "").strip(),
                    to=str(hdr.get("To") or "").strip(),
                    cc=str(hdr.get("Cc") or "").strip(),
                    subject=str(hdr.get("Subject") or "").strip(),
                    date=str(hdr.get("Date") or "").strip(),
                )
            )
        results.reverse()
        return results

    def fetch_raw_drafts(
        self, uids: Sequence[str] | None = None
    ) -> list[tuple[str, bytes]]:
        """Fetch raw RFC 822 message bytes for selected (or all) server drafts."""
        target_uids = list(uids) if uids is not None else self._search_all_uids(readonly=True)
        if not target_uids:
            return []
        if uids is not None:
            if self._client is None:
                self.connect()
            assert self._client is not None
            assert self._drafts_mailbox is not None
            typ, _ = self._client.select(_quote_mailbox(self._drafts_mailbox), readonly=True)
            if typ != "OK":
                return []
        assert self._client is not None
        typ, fetched = self._client.uid("fetch", ",".join(target_uids), "(BODY.PEEK[])")
        if typ != "OK" or not fetched:
            return []

        raw_list: list[tuple[str, bytes]] = []
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("ascii", errors="ignore")
            uid_match = _UID_RE.search(meta)
            if uid_match:
                raw_list.append((uid_match.group(1), item[1]))
        return raw_list

    def delete_drafts_by_uid(self, uids: Sequence[str]) -> int:
        """Delete drafts by IMAP UID from the server Drafts folder."""
        clean_uids = [u.strip() for u in uids if u.strip()]
        if not clean_uids:
            return 0
        if self._client is None:
            self.connect()
        assert self._client is not None
        assert self._drafts_mailbox is not None
        typ, _ = self._client.select(_quote_mailbox(self._drafts_mailbox), readonly=False)
        if typ != "OK":
            return 0
        typ, _ = self._client.uid("store", ",".join(clean_uids), "+FLAGS", "(\\Deleted)")
        if typ != "OK":
            return 0
        self._client.expunge()
        return len(clean_uids)
