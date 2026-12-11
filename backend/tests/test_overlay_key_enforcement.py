"""Overlay keys: the name they arrive under, and the flag that requires them.

Two defects this suite pins, both of the "looks configured, does nothing" kind:

1. The mint panel and the overlay hub hand out URLs with ``?k=<token>``, but the
   API used to read only ``key=`` / ``X-Overlay-Key``. A source built from the
   product's own URL therefore sent a parameter nobody read and the key was
   silently ignored. ``k`` is now primary, the other two remain aliases, and a
   request whose carriers disagree is refused instead of guessed at.

2. ``streams.overlay_key_required`` was displayed by the hub and persisted by
   Settings but consulted by nothing. It is now enforced on the overlay read
   paths: an operator always passes, a verified credential for the stream
   passes, and an unauthenticated read of a flagged stream is refused -- 403
   JSON for the data routes, one plain line for the HTML widgets an OBS browser
   source renders. ``flag = 0`` keeps the cookieless 200 every existing source
   relies on.
"""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from backend.app import auth, config, streamaccess
from backend.app.db import get_connection
from backend.app.main import app
from backend.app.routers.overlay import (
    HUB_KEY_NOTE,
    OVERLAY_KEY_REQUIRED_DETAIL,
)

SECRET = "f" * 64
OWNER = "owner@example.com"


def _insert_stream(conn, stream_id, enabled=1, order=10, key_required=0):
    now = time.time()
    conn.execute(
        "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
        "sort_order, created_at, updated_at, overlay_key_required) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (stream_id, stream_id, f"@{stream_id}", enabled, order, now, now, key_required),
    )


def _clean() -> None:
    with get_connection() as conn:
        for stream_id in ("a", "b"):
            conn.execute(
                "DELETE FROM stream_overlay_keys WHERE stream_id = ?", (stream_id,)
            )
            conn.execute("DELETE FROM streams WHERE id = ?", (stream_id,))


def _set_flag(stream_id: str, required: bool) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE streams SET overlay_key_required = ? WHERE id = ?",
            (1 if required else 0, stream_id),
        )


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_REQUIRE_SCOPE", False, raising=False)
    _clean()
    with get_connection() as conn:
        _insert_stream(conn, "a", order=1)
        _insert_stream(conn, "b", order=2)
    value, _ = auth.mint_session(SECRET, OWNER)
    with TestClient(app) as client:
        yield {
            "client": client,
            "operator": {auth.SESSION_COOKIE: value},
            "key_a": streamaccess.mint_overlay_key("a", created_by="test"),
            "key_b": streamaccess.mint_overlay_key("b", created_by="test"),
        }
    _clean()


# --- Defect 1: the key arrives under `k` --------------------------------------


def test_k_query_parameter_sets_the_stream(world):
    r = world["client"].get("/api/overlay/leaderboard", params={"k": world["key_a"]})
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_key_query_alias_still_works(world):
    r = world["client"].get("/api/overlay/leaderboard", params={"key": world["key_a"]})
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_header_alias_still_works(world):
    r = world["client"].get(
        "/api/overlay/leaderboard", headers={"X-Overlay-Key": world["key_a"]}
    )
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_conflicting_key_carriers_are_refused(world):
    # Two carriers naming different streams: no safe pick, so refuse -- never
    # honour whichever one happens to be read first.
    r = world["client"].get(
        "/api/overlay/leaderboard",
        params={"k": world["key_a"], "key": world["key_b"]},
    )
    assert r.status_code == 400


def test_conflicting_query_and_header_are_refused(world):
    r = world["client"].get(
        "/api/overlay/leaderboard",
        params={"k": world["key_a"]},
        headers={"X-Overlay-Key": world["key_b"]},
    )
    assert r.status_code == 400


# --- Defect 2: overlay_key_required is enforced -------------------------------


def test_flag_on_without_key_is_403_json(world):
    _set_flag("a", True)
    r = world["client"].get("/api/overlay/leaderboard", params={"stream": "a"})
    assert r.status_code == 403
    assert r.json()["detail"] == OVERLAY_KEY_REQUIRED_DETAIL


def test_flag_on_without_key_is_403_html_naming_the_stream(world):
    _set_flag("a", True)
    r = world["client"].get("/overlays/hud", params={"stream": "a"})
    assert r.status_code == 403
    assert "a" in r.text
    assert "require a key" in r.text


def test_flag_on_with_valid_key_is_200(world):
    _set_flag("a", True)
    r = world["client"].get(
        "/api/overlay/leaderboard", params={"stream": "a", "k": world["key_a"]}
    )
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_key_stream_cannot_be_redirected_by_conflicting_stream(world):
    _set_flag("a", True)
    _set_flag("b", True)
    # The key names stream a. Asking for a is fine; asking for b is refused --
    # the key's stream is authoritative, so b is never served under it.
    own = world["client"].get(
        "/api/overlay/leaderboard", params={"stream": "a", "k": world["key_a"]}
    )
    assert own.status_code == 200
    assert own.json()["stream_id"] == "a"
    other = world["client"].get(
        "/api/overlay/leaderboard", params={"stream": "b", "k": world["key_a"]}
    )
    assert other.status_code == 403


def test_key_for_another_stream_is_403_when_flag_on(world):
    _set_flag("b", True)
    r = world["client"].get(
        "/api/overlay/leaderboard", params={"stream": "b", "k": world["key_a"]}
    )
    assert r.status_code == 403


def test_flag_on_operator_cookie_is_200_without_key(world):
    _set_flag("a", True)
    r = world["client"].get(
        "/api/overlay/leaderboard",
        params={"stream": "a"},
        cookies=world["operator"],
    )
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_flag_on_operator_cookie_html_is_200_without_key(world):
    _set_flag("a", True)
    r = world["client"].get(
        "/overlays/hud", params={"stream": "a"}, cookies=world["operator"]
    )
    assert r.status_code == 200


def test_flag_off_without_key_is_200_unchanged(world):
    _set_flag("a", False)
    r = world["client"].get("/api/overlay/leaderboard", params={"stream": "a"})
    assert r.status_code == 200
    assert r.json()["stream_id"] == "a"


def test_flag_off_html_without_key_is_200(world):
    _set_flag("a", False)
    r = world["client"].get("/overlays/hud", params={"stream": "a"})
    assert r.status_code == 200


def test_hub_lists_only_key_free_streams_when_a_flag_is_on(world):
    _set_flag("a", True)
    r = world["client"].get("/overlays/")
    assert r.status_code == 200
    assert "?stream=a" not in r.text
    assert "?stream=b" in r.text
    assert HUB_KEY_NOTE in r.text
