"""Gift accounting on ``GET /api/events/gifts``.

The endpoint answers one question the stats roll-up cannot: what the room's gifts
were worth, priced server-side so two clients can never disagree about the rate.

The seed lives on its own stream so the shared session temp database (which every
other suite also writes to) cannot make a count flaky, and every assertion scopes
to that stream for the same reason. One row is planted on a second stream to prove
the room total is stream-scoped.
"""

import time

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.db import get_connection
from backend.app.main import app

STREAM = "gifts-test"
OTHER_STREAM = "gifts-other"

# One frozen instant, so the default 24 h window and the relative offsets below
# stay inside it however long the suite takes.
NOW = time.time()

ROSE = "Rose"
GALAXY = "Galaxy"
LOLLIPOP = "Lollipop"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _insert(conn, stream_id, event_id, when, user_id, username, display_name, data):
    import json

    raw = json.dumps({
        "id": event_id,
        "event_type": "gift",
        "timestamp": when,
        "user_id": user_id,
        "username": username,
        "display_name": display_name,
        "data": data,
    })
    conn.execute(
        "INSERT OR REPLACE INTO events "
        "(id, event_type, timestamp, user_id, username, display_name, "
        "raw_payload, processed, is_simulated, stream_id) "
        "VALUES (?, 'gift', ?, ?, ?, ?, ?, 1, 0, ?)",
        (event_id, when, user_id, username, display_name, raw, stream_id),
    )


@pytest.fixture(scope="module", autouse=True)
def seeded(client):
    with get_connection() as conn:
        for sid in (STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))

        # u1 sends two Roses; the second is a separate frame.
        _insert(conn, STREAM, "g1", NOW - 300, "u1", "alice", "Alice",
                {"gift_name": ROSE, "diamond_count": 1, "repeat_count": 1})
        _insert(conn, STREAM, "g2", NOW - 290, "u1", "alice", "Alice",
                {"gift_name": ROSE, "diamond_count": 1, "repeat_count": 1})

        # Two different people whose display name is the same "Sam".
        _insert(conn, STREAM, "g3", NOW - 280, "u2", "bob", "Sam",
                {"gift_name": GALAXY, "diamond_count": 100, "repeat_count": 1})
        # A 5x combo: diamond_count is the per-frame price, repeat_count the streak.
        _insert(conn, STREAM, "g4", NOW - 270, "u3", "carol", "Sam",
                {"gift_name": GALAXY, "diamond_count": 100, "repeat_count": 5})

        # No user id at all: the gifter key must fall back to the username.
        _insert(conn, STREAM, "g5", NOW - 260, None, "dave", "Dave",
                {"gift_name": ROSE, "diamond_count": 1, "repeat_count": 1})

        # Three unpriceable frames, one per shape a missing price takes.
        _insert(conn, STREAM, "g6", NOW - 250, "u5", "eve", "Eve",
                {"gift_name": LOLLIPOP, "repeat_count": 1})
        _insert(conn, STREAM, "g7", NOW - 240, "u6", "frank", "Frank",
                {"gift_name": LOLLIPOP, "diamond_count": None, "repeat_count": 1})
        _insert(conn, STREAM, "g8", NOW - 230, "u7", "gina", "Gina",
                {"gift_name": LOLLIPOP, "diamond_count": "50", "repeat_count": 1})

        # Another room's gift, which no STREAM-scoped total may include.
        _insert(conn, OTHER_STREAM, "o1", NOW - 200, "o", "other", "Other",
                {"gift_name": ROSE, "diamond_count": 5, "repeat_count": 1})
        conn.commit()
        yield
        for sid in (STREAM, OTHER_STREAM):
            conn.execute("DELETE FROM events WHERE stream_id = ?", (sid,))
        conn.commit()


def _gifts(client, params=None):
    query = {"stream": STREAM}
    query.update(params or {})
    r = client.get("/api/events/gifts", params=query)
    assert r.status_code == 200, (query, r.status_code, r.text)
    return r.json()


# --------------------------------------------------------------- pricing ---


def test_absent_or_null_price_adds_no_diamonds_and_is_counted(client):
    body = _gifts(client)
    totals = body["totals"]

    # 1 + 1 + 100 + 100 + 1; the three unpriceable frames add nothing. A "0 for
    # unknown" shortcut would still pass the diamond sum here, which is exactly
    # why unknown_price_frames exists: it is the part good sense cannot fake.
    assert totals["diamonds"] == 203
    assert totals["unknown_price_frames"] == 3
    assert totals["frames"] == 8

    lollipop = next(g for g in body["by_gift"] if g["gift_name"] == LOLLIPOP)
    assert lollipop["frames"] == 3
    assert lollipop["diamonds"] == 0
    assert lollipop["est_payout_usd"] == 0.0


def test_repeat_count_is_reported_but_diamonds_are_counted_once_per_frame(client):
    body = _gifts(client)
    galaxy = next(g for g in body["by_gift"] if g["gift_name"] == GALAXY)

    # g3 and g4 are two frames of 100 diamonds each. repeat_sum shows the 5x
    # combo (1 + 5 = 6); diamonds stay 200 and NOT 100 + 100*5 = 600, because
    # repeat_count is the streak's running total and a 5x combo arrives as frames
    # carrying 1, 2, 3, 4, 5 -- multiplying would bill the same diamonds five
    # times. This test pins which of the two numbers the payout uses.
    assert galaxy["frames"] == 2
    assert galaxy["repeat_sum"] == 6
    assert galaxy["diamonds"] == 200
    assert galaxy["est_payout_usd"] == 1.0


def test_payout_uses_the_configured_rate(monkeypatch, client):
    # All three move together: a payout range is one thought, not three knobs.
    monkeypatch.setattr(config, "USD_PER_DIAMOND", 0.01)
    monkeypatch.setattr(config, "USD_PER_DIAMOND_LOW", 0.006)
    monkeypatch.setattr(config, "USD_PER_DIAMOND_HIGH", 0.014)
    body = _gifts(client)
    totals = body["totals"]

    assert totals["usd_per_diamond"] == 0.01
    assert totals["usd_per_diamond_low"] == 0.006
    assert totals["usd_per_diamond_high"] == 0.014
    assert totals["est_payout_usd"] == round(203 * 0.01, 2)
    assert totals["est_payout_low_usd"] == round(203 * 0.006, 2)
    assert totals["est_payout_high_usd"] == round(203 * 0.014, 2)
    assert (totals["est_payout_low_usd"] < totals["est_payout_usd"]
            < totals["est_payout_high_usd"])

    galaxy = next(g for g in body["by_gift"] if g["gift_name"] == GALAXY)
    assert galaxy["est_payout_usd"] == round(200 * 0.01, 2)
    assert galaxy["est_payout_low_usd"] == round(200 * 0.006, 2)
    assert galaxy["est_payout_high_usd"] == round(200 * 0.014, 2)

    bob = next(g for g in body["by_gifter"] if g["user_id"] == "u2")
    assert bob["est_payout_usd"] == round(100 * 0.01, 2)
    assert bob["est_payout_low_usd"] == round(100 * 0.006, 2)
    assert bob["est_payout_high_usd"] == round(100 * 0.014, 2)

    # Compared against the module values, not literals: an operator who sets
    # TIKBOX_USD_PER_DIAMOND* in .env must not turn the suite red. The shipped
    # defaults are asserted in test_default_rates_are_the_documented_estimates.
    assert totals["usd_per_diamond"] == config.USD_PER_DIAMOND
    assert (totals["est_payout_low_usd"] < totals["est_payout_usd"]
            < totals["est_payout_high_usd"])


def test_labels_are_verbatim_and_money_is_never_presented_as_fact(client):
    totals = _gifts(client)["totals"]

    assert totals["rate_label"] == (
        "estimated payout — not an official TikTok figure; TikTok publishes no "
        "conversion rate and the real amount varies by region and rewards programme"
    )
    assert totals["gift_cost_label"] == (
        "estimated gift cost to viewers — coin price varies by pack, region and "
        "in-app purchase"
    )

    # Viewer spend is its own, wider range: 1 coin per diamond of catalogue value,
    # at $0.0105 (web) to $0.0152 (in-app). Never a single "spent" figure, and
    # never the same number as the streamer's payout.
    assert totals["est_gift_cost_low_usd"] == round(203 * 0.0105, 2)
    assert totals["est_gift_cost_high_usd"] == round(203 * 0.0152, 2)
    assert (totals["est_gift_cost_low_usd"]
            > totals["est_payout_high_usd"])


def test_default_rates_are_the_documented_estimates(client):
    # The shipped defaults, independent of whatever .env says at runtime.
    from pathlib import Path

    source = Path(config.__file__).read_text()
    assert 'os.getenv("TIKBOX_USD_PER_DIAMOND", "0.005")' in source
    assert 'os.getenv("TIKBOX_USD_PER_DIAMOND_LOW", "0.0025")' in source
    assert 'os.getenv("TIKBOX_USD_PER_DIAMOND_HIGH", "0.0053")' in source

    # With the defaults live, the midpoint is round(diamonds * 0.005) and the
    # bounds bracket it. Skipped when the environment overrides the rate, since
    # then the assertion is about the operator's box, not the shipped default.
    if (config.USD_PER_DIAMOND, config.USD_PER_DIAMOND_LOW,
            config.USD_PER_DIAMOND_HIGH) != (0.005, 0.0025, 0.0053):
        pytest.skip("TIKBOX_USD_PER_DIAMOND* is overridden in this environment")

    totals = _gifts(client)["totals"]
    assert totals["est_payout_usd"] == round(203 * 0.005, 2)
    assert totals["est_payout_low_usd"] < totals["est_payout_usd"] < totals["est_payout_high_usd"]


# --------------------------------------------------------------- gifters ---


def test_gifter_key_is_user_id_then_username(client):
    body = _gifts(client, {"gifter_limit": "100"})
    rows = body["by_gifter"]

    assert body["by_gifter_total"] == 7
    assert body["totals"]["unique_gifters"] == 7

    # bob and carol share the display name "Sam". They are two gifters, and
    # keying on display_name -- or on username alone -- would merge them.
    sams = [r for r in rows if r["display_name"] == "Sam"]
    assert len(sams) == 2
    assert {r["user_id"] for r in sams} == {"u2", "u3"}
    assert all(r["diamonds"] == 100 for r in sams)

    # g5 has no user id, so the gifter is the username.
    dave = next(r for r in rows if r["username"] == "dave")
    assert dave["user_id"] is None
    assert dave["gifts"] == 1
    assert dave["diamonds"] == 1

    # Sorted by diamonds desc, so the two 100s lead.
    assert [r["diamonds"] for r in rows[:2]] == [100, 100]
    assert rows[0]["est_payout_usd"] == 0.5


def test_gifter_pagination_pages_are_disjoint_and_complete(client):
    full = _gifts(client, {"gifter_limit": "100"})
    page_a = _gifts(client, {"gifter_limit": "2", "gifter_offset": "0"})
    page_b = _gifts(client, {"gifter_limit": "2", "gifter_offset": "2"})
    page_c = _gifts(client, {"gifter_limit": "2", "gifter_offset": "4"})
    page_d = _gifts(client, {"gifter_limit": "2", "gifter_offset": "6"})

    pages = [p["by_gifter"] for p in (page_a, page_b, page_c, page_d)]
    assert [len(p) for p in pages] == [2, 2, 2, 1]

    seen = [r["username"] for page in pages for r in page]
    assert len(seen) == len(set(seen)) == 7
    assert seen == [r["username"] for r in full["by_gifter"]]

    # Every page recomputes over the same filtered set, so the totals never move
    # with the page, and the pages add up to the headline.
    assert {p["totals"]["diamonds"] for p in (page_a, page_b, page_c, page_d)} == {203}
    assert sum(r["diamonds"] for page in pages for r in page) == 203

    empty = _gifts(client, {"gifter_limit": "25", "gifter_offset": "99"})
    assert empty["by_gifter"] == []
    assert empty["by_gifter_total"] == 7


def test_top_gift_list_is_capped_and_counts_the_rest(monkeypatch, client):
    body = _gifts(client)
    assert body["by_gift_total"] == 3
    assert body["more"] == 0
    assert [g["gift_name"] for g in body["by_gift"]] == [GALAXY, ROSE, LOLLIPOP]

    # A short cap proves `more` is a count, not a boolean: 3 names, 1 shown.
    from backend.app.routers import events as events_router

    monkeypatch.setattr(events_router, "_GIFT_TOP", 1)
    capped = _gifts(client)
    assert [g["gift_name"] for g in capped["by_gift"]] == [GALAXY]
    assert capped["more"] == 2
    assert capped["by_gift_total"] == 3
    # The cap must not touch the totals: the top list is a view, not the data.
    assert capped["totals"]["diamonds"] == 203


# ---------------------------------------------------------------- filters ---


def test_filters_compose_and_the_total_is_stream_scoped(client):
    # Gift name only.
    rose = _gifts(client, {"gift": ROSE})
    assert rose["totals"]["frames"] == 3
    assert rose["totals"]["diamonds"] == 3

    # Gift name + since: g1 (NOW-300) drops out, g2 and g5 stay.
    windowed = _gifts(client, {"gift": ROSE, "since": str(NOW - 295)})
    assert windowed["totals"]["frames"] == 2
    assert windowed["totals"]["diamonds"] == 2
    assert windowed["window"]["since"] == pytest.approx(NOW - 295, abs=1)

    # q is the gift-name search: "Gal" must not match the gifters of Rose.
    narrowed = _gifts(client, {"q": "Gal"})
    assert [g["gift_name"] for g in narrowed["by_gift"]] == [GALAXY]

    # Unscoped, the other room's Rose is visible; scoped it is not. That is the
    # proof the headline is a room total and not a global one.
    global_body = client.get("/api/events/gifts", params={"gift": ROSE}).json()
    assert global_body["totals"]["diamonds"] > rose["totals"]["diamonds"]

    # event_type is accepted and then forced: asking for chat must not narrow
    # (or widen) a gift answer.
    forced = _gifts(client, {"event_type": "chat"})
    assert forced["totals"] == _gifts(client)["totals"]


def test_window_defaults_to_24h_and_clamps_until(client):
    body = _gifts(client)
    assert body["window"]["until"] <= time.time() + 1
    assert body["window"]["until"] - body["window"]["since"] == pytest.approx(
        24 * 3600, abs=5
    )
    assert body["window"]["capped"] is False

    last_hour = _gifts(client, {"last": "1h"})
    assert last_hour["window"]["until"] - last_hour["window"]["since"] == pytest.approx(
        3600, abs=5
    )
    # NOW is older than the request time, so a 1 h window still holds the seed.
    assert last_hour["totals"]["frames"] == 8

    # until is a ceiling: a future value is clamped, never rejected.
    future = _gifts(client, {"until": str(time.time() + 3600)})
    assert future["window"]["until"] <= time.time() + 1
    assert future["totals"]["frames"] == 8


@pytest.mark.parametrize("params", [
    {"min_diamonds": "abc"},
    {"max_repeat": "1.5"},
    {"min_diamonds": "10", "max_diamonds": "5"},
    {"since": "yesterday"},
    {"last": "bogus"},
    {"last": "8d"},
    {"last": "1h", "since": "0"},
    {"event_type": "gift,wat"},
    {"gifter_limit": "0"},
    {"gifter_limit": "101"},
    {"gifter_offset": "-1"},
])
def test_invalid_params_are_400_not_422(client, params):
    query = {"stream": STREAM}
    query.update(params)
    r = client.get("/api/events/gifts", params=query)
    assert r.status_code == 400, (query, r.status_code, r.text)
