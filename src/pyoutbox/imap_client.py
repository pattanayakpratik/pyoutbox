"""IMAP transport for saving rendered emails as drafts (e.g., Gmail Drafts)."""

from __future__ import annotations

import email
import email.policy
import email.utils
import imaplib
import re
import time
from dataclasses import dataclass
from email.message import EmailMessage, Message
from pathlib import Path
from types import TracebackType
from typing import Sequence

from pyoutbox.models import ImapConfig
from pyoutbox.oauth import OAuthTokenError, format_xoauth2_string
from pyoutbox.smtp_client import SmtpDeliveryError
from pyoutbox.templates import html_to_plain_text

_LIST_LINE_RE = re.compile(r'^\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$')
_UID_RE = re.compile(r"\bUID\s+(\d+)\b", re.IGNORECASE)
_FLAGS_RE = re.compile(r"\bFLAGS\s*\(([^)]*)\)", re.IGNORECASE)
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class ServerDraftSummary:
    """Metadata for a draft stored in the mail server's Drafts folder."""

    uid: str
    message_id: str
    to: str
    cc: str
    subject: str
    date: str


@dataclass(frozen=True)
class MailFolder:
    """IMAP folder metadata returned by LIST."""

    name: str
    flags: tuple[str, ...]


@dataclass(frozen=True)
class MailSummary:
    """Lightweight header summary for a message in any IMAP folder."""

    uid: str
    message_id: str
    from_addr: str
    to: str
    cc: str
    subject: str
    date: str
    is_read: bool


@dataclass(frozen=True)
class MailAttachment:
    """Decoded attachment extracted from an IMAP email."""

    filename: str
    content_type: str
    size: int
    data: bytes


@dataclass(frozen=True)
class FullMailMessage:
    """Full parsed email fetched from IMAP."""

    uid: str
    message_id: str
    references: str
    from_addr: str
    to: str
    cc: str
    reply_to: str
    subject: str
    date: str
    text_body: str
    html_body: str | None
    attachments: tuple[MailAttachment, ...]
    is_read: bool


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


def _sanitize_filename(raw_name: str | None, fallback_index: int) -> str:
    base = Path(raw_name or "").name.strip()
    cleaned = _INVALID_FILENAME_RE.sub("_", base) if base else ""
    if not cleaned or cleaned in (".", ".."):
        return f"attachment_{fallback_index}.bin"
    return cleaned


def _extract_bodies_and_attachments(
    msg: Message,
) -> tuple[str, str | None, tuple[MailAttachment, ...]]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[MailAttachment] = []

    parts = msg.walk() if msg.is_multipart() else [msg]
    att_idx = 1
    for part in parts:
        if part.is_multipart():
            continue
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        ctype = part.get_content_type()
        payload = part.get_payload(decode=True)
        if payload is None:
            continue

        if disposition == "attachment" or (filename and disposition != "inline"):
            safe_name = _sanitize_filename(filename, att_idx)
            att_idx += 1
            attachments.append(
                MailAttachment(
                    filename=safe_name,
                    content_type=ctype,
                    size=len(payload),
                    data=payload,
                )
            )
            continue

        charset = part.get_content_charset() or "utf-8"
        decoded = payload.decode(charset, errors="replace")
        if ctype == "text/plain":
            text_parts.append(decoded)
        elif ctype == "text/html":
            html_parts.append(decoded)
        elif filename:
            safe_name = _sanitize_filename(filename, att_idx)
            att_idx += 1
            attachments.append(
                MailAttachment(
                    filename=safe_name,
                    content_type=ctype,
                    size=len(payload),
                    data=payload,
                )
            )

    html_body = "\n".join(html_parts).strip() or None
    text_body = "\n".join(text_parts).strip()
    if not text_body and html_body:
        text_body = html_to_plain_text(html_body)
    return text_body, html_body, tuple(attachments)


def parse_list_folders(list_entries: Sequence[bytes | str | None]) -> list[MailFolder]:
    """Parse IMAP LIST responses into MailFolder objects."""
    folders: list[MailFolder] = []
    for raw in list_entries:
        if raw is None:
            continue
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        match = _LIST_LINE_RE.match(line.strip())
        if not match:
            continue
        flags = tuple(flag for flag in match.group("flags").split() if flag)
        name = _unquote_mailbox(match.group("name"))
        folders.append(MailFolder(name=name, flags=flags))
    return folders


def parse_drafts_mailbox(list_entries: list[bytes | str], *, host: str = "") -> str:
    """Select the Drafts mailbox from IMAP LIST responses using RFC 6154 \\Drafts."""
    folders = parse_list_folders(list_entries)
    for folder in folders:
        if any(f.lower() == "\\drafts" for f in folder.flags):
            return folder.name

    for folder in folders:
        lowered = folder.name.lower()
        if lowered == "drafts" or lowered.endswith("/drafts") or lowered.endswith(".drafts"):
            return folder.name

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
        client: imaplib.IMAP4_SSL | None = None
        try:
            client = imaplib.IMAP4_SSL(
                self.config.host,
                self.config.port,
                timeout=self.config.timeout_seconds,
            )
            if self.config.oauth_token:
                auth_bytes = format_xoauth2_string(self.config.username, self.config.oauth_token)
                client.authenticate("XOAUTH2", lambda _: auth_bytes)
            elif self.config.username:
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
        except OAuthTokenError as exc:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
            raise SmtpDeliveryError(str(exc), transient=False) from exc
        except imaplib.IMAP4.error as exc:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
            raise SmtpDeliveryError(
                f"IMAP authentication or setup failed for {self.config.username!r}: {exc}",
                transient=False,
            ) from exc
        except (OSError, TimeoutError) as exc:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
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
        except OAuthTokenError as exc:
            if client is not None:
                try:
                    client.logout()
                except Exception:
                    pass
            raise SmtpDeliveryError(str(exc), transient=False) from exc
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
            hdr_to = str(hdr_msg.get("To") or "").strip()
            hdr_to_addrs = {
                addr.strip().lower()
                for _, addr in email.utils.getaddresses([hdr_to])
                if addr.strip()
            }

            matched = bool(hdr_id and hdr_id in msg_ids) or any(
                (t_email in hdr_to_addrs or t_email == hdr_to.lower()) and (t_subj == hdr_subj)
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

    def read_draft(self, uid: str) -> FullMailMessage:
        """Read a single draft by UID from the resolved Drafts mailbox (BODY.PEEK[])."""
        if self._client is None:
            self.connect()
        assert self._drafts_mailbox is not None
        return self.read_message(uid, folder=self._drafts_mailbox, mark_read=False)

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

    def _select_folder(self, folder: str, *, readonly: bool = True) -> bool:
        if self._client is None:
            self.connect()
        assert self._client is not None
        typ, _ = self._client.select(_quote_mailbox(folder), readonly=readonly)
        return typ == "OK"

    def list_folders(self) -> list[MailFolder]:
        """List all available IMAP folders/labels on the server."""
        if self._client is None:
            self.connect()
        assert self._client is not None
        typ, entries = self._client.list()
        if typ != "OK" or not entries:
            return []
        return parse_list_folders(entries)

    def list_messages(
        self,
        *,
        folder: str = "INBOX",
        limit: int = 20,
        unread_only: bool = False,
        from_filter: str | None = None,
        subject_filter: str | None = None,
        query: str | None = None,
    ) -> list[MailSummary]:
        """List messages in an IMAP folder (newest first) with optional filters."""
        if not self._select_folder(folder, readonly=True):
            raise SmtpDeliveryError(f"Mailbox folder not found or inaccessible: {folder!r}")
        assert self._client is not None

        criteria: list[str] = []
        if unread_only:
            criteria.append("UNSEEN")
        post_filters: list[tuple[str, str]] = []

        for field_name, val in (
            ("FROM", from_filter),
            ("SUBJECT", subject_filter),
            ("TEXT", query),
        ):
            if not val:
                continue
            cleaned = val.replace('"', "").strip()
            if cleaned.isascii():
                criteria.extend([field_name, f'"{cleaned}"'])
            else:
                post_filters.append((field_name, cleaned.lower()))

        search_args = criteria if criteria else ["ALL"]
        typ, data = self._client.uid("search", None, *search_args)
        if typ != "OK" or not data or not data[0]:
            return []

        uids = [u for u in data[0].decode("ascii", errors="ignore").split() if u]
        if not uids:
            return []

        if not post_filters and limit > 0:
            selected = uids[-limit:]
        else:
            selected = uids

        typ, fetched = self._client.uid(
            "fetch",
            ",".join(selected),
            "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM TO CC SUBJECT DATE)])",
        )
        if typ != "OK" or not fetched:
            return []

        summaries: list[MailSummary] = []
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("ascii", errors="ignore")
            uid_match = _UID_RE.search(meta)
            if not uid_match:
                continue
            flags_match = _FLAGS_RE.search(meta)
            flags_text = flags_match.group(1).lower() if flags_match else ""
            is_read = "\\seen" in flags_text

            hdr = email.message_from_bytes(item[1], policy=email.policy.default)
            from_addr = str(hdr.get("From") or "").strip()
            to_addr = str(hdr.get("To") or "").strip()
            cc_addr = str(hdr.get("Cc") or "").strip()
            subj = str(hdr.get("Subject") or "").strip()
            date_str = str(hdr.get("Date") or "").strip()
            msg_id = str(hdr.get("Message-ID") or "").strip()

            if post_filters:
                skip = False
                for kind, needle in post_filters:
                    if kind == "FROM" and needle not in from_addr.lower():
                        skip = True
                    elif kind == "SUBJECT" and needle not in subj.lower():
                        skip = True
                    elif kind == "TEXT" and needle not in f"{from_addr} {to_addr} {subj}".lower():
                        skip = True
                if skip:
                    continue

            summaries.append(
                MailSummary(
                    uid=uid_match.group(1),
                    message_id=msg_id,
                    from_addr=from_addr,
                    to=to_addr,
                    cc=cc_addr,
                    subject=subj,
                    date=date_str,
                    is_read=is_read,
                )
            )

        summaries.reverse()
        return summaries[:limit] if (post_filters and limit > 0) else summaries

    def read_message(
        self, uid: str, *, folder: str = "INBOX", mark_read: bool = False
    ) -> FullMailMessage:
        """Fetch and parse a full email by UID using BODY.PEEK[] (safe by default)."""
        if not self._select_folder(folder, readonly=not mark_read):
            raise SmtpDeliveryError(f"Mailbox folder not found or inaccessible: {folder!r}")
        assert self._client is not None

        typ, fetched = self._client.uid(
            "fetch", uid.strip(), "(FLAGS BODY.PEEK[])"
        )
        if typ != "OK" or not fetched:
            raise SmtpDeliveryError(f"Message UID {uid} not found in {folder!r}.")

        raw_bytes: bytes | None = None
        meta = ""
        for item in fetched:
            if isinstance(item, tuple) and len(item) >= 2:
                meta = item[0].decode("ascii", errors="ignore")
                raw_bytes = item[1]
                break
        if raw_bytes is None:
            raise SmtpDeliveryError(f"Message UID {uid} not found in {folder!r}.")

        flags_match = _FLAGS_RE.search(meta)
        is_read = "\\seen" in (flags_match.group(1).lower() if flags_match else "")
        if mark_read and not is_read:
            self._client.uid("store", uid.strip(), "+FLAGS", "(\\Seen)")
            is_read = True

        parsed = email.message_from_bytes(raw_bytes, policy=email.policy.default)
        text_body, html_body, attachments = _extract_bodies_and_attachments(parsed)
        return FullMailMessage(
            uid=uid.strip(),
            message_id=str(parsed.get("Message-ID") or "").strip(),
            references=str(parsed.get("References") or "").strip(),
            from_addr=str(parsed.get("From") or "").strip(),
            to=str(parsed.get("To") or "").strip(),
            cc=str(parsed.get("Cc") or "").strip(),
            reply_to=str(parsed.get("Reply-To") or "").strip(),
            subject=str(parsed.get("Subject") or "").strip(),
            date=str(parsed.get("Date") or "").strip(),
            text_body=text_body,
            html_body=html_body,
            attachments=attachments,
            is_read=is_read,
        )

    def set_read_status(
        self, uid: str, *, seen: bool, folder: str = "INBOX"
    ) -> bool:
        """Mark a message read (seen=True) or unread (seen=False)."""
        if not self._select_folder(folder, readonly=False):
            return False
        assert self._client is not None
        op = "+FLAGS" if seen else "-FLAGS"
        typ, _ = self._client.uid("store", uid.strip(), op, "(\\Seen)")
        return typ == "OK"

    def verify_access(self) -> tuple[bool, bool, str]:
        """Verify read-only access to INBOX and the resolved Drafts mailbox."""
        if self._client is None:
            self.connect()
        assert self._client is not None
        inbox_ok = self._select_folder("INBOX", readonly=True)
        drafts_name = self._drafts_mailbox or ""
        drafts_ok = self._select_folder(drafts_name, readonly=True) if drafts_name else False
        return inbox_ok, drafts_ok, drafts_name

    def fetch_bounce_messages(
        self, *, folder: str = "INBOX", limit: int = 100
    ) -> tuple[int, list[bytes]]:
        """Scan recent messages safely via BODY.PEEK[] and return raw bytes of bounce notices."""
        if not self._select_folder(folder, readonly=True):
            raise SmtpDeliveryError(f"Mailbox folder not found or inaccessible: {folder!r}")
        assert self._client is not None
        typ, data = self._client.uid("search", None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return 0, []
        uids = [u for u in data[0].decode("ascii", errors="ignore").split() if u]
        if not uids:
            return 0, []
        selected = uids[-limit:] if limit > 0 else uids
        typ, fetched = self._client.uid(
            "fetch",
            ",".join(selected),
            "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT CONTENT-TYPE)])",
        )
        if typ != "OK" or not fetched:
            return len(selected), []

        bounce_markers = (
            "mailer-daemon",
            "postmaster",
            "delivery-status",
            "undeliver",
            "delivery status notification",
            "returned mail",
            "mail delivery failed",
            "delivery incomplete",
            "address not found",
        )
        candidate_uids: list[str] = []
        for item in fetched:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            meta = item[0].decode("ascii", errors="ignore")
            uid_match = _UID_RE.search(meta)
            if not uid_match:
                continue
            hdr = email.message_from_bytes(item[1], policy=email.policy.default)
            haystack = " ".join(
                [
                    str(hdr.get("From") or ""),
                    str(hdr.get("Subject") or ""),
                    str(hdr.get("Content-Type") or ""),
                ]
            ).lower()
            if any(marker in haystack for marker in bounce_markers):
                candidate_uids.append(uid_match.group(1))

        raw_bounces: list[bytes] = []
        for b_uid in candidate_uids:
            b_typ, b_fetched = self._client.uid("fetch", b_uid, "(BODY.PEEK[])")
            if b_typ != "OK" or not b_fetched:
                continue
            for item in b_fetched:
                if isinstance(item, tuple) and len(item) >= 2:
                    raw_bounces.append(item[1])
                    break
        return len(selected), raw_bounces

    @staticmethod
    def save_attachments(message: FullMailMessage, dest_dir: Path) -> list[Path]:
        """Save all attachments from a FullMailMessage safely into dest_dir."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        for att in message.attachments:
            target = dest_dir / att.filename
            if target.exists():
                stem = target.stem
                suffix = target.suffix
                counter = 1
                while target.exists():
                    target = dest_dir / f"{stem}_{counter}{suffix}"
                    counter += 1
            target.write_bytes(att.data)
            saved.append(target)
        return saved


ImapClient = ImapDraftTransport
