"""Tests for Jinja2 template rendering and responsible-use checks."""

from __future__ import annotations

import pytest

from mail_automation.models import Recipient, SenderIdentity
from mail_automation.templates import (
    CampaignTemplateError,
    html_to_plain_text,
    render_campaign_message,
)


def _sender(*, with_unsub: bool = True) -> SenderIdentity:
    return SenderIdentity(
        from_name="Acme News",
        from_email="news@acme.example",
        reply_to="support@acme.example",
        unsubscribe_url="https://acme.example/unsub?email={{email}}" if with_unsub else None,
        unsubscribe_email="unsub@acme.example" if with_unsub else None,
    )


def _recipient() -> Recipient:
    return Recipient(
        email="sam@example.com",
        name="Sam <VIP>",
        consent_source="web_form",
        attributes={"plan": "pro"},
    )


def test_render_html_with_plain_text_fallback_and_autoescape() -> None:
    rendered = render_campaign_message(
        subject_template="Hello {{ name }} & Welcome",
        html_template=(
            "<p>Hi {{ name }}, plan={{ plan }}.</p>"
            "<p><a href='{{ unsubscribe_url }}'>Unsubscribe</a></p>"
        ),
        text_template=None,
        recipient=_recipient(),
        sender=_sender(),
    )

    assert rendered.subject == "Hello Sam <VIP> & Welcome"
    assert rendered.html_body is not None
    assert "Sam &lt;VIP&gt;" in rendered.html_body
    assert "Unsubscribe" in rendered.text_body
    assert rendered.unsubscribe_url == "https://acme.example/unsub?email=sam@example.com"


def test_marketing_email_requires_unsubscribe_in_body_and_config() -> None:
    with pytest.raises(CampaignTemplateError, match="unsubscribe"):
        render_campaign_message(
            subject_template="Promo",
            html_template=None,
            text_template="Buy now!",
            recipient=_recipient(),
            sender=_sender(with_unsub=True),
            transactional=False,
        )

    with pytest.raises(CampaignTemplateError, match="MAILAUTO_UNSUBSCRIBE_URL"):
        render_campaign_message(
            subject_template="Promo",
            html_template=None,
            text_template="Click here to unsubscribe.",
            recipient=_recipient(),
            sender=_sender(with_unsub=False),
            transactional=False,
        )


def test_transactional_email_allows_no_unsubscribe() -> None:
    rendered = render_campaign_message(
        subject_template="Password Reset",
        html_template=None,
        text_template="Use code 1234.",
        recipient=_recipient(),
        sender=_sender(with_unsub=True),
        transactional=True,
    )
    assert rendered.text_body == "Use code 1234."
    assert rendered.unsubscribe_url is None
    assert rendered.unsubscribe_email is None


def test_missing_template_variable_raises_strict_error() -> None:
    with pytest.raises(CampaignTemplateError, match="missing_var"):
        render_campaign_message(
            subject_template="Hello {{ missing_var }}",
            html_template=None,
            text_template="Unsubscribe here.",
            recipient=_recipient(),
            sender=_sender(),
        )


def test_html_to_plain_text_strips_scripts_and_tags() -> None:
    text = html_to_plain_text(
        "<style>.x{color:red}</style><p>Hello <b>World</b></p><p>Line 2</p>"
    )
    assert text == "Hello World\nLine 2"


def test_render_per_row_subject_and_body_without_external_templates() -> None:
    row_recipient = Recipient(
        email="alex@example.com",
        name="Alex",
        subject="Your Report, {{ name }}",
        body="<p>Hi {{ name }}, your report is ready.</p>",
    )
    rendered = render_campaign_message(
        subject_template="",
        html_template=None,
        text_template=None,
        recipient=row_recipient,
        sender=_sender(with_unsub=False),
        transactional=True,
    )
    assert rendered.subject == "Your Report, Alex"
    assert rendered.html_body == "<p>Hi Alex, your report is ready.</p>"
    assert rendered.text_body == "Hi Alex, your report is ready."
