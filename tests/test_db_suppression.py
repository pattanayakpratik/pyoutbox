"""Tests for SQLite database persistence and suppression management."""

from __future__ import annotations

from pathlib import Path

from pyoutbox.db import MailDatabase
from pyoutbox.models import Recipient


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


def test_previously_sent_and_followup_candidates(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    db = MailDatabase(tmp_path / "outreach.db")
    db.init_schema()

    db.create_campaign(campaign_id="c1", name="Wave 1", subject_template="Hello")
    db.add_recipients(
        "c1",
        [
            Recipient(email="old@example.com", name="Old", subject="Intro"),
            Recipient(email="recent@example.com", name="Recent", subject="Intro"),
            Recipient(email="sup@example.com", name="Sup", subject="Intro"),
            Recipient(email="draft@example.com", name="Draft", subject="Intro"),
        ],
    )
    recs = {r.email: r for r in db.get_deliveries_to_send("c1")}
    db.mark_delivery_sent(recs["old@example.com"].id)
    db.mark_delivery_sent(recs["recent@example.com"].id)
    db.mark_delivery_sent(recs["sup@example.com"].id)
    db.mark_delivery_drafted(recs["draft@example.com"].id, draft_message_id="<d-1@example.com>")
    db.add_suppression("sup@example.com", "unsubscribed")

    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(days=10)).isoformat()
    recent_ts = (now - timedelta(days=2)).isoformat()
    with db._connect() as conn:
        conn.execute("UPDATE deliveries SET sent_at = ? WHERE email = ?", (old_ts, "old@example.com"))
        conn.execute("UPDATE deliveries SET sent_at = ? WHERE email = ?", (old_ts, "sup@example.com"))
        conn.execute("UPDATE deliveries SET sent_at = ? WHERE email = ?", (recent_ts, "recent@example.com"))

    sent_only = db.get_previously_sent_emails()
    assert sent_only == {"old@example.com", "recent@example.com", "sup@example.com"}
    assert "old@example.com" not in db.get_previously_sent_emails(exclude_campaign_id="c1")
    with_drafts = db.get_previously_sent_emails(include_drafted=True)
    assert "draft@example.com" in with_drafts

    candidates = db.get_followup_candidates("c1", after_days=7.0, now=now)
    assert [c.email for c in candidates] == ["old@example.com"]

    # Once a follow-up campaign targets old@example.com, it should not reappear.
    db.create_campaign(campaign_id="c1-fu", name="Follow-up", subject_template="", followup_of="c1")
    db.add_recipients("c1-fu", [Recipient(email="old@example.com", subject="Re: Intro", body="Ping")])
    assert db.get_followup_candidates("c1", after_days=7.0, now=now) == []

    # Multi-recipient cells split into individual normalized addresses.
    db.create_campaign(campaign_id="c2", name="Multi", subject_template="Hi")
    db.add_recipients("c2", [Recipient(email="one@example.com, two@example.com", subject="Team")])
    multi_rec = db.get_deliveries_to_send("c2")[0]
    db.mark_delivery_sent(multi_rec.id)
    all_sent = db.get_previously_sent_emails()
    assert "one@example.com" in all_sent
    assert "two@example.com" in all_sent
