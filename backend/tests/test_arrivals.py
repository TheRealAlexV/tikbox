"""Arrival sources: durable member frames, queryable by window.

The ingest daemon forwards one ``arrival`` frame per member message. It is not
an event — it never writes an ``events`` row and is never broadcast on ``/ws``
— but it is stored in ``stream_arrivals`` so a page or an overlay can ask
"where did viewers actually come from in the last 24 h".

Two things these tests pin down beyond the arithmetic:

* ``share`` is the share of *observed entries*, not of concurrent viewers. The
  endpoint can never claim "25% of viewers" from these rows, and the docstring
  it returns documents that.
* A source the wire left empty is ``null`` and lands in ``unlabelled``. It is
  never folded into a guessed label.
"""

import json
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection, record_arrival_in_db
from backend.app.event_bus import event_bus
from backend.app.main import app

INGEST_TOKEN = "arrivals-token-0123456789abcdef"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)
    with TestClient(app) as c:
        yield c


def _clear(stream_id: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM stream_arrivals WHERE stream_id = ?", (stream_id,))
        conn.commit()


@contextmanager
def _seed(stream_id: str, rows, usernames=None):
    """Insert ``(source, client_type, is_follower, user_id, when)`` rows.

    ``usernames`` overrides the derived ``name-<id>`` so a test can supply
    viewer names while leaving ``user_id`` empty.
    """
    _clear(stream_id)
    for index, (source, client_type, is_follower, user_id, when) in enumerate(rows):
        username = None
        if usernames is not None:
            username = usernames[index]
        elif user_id:
            username = f"name-{user_id}"
        assert record_arrival_in_db(
            {
                "stream_id": stream_id,
                "source": source,
                "client_type": client_type,
                "is_follower": is_follower,
                "user_id": user_id,
                "username": username,
                "timestamp": when,
            }
        )
    try:
        yield
    finally:
        _clear(stream_id)


def test_totals_by_source_and_shares(client):
    now = time.time()
    rows = [
        ("homepage_hot-live_cell", "click", True, "u1", now - 300),
        ("homepage_hot-live_cell", "click", True, "u2", now - 200),
        ("homepage_hot-video_head", "click", False, "u3", now - 100),
        ("follow_recommend-message", "draw", None, "u1", now - 50),
        (None, None, None, "u4", now - 10),
        (None, None, None, "u5", now - 5),
        ("others_homepage-following_list", "click", False, "u6", now - 4),
    ]
    gen = _seed("arrivals-shape", rows)
    with gen:
        body = client.get(
            "/api/events/arrivals",
            params={"stream": "arrivals-shape", "since": now - 3600, "until": now},
        ).json()

    assert body["total"] == 7
    assert body["unique_users"] == 6

    by_source = {item["source"]: item for item in body["by_source"]}
    assert by_source["homepage_hot-live_cell"] == {
        "source": "homepage_hot-live_cell",
        "entries": 2,
        "users": 2,
    }
    assert by_source["follow_recommend-message"]["entries"] == 1
    assert by_source[None]["entries"] == 2
    assert by_source["others_homepage-following_list"]["entries"] == 1

    by_client = {item["client_type"]: item["entries"] for item in body["by_client_type"]}
    assert by_client["click"] == 4
    assert by_client["draw"] == 1
    assert by_client[None] == 2

    assert body["followers"] == {"follower": 2, "non_follower": 2, "unknown": 3}

    # Recommended = homepage_hot* only. follow_recommend-message is a different
    # surface and stays its own row in by_source, so it must not be folded in.
    assert body["recommended"]["entries"] == 3
    assert body["recommended"]["users"] == 3
    assert body["recommended"]["share"] == round(3 / 7, 3)
    assert set(body["recommended"]["sources"]) == {
        "homepage_hot-live_cell",
        "homepage_hot-video_head",
    }

    assert body["unlabelled"]["entries"] == 2
    assert body["unlabelled"]["share"] == round(2 / 7, 3)

    assert sum(point["entries"] for point in body["hourly"]) == 7


def test_follow_recommend_is_not_counted_as_recommended(client):
    """``follow_recommend`` is a different surface: own row, never in recommended.

    The page renders a ``Follow recommendation`` row and a rollup that sums only
    the recommended (hot) feed; folding ``follow_recommend`` into the rollup made
    the two disagree by exactly that row's count.
    """
    now = time.time()
    rows = [
        ("homepage_hot-live_cell", "click", True, "u1", now - 300),
        ("homepage_hot-video_head", "click", True, "u2", now - 200),
        ("follow_recommend-message", "draw", None, "u3", now - 150),
        ("follow_recommend-message", "draw", None, "u4", now - 100),
        ("follow_recommend-message", "draw", None, "u5", now - 50),
    ]
    with _seed("arrivals-follow-rec", rows):
        body = client.get(
            "/api/events/arrivals",
            params={
                "stream": "arrivals-follow-rec",
                "since": now - 3600,
                "until": now,
            },
        ).json()

    assert body["total"] == 5
    assert body["recommended"]["entries"] == 2
    assert body["recommended"]["users"] == 2
    assert body["recommended"]["share"] == round(2 / 5, 3)
    assert set(body["recommended"]["sources"]) == {
        "homepage_hot-live_cell",
        "homepage_hot-video_head",
    }

    by_source = {item["source"]: item for item in body["by_source"]}
    assert by_source["follow_recommend-message"]["entries"] == 3
    assert by_source["follow_recommend-message"]["users"] == 3


def test_same_user_twice_is_two_entries_one_user(client):
    now = time.time()
    with _seed(
        "arrivals-repeat",
        [
            ("homepage_hot-live_cell", "click", True, "same", now - 60),
            ("homepage_hot-live_cell", "click", True, "same", now - 30),
        ],
    ):
        body = client.get(
            "/api/events/arrivals",
            params={"stream": "arrivals-repeat", "since": now - 600, "until": now},
        ).json()

    assert body["total"] == 2
    assert body["unique_users"] == 1
    assert body["by_source"] == [
        {"source": "homepage_hot-live_cell", "entries": 2, "users": 1}
    ]


def test_username_is_the_key_when_the_wire_omits_the_id(client):
    """Real frames sometimes carry no user id; the username still counts once."""
    now = time.time()
    with _seed(
        "arrivals-noid",
        [
            (None, "click", None, None, now - 60),
            (None, "click", None, None, now - 30),
        ],
        usernames=["viewer-a", "viewer-b"],
    ):
        body = client.get(
            "/api/events/arrivals",
            params={"stream": "arrivals-noid", "since": now - 600, "until": now},
        ).json()

    assert body["total"] == 2
    assert body["unique_users"] == 2


def test_until_is_clamped_to_now(client):
    now = time.time()
    with _seed("arrivals-clamp", [(None, None, None, "u1", now - 10)]):
        body = client.get(
            "/api/events/arrivals",
            params={
                "stream": "arrivals-clamp",
                "since": now - 60,
                "until": now + 100000,
            },
        ).json()

    assert body["window"]["until"] <= time.time() + 1
    assert body["window"]["seconds"] == pytest.approx(60, abs=2)
    assert body["total"] == 1


def test_default_window_is_twenty_four_hours(client):
    body = client.get("/api/events/arrivals").json()
    assert body["window"]["seconds"] == pytest.approx(24 * 3600, abs=2)


@pytest.mark.parametrize(
    "params",
    [
        {"since": "not-a-number"},
        {"until": "not-a-number"},
        {"last": "soon"},
        {"last": "9d"},
        {"last": "0m"},
        {"last": "1h", "since": str(time.time() - 60)},
        {"since": str(time.time() + 60), "until": str(time.time())},
    ],
)
def test_bad_window_parameters_are_400(client, params):
    response = client.get("/api/events/arrivals", params=params)
    assert response.status_code == 400, response.text


def test_last_shortcut_works(client):
    body = client.get("/api/events/arrivals", params={"last": "2h"}).json()
    assert body["window"]["seconds"] == pytest.approx(2 * 3600, abs=2)


def test_arrival_never_becomes_an_event_and_is_never_broadcast(client, monkeypatch):
    """The ingest loop stores an arrival and continues — no row, no /ws push."""
    broadcast_calls = []
    publish_calls = []

    async def _broadcast(payload):
        broadcast_calls.append(payload)

    async def _publish(event):
        publish_calls.append(event)

    monkeypatch.setattr(event_bus, "broadcast", _broadcast)
    monkeypatch.setattr(event_bus, "publish", _publish)

    with get_connection() as conn:
        before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    now = time.time()
    frame = {
        "type": "arrival",
        "stream_id": "arrivals-wire",
        "source": "homepage_hot-live_cell",
        "client_type": "click",
        "user_id": "wire-user",
        "username": "wire-user",
        "is_follower": True,
        "timestamp": now,
    }
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        ws.send_text(json.dumps(frame))

    with get_connection() as conn:
        after = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        stored = conn.execute(
            "SELECT source, client_type, is_follower FROM stream_arrivals "
            "WHERE stream_id = 'arrivals-wire'"
        ).fetchall()

    try:
        assert after == before, "an arrival must never write an events row"
        assert len(stored) == 1 and stored[0][0] == "homepage_hot-live_cell"
        assert stored[0][1] == "click"
        assert stored[0][2] == 1
        assert broadcast_calls == [], "arrival traffic must not spam overlays on /ws"
        assert publish_calls == []

        feed = client.get("/api/events", params={"limit": 200}).json()
        assert all(row["event_type"] != "arrival" for row in feed)
    finally:
        _clear("arrivals-wire")
