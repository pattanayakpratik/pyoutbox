"""Tests for SQLite database persistence and suppression management."""

from __future__ import annotations

from pathlib import Path

from mail_automation.db import MailDatabase
from mail_automation.models import Recipient


def test_campaign_and_delivery_lifecycle(tmp_path: Path) -> None:
    db = MailDatabase(tmp_path / "test.db")
    db.init_schema()

    camp = db.create_campaign(
        campaign_id="camp-1",
        name="Launch",
        subject_template="Hi {{ name }}",
        text_template_path="campaign.txt",
        approved_by="ops",
    )
    assert camp.status == "draft"

    inserted = db.add_recipients(
        "camp-1",
        [
            Recipient(email="a@example.com", name="A"),
            Recipient(email="b@example.com", name="B"),
            Recipient(email="A@example.com", name="A dup"),
        ],
    )
    assert inserted == 2

    pending = db.get_deliveries_to_send("camp-1")
    assert [d.email for d in pending] == ["a@example.com", "b@example.com"]

    db.mark_delivery_sent(pending[0].id)
    db.mark_delivery_failed(pending[1].id, "550 mailbox unavailable")

    stats = db.get_campaign_stats("camp-1")
    assert stats == {
        "pending": 0,
        "sent": 1,
        "drafted": 0,
        "failed": 1,
        "suppressed": 0,
        "total": 2,
    }
    failures = db.get_recent_failures("camp-1")
    assert len(failures) == 1
    assert failures[0].last_error == "550 mailbox unavailable"


def test_suppression_crud_and_bulk_upsert(tmp_path: Path) -> None:
    db = MailDatabase(tmp_path / "test.db")
    db.init_schema()

    db.add_suppression("User@Example.com", "unsubscribed", source="footer")
    entry = db.is_suppressed("user@example.com")
    assert entry is not None
    assert entry.reason == "unsubscribed"

    count = db.add_suppressions_bulk(
        [
            ("user@example.com", "bounced", "smtp_550"),
            ("spam@example.com", "complained", "fbl"),
        ]
    )
    assert count == 2

    all_entries = db.list_suppressions()
    assert len(all_entries) == 2
    assert db.get_suppressed_map()["user@example.com"] == "bounced"

    assert db.remove_suppression("spam@example.com") is True
    assert db.remove_suppression("spam@example.com") is False
