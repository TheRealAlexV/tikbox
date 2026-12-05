"""A rejected ingest frame must be visible on /healthz, not only in the journal.

The loop catches every per-frame exception and moves on. A shape drift (the
numeric ``user_id`` case) would empty every board and points write while the
overlay just looks idle. The counter proves a rejected frame happened, and the
log is deduplicated per failure signature so a 50 fps bad stream cannot flood
the journal.
"""

import json
import logging
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.actions_engine import ActionsEngine
from backend.app.main import app

INGEST_TOKEN = "dropped-frames-token-0123456789"
PAYLOAD_MARKER = "never-log-this-comment-9f2c"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST_TOKEN, raising=False)

    async def _skip(self, action_type, parameters):
        return {"status": "skipped", "action": action_type}

    monkeypatch.setattr(ActionsEngine, "execute_action", _skip)
    with TestClient(app) as c:
        yield c


def _send_raw(client, texts):
    with client.websocket_connect(
        "/ingest", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}
    ) as ws:
        for text in texts:
            ws.send_text(text)


def _dropped(client):
    return client.get("/healthz").json()["dropped_ingest_frames"]


def _bad_frame():
    # A type the model rejects, with a payload marker that must never be logged.
    return {
        "event_type": "chat",
        "timestamp": time.time(),
        "user_id": "dropped_frames_user",
        "username": "dropped_frames_user",
        "profile_picture_url": 12345,
        "data": {"comment": PAYLOAD_MARKER},
        "is_simulated": False,
        "stream_id": "default",
    }


def _good_frame():
    return {
        "event_type": "like",
        "timestamp": time.time(),
        "user_id": "dropped_frames_ok",
        "username": "dropped_frames_ok",
        "data": {"like_count": 2},
        "is_simulated": False,
        "stream_id": "default",
    }


def test_healthz_exposes_the_counter(client):
    body = client.get("/healthz").json()
    assert "dropped_ingest_frames" in body
    assert isinstance(body["dropped_ingest_frames"], int)


def test_two_same_shape_rejects_increment_twice_and_log_once(client, caplog):
    before = _dropped(client)
    bad = json.dumps(_bad_frame())

    with caplog.at_level(logging.WARNING, logger="tikbox.ingest"):
        _send_raw(client, [bad, bad, json.dumps(_good_frame())])

    assert _dropped(client) == before + 2

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "tikbox.ingest" and "Dropped ingest frame" in record.getMessage()
    ]
    assert len(lines) == 1, lines
    assert "ValidationError" in lines[0]
    assert "profile_picture_url" in lines[0]
    assert PAYLOAD_MARKER not in lines[0]


def test_a_valid_frame_does_not_touch_the_counter(client):
    before = _dropped(client)
    _send_raw(client, [json.dumps(_good_frame())])
    assert _dropped(client) == before


def test_non_json_is_counted_with_its_own_signature(client, caplog):
    before = _dropped(client)
    with caplog.at_level(logging.WARNING, logger="tikbox.ingest"):
        _send_raw(client, ["{not json"])
    assert _dropped(client) == before + 1

    lines = [
        record.getMessage()
        for record in caplog.records
        if record.name == "tikbox.ingest" and "Dropped ingest frame" in record.getMessage()
    ]
    assert any("JSONDecodeError" in line for line in lines), lines
