"""The status page must tell a wait apart from an exhausted budget, and must
measure against the cap the daemon actually enforced.

Three confirmed defects:
  * a stream that had never attempted rendered "Budget spent" because a
    time-wait refusal was reported as ``budget_exhausted``;
  * ``DEFAULT_ATTEMPT_CAP = 1200`` disagreed with the daemon's 100, so the page
    printed "2% within cap" against a number nothing enforced;
  * ``attempts_cap`` was stripped by the ingest registry, so the page could not
    use the daemon's number even when it was sent.
"""

from __future__ import annotations

from backend.app.routers import settings_page
from backend.app.routers.ingest import StreamStatusRegistry


def _row(status: dict, stream_id: str = "room") -> dict:
    return {
        "id": stream_id,
        "display_name": "Room",
        "streamer_handle": "room",
        "enabled": True,
        "has_key": False,
        "key_last4": None,
        "sort_order": 0,
        "status": status,
    }


def test_wait_state_is_not_labelled_budget_spent():
    label, tone = settings_page._live(
        {"enabled": True, "status": {"state": "waiting", "budget_exhausted": False}}
    )
    assert label != "Budget spent"
    assert label == "Next attempt soon"
    assert tone in settings_page.TONE_CLASS


def test_budget_spent_is_labelled_only_for_real_exhaustion():
    assert settings_page._live(
        {"enabled": True, "status": {"state": "budget_exhausted", "budget_exhausted": True}}
    )[0] == "Budget spent"
    assert settings_page._live(
        {"enabled": True, "status": {"state": "backoff", "budget_exhausted": False}}
    )[0] != "Budget spent"


def test_registry_forwards_the_attempts_cap():
    registry = StreamStatusRegistry()
    registry.apply_report(
        [{"id": "room", "state": "backoff", "attempts_used_today": 27, "attempts_cap": 1500}]
    )
    snapshot = registry.snapshot_one("room")
    assert snapshot["attempts_cap"] == 1500
    assert snapshot["attempts_used_today"] == 27


def test_status_payload_uses_the_daemons_cap_not_the_1200_default(monkeypatch):
    monkeypatch.setenv("TIKBOX_ATTEMPT_CAP", "1200")
    payload = settings_page.status_payload(
        [
            _row(
                {
                    "state": "connected",
                    "attempts_used_today": 27,
                    "attempts_cap": 100,
                    "budget_exhausted": False,
                }
            )
        ],
        now=1_767_000_000.0,
    )
    budget = payload["streams"][0]["budget"]
    assert budget["cap"] == 100
    assert budget["pct"] == 27
    assert "1200" not in budget["note"]
    assert payload["budget"]["cap"] == 100


def test_status_payload_falls_back_when_the_daemon_reports_no_cap():
    payload = settings_page.status_payload(
        [_row({"state": "unknown", "attempts_used_today": 27})],
        now=1_767_000_000.0,
    )
    assert payload["streams"][0]["budget"]["cap"] == settings_page.DEFAULT_ATTEMPT_CAP


def test_offline_room_is_labelled_streamer_offline():
    label, _tone = settings_page._live(
        {"enabled": True, "status": {"state": "backoff", "last_failure_class": "not_live"}}
    )
    assert label == "Streamer offline"


def test_percentage_is_capped_at_100_and_never_within_cap_when_exhausted():
    assert settings_page.budget_view(1500, 100)["pct"] <= 100
    view = settings_page.budget_view(100, 100, exhausted=True)
    assert view["pct"] <= 100
    assert view["chip"] != "Within cap"
    assert view["chip"] == "At cap"
    assert view["tone"] == "bad"
