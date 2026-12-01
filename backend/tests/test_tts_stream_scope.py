"""Regression: TTS privileges must not depend on which stream row SQLite returns.

Points and gamification are keyed ``(stream_id, user_id)`` since schema 5, so a
viewer holds one row per stream. ``resolve_viewer_privileges`` used to read
``user_points`` / ``gamification`` by ``user_id`` alone, which returned an
arbitrary stream's row. Privileges are a property of the viewer's history, not
of one stream, so the documented rule is to aggregate: diamonds are summed,
badges unioned, across every row the viewer owns.
"""

from app.db import get_connection
from app.tts_engine import resolve_viewer_privileges

USER = "tts_stream_scope_user"
BETA_ONLY = "tts_beta_only_user"


def _insert(stream_id, user_id, diamonds, badges):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO user_points "
            "(stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (stream_id, user_id, user_id, user_id, 0, diamonds, 0.0),
        )
        conn.execute(
            "INSERT INTO gamification (stream_id, user_id, badges) VALUES (?, ?, ?)",
            (stream_id, user_id, badges),
        )
        conn.commit()


def test_privileges_aggregate_across_streams():
    _insert("alpha", USER, 100, '["vip"]')
    _insert("beta", USER, 40, '["moderator"]')

    roles, diamonds = resolve_viewer_privileges(USER)

    assert diamonds == 140, "diamonds must be the viewer's total, not one row"
    assert set(roles) == {"vip", "moderator"}, "roles union across streams"

    # A viewer who only exists off 'default' still resolves their own row.
    _insert("beta", BETA_ONLY, 250, '["vip"]')
    assert resolve_viewer_privileges(BETA_ONLY) == (["vip"], 250)
