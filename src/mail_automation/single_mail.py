"""Parse single-email payloads from .txt, .md, .html, .json, or .eml files."""

from __future__ import annotations

import email
import email.policy
import html
import json
import re
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from mail_automation.recipients import parse_recipient_emails

_HEADER_LINE_RE = re.compile(
    r"^(to|cc|bcc|subject|attach|attachment|attachments|resume|inline)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


class SingleMailParseError(ValueError):
    """Raised when a single-mail input file cannot be parsed or is invalid."""


@dataclass(frozen=True)
class ParsedSingleMail:
    """Normalized fields extracted from a single-mail file."""

    to: str | None = None
    cc: str | None = None
    bcc: str | None = None
    subject: str | None = None
    body: str | None = None
    html_body: str | None = None
    attachments: tuple[str, ...] = ()
    inline_images: tuple[str, ...] = ()
    raw_eml_message: EmailMessage | None = None


def _split_list_paths(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(x).strip() for x in raw if str(x).strip())
    return tuple(p.strip() for p in re.split(r"[;|]", str(raw)) if p.strip())


def _normalize_addr_field(raw: Any, label: str) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        raw_text = ",".join(str(x).strip() for x in raw if str(x).strip())
    else:
        raw_text = str(raw).strip()
    if not raw_text:
        return None
    parsed = parse_recipient_emails(raw_text)
    if not parsed:
        raise SingleMailParseError(f"Invalid email address(es) in {label}: {raw_text!r}")
    return ", ".join(parsed)


def _markdown_to_html(md_text: str) -> str:
    paragraphs: list[str] = []
    for block in re.split(r"\r?\n\s*\r?\n", md_text.strip()):
        if not block.strip():
            continue
        escaped = html.escape(block.strip())
        escaped = _MD_LINK_RE.sub(r'<a href="\2">\1</a>', escaped)
        escaped = _MD_BOLD_RE.sub(r"<strong>\1</strong>", escaped)
        escaped = escaped.replace("\n", "<br>\n")
        paragraphs.append(f"<p>{escaped}</p>")
    return "\n".join(paragraphs)


def _parse_text_or_markdown(content: str, *, is_markdown: bool) -> ParsedSingleMail:
    lines = content.splitlines()
    idx = 0
    if lines and lines[0].strip() == "---":
        idx = 1
        end_idx = None
        for pos in range(1, len(lines)):
            if lines[pos].strip() == "---":
                end_idx = pos
                break
        if end_idx is not None:
            header_lines = lines[1:end_idx]
            body_text = "\n".join(lines[end_idx + 1 :]).lstrip("\r\n")
            return _build_from_headers(header_lines, body_text, is_markdown=is_markdown)

    # Check for RFC-style leading Key: Value lines before first blank line
    header_lines = []
    pos = idx
    while pos < len(lines) and lines[pos].strip() != "":
        if _HEADER_LINE_RE.match(lines[pos].strip()):
            header_lines.append(lines[pos].strip())
            pos += 1
        else:
            header_lines = []
            break

    if header_lines:
        while pos < len(lines) and lines[pos].strip() == "":
            pos += 1
        body_text = "\n".join(lines[pos:])
        return _build_from_headers(header_lines, body_text, is_markdown=is_markdown)

    body_text = content.strip()
    return ParsedSingleMail(
        body=body_text or None,
        html_body=_markdown_to_html(body_text) if (is_markdown and body_text) else None,
    )


def _build_from_headers(
    header_lines: list[str], body_text: str, *, is_markdown: bool
) -> ParsedSingleMail:
    headers: dict[str, list[str]] = {}
    for line in header_lines:
        match = _HEADER_LINE_RE.match(line.strip())
        if not match:
            continue
        key = match.group(1).lower()
        val = match.group(2).strip()
        headers.setdefault(key, []).append(val)

    to_val = _normalize_addr_field(headers.get("to"), "To") if "to" in headers else None
    cc_val = _normalize_addr_field(headers.get("cc"), "Cc") if "cc" in headers else None
    bcc_val = _normalize_addr_field(headers.get("bcc"), "Bcc") if "bcc" in headers else None
    subject_val = headers["subject"][-1] if "subject" in headers else None

    att_raw = (
        headers.get("attach", [])
        + headers.get("attachment", [])
        + headers.get("attachments", [])
        + headers.get("resume", [])
    )
    attachments = tuple(p for item in att_raw for p in _split_list_paths(item))
    inline = tuple(
        p for item in headers.get("inline", []) for p in _split_list_paths(item)
    )

    clean_body = body_text.strip() or None
    return ParsedSingleMail(
        to=to_val,
        cc=cc_val,
        bcc=bcc_val,
        subject=subject_val,
        body=clean_body,
        html_body=_markdown_to_html(clean_body) if (is_markdown and clean_body) else None,
        attachments=attachments,
        inline_images=inline,
    )


def _parse_json(content: str, path: Path) -> ParsedSingleMail:
    try:
        data = json.loads(content)
    except json.JSONDecodeError as exc:
        raise SingleMailParseError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SingleMailParseError(f"Single-mail JSON must be an object: {path}")

    lowered = {str(k).strip().lower(): v for k, v in data.items()}
    raw_to = next(
        (lowered[k] for k in ("to", "email", "mail id", "mail_id") if k in lowered), None
    )
    raw_body = next(
        (lowered[k] for k in ("body", "text", "text_body", "message") if k in lowered),
        None,
    )
    raw_html = next(
        (lowered[k] for k in ("html", "html_body", "html body") if k in lowered),
        None,
    )
    raw_att = next(
        (lowered[k] for k in ("attachments", "attachment", "resume") if k in lowered),
        None,
    )
    raw_inline = next(
        (lowered[k] for k in ("inline_images", "inline", "inline_image") if k in lowered),
        None,
    )

    return ParsedSingleMail(
        to=_normalize_addr_field(raw_to, "to"),
        cc=_normalize_addr_field(lowered.get("cc"), "cc"),
        bcc=_normalize_addr_field(lowered.get("bcc"), "bcc"),
        subject=str(lowered["subject"]).strip() if lowered.get("subject") else None,
        body=str(raw_body) if raw_body is not None else None,
        html_body=str(raw_html) if raw_html is not None else None,
        attachments=_split_list_paths(raw_att),
        inline_images=_split_list_paths(raw_inline),
    )


def _parse_eml(raw_bytes: bytes) -> ParsedSingleMail:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    if not isinstance(msg, EmailMessage):
        raise SingleMailParseError("Unable to parse .eml file as EmailMessage.")
    return ParsedSingleMail(
        to=str(msg.get("To") or "").strip() or None,
        cc=str(msg.get("Cc") or "").strip() or None,
        bcc=str(msg.get("Bcc") or "").strip() or None,
        subject=str(msg.get("Subject") or "").strip() or None,
        raw_eml_message=msg,
    )


def load_single_mail_file(path: Path) -> ParsedSingleMail:
    """Load a single email from .txt, .md, .html, .json, or .eml."""
    if not path.is_file():
        raise SingleMailParseError(f"Email file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".eml":
        return _parse_eml(path.read_bytes())

    text = path.read_text(encoding="utf-8-sig")
    if suffix == ".json":
        return _parse_json(text, path)
    if suffix in (".html", ".htm"):
        title_match = _TITLE_RE.search(text)
        title_subj = html.unescape(title_match.group(1)).strip() if title_match else None
        return ParsedSingleMail(subject=title_subj or None, html_body=text)
    if suffix in (".md", ".markdown"):
        return _parse_text_or_markdown(text, is_markdown=True)
    return _parse_text_or_markdown(text, is_markdown=False)
