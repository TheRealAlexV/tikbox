import os
import time
import math
import uuid
import json
import random
import logging
from typing import Dict, Any, List, Optional, Tuple
from pydantic import BaseModel, Field

from .db import get_connection
from .models import UserPoints, GamificationProfile
from .event_bus import event_bus

logger = logging.getLogger("tikbox.gamification")

# -------------------------------------------------------------
# Points Economy & Watch-Time Accrual
# -------------------------------------------------------------

class PointsManager:
    """
    Handles user balance, watch time accrual, chatting rewards,
    gift diamond multipliers, and reward redemptions.
    """
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.points_per_chat = 5
        self.points_per_watch_interval = 10  # e.g., per 5-minute interval
        self.diamond_multiplier = 10  # 1 diamond = 10 points

    def record_activity(
        self,
        user_id: str,
        username: str,
        display_name: Optional[str] = None,
        activity_type: str = "chat",
        diamonds: int = 0,
        stream_id: str = "default",
        source: str = "real",
        points: Optional[int] = None,
    ) -> UserPoints:
        """
        Calculates and credits points for viewer activities (chat, gifting, watch time).

        Balances are per stream: the same viewer has independent totals on every
        stream, and an unscoped call lands on 'default' exactly as it always did.
        """
        now = time.time()
        delta_points = 0

        if activity_type == "chat":
            delta_points = self.points_per_chat
        elif activity_type == "watch_time":
            delta_points = self.points_per_watch_interval
        elif activity_type == "gift":
            delta_points = max(1, diamonds * self.diamond_multiplier)
        elif activity_type == "bonus":
            # An explicit award (the wheel's points slice). Never negative: a
            # bonus credits, and a debit belongs on the redemption path.
            delta_points = max(0, int(points or 0))

        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            # One statement, so two workers (or a threadpool route) cannot both
            # read the same balance and each write its absolute result: SQLite
            # applies the increment to whatever value is current at write time.
            cursor.execute("""
                INSERT INTO user_points
                    (stream_id, user_id, username, display_name, points,
                     total_diamonds_gifted, last_seen, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stream_id, user_id) DO UPDATE SET
                    username = excluded.username,
                    display_name = excluded.display_name,
                    points = user_points.points + excluded.points,
                    total_diamonds_gifted =
                        user_points.total_diamonds_gifted + excluded.total_diamonds_gifted,
                    last_seen = excluded.last_seen
            """, (stream_id, user_id, username, display_name or username,
                  delta_points, diamonds, now, source))
            cursor.execute(
                "SELECT points, total_diamonds_gifted FROM user_points "
                "WHERE stream_id = ? AND user_id = ?",
                (stream_id, user_id),
            )
            row = cursor.fetchone()
            current_points = row["points"]
            current_diamonds = row["total_diamonds_gifted"]
            if delta_points:
                cursor.execute(
                    "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (stream_id, user_id, delta_points, now),
                )
            conn.commit()

        # Update Gamification XP / Level
        self._add_xp(user_id, delta_points, stream_id=stream_id)

        return UserPoints(
            user_id=user_id,
            username=username,
            display_name=display_name or username,
            points=current_points,
            total_diamonds_gifted=current_diamonds,
            last_seen=now
        )

    def redeem_reward(self, user_id: str, cost: int, reward_id: str,
                      stream_id: str = "default") -> Tuple[bool, int, str]:
        """
        Redeems points for interactive rewards. Returns (success, remaining_balance, message).

        Only the balance on the named stream can pay for a redemption.
        """
        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            # The balance check lives in the WHERE clause: a redemption that
            # would overdraw matches no row and changes nothing, even when
            # another worker debits the same balance concurrently.
            cursor.execute(
                "UPDATE user_points SET points = points - ? "
                "WHERE stream_id = ? AND user_id = ? AND points >= ?",
                (cost, stream_id, user_id, cost),
            )
            if cursor.rowcount == 0:
                cursor.execute(
                    "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
                    (stream_id, user_id),
                )
                row = cursor.fetchone()
                return False, (row["points"] if row else 0), "Insufficient points balance"

            cursor.execute(
                "INSERT INTO point_events (stream_id, user_id, delta, created_at) "
                "VALUES (?, ?, ?, ?)",
                (stream_id, user_id, -cost, time.time()),
            )
            cursor.execute(
                "SELECT points FROM user_points WHERE stream_id = ? AND user_id = ?",
                (stream_id, user_id),
            )
            new_balance = cursor.fetchone()["points"]
            conn.commit()
            return True, new_balance, f"Redemption of {reward_id} successful"

    def _add_xp(self, user_id: str, xp_amount: int, stream_id: str = "default") -> None:
        if xp_amount <= 0:
            return
        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT streak_count, highest_combo, badges, level, xp FROM gamification "
                "WHERE stream_id = ? AND user_id = ?",
                (stream_id, user_id),
            )
            row = cursor.fetchone()
            if row:
                current_xp = row["xp"] + xp_amount
                current_level = int(1 + math.floor(math.sqrt(current_xp / 100)))
                cursor.execute(
                    "UPDATE gamification SET xp = ?, level = ? WHERE stream_id = ? AND user_id = ?",
                    (current_xp, current_level, stream_id, user_id),
                )
            else:
                current_xp = xp_amount
                current_level = int(1 + math.floor(math.sqrt(current_xp / 100)))
                cursor.execute("""
                    INSERT INTO gamification (stream_id, user_id, streak_count, highest_combo, badges, level, xp)
                    VALUES (?, ?, 0, 0, '[]', ?, ?)
                """, (stream_id, user_id, current_level, current_xp))
            conn.commit()


# -------------------------------------------------------------
# Sliding Window Leaderboards (Stream, Weekly, All-Time)
# -------------------------------------------------------------

class LeaderboardEngine:
    """
    Maintains leaderboards across multiple sliding windows:
      - 'stream': Since stream started or current session window
      - 'weekly': Last 7 days
      - 'all_time': Full historical records
    """
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path
        self.stream_start_time = time.time()
        # Per-stream windows; a stream never reset inherits the default window.
        self._stream_start_times: Dict[str, float] = {}

    def reset_stream_window(self, stream_id: str = "default") -> None:
        now = time.time()
        self._stream_start_times[stream_id] = now
        if stream_id == "default":
            self.stream_start_time = now

    def forget_stream(self, stream_id: str) -> None:
        """Drop a deleted stream's window so a recreated id starts fresh."""
        self._stream_start_times.pop(stream_id, None)

    def _window_start(self, stream_id: Optional[str]) -> float:
        if stream_id is None:
            return self.stream_start_time
        return self._stream_start_times.get(stream_id, self.stream_start_time)

    def _ledger_leaderboard(
        self, since: float, stream_id: Optional[str], limit: int
    ) -> List[Dict[str, Any]]:
        """Sum ledger deltas at or after ``since`` for the points metric.

        The join supplies the display names the leaderboard has always shown;
        every scoring value comes from ``point_events``. Unscoped, the deltas
        across streams add up, matching the unscoped balance view.
        """
        where = ["pe.created_at >= ?"]
        params: List[Any] = [since]
        if stream_id is not None:
            where.append("pe.stream_id = ?")
            params.append(stream_id)
        where_sql = " AND ".join(where)
        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT pe.user_id AS user_id, MAX(up.username) AS username, "
                f"MAX(up.display_name) AS display_name, SUM(pe.delta) AS points, "
                f"MAX(up.total_diamonds_gifted) AS total_diamonds_gifted, "
                f"MAX(pe.created_at) AS last_seen "
                f"FROM point_events pe "
                f"LEFT JOIN user_points up "
                f"ON up.stream_id = pe.stream_id AND up.user_id = pe.user_id "
                f"WHERE {where_sql} GROUP BY pe.user_id "
                f"ORDER BY points DESC LIMIT ?",
                (*params, limit),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_leaderboard(
        self,
        timeframe: str = "all_time",
        metric: str = "points",
        limit: int = 10,
        stream_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Rank viewers, per stream when ``stream_id`` is given.

        Unscoped, the result is the all-stream view: one row per viewer, summing
        their balances across streams, which equals the pre-migration global
        row exactly on a single-stream install.
        """
        if timeframe in ("weekly", "stream") and metric == "points":
            # Windowed points come from the ledger, not from a lifetime balance
            # filtered by last_seen. A viewer active today no longer reports
            # their entire balance as this week's score.
            since = (
                time.time() - (7 * 86400)
                if timeframe == "weekly"
                else self._window_start(stream_id)
            )
            return self._ledger_leaderboard(since, stream_id, limit)

        sort_col = "total_diamonds_gifted" if metric == "diamonds" else "points"
        if timeframe == "all_time":
            since = None
        elif timeframe == "weekly":
            since = time.time() - (7 * 86400)
        elif timeframe == "stream":
            since = self._window_start(stream_id)
        else:
            return []

        where = []
        params: List[Any] = []
        if stream_id is not None:
            where.append("stream_id = ?")
            params.append(stream_id)
        if since is not None:
            where.append("last_seen >= ?")
            params.append(since)
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""

        with get_connection(self.db_path) if self.db_path else get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT user_id, MAX(username) AS username, MAX(display_name) AS display_name, "
                f"SUM(points) AS points, SUM(total_diamonds_gifted) AS total_diamonds_gifted, "
                f"MAX(last_seen) AS last_seen FROM user_points{where_sql} "
                f"GROUP BY user_id ORDER BY {sort_col} DESC LIMIT ?",
                (*params, limit),
            )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]


# -------------------------------------------------------------
# Auction Engine (Timed Bidding & Anti-Snipe Overtime)
# -------------------------------------------------------------

class Bid(BaseModel):
    user_id: str
    username: str
    amount: int
    timestamp: float = Field(default_factory=time.time)


class AuctionEngine:
    """
    Handles live chat/gift item auctions with anti-snipe buffer:
    If a bid is placed in the final 15 seconds, the timer extends by 30 seconds.
    """
    def __init__(self):
        self.is_active = False
        self.item_name = ""
        self.end_time = 0.0
        self.current_highest_bid: Optional[Bid] = None
        self.bids_history: List[Bid] = []
        self.min_bid_increment: int = 10

    def start_auction(self, item_name: str, duration_seconds: int = 120, min_bid: int = 10, min_increment: int = 10) -> Dict[str, Any]:
        self.is_active = True
        self.item_name = item_name
        self.end_time = time.time() + duration_seconds
        self.min_bid_increment = min_increment
        self.current_highest_bid = Bid(user_id="system", username="Minimum Starting Bid", amount=max(0, min_bid - min_increment))
        self.bids_history = []

        return self.get_status()

    def place_bid(self, user_id: str, username: str, amount: int) -> Dict[str, Any]:
        if not self.is_active:
            return {"success": False, "reason": "No active auction"}

        now = time.time()
        if now > self.end_time:
            self.is_active = False
            return {"success": False, "reason": "Auction has ended"}

        current_amount = self.current_highest_bid.amount if self.current_highest_bid else 0
        if amount < current_amount + self.min_bid_increment:
            return {
                "success": False,
                "reason": f"Bid must be at least {current_amount + self.min_bid_increment}"
            }

        new_bid = Bid(user_id=user_id, username=username, amount=amount, timestamp=now)
        self.current_highest_bid = new_bid
        self.bids_history.append(new_bid)

        # Snipe overtime protection: If bid within last 15s, extend by +30s
        time_left = self.end_time - now
        extended = False
        if time_left < 15.0:
            self.end_time += 30.0
            extended = True

        return {
            "success": True,
            "bid": new_bid.model_dump(),
            "time_remaining_s": max(0.0, round(self.end_time - time.time(), 1)),
            "extended": extended
        }

    def get_status(self) -> Dict[str, Any]:
        now = time.time()
        time_left = max(0.0, self.end_time - now) if self.is_active else 0.0
        if self.is_active and time_left <= 0.0:
            self.is_active = False

        return {
            "is_active": self.is_active,
            "item_name": self.item_name,
            "time_remaining_s": round(time_left, 1),
            "highest_bid": self.current_highest_bid.model_dump() if self.current_highest_bid else None,
            "total_bids": len(self.bids_history)
        }

    def cancel(self) -> Dict[str, Any]:
        """Abandon the auction with no winner; the item goes unsold."""
        was_active = self.is_active
        item_name = self.item_name
        self.is_active = False
        self.item_name = ""
        self.end_time = 0.0
        self.current_highest_bid = None
        self.bids_history = []
        return {"success": True, "cancelled": was_active, "item_name": item_name}

    def force_close(self) -> Dict[str, Any]:
        """Settle now instead of waiting out the clock; current leader wins."""
        winner = self.current_highest_bid.model_dump() if self.current_highest_bid else None
        item_name = self.item_name
        settled = self.is_active and winner is not None
        self.is_active = False
        self.end_time = 0.0
        return {
            "success": True,
            "settled": settled,
            "item_name": item_name,
            "winner": winner,
            "total_bids": len(self.bids_history),
        }

    def extend(self, seconds: float) -> Dict[str, Any]:
        """Push the deadline out by N seconds without touching the bids."""
        if not self.is_active:
            return {"success": False, "reason": "No active auction"}
        seconds = max(0.0, float(seconds))
        self.end_time += seconds
        return {
            "success": True,
            "extended_by_s": seconds,
            "time_remaining_s": max(0.0, round(self.end_time - time.time(), 1)),
            "end_time": self.end_time,
        }


# -------------------------------------------------------------
# Throne Engine (King-of-the-Hill & Timer)
# -------------------------------------------------------------

class ThroneEngine:
    """
    King of the Hill: A user takes the throne by gifting highest diamonds or bidding.
    Hold duration timer decrements; if king holds until timer expires, they win the round.
    """
    def __init__(self, default_hold_time_s: int = 60):
        self.current_king: Optional[str] = None
        self.king_username: Optional[str] = None
        self.current_diamonds: int = 0
        self.throne_hold_duration_s = default_hold_time_s
        self.timer_expires_at: float = 0.0
        self.reign_count: int = 0

    def claim_throne(self, user_id: str, username: str, diamonds: int) -> Dict[str, Any]:
        now = time.time()
        # To usurp, must gift more than current diamonds or take empty throne
        if self.current_king is None or diamonds > self.current_diamonds:
            self.current_king = user_id
            self.king_username = username
            self.current_diamonds = diamonds
            self.timer_expires_at = now + self.throne_hold_duration_s
            self.reign_count += 1
            return {
                "success": True,
                "status": "usurped",
                "king_username": username,
                "diamonds": diamonds,
                "timer_expires_at": self.timer_expires_at,
                "hold_remaining_s": self.throne_hold_duration_s
            }
        return {
            "success": False,
            "status": "held",
            "reason": f"Requires more than {self.current_diamonds} diamonds to claim the throne",
            "current_king": self.king_username
        }

    def get_status(self) -> Dict[str, Any]:
        now = time.time()
        remaining = max(0.0, self.timer_expires_at - now) if self.current_king else 0.0
        crowned = (self.current_king is not None and remaining <= 0.0)

        return {
            "current_king_id": self.current_king,
            "current_king_username": self.king_username,
            "diamonds_staked": self.current_diamonds,
            "hold_remaining_s": round(remaining, 1),
            "reign_completed": crowned,
            "reign_count": self.reign_count
        }

    def crown_current(self) -> Dict[str, Any]:
        """End the hold timer now so the current holder is crowned immediately.

        Refuses when the throne is empty: crowning nobody would be a fake success.
        """
        if self.current_king is None:
            return {"success": False, "reason": "No holder on the throne"}
        self.timer_expires_at = time.time()
        self.reign_count += 1
        return {
            "success": True,
            "crowned": True,
            "king_username": self.king_username,
            "diamonds": self.current_diamonds,
            **self.get_status(),
        }


# -------------------------------------------------------------
# Wheel of Actions (Physics Spin & Outcomes)
# -------------------------------------------------------------

class WheelSlice(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    label: str
    weight: float = 1.0
    action_type: str = "sound_fx"  # sound_fx, light_flash, obs_scene, points_bonus
    action_payload: Dict[str, Any] = Field(default_factory=dict)


class WheelOfActions:
    """
    Wheel spin simulation with weighted probabilities and physics momentum.
    """
    def __init__(self, slices: Optional[List[WheelSlice]] = None):
        self.last_result: Optional[Dict[str, Any]] = None
        self.slices = slices or [
            WheelSlice(label="Confetti Cannon", weight=2.0, action_type="overlay_fx", action_payload={"effect": "confetti"}),
            WheelSlice(label="Disco Lights", weight=1.5, action_type="light_flash", action_payload={"color": "rainbow"}),
            WheelSlice(label="Sound FX Horn", weight=2.0, action_type="sound_fx", action_payload={"sound": "airhorn"}),
            WheelSlice(label="Bonus 500 Points", weight=1.0, action_type="points_bonus", action_payload={"points": 500}),
            WheelSlice(label="Jumpscare Alert", weight=0.5, action_type="obs_scene", action_payload={"scene": "Jumpscare"}),
        ]

    def spin(self) -> Dict[str, Any]:
        total_weight = sum(s.weight for s in self.slices)
        r = random.uniform(0, total_weight)
        cumulative = 0.0
        selected_slice = self.slices[0]

        for s in self.slices:
            cumulative += s.weight
            if r <= cumulative:
                selected_slice = s
                break

        # Simulate physics spin degrees (3-5 full rotations + slice angle)
        slice_index = self.slices.index(selected_slice)
        slice_angle = 360.0 / max(1, len(self.slices))
        target_deg = 360.0 * random.randint(3, 6) + (slice_index * slice_angle) + random.uniform(5.0, slice_angle - 5.0)

        result = {
            "selected_slice": selected_slice.model_dump(),
            "rotation_degrees": round(target_deg, 2),
            "slice_index": slice_index,
            "duration_s": 4.5
        }
        self.last_result = result
        return result

    def reset(self) -> Dict[str, Any]:
        """Clear spin state so the next spin starts from a clean wheel.

        The slice configuration is operator-authored and is intentionally kept;
        "reset" means forget the last result, not wipe the configured wheel.
        """
        self.last_result = None
        return {
            "success": True,
            "reset": True,
            "slice_count": len(self.slices),
            "slices": [s.model_dump() for s in self.slices]
        }


# -------------------------------------------------------------
# Goals & Interactive Timers
# -------------------------------------------------------------

class GoalManager:
    """
    Manages interactive Goal Bars, Subathon Timer Extensions,
    Heart-Me Goals, Gift Box Accumulators, and Campaign Bars.
    """
    def __init__(self):
        self.subathon_timer_s: float = 3600.0  # 1 hour initial
        self.subathon_timer_end: float = time.time() + 3600.0
        self.subathon_running: bool = False

        # Goal Bars
        self.goals: Dict[str, Dict[str, Any]] = {
            "like_goal": {"title": "Likes Goal", "current": 0, "target": 5000, "unit": "likes"},
            "gift_goal": {"title": "Diamond Goal", "current": 0, "target": 1000, "unit": "diamonds"},
            "follow_goal": {"title": "Follow Goal", "current": 0, "target": 100, "unit": "followers"},
            "heart_me": {"title": "Heart-Me Goal", "current": 0, "target": 50, "unit": "hearts"},
            "gift_box": {"title": "Mystery Gift Box", "current": 0, "target": 250, "unit": "diamonds", "opened": False},
            "campaign": {"title": "Charity Campaign", "current": 0, "target": 10000, "unit": "diamonds"}
        }

    def extend_timer(self, seconds: float) -> float:
        now = time.time()
        if self.subathon_timer_end < now:
            self.subathon_timer_end = now + seconds
        else:
            self.subathon_timer_end += seconds
        return max(0.0, self.subathon_timer_end - now)

    def update_goal(self, goal_key: str, increment: int) -> Dict[str, Any]:
        if goal_key not in self.goals:
            self.goals[goal_key] = {"title": goal_key, "current": 0, "target": 100, "unit": "count"}

        goal = self.goals[goal_key]
        goal["current"] += increment
        progress = min(1.0, float(goal["current"]) / max(1, goal["target"]))
        achieved = goal["current"] >= goal["target"]

        if goal_key == "gift_box" and achieved:
            goal["opened"] = True

        return {
            "goal_key": goal_key,
            "current": goal["current"],
            "target": goal["target"],
            "progress_percent": round(progress * 100, 1),
            "achieved": achieved,
            "goal": goal
        }

    #: goal kinds an operator can reset, mapped to the goal keys they zero.
    GOAL_KIND_KEYS: Dict[str, List[str]] = {
        "gift": ["gift_goal"],
        "like": ["like_goal"],
        "follow": ["follow_goal"],
        "heartme": ["heart_me"],
    }

    def reset_goal(self, kind: str) -> Dict[str, Any]:
        """Zero one goal bar (or every bar when kind is "all").

        "heartme" is listed separately because the Heart-Me bar is its own goal,
        not the same counter as likes, even though the overlay shows them together.
        """
        kind = (kind or "").lower()
        if kind == "all":
            keys = list(self.goals.keys())
        elif kind in self.GOAL_KIND_KEYS:
            keys = self.GOAL_KIND_KEYS[kind]
        else:
            return {
                "success": False,
                "reason": f"unknown goal kind {kind!r}",
                "valid_kinds": sorted([*self.GOAL_KIND_KEYS, "all"]),
            }

        for key in keys:
            goal = self.goals.setdefault(key, {"title": key, "current": 0, "target": 100, "unit": "count"})
            goal["current"] = 0
            if "opened" in goal:
                goal["opened"] = False

        return {"success": True, "kind": kind, "reset": keys, "goals": self.goals}

    def get_status(self) -> Dict[str, Any]:
        now = time.time()
        time_left = max(0.0, self.subathon_timer_end - now)
        return {
            "subathon_time_remaining_s": round(time_left, 1),
            "goals": self.goals
        }


# -------------------------------------------------------------
# Per-stream engine registry
# -------------------------------------------------------------
# The engines keep no DB state but they do hold live session state (auction
# bids, throne holder, wheel result, goal counters, subathon timer). One
# stream's state must never surface on another stream's overlay, so every
# engine instance is per stream and created on first use. The module-level
# names below stay the 'default' stream instances, so every unscoped caller
# and every existing test keeps the exact object it always had.

_STREAM_ENGINES: Dict[str, Dict[str, Any]] = {}

_ENGINE_FACTORIES = {
    "auction": AuctionEngine,
    "throne": ThroneEngine,
    "wheel": WheelOfActions,
    "goals": GoalManager,
}


def _engines_for(stream_id: str) -> Dict[str, Any]:
    engines = _STREAM_ENGINES.get(stream_id)
    if engines is None:
        engines = {name: factory() for name, factory in _ENGINE_FACTORIES.items()}
        _STREAM_ENGINES[stream_id] = engines
    return engines


def forget_stream(stream_id: str) -> None:
    """Drop every in-memory engine and window held for ``stream_id``.

    Called when a stream row is deleted. The id can be created again, so any
    state left behind (throne holder, goal counters, auction, subathon timer,
    leaderboard window) would otherwise surface on the new stream.
    """
    _STREAM_ENGINES.pop(stream_id, None)
    leaderboard_engine.forget_stream(stream_id)


def get_auction_engine(stream_id: str = "default") -> AuctionEngine:
    return _engines_for(stream_id)["auction"]


def get_throne_engine(stream_id: str = "default") -> ThroneEngine:
    return _engines_for(stream_id)["throne"]


def get_wheel_of_actions(stream_id: str = "default") -> WheelOfActions:
    return _engines_for(stream_id)["wheel"]


def get_goal_manager(stream_id: str = "default") -> GoalManager:
    return _engines_for(stream_id)["goals"]


# Singleton instances (the 'default' stream)
points_manager = PointsManager()
leaderboard_engine = LeaderboardEngine()
auction_engine = get_auction_engine()
throne_engine = get_throne_engine()
wheel_of_actions = get_wheel_of_actions()
goal_manager = get_goal_manager()
