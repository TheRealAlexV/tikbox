"""Phase 6: `/api/streams` CRUD and the daemon's secret-free stream config.

The suite-wide conftest overrides ``require_admin`` but not ``require_operator``,
so these calls authenticate with a real bearer token against a patched
``config.TIKBOX_ADMIN_TOKEN`` -- the same path the Stream Deck plugin uses. One
test proves the anonymous refusal, because a stream list is operator state.
"""

import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import app
from backend.app.routers.ingest import stream_status

ADMIN = "test-admin-token-streams-0123456789"
INGEST = "test-ingest-token-streams-abcdefghij"

AUTH = {"Authorization": f"Bearer {ADMIN}"}
INGEST_AUTH = {"Authorization": f"Bearer {INGEST}"}


@pytest.fixture
def keys_dir(tmp_path, monkeypatch):
    target = tmp_path / "stream-keys"
    monkeypatch.setattr(config, "STREAM_KEYS_DIR", str(target), raising=False)
    return target


@pytest.fixture
def client(monkeypatch, keys_dir):
    monkeypatch.setattr(config, "TIKBOX_ADMIN_TOKEN", ADMIN, raising=False)
    monkeypatch.setattr(config, "TIKBOX_INGEST_TOKEN", INGEST, raising=False)
    monkeypatch.setattr(config, "TIKBOX_MAX_STREAMS", 5, raising=False)
    # The shared test DB is reused across the module; leave only the seeded row.
    from backend.app.db import get_connection

    with TestClient(app) as test_client:
        with get_connection() as conn:
            conn.execute("DELETE FROM streams WHERE id <> 'default'")
            conn.commit()
        stream_status._reports.clear()
        yield test_client
    with get_connection() as conn:
        conn.execute("DELETE FROM streams WHERE id <> 'default'")
        conn.commit()


def _create(client, **overrides):
    body = {
        "id": "second",
        "display_name": "Second room",
        "streamer_handle": "second_handle",
    }
    body.update(overrides)
    return client.post("/api/streams", json=body, headers=AUTH)


def _public_text(response) -> str:
    return json.dumps(response.json())


def test_anonymous_list_is_refused(client):
    assert client.get("/api/streams").status_code == 401


def test_list_includes_default_and_never_returns_a_key(client):
    response = client.get("/api/streams", headers=AUTH)
    assert response.status_code == 200
    data = response.json()
    assert data["max_streams"] == 5
    ids = [row["id"] for row in data["streams"]]
    assert "default" in ids
    row = next(r for r in data["streams"] if r["id"] == "default")
    assert row["has_key"] is False
    assert row["key_last4"] is None
    assert set(row["status"]) == {
        "state",
        "last_event_at",
        "last_error",
        # The numeric room id the daemon reports; operator visibility only
        # (Euler reads streams.last_room_id), but a reported field must not be
        # silently dropped from the status payload.
        "room_id",
        "attempts_used_today",
        "attempts_cap",
        "remaining_minute",
        "remaining_hour",
        "remaining_day",
        "next_allowed_at",
        "offline_recheck_ms",
        "last_failure_class",
        "budget_exhausted",
        "dropped_messages",
        "dropped_by_method",
        "member_probe",
        "key_id",
        "key_pinned_at",
        "key_pin_age_s",
        "keys_total",
        "keys_available",
        "attempts_wasted",
        "attempts_wasted_by_class",
        "timestamp_fallbacks",
        "emote_events",
        "emote_malformed",
        "emote_url_rejected",
        # Chat frames that arrived with no text (missing or empty); emitted as
        # `comment: ''` and surfaced so they are not mistaken for empty messages.
        "chat_without_text",
        "social_unclassified",
        "refunded_today",
        "switches_today",
        "switch_cap_reached",
        "pool_attempts_hour",
        "pool_ceiling",
        "device_blocked_today",
        "pool_cooled_down",
        "pool_cooled_until",
        "keys",
    }
    # The pool-key pin is public on purpose: the daemon reports the pin start
    # (epochs-ms, converted to seconds like ``next_allowed_at``) and the hold
    # age, and the page renders both. A stream that has never pinned must
    # report JSON null for both -- no 500 from the age arithmetic and no
    # stringified ``"None"`` on the wire.
    assert row["status"]["key_pinned_at"] is None
    assert row["status"]["key_pin_age_s"] is None
    assert '"key_pinned_at":null' in response.text
    assert '"key_pin_age_s":null' in response.text
    assert "euler_api_key" not in _public_text(response)


def test_create_returns_public_shape_and_writes_key_file(client, keys_dir):
    secret = "euler-secret-abcd1234"
    response = _create(client, euler_api_key=secret)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == "second"
    assert body["has_key"] is True
    assert body["key_last4"] == "1234"
    assert secret not in _public_text(response)

    key_file = keys_dir / "second.key"
    assert key_file.read_text() == secret
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600

    listed = client.get("/api/streams", headers=AUTH)
    assert secret not in listed.text


def test_create_refuses_bad_id_duplicates_and_empty_handle(client):
    assert _create(client, id="Bad Slug").status_code == 400
    assert _create(client, id="default").status_code == 409
    assert _create(client, streamer_handle="  ").status_code == 400

    assert _create(client).status_code == 201
    assert _create(client).status_code == 409  # same id
    assert _create(client, id="third", streamer_handle="second_handle").status_code == 409


def test_handle_normalisation_rejects_case_and_at_variants(client):
    """One TikTok room must not become two streams: alice, Alice, @alice collide."""
    assert _create(client, id="alice", streamer_handle="alice").status_code == 201

    upper = _create(client, id="alice_upper", streamer_handle="Alice")
    assert upper.status_code == 409
    assert "already used" in upper.json()["detail"]

    at = _create(client, id="alice_at", streamer_handle="@alice")
    assert at.status_code == 409
    assert "already used" in at.json()["detail"]

    # The stored handle is normalised on the way in.
    listed = client.get("/api/streams", headers=AUTH).json()["streams"]
    alice = [row for row in listed if row["id"] == "alice"][0]
    assert alice["streamer_handle"] == "alice"


def test_patch_handle_normalisation_rejects_case_variant(client):
    assert _create(client, id="alice", streamer_handle="alice").status_code == 201
    assert _create(client, id="bob", streamer_handle="bob").status_code == 201

    response = client.patch(
        "/api/streams/bob", json={"streamer_handle": "@ALICE"}, headers=AUTH
    )
    assert response.status_code == 409
    assert "already used" in response.json()["detail"]

    # Normalising to the stream's own existing value is not a conflict.
    same = client.patch(
        "/api/streams/bob", json={"streamer_handle": "@BOB"}, headers=AUTH
    )
    assert same.status_code == 200
    assert same.json()["streamer_handle"] == "bob"


def test_create_refuses_past_the_limit(client, monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_MAX_STREAMS", 1, raising=False)
    response = _create(client)
    assert response.status_code == 409
    assert "stream limit reached (1)" in response.json()["detail"]


def test_patch_edits_fields_and_refuses_id_change(client):
    assert _create(client).status_code == 201

    response = client.patch(
        "/api/streams/second",
        json={"display_name": "Renamed", "enabled": False, "sort_order": 7},
        headers=AUTH,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["display_name"] == "Renamed"
    assert body["enabled"] is False
    assert body["sort_order"] == 7

    refused = client.patch("/api/streams/second", json={"id": "renamed"}, headers=AUTH)
    assert refused.status_code == 400
    assert "immutable" in refused.json()["detail"]


def test_patch_enforces_handle_uniqueness_and_clears_the_key(client, keys_dir):
    assert _create(client, id="alpha", streamer_handle="alpha_handle").status_code == 201
    assert _create(client, id="beta", streamer_handle="beta_handle", euler_api_key="k-9999").status_code == 201

    clash = client.patch(
        "/api/streams/beta", json={"streamer_handle": "alpha_handle"}, headers=AUTH
    )
    assert clash.status_code == 409

    cleared = client.patch("/api/streams/beta", json={"euler_api_key": ""}, headers=AUTH)
    assert cleared.status_code == 200
    assert cleared.json()["has_key"] is False
    assert not (keys_dir / "beta.key").exists()


def test_delete_refuses_default_and_removes_others(client, keys_dir):
    refused = client.delete("/api/streams/default", headers=AUTH)
    assert refused.status_code == 400
    assert "default" in refused.json()["detail"]

    assert _create(client, euler_api_key="doomed-0001").status_code == 201
    assert (keys_dir / "second.key").exists()
    assert client.delete("/api/streams/second", headers=AUTH).json() == {"deleted": "second"}
    assert client.delete("/api/streams/second", headers=AUTH).status_code == 404
    assert not (keys_dir / "second.key").exists()

    ids = [row["id"] for row in client.get("/api/streams", headers=AUTH).json()["streams"]]
    assert ids == ["default"]


def test_ingest_config_requires_the_ingest_token_not_the_operator_one(client):
    assert client.get("/api/ingest/streams").status_code == 401
    assert client.get("/api/ingest/streams", headers=AUTH).status_code == 401
    # The operator does not get the daemon's config with the ingest route open.
    assert client.get("/api/ingest/streams", headers=INGEST_AUTH).status_code == 200


def test_ingest_config_is_secret_free_and_versioned(client):
    first = client.get("/api/ingest/streams", headers=INGEST_AUTH)
    assert first.status_code == 200
    payload = first.json()
    assert payload["streams"] == [
        {
            "id": "default",
            "streamer_handle": "therealalexv",
            "has_key": False,
            "key_fingerprint": None,
        }
    ]
    version = payload["config_version"]
    assert isinstance(version, int)

    # Unchanged config -> unchanged version, every poll.
    again = client.get("/api/ingest/streams", headers=INGEST_AUTH).json()
    assert again["config_version"] == version

    secret = "euler-secret-xyz9876"
    assert _create(client, euler_api_key=secret).status_code == 201
    added = client.get("/api/ingest/streams", headers=INGEST_AUTH)
    assert secret not in added.text
    assert secret[-4:] not in added.text
    assert added.json()["config_version"] != version
    assert added.json()["streams"][-1]["id"] == "second"
    assert added.json()["streams"][-1]["streamer_handle"] == "second_handle"
    assert added.json()["streams"][-1]["has_key"] is True
    assert isinstance(added.json()["streams"][-1]["key_fingerprint"], str)
    assert len(added.json()["streams"][-1]["key_fingerprint"]) == 12

    # Rotating the key on an existing stream changes config_version and key_fingerprint
    rotated_secret = "euler-secret-abc1234"
    client.patch("/api/streams/second", json={"euler_api_key": rotated_secret}, headers=AUTH)
    rotated = client.get("/api/ingest/streams", headers=INGEST_AUTH)
    assert rotated_secret not in rotated.text
    assert rotated_secret[-4:] not in rotated.text
    assert rotated.json()["config_version"] != added.json()["config_version"]
    assert rotated.json()["streams"][-1]["key_fingerprint"] != added.json()["streams"][-1]["key_fingerprint"]

    # Disabling removes the row from the daemon's list and moves the version.
    client.patch("/api/streams/second", json={"enabled": False}, headers=AUTH)
    disabled = client.get("/api/ingest/streams", headers=INGEST_AUTH).json()
    assert [row["id"] for row in disabled["streams"]] == ["default"]
    assert disabled["config_version"] != added.json()["config_version"]


def test_status_route_keeps_its_shape_and_adds_per_stream_rows(client):
    response = client.get("/api/ingest/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["state"] in {"connected", "reconnecting", "disconnected"}
    assert [row["id"] for row in body["streams"]] == ["default"]
    assert body["streams"][0]["state"] == "unknown"


def test_status_route_merges_a_daemon_report(client):
    stream_status.apply_report(
        [
            {
                "id": "default",
                "state": "connected",
                "last_error": None,
                "attempts_used_today": 3,
            }
        ]
    )
    stream_status.on_event("default")
    body = client.get("/api/ingest/status", headers=AUTH).json()
    row = body["streams"][0]
    assert row["state"] == "connected"
    assert row["attempts_used_today"] == 3
    assert isinstance(row["last_event_at"], float)


def test_the_offline_recheck_interval_reaches_the_route(client):
    """The daemon's steady offline interval must survive the snapshot projection.

    It is stored by ``apply_report``; a projection that forgets it leaves the page
    unable to say how stale "offline" is, while the field still looks correct in
    the registry.
    """
    stream_status.apply_report(
        [{"id": "default", "state": "offline", "offline_recheck_ms": 300_000}]
    )
    assert stream_status.snapshot_one("default")["offline_recheck_ms"] == 300_000
    body = client.get("/api/ingest/status", headers=AUTH).json()
    assert body["streams"][0]["offline_recheck_ms"] == 300_000


def test_an_absent_or_bogus_recheck_interval_is_none_not_zero(client):
    stream_status.apply_report([{"id": "default", "state": "offline"}])
    assert client.get("/api/ingest/status", headers=AUTH).json()["streams"][0][
        "offline_recheck_ms"
    ] is None
    stream_status.apply_report(
        [{"id": "default", "state": "offline", "offline_recheck_ms": "300000"}]
    )
    assert client.get("/api/ingest/status", headers=AUTH).json()["streams"][0][
        "offline_recheck_ms"
    ] is None


def test_registry_forgets_a_deleted_stream():
    stream_status.apply_report([{"id": "gone", "state": "connected"}])
    stream_status.forget("gone")
    assert stream_status.snapshot_one("gone")["state"] == "unknown"


def test_a_stopped_row_clears_the_state_and_the_stale_timestamp():
    """A stream the daemon stopped must not keep reporting connected."""
    stream_status.apply_report(
        [{"id": "default", "state": "connected", "attempts_used_today": 2}]
    )
    stream_status.on_event("default")
    assert stream_status.snapshot_one("default")["state"] == "connected"
    assert stream_status.snapshot_one("default")["last_event_at"] is not None

    stream_status.apply_report([{"id": "default", "state": "stopped", "stopped": True}])
    row = stream_status.snapshot_one("default")
    assert row["state"] == "unknown"
    assert row["last_event_at"] is None
    assert row["attempts_used_today"] is None


def test_a_row_without_the_stopped_flag_still_merges():
    """Backward compatibility: an older daemon sends no ``stopped`` key."""
    stream_status.apply_report([{"id": "default", "state": "connected"}])
    assert stream_status.snapshot_one("default")["state"] == "connected"
    stream_status.apply_report([{"id": "default", "state": "backoff", "stopped": False}])
    assert stream_status.snapshot_one("default")["state"] == "backoff"


def test_status_route_does_not_shrink_when_a_stopped_row_arrives(client):
    """The response shape is unchanged; only the values reset."""
    stream_status.apply_report([{"id": "default", "state": "connected"}])
    stream_status.apply_report([{"id": "default", "state": "stopped", "stopped": True}])
    body = client.get("/api/ingest/status", headers=AUTH).json()
    assert [row["id"] for row in body["streams"]] == ["default"]
    assert body["streams"][0]["state"] == "unknown"
