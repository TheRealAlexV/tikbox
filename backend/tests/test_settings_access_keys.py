"""Per-stream access configuration in Settings and its operator API.

The load-bearing claims: a minted key is returned exactly once, a stored hash
never leaves the server, rotation has a grace window and revocation does not,
a stream cannot reach another stream's key, policy changes need the operator
CSRF token, and the rendered page never contains a secret.
"""

import hashlib
import types

import pytest
from fastapi.testclient import TestClient

from backend.app import config, db, streamaccess
from backend.app.main import app

OWNER = "owner@example.test"
SESSION_SECRET = "unit-test-session-secret-0123456789"
STREAMCODE_SECRET = "unit-test-streamcode-secret-0123456789"
FULL_ID = "-000abcdefGHIJKLMNOPQRSTUVWXYZ0123456789tail"
SHORT = FULL_ID[:6] + "…" + FULL_ID[-4:]
CODE = "the-secret-code"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SESSION_SECRET, raising=False)
    monkeypatch.setattr(config, "TIKBOX_STREAMCODE_SECRET", STREAMCODE_SECRET, raising=False)


@pytest.fixture(autouse=True)
def clean():
    def wipe():
        with db.get_connection() as conn:
            conn.execute("DELETE FROM stream_owners")
            conn.execute("DELETE FROM stream_overlay_keys")
            conn.execute("DELETE FROM stream_access_failures")
            conn.execute("DELETE FROM streams WHERE id <> 'default'")

    wipe()
    with db.get_connection() as conn:
        for sid, name, handle, order in (
            ("alpha", "Alpha Room", "alphahandle", 10),
            ("beta", "Beta Room", "betahandle", 11),
        ):
            conn.execute(
                "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
                "sort_order, created_at, updated_at) VALUES (?, ?, ?, 1, ?, 1, 1)",
                (sid, name, handle, order),
            )
        conn.commit()
    yield
    wipe()


@pytest.fixture
def client(configured):
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture
def clock(monkeypatch):
    """A frozen clock installed inside ``streamaccess`` only."""
    state = {"now": 1_700_000_000.0}
    monkeypatch.setattr(
        streamaccess, "time", types.SimpleNamespace(time=lambda: state["now"])
    )
    return state


def _settings(client: TestClient) -> str:
    response = client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert response.status_code == 200
    return response.text


def _csrf(client: TestClient) -> str:
    _settings(client)
    token = client.cookies.get("tikbox_csrf")
    assert token
    return token


def _post_key(client: TestClient, stream_id: str, *, rotate: bool = False) -> dict:
    path = f"/api/streams/{stream_id}/overlay-key" + ("/rotate" if rotate else "")
    response = client.post(path, headers={"X-CSRF-Token": _csrf(client)})
    assert response.status_code == 200, response.text
    return response.json()


def _set_code(stream_id: str, code: str = CODE) -> str:
    stored = streamaccess.hash_code(code)
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE streams SET access_code_hash = ?, code_version = 1 WHERE id = ?",
            (stored, stream_id),
        )
        conn.commit()
    return stored


def test_create_returns_the_full_url_once_and_never_the_hash(client):
    data = _post_key(client, "alpha")
    token = data["key"]
    assert len(token) == 64
    stored_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    assert data["urls"], "the response must carry the widget URLs"
    assert "mostlikes" in data["urls"]
    assert data["urls"]["mostlikes"] == (
        f"https://testserver/overlays/mostlikes?stream=alpha&k={token}"
    )
    for url in data["urls"].values():
        assert url.startswith("https://testserver/overlays/")
        assert f"?stream=alpha&k={token}" in url
    for url in data["local_urls"].values():
        assert url.startswith("http://10.100.0.46/overlays/")
        assert "127.0.0.1" not in url
    assert stored_hash not in str(data)

    listing = client.get("/api/streams").text
    assert token not in listing
    assert stored_hash not in listing
    row = next(r for r in client.get("/api/streams").json()["streams"] if r["id"] == "alpha")
    assert row["overlay_key_active"] is True
    assert row["overlay_key_last_used_at"] is None


def test_rotate_keeps_the_old_key_through_the_grace_window(client, clock):
    old = _post_key(client, "alpha")["key"]
    new = _post_key(client, "alpha", rotate=True)["key"]
    assert old != new

    assert streamaccess.verify_overlay_key(old, now=clock["now"]) == "alpha"
    assert streamaccess.verify_overlay_key(new, now=clock["now"]) == "alpha"

    after = clock["now"] + streamaccess.OVERLAY_ROTATION_GRACE_SECONDS + 1
    assert streamaccess.verify_overlay_key(old, now=after) is None
    assert streamaccess.verify_overlay_key(new, now=after) == "alpha"


def test_revoke_kills_the_key_immediately(client, clock):
    token = _post_key(client, "alpha")["key"]
    assert streamaccess.verify_overlay_key(token, now=clock["now"]) == "alpha"

    response = client.delete(
        "/api/streams/alpha/overlay-key", headers={"X-CSRF-Token": _csrf(client)}
    )
    assert response.status_code == 200
    assert response.json()["revoked"] is True
    assert streamaccess.verify_overlay_key(token, now=clock["now"]) is None


def test_a_stream_cannot_reach_another_streams_key(client, clock):
    alpha = _post_key(client, "alpha")["key"]
    beta = _post_key(client, "beta")["key"]
    assert streamaccess.verify_overlay_key(alpha, now=clock["now"]) == "alpha"
    assert streamaccess.verify_overlay_key(beta, now=clock["now"]) == "beta"

    # Revocation is per stream: beta's key survives alpha's revoke.
    client.delete("/api/streams/alpha/overlay-key", headers={"X-CSRF-Token": _csrf(client)})
    assert streamaccess.verify_overlay_key(beta, now=clock["now"]) == "beta"


def test_access_code_set_is_write_only_and_bumps_the_version(client):
    response = client.post(
        "/api/streams/alpha/access-code",
        json={"code": CODE},
        headers={"X-CSRF-Token": _csrf(client)},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["has_access_code"] is True
    assert body["code_version"] >= 1
    assert CODE not in response.text
    assert "scrypt" not in response.text

    cleared = client.request(
        "DELETE",
        "/api/streams/alpha/access-code",
        headers={"X-CSRF-Token": client.cookies.get("tikbox_csrf")},
    )
    assert cleared.status_code == 200
    assert cleared.json()["has_access_code"] is False
    assert cleared.json()["code_version"] > body["code_version"]


def test_policy_patch_requires_csrf_and_is_operator_only(client):
    session_csrf = _csrf(client)
    missing = client.patch(
        "/api/streams/alpha/overlay-policy", json={"overlay_key_required": True}
    )
    assert missing.status_code == 403

    anonymous = TestClient(app, base_url="https://testserver")
    assert (
        anonymous.patch(
            "/api/streams/alpha/overlay-policy", json={"overlay_key_required": True}
        ).status_code
        == 401
    )

    ok = client.patch(
        "/api/streams/alpha/overlay-policy",
        json={"overlay_key_required": True, "overlay_local_url": True},
        headers={"X-CSRF-Token": session_csrf},
    )
    assert ok.status_code == 200
    assert ok.json()["overlay_key_required"] is True
    assert ok.json()["overlay_local_url"] is True


def test_settings_never_render_a_secret_or_a_full_open_id(client):
    stored = _set_code("alpha")
    token = _post_key(client, "alpha")["key"]
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO stream_owners (open_id, stream_id, granted_at, granted_by) "
            "VALUES (?, 'alpha', 1, 'test')",
            (FULL_ID,),
        )
        conn.commit()

    body = _settings(client)
    assert stored not in body
    assert CODE not in body
    assert token not in body
    assert hashlib.sha256(token.encode("utf-8")).hexdigest() not in body
    assert FULL_ID not in body
    assert SHORT in body


def test_settings_access_block_carries_the_exact_copy(client):
    body = _settings(client)
    start = body.index('<section id="stream-access"')
    section = body[start : body.index("</section>", start)]

    assert "Static access code" in section
    assert "Set code" in section
    assert "Clear code" in section
    assert "one code per stream · rotating it signs out existing sessions" in section
    assert "Create overlay key" in section
    assert "Rotate" in section
    assert "Revoke" in section
    assert "never used" in section
    assert "Require overlay key" in section
    assert "off — anyone with the overlay URL can read this stream's overlays" in section
    assert "Local OBS URL" in section
    assert "use the plain-HTTP origin for OBS on the LAN (10.100.0.46:80)" in section
    assert "127.0.0.1" not in section


def test_settings_policy_copy_flips_when_the_toggle_is_on(client):
    client.patch(
        "/api/streams/alpha/overlay-policy",
        json={"overlay_key_required": True},
        headers={"X-CSRF-Token": _csrf(client)},
    )
    body = _settings(client)
    start = body.index('<section id="stream-access"')
    section = body[start : body.index("</section>", start)]
    assert "on — overlay URLs need ?k=; a missing key is refused" in section
