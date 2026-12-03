"""Per-stream control frames must name the stream they belong to.

The overlay client accepts any frame that carries no ``stream_id``, so a frame
broadcast for stream B used to open stream A's auction and reset A's wheel on a
two-stream box. These tests drive the real routes and read the frames the event
bus published.

Global frames (overlay visibility, clear, rotator/event-feed UI) deliberately
carry no ``stream_id``: they are not scoped to one stream's gamification state.
"""

import pytest
from fastapi.testclient import TestClient

from backend.app.event_bus import event_bus
from backend.app.gamification import get_auction_engine, get_throne_engine
from backend.app.main import app

STREAM = "bravo"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def frames(monkeypatch):
    captured = []

    async def recorder(payload):
        captured.append(payload)

    monkeypatch.setattr(event_bus, "broadcast", recorder)
    return captured


def _for(frames, frame_type):
    return [f for f in frames if f.get("type") == frame_type]


def test_wheel_reset_frame_names_the_stream(client, frames):
    res = client.post(f"/api/actions/wheel/reset?stream={STREAM}")
    assert res.status_code == 200
    assert _for(frames, "wheel_reset")[-1]["stream_id"] == STREAM


def test_wheel_spin_frame_names_the_stream(client, frames):
    res = client.post(f"/api/actions/wheel/spin?stream={STREAM}")
    assert res.status_code == 200
    assert _for(frames, "wheel_spin")[-1]["stream_id"] == STREAM


def test_goal_update_frame_names_the_stream(client, frames):
    res = client.post(
        f"/api/actions/goals/update?stream={STREAM}",
        json={"goal_key": "follow_goal", "increment": 1},
    )
    assert res.status_code == 200
    assert _for(frames, "goal_updated")[-1]["stream_id"] == STREAM


def test_goal_reset_frame_names_the_stream(client, frames):
    res = client.post(f"/api/actions/goals/reset?stream={STREAM}", json={"kind": "like"})
    assert res.status_code == 200
    assert _for(frames, "goal_reset")[-1]["stream_id"] == STREAM


def test_auction_cancel_frames_name_the_stream(client, frames):
    get_auction_engine(STREAM).start_auction(item_name="Item", duration_seconds=60)
    res = client.post(f"/api/actions/auction/cancel?stream={STREAM}")
    assert res.status_code == 200
    assert _for(frames, "auction_cancel")[-1]["stream_id"] == STREAM
    assert _for(frames, "auction_toggle")[-1]["stream_id"] == STREAM


def test_auction_close_and_extend_frames_name_the_stream(client, frames):
    get_auction_engine(STREAM).start_auction(item_name="Item", duration_seconds=60)
    assert client.post(f"/api/actions/auction/extend?stream={STREAM}", json={"seconds": 30}).status_code == 200
    assert _for(frames, "auction_extend")[-1]["stream_id"] == STREAM
    assert _for(frames, "auction_toggle")[-1]["stream_id"] == STREAM

    get_auction_engine(STREAM).start_auction(item_name="Item", duration_seconds=60)
    assert client.post(f"/api/actions/auction/close?stream={STREAM}").status_code == 200
    assert _for(frames, "auction_settle")[-1]["stream_id"] == STREAM


def test_throne_crown_frame_names_the_stream(client, frames):
    get_throne_engine(STREAM).claim_throne("u1", "alice", 100)
    res = client.post(f"/api/actions/throne/crown?stream={STREAM}")
    assert res.status_code == 200
    assert _for(frames, "throne_crown")[-1]["stream_id"] == STREAM


def test_overlay_stream_controls_accept_and_stamp_a_stream(client, frames):
    cases = [
        (f"/api/overlay/throne/reset?stream={STREAM}", "throne_reset"),
        (
            f"/api/overlay/timer/extend?stream={STREAM}",
            "timer_control",
        ),
        (f"/api/overlay/wheel/spin?stream={STREAM}", "wheel_spin"),
        (
            f"/api/overlay/auction/toggle?stream={STREAM}",
            "auction_toggle",
        ),
    ]
    for url, frame_type in cases:
        body = {"action": "add", "seconds": 30} if frame_type == "timer_control" else (
            {"action": "toggle"} if frame_type == "auction_toggle" else None
        )
        res = client.post(url, json=body) if body is not None else client.post(url)
        assert res.status_code == 200, (url, res.text)
        assert _for(frames, frame_type)[-1]["stream_id"] == STREAM, url


def test_global_frames_stay_unscoped(client, frames):
    assert client.post("/api/overlay/clear").status_code == 200
    assert client.post("/api/overlay/visibility", json={"visible": True}).status_code == 200
    assert client.post("/api/overlay/rotator/next").status_code == 200
    for frame_type in ("clear_overlays", "overlay_visibility", "rotator_next"):
        frame = _for(frames, frame_type)[-1]
        assert "stream_id" not in frame, (frame_type, frame)
