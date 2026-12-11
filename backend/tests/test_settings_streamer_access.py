"""The "Streamer access" section of /settings.

Proves the server-rendered rows: a bound stream shows a truncated open_id (the
full value never reaches the browser), an unbound one says "no one", the
controls carry the confirm text, and the bind/revoke calls the page makes go
through the CSRF double-submit.
"""

import pytest
from fastapi.testclient import TestClient

from backend.app import config, db
from backend.app.main import app

OWNER = "owner@example.test"
SECRET = "unit-test-session-secret-0123456789"
FULL_ID = "-000abcdefGHIJKLMNOPQRSTUVWXYZ0123456789tail"
SHORT = FULL_ID[:6] + "…" + FULL_ID[-4:]


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(config, "TIKBOX_OWNER_EMAIL", OWNER, raising=False)
    monkeypatch.setattr(config, "TIKBOX_SESSION_SECRET", SECRET, raising=False)


@pytest.fixture
def client(configured):
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def clean():
    def wipe():
        with db.get_connection() as conn:
            conn.execute("DELETE FROM stream_owners")
            conn.execute("DELETE FROM streams WHERE id <> 'default'")

    wipe()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES "
            "('own1', 'Owned Room', 'ownedhandle', 1, 10, 1, 1)"
        )
        conn.execute(
            "INSERT INTO streams (id, display_name, streamer_handle, enabled, "
            "sort_order, created_at, updated_at) VALUES "
            "('free1', 'Free Room', 'freehandle', 1, 11, 1, 1)"
        )
    yield
    wipe()


def _page(client) -> str:
    response = client.get("/settings", headers={"X-Auth-Request-Email": OWNER})
    assert response.status_code == 200
    return response.text


def _owner_section(body: str) -> str:
    start = body.index('<section id="streamer-access"')
    return body[start : body.index("</section>", start)]


def _bind(client, stream_id, open_id=FULL_ID, csrf=None):
    token = client.cookies.get("tikbox_csrf") if csrf is None else csrf
    headers = {"X-CSRF-Token": token} if token else {}
    return client.put(
        f"/api/streams/{stream_id}/owner", json={"open_id": open_id}, headers=headers
    )


def _revoke(client, stream_id, csrf=None):
    token = client.cookies.get("tikbox_csrf") if csrf is None else csrf
    headers = {"X-CSRF-Token": token} if token else {}
    return client.delete(f"/api/streams/{stream_id}/owner", headers=headers)


def test_bound_row_shows_truncated_id_only(client):
    _page(client)
    assert _bind(client, "own1").status_code == 200

    body = _page(client)
    section = _owner_section(body)

    assert FULL_ID not in body
    assert FULL_ID[6:-4] not in body
    assert SHORT in section
    assert "since " in section
    assert "Owned Room" in section and "@ownedhandle" in section
    assert ">Revoke</button>" in section


def test_unbound_row_says_no_one_and_does_not_warn(client):
    section = _owner_section(_page(client))
    row = section[section.index('data-owner-row="free1"') :]
    row = row[: row.index("</tr>")]

    assert "no one — this stream has no streamer page" in row
    assert "Revoke" not in row
    assert 'class="owner-none"' in row
    assert "warn" not in row and "bad" not in row
    assert ">Bind</button>" in row


def test_revoke_control_carries_the_confirm_text(client):
    _page(client)
    _bind(client, "own1")
    section = _owner_section(_page(client))

    assert (
        f'data-confirm="Revoke access for {SHORT}? '
        'Their page stops working immediately."'
    ) in section


def test_help_line_names_the_login_page_and_log_line(client):
    section = _owner_section(_page(client))
    assert "/stream" in section
    assert "Streamer login complete: open_id=" in section


def test_bind_then_revoke_round_trip(client):
    _page(client)

    assert _bind(client, "free1").status_code == 200
    assert client.get("/api/streams/free1/owner").json()["open_id"] == FULL_ID
    assert FULL_ID not in _page(client)

    assert _revoke(client, "free1").status_code == 200
    assert client.get("/api/streams/free1/owner").json() is None

    section = _owner_section(_page(client))
    row = section[section.index('data-owner-row="free1"') :]
    assert "no one" in row[: row.index("</tr>")]


def test_bind_empty_and_oversized_return_400(client):
    _page(client)
    assert _bind(client, "free1", open_id="   ").status_code == 400
    assert _bind(client, "free1", open_id="x" * 201).status_code == 400


def test_mutations_without_csrf_are_rejected(client):
    _page(client)
    assert _bind(client, "free1", csrf="").status_code == 403
    assert _bind(client, "free1", csrf="wrong").status_code == 403
    assert client.get("/api/streams/free1/owner").json() is None

    assert _bind(client, "free1").status_code == 200
    assert _revoke(client, "free1", csrf="").status_code == 403
    assert _revoke(client, "free1", csrf="wrong").status_code == 403
    assert client.get("/api/streams/free1/owner").json() is not None


def test_short_open_ids_are_still_shortened():
    from backend.app.routers.settings_page import short_open_id

    assert short_open_id("abcdefghijkl") == "abcdef…ijkl"
    assert short_open_id("abcdefgh") == "ab…gh"
    assert short_open_id("abc") == "…"
    assert short_open_id(None) == ""
