import pytest
import time
from backend.app.gamification import (
    PointsManager,
    LeaderboardEngine,
    AuctionEngine,
    ThroneEngine,
    WheelOfActions,
    GoalManager
)
from backend.app.actions_engine import ActionsEngine, SongQueueManager

@pytest.fixture
def gamification_db(tmp_path):
    db_file = tmp_path / "test_gamification.db"
    from backend.app.db import init_db
    init_db(str(db_file))
    return str(db_file)

def test_points_economy_and_redemption(gamification_db):
    pm = PointsManager(db_path=gamification_db)

    # Chat accrual
    user = pm.record_activity("u123", "cool_viewer", activity_type="chat")
    assert user.points == 5
    assert user.total_diamonds_gifted == 0

    # Gift multiplier accrual (10 diamonds * 10 multiplier = 100 points)
    user2 = pm.record_activity("u123", "cool_viewer", activity_type="gift", diamonds=10)
    assert user2.points == 105
    assert user2.total_diamonds_gifted == 10

    # Redemption
    ok, bal, msg = pm.redeem_reward("u123", cost=50, reward_id="vip_badge")
    assert ok is True
    assert bal == 55

    # Insufficient balance redemption
    fail_ok, bal, msg = pm.redeem_reward("u123", cost=1000, reward_id="super_reward")
    assert fail_ok is False
    assert bal == 55

def test_sliding_window_leaderboard(gamification_db):
    pm = PointsManager(db_path=gamification_db)
    lb = LeaderboardEngine(db_path=gamification_db)

    pm.record_activity("u1", "alice", activity_type="gift", diamonds=50)
    pm.record_activity("u2", "bob", activity_type="gift", diamonds=100)

    # All-time leaderboard by points
    all_time = lb.get_leaderboard(timeframe="all_time", metric="points", limit=5)
    assert len(all_time) == 2
    assert all_time[0]["username"] == "bob"

    # All-time leaderboard by diamonds
    all_time_diamonds = lb.get_leaderboard(timeframe="all_time", metric="diamonds", limit=5)
    assert all_time_diamonds[0]["total_diamonds_gifted"] == 100

def test_auction_engine_and_snipe_overtime():
    auction = AuctionEngine()
    auction.start_auction(item_name="Signed Poster", duration_seconds=10, min_bid=10, min_increment=10)

    # First bid
    res = auction.place_bid("u1", "alice", 20)
    assert res["success"] is True
    assert res["bid"]["amount"] == 20
    # Placed with <= 15s remaining, so snipe overtime triggered
    assert res["extended"] is True
    assert res["time_remaining_s"] > 15.0

    # Under minimum increment bid should fail
    fail_res = auction.place_bid("u2", "bob", 25)
    assert fail_res["success"] is False

    # Valid higher bid
    valid_res = auction.place_bid("u2", "bob", 30)
    assert valid_res["success"] is True
    assert valid_res["bid"]["amount"] == 30

def test_throne_engine_king_of_the_hill():
    throne = ThroneEngine(default_hold_time_s=30)
    status_initial = throne.get_status()
    assert status_initial["current_king_id"] is None

    # First claim
    res1 = throne.claim_throne("u1", "king_alice", diamonds=50)
    assert res1["success"] is True
    assert res1["king_username"] == "king_alice"

    # Usurp with higher diamonds
    res2 = throne.claim_throne("u2", "emperor_bob", diamonds=100)
    assert res2["success"] is True
    assert res2["king_username"] == "emperor_bob"

    # Failed usurp with lower diamonds
    res3 = throne.claim_throne("u3", "peasant_charlie", diamonds=75)
    assert res3["success"] is False
    assert "Requires more than" in res3["reason"]

def test_wheel_of_actions_spin():
    wheel = WheelOfActions()
    spin_result = wheel.spin()

    assert "selected_slice" in spin_result
    assert "rotation_degrees" in spin_result
    assert spin_result["rotation_degrees"] > 360.0
    assert spin_result["duration_s"] > 0

def test_goal_manager_and_subathon_timer():
    goals = GoalManager()

    # Likes goal update
    res = goals.update_goal("like_goal", increment=150)
    assert res["current"] == 150
    assert res["achieved"] is False

    # Timer extension
    initial_remaining = goals.get_status()["subathon_time_remaining_s"]
    new_remaining = goals.extend_timer(300.0)
    assert new_remaining >= initial_remaining + 295.0

@pytest.mark.asyncio
async def test_actions_engine_event_processing(gamification_db, monkeypatch):
    # ``JockeyBoxClient.add_sound`` is the exact boundary SongQueueManager calls.
    # Left live, ``base()`` probes up to 1 + JOCKEYBOX_PORT_SCAN URLs (11 by
    # default) with a 5s timeout each against config.JOCKEYBOX_URL, so the test
    # both opens sockets and inherits whatever answers on 127.0.0.1:17890.
    from backend.app.livebox.jockeybox_client import JockeyBoxClient

    sound_calls = []

    async def fake_add_sound(self, path=None, url=None):
        sound_calls.append((path, url))
        return {"ok": True}

    async def fake_close(self):
        self._session = None

    monkeypatch.setattr(JockeyBoxClient, "add_sound", fake_add_sound)
    monkeypatch.setattr(JockeyBoxClient, "close", fake_close)

    # The seeded ``default_ha_light_gift`` trigger fires on the gift event below
    # and would POST to config.HA_URL (127.0.0.1:8123) with a 3s timeout, again
    # making runtime and outcome depend on ambient network state.
    ha_calls = []

    async def fake_call_homeassistant(self, domain, service, service_data):
        ha_calls.append((domain, service, service_data))
        return {"status": "success", "http_status": 200, "response": {}}

    monkeypatch.setattr(ActionsEngine, "_call_homeassistant", fake_call_homeassistant)

    engine = ActionsEngine(db_path=gamification_db)
    
    # Process gift event
    gift_payload = {
        "user_id": "u55",
        "username": "generous_giver",
        "diamond_count": 50,
        "repeat_count": 1
    }
    actions = await engine.process_tiktok_event("gift", gift_payload)
    assert isinstance(actions, list)
    # The seeded HA trigger must still fire through execute_action.
    assert ha_calls and ha_calls[0][:2] == ("light", "turn_on")

    # Process chat command (!sr song name)
    chat_payload = {
        "user_id": "u66",
        "username": "music_lover",
        "comment": "!sr Never Gonna Give You Up"
    }
    chat_actions = await engine.process_tiktok_event("chat", chat_payload)
    assert len(chat_actions) > 0
    assert chat_actions[0]["status"] == "queued"
    assert "Never Gonna Give You Up" in chat_actions[0]["title"]

    # The call site must still dispatch to JockeyBox with the resolved URL, and
    # the dispatched result must still be consumed (jockeybox_synced).
    assert sound_calls and sound_calls[-1] == (
        None,
        "https://open.spotify.com/search/Never Gonna Give You Up",
    )
    assert chat_actions[0]["jockeybox_synced"] is True
