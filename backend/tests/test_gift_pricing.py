"""A gift is priced on its real diamond count, or honestly not at all.

The v3 daemon now sends the true ``diamond_count`` (Rose = 5) and ``null`` for
a gift frame that carries no gift struct. The engine used to read the field as
``... or 1``, so every unpriced gift was silently sold for one diamond and the
viewer was paid for it. These tests pin the replacement rule end to end through
the real ``/ingest`` socket: the count that arrives is the count that pays, a
missing count pays nothing, and the gift event still reaches the database the
overlays read.

``PointsManager`` pays ``diamond_multiplier`` (10) points per diamond; these
tests assert against that real value rather than a guessed one.
"""

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.actions_engine import ActionsEngine, actions_engine
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.models import GiftEventData

INGEST_TOKEN = "gift-pricing-token-0123456789"
POINTS_PER_DIAMOND = 10


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    # The seeded gift triggers reach for 127.0.0.1; the path under test is the
    # pricing/credit decision, so dispatch is a no-op here.
    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    with TestClient(app) as c:
        yield c


def _gift_frame(user_id, diamonds, gift_id):
    return {
        "event_type": "gift",
        "timestamp": time.time(),
        "user_id": user_id,
        "username": f"{user_id}_name",
        "display_name": f"{user_id} display",
        "stream_id": "default",
        "data": {
            "gift_id": gift_id,
            "gift_name": "Rose",
            "diamond_count": diamonds,
            "repeat_count": 1,
            "combo_count": 1,
            "repeat_end": True,
        },
    }


def _send(client, frames):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        for frame in frames:
            ws.send_text(json.dumps(frame))


def _points(user_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT points, total_diamonds_gifted FROM user_points WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return (row["points"], row["total_diamonds_gifted"]) if row else None


def _event_rows(user_id):
    with get_connection() as conn:
        return conn.execute(
            "SELECT stream_id FROM events WHERE user_id = ?", (user_id,)
        ).fetchall()


def test_gift_event_data_accepts_a_null_diamond_count():
    """A frame with no gift struct is legal input, not a validation failure."""
    parsed = GiftEventData(
        gift_id=5655, gift_name="Rose", diamond_count=None
    )
    assert parsed.diamond_count is None


def test_real_diamond_count_is_what_pays(client):
    user_id = "price_real_5"
    _send(client, [_gift_frame(user_id, 5, 5655)])

    assert _points(user_id) == (5 * POINTS_PER_DIAMOND, 5)


def test_large_real_diamond_count_is_not_capped(client):
    user_id = "price_large_500"
    _send(client, [_gift_frame(user_id, 500, 5655)])

    assert _points(user_id) == (500 * POINTS_PER_DIAMOND, 500)


def test_null_diamond_count_pays_nothing_but_still_emits_the_event(client):
    user_id = "price_null"
    _send(client, [_gift_frame(user_id, None, 700001)])

    # The event row itself inserts the viewer's last-seen row with 0/0; what
    # matters is that no diamonds and no points were credited for the gift.
    assert _points(user_id) == (0, 0), "an unpriced gift must not credit diamonds"
    # Downstream the event is unchanged: the overlay/alerts read this row.
    assert [row["stream_id"] for row in _event_rows(user_id)] == ["default"]


def test_zero_diamond_count_behaves_like_null(client):
    user_id = "price_zero"
    _send(client, [_gift_frame(user_id, 0, 700002)])

    assert _points(user_id) == (0, 0)
    assert len(_event_rows(user_id)) == 1


def test_unpriced_gift_warns_once_per_gift_id(client, caplog):
    """Three frames, one line: the count carries the volume, not the log."""
    gift_id = 700003
    before = actions_engine.unpriced_gifts
    frames = [_gift_frame(f"price_spam_{i}", None, gift_id) for i in range(3)]

    with caplog.at_level(logging.WARNING, logger="tikbox.actions_engine"):
        _send(client, frames)

    lines = [
        record.getMessage()
        for record in caplog.records
        if f"gift_id={gift_id}" in record.getMessage()
    ]
    assert len(lines) == 1, lines
    assert "no points credited" in lines[0]
    assert actions_engine.unpriced_gifts == before + 3, (
        "every unpriced frame must be counted, even when its warning is deduped"
    )
