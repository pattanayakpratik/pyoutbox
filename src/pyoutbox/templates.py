"""Jinja2 template rendering, HTML-to-text fallback, and compliance validation."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jinja2 import Environment, StrictUndefined
from jinja2 import TemplateError as JinjaTemplateError

from pyoutbox.models import Recipient, SenderIdentity

_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_BLOCK_BREAK_RE = re.compile(r"</?(p|div|br|li|tr|h[1-6])\b[^>]*>", re.IGNORECASE)
_HTML_LIKE_RE = re.compile(r"<(?:html|body|p|div|br|table|a\s|ul|ol|li|h[1-6]|strong|em)\b", re.IGNORECASE)


class CampaignTemplateError(ValueError):
    """Raised when a campaign template is missing, invalid, or non-compliant."""


@dataclass(frozen=True)
class RenderedMessage:
    """Fully rendered email content ready for preview or SMTP delivery."""

    subject: str
    text_body: str
    html_body: str | None
    unsubscribe_url: str | None
    unsubscribe_email: str | None


_TEXT_ENV = Environment(undefined=StrictUndefined, autoescape=False)
_HTML_ENV = Environment(undefined=StrictUndefined, autoescape=True)


def html_to_plain_text(html_content: str) -> str:
    """Convert HTML into a readable plain-text fallback."""
    cleaned = _STYLE_SCRIPT_RE.sub("", html_content)
    cleaned = _BLOCK_BREAK_RE.sub("\n", cleaned)
    cleaned = _TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [line.strip() for line in cleaned.splitlines()]
    collapsed = "\n".join(line for line in lines if line)
    return collapsed.strip()


def build_template_context(
    recipient: Recipient, sender: SenderIdentity
) -> dict[str, Any]:
    """Assemble Jinja2 context from recipient fields, attributes, and sender."""
    context: dict[str, Any] = dict(recipient.attributes)
    context.update(
        {
            "email": recipient.email,
            "name": recipient.name or "",
            "consent_source": recipient.consent_source or "",
            "opted_in_at": recipient.opted_in_at or "",
            "subject": recipient.subject or "",
            "body": recipient.body or "",
            "from_name": sender.from_name,
            "from_email": sender.from_email,
            "reply_to": sender.reply_to or sender.from_email,
            "unsubscribe_email": sender.unsubscribe_email or "",
        }
    )

    rendered_unsub_url = ""
    if sender.unsubscribe_url:
        try:
            rendered_unsub_url = _TEXT_ENV.from_string(sender.unsubscribe_url).render(
                **context
            )
        except JinjaTemplateError as exc:
            raise CampaignTemplateError(
                f"Failed to render unsubscribe_url template: {exc}"
            ) from exc
    context["unsubscribe_url"] = rendered_unsub_url
    return context


def _render_string(env: Environment, source: str, context: dict[str, Any], label: str) -> str:
    try:
        return env.from_string(source).render(**context)
    except JinjaTemplateError as exc:
        raise CampaignTemplateError(f"Failed to render {label}: {exc}") from exc


def load_template_text(path: Path | None, label: str) -> str | None:
    """Read a template file from disk if a path is given."""
    if path is None:
        return None
    if not path.exists():
        raise CampaignTemplateError(f"{label} template file not found: {path}")
    return path.read_text(encoding="utf-8")


def render_campaign_message(
    *,
    subject_template: str,
    html_template: str | None,
    text_template: str | None,
    recipient: Recipient,
    sender: SenderIdentity,
    transactional: bool = False,
) -> RenderedMessage:
    """Render subject/body templates (or per-row subject/body) and enforce unsubscribe rules."""
    effective_html_tpl = html_template
    effective_text_tpl = text_template

    if effective_html_tpl is None and effective_text_tpl is None:
        if recipient.html_body:
            effective_html_tpl = recipient.html_body
        if recipient.body:
            if effective_html_tpl is None and _HTML_LIKE_RE.search(recipient.body):
                effective_html_tpl = recipient.body
            else:
                effective_text_tpl = recipient.body
        if effective_html_tpl is None and effective_text_tpl is None:
            raise CampaignTemplateError(
                "No body provided: supply --html/--text templates or a 'body'/'html_body' column in the CSV."
            )

    effective_subject_tpl = recipient.subject if recipient.subject else subject_template
    if not effective_subject_tpl:
        raise CampaignTemplateError(
            "No subject provided: supply --subject or a 'subject' column in the CSV."
        )

    context = build_template_context(recipient, sender)
    subject = _render_string(_TEXT_ENV, effective_subject_tpl, context, "subject").strip()
    if not subject:
        raise CampaignTemplateError("Rendered email subject cannot be empty.")

    rendered_html: str | None = None
    if effective_html_tpl is not None:
        rendered_html = _render_string(_HTML_ENV, effective_html_tpl, context, "HTML body")

    if effective_text_tpl is not None:
        rendered_text = _render_string(_TEXT_ENV, effective_text_tpl, context, "text body")
    else:
        assert rendered_html is not None
        rendered_text = html_to_plain_text(rendered_html)

    unsub_url = None if transactional else (context["unsubscribe_url"] or None)
    unsub_email = None if transactional else sender.unsubscribe_email

    if not transactional:
        if not unsub_url and not unsub_email:
            raise CampaignTemplateError(
                "Marketing emails require PYOUTBOX_UNSUBSCRIBE_URL or "
                "PYOUTBOX_UNSUBSCRIBE_EMAIL (or use --transactional for service updates)."
            )
        combined_body = f"{rendered_text}\n{rendered_html or ''}".lower()
        if "unsubscribe" not in combined_body:
            raise CampaignTemplateError(
                "Marketing email body must include an unsubscribe option/wording "
                "(e.g., {{unsubscribe_url}}) or use --transactional."
            )

    return RenderedMessage(
        subject=subject,
        text_body=rendered_text,
        html_body=rendered_html,
        unsubscribe_url=unsub_url,
        unsubscribe_email=unsub_email,
    )
