"""Regression: TTS privileges are resolved per-stream (plus 'default' legacy rows).

Points and gamification are keyed ``(stream_id, user_id)`` since schema 5, so a
viewer holds one row per stream. ``resolve_viewer_privileges`` scopes privileges
and diamond totals to the requested stream plus 'default' legacy rows.

Where no stream is requested, it defaults to 'default'.
Exact user_id matches take priority over username matches, and diamonds are never
summed across distinct user_ids sharing a username.
"""

from app.db import get_connection
from app.tts_engine import resolve_viewer_privileges

USER = "tts_stream_scope_user"
BETA_ONLY = "tts_beta_only_user"
RECLAIMED_USER_OLD = "tts_old_user_id"
RECLAIMED_USER_NEW = "tts_new_user_id"
SHARED_USERNAME = "popular_handle"


def _insert(stream_id, user_id, diamonds, badges, username=None):
    un = username or user_id
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO user_points "
            "(stream_id, user_id, username, display_name, points, total_diamonds_gifted, last_seen) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (stream_id, user_id, un, un, 0, diamonds, 0.0),
        )
        conn.execute(
            "INSERT INTO gamification (stream_id, user_id, badges) VALUES (?, ?, ?)",
            (stream_id, user_id, badges),
        )
        conn.commit()


def test_privileges_scoped_to_stream():
    _insert("alpha", USER, 100, '["vip"]')
    _insert("beta", USER, 40, '["moderator"]')

    roles_alpha, diamonds_alpha = resolve_viewer_privileges(USER, stream_id="alpha")
    assert diamonds_alpha == 100, "diamonds must be scoped to alpha"
    assert roles_alpha == ["vip"], "roles on alpha must only include vip"

    roles_beta, diamonds_beta = resolve_viewer_privileges(USER, stream_id="beta")
    assert diamonds_beta == 40, "diamonds must be scoped to beta"
    assert roles_beta == ["moderator"], "roles on beta must only include moderator"

    # Default fallback when no stream is provided:
    roles_default, diamonds_default = resolve_viewer_privileges(USER)
    assert diamonds_default == 0
    assert roles_default == []


def test_privileges_legacy_default_stream_fallback():
    # 'default' legacy rows are included when scoped to another stream
    _insert("default", "legacy_user", 50, '["vip"]')
    _insert("gamma", "legacy_user", 25, '["moderator"]')

    roles, diamonds = resolve_viewer_privileges("legacy_user", stream_id="gamma")
    assert diamonds == 75, "gamma diamonds plus default legacy diamonds"
    assert set(roles) == {"vip", "moderator"}, "roles from gamma and default legacy stream"


def test_username_reuse_identity_fallback():
    # Two distinct user IDs sharing the same username (reclaimed handle)
    _insert("alpha", RECLAIMED_USER_OLD, 500, '["vip"]', username=SHARED_USERNAME)
    _insert("alpha", RECLAIMED_USER_NEW, 50, '["moderator"]', username=SHARED_USERNAME)

    # Looking up by exact user_id of the new user gets ONLY new user's diamonds
    roles_new, diamonds_new = resolve_viewer_privileges(RECLAIMED_USER_NEW, stream_id="alpha")
    assert diamonds_new == 50
    assert roles_new == ["moderator"]

    # Looking up by exact user_id of the old user gets ONLY old user's diamonds
    roles_old, diamonds_old = resolve_viewer_privileges(RECLAIMED_USER_OLD, stream_id="alpha")
    assert diamonds_old == 500
    assert roles_old == ["vip"]

    # Looking up by SHARED_USERNAME falls back to one canonical user, never summing across both
    roles_un, diamonds_un = resolve_viewer_privileges(SHARED_USERNAME, stream_id="alpha")
    assert diamonds_un in (50, 500), "must not sum diamonds across distinct user IDs"
    assert diamonds_un != 550, "must never sum across different users sharing a handle"
