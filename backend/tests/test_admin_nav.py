"""``GET /admin-nav`` -- the link set the current listener can actually serve.

The failure this pins is a nav that links somewhere the listener 404s: on the
firewalled ``:80`` vhost, ``/`` and ``/settings`` do not exist, so offering them
is worse than offering nothing. The origin is decided from ``X-Forwarded-Proto``
(``https`` -> the full set, anything else -> the small one), and an absent or
unrecognised header must fail closed to the small set.
"""

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app

client = TestClient(app)


def _nav(proto: str | None) -> dict:
    headers = {} if proto is None else {"X-Forwarded-Proto": proto}
    response = client.get("/admin-nav", headers=headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    return response.json()


def _hrefs(payload: dict) -> list[str]:
    return [item["href"] for item in payload["items"]]


def test_https_gets_the_full_operator_set():
    payload = _nav("https")
    assert payload["origin"] == "sso"
    assert _hrefs(payload) == ["/", "/events", "/gifts", "/overlays/", "/settings"]


def test_plain_http_gets_only_the_pages_that_answer_there():
    payload = _nav("http")
    assert payload["origin"] == "lan"
    assert _hrefs(payload) == ["/events", "/gifts", "/overlays/"]
    # The two paths the :80 vhost 404s must never appear on the lan set.
    assert "/settings" not in _hrefs(payload)
    assert "/" not in _hrefs(payload)


@pytest.mark.parametrize("proto", [None, "", "  ", "HTTPS-ish", "https, http", "gopher"])
def test_unrecognised_or_absent_proto_fails_closed_to_the_lan_set(proto):
    payload = _nav(proto)
    assert payload["origin"] == "lan"
    assert _hrefs(payload) == ["/events", "/gifts", "/overlays/"]


def test_items_carry_a_label_and_an_absolute_path():
    for payload in (_nav("https"), _nav("http")):
        for item in payload["items"]:
            assert set(item) == {"label", "href"}
            assert item["label"].strip()
            assert item["href"].startswith("/")


def test_response_is_not_cacheable():
    response = client.get("/admin-nav", headers={"X-Forwarded-Proto": "http"})
    assert response.headers["cache-control"] == "no-store"
    assert "x-forwarded-proto" in response.headers["vary"].lower()


def test_post_is_not_a_route():
    # GET-only in the app; nginx denies the method outright on :80 (403) and the
    # app itself has no POST handler behind it.
    assert client.post("/admin-nav", headers={"X-Forwarded-Proto": "http"}).status_code == 405


def test_the_shared_client_is_served_from_the_overlay_asset_route():
    response = client.get("/overlays/admin-nav.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert 'setAttribute("aria-label", "Admin")' in response.text


def test_pages_that_carry_the_nav_offer_a_placeholder_and_the_client():
    # /settings needs an owner session to render at all, so it is covered by the
    # live screenshot run instead of here. frontend/events.html is another
    # lane's file right now and is not touched or asserted.
    for path in ("/", "/overlays/"):
        body = client.get(path).text
        assert '<div id="admin-nav"></div>' in body, path
        assert '<script src="/overlays/admin-nav.js" defer></script>' in body, path


def test_the_overlay_hub_declares_the_dark_register():
    body = client.get("/overlays/").text
    assert 'data-admin-nav-tone="dark"' in body
