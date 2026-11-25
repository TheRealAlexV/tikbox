"""The public root URL is the operator's front door.

A JSON 404 at ``/`` reads as a broken deployment, so these tests pin the page
that replaces it: HTML, every overlay reachable, and a status read that cannot
take the page down.
"""

import re

from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.routers.index import _human_uptime
from backend.app.routers.overlay import OVERLAY_WIDGETS

client = TestClient(app)


def test_root_serves_the_operator_index():
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert "Overlays" in response.text
    assert "TikBox" in response.text


def test_root_links_every_overlay_and_nothing_else():
    body = client.get("/").text
    linked = set(re.findall(r'href="/overlays/([a-z0-9_-]+)"', body))
    # Derived from the registry the overlay route validates against, so a rename
    # or a fourteenth overlay cannot leave the front page out of date.
    assert linked == set(OVERLAY_WIDGETS)
    assert len(linked) == 13


def test_overlay_links_open_in_a_new_tab():
    body = client.get("/").text
    for link in re.findall(r"<a [^>]*href=\"/overlays/[^\"]+\"[^>]*>", body):
        assert 'target="_blank"' in link
        assert 'rel="noopener"' in link


def test_status_strip_matches_healthz():
    status = client.get("/healthz").json()
    body = client.get("/").text
    assert status["version"] in body
    assert status["state"] in body
    # Uptime is rendered in human terms, never as raw seconds. Read the element
    # itself rather than searching the whole page for the raw number: the page's
    # own CSS contains values such as ``letter-spacing: 0.09em``, and on a cold
    # app the uptime rounds to exactly that, which made a whole-body search fail
    # spuriously.
    rendered = re.search(r'id="uptime"[^>]*>([^<]+)<', body)
    assert rendered, "the index page has no uptime element"
    assert re.fullmatch(
        r"\d+(?:\.\d+)? (?:second|minute|hour|day)s?", rendered.group(1)
    ), f"uptime is not humanised: {rendered.group(1)!r}"


def test_a_broken_status_read_still_renders(monkeypatch):
    async def boom():
        raise RuntimeError("health is down")

    monkeypatch.setattr("backend.app.routers.health.healthz", boom)
    response = client.get("/")
    assert response.status_code == 200
    assert "Overlays" in response.text
    assert response.text.count("unavailable") == 3


def test_uptime_reads_in_human_terms():
    assert _human_uptime(30910.2) == "8.6 hours"
    assert _human_uptime(42) == "42 seconds"
    assert _human_uptime(1) == "1 second"
    assert _human_uptime(90) == "1.5 minutes"
    assert _human_uptime(86400 * 2) == "2 days"
    assert _human_uptime(None) == "unavailable"


def test_favicon_answers_204_with_no_body():
    response = client.get("/favicon.ico")
    assert response.status_code == 204
    assert response.content == b""
