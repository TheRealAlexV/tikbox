"""Gift recipient persistence.

A gift row used to record only the sender, so a gift from one boxed guest to
another was indistinguishable from a gift to the anchor. These tests pin the
two halves of the fix: the three recipient columns are written when the frame
carried a recipient, and they stay NULL (never the sender) when it did not.
"""

import json

from backend.app.models import TikTokEvent
from backend.app.routers.simulator import record_event_in_db


def _row(event_id):
    from backend.app.db import get_connection

    conn = get_connection()
    try:
        return conn.execute(
            "SELECT user_id, username, to_user_id, to_username, to_display_name, raw_payload "
            "FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
    finally:
        conn.close()


def test_record_event_in_db_persists_gift_recipient(client):
    """A guest-to-guest gift keeps the recipient distinct from the sender."""
    event = TikTokEvent(
        event_type="gift",
        user_id="111",
        username="sender_one",
        display_name="Sender One",
        to_user_id="222",
        to_username="guest_bee",
        to_display_name="Guest Bee",
        data={"gift_id": 5655, "gift_name": "Rose"},
        stream_id="stream_a",
    )

    record_event_in_db(event)
    row = _row(event.id)

    assert row["user_id"] == "111"
    assert row["to_user_id"] == "222"
    assert row["to_username"] == "guest_bee"
    assert row["to_display_name"] == "Guest Bee"
    # The recipient lands in raw_payload too, so a future reader does not have
    # to re-query the columns for it.
    payload = json.loads(row["raw_payload"])
    assert payload["to_user_id"] == "222"
    assert payload["to_username"] == "guest_bee"


def test_gift_with_no_recipient_stores_null_not_the_sender(client):
    """An unrecorded recipient is NULL; the sender is never copied into it."""
    event = TikTokEvent(
        event_type="gift",
        user_id="111",
        username="sender_one",
        data={"gift_id": 5655, "gift_name": "Rose"},
        stream_id="stream_a",
    )

    record_event_in_db(event)
    row = _row(event.id)

    assert row["user_id"] == "111"
    assert row["to_user_id"] is None
    assert row["to_username"] is None
    assert row["to_display_name"] is None
    assert json.loads(row["raw_payload"])["to_user_id"] is None


def test_numeric_recipient_id_is_normalised_to_text(client):
    """A numeric id from the wire is stored as the same string the sender uses."""
    event = TikTokEvent(
        event_type="gift",
        user_id=111,
        username="sender_one",
        to_user_id=222,
        to_username="guest_bee",
        data={"gift_id": 5655, "gift_name": "Rose"},
    )

    record_event_in_db(event)
    row = _row(event.id)

    assert row["to_user_id"] == "222"
