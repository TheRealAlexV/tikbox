"""Resolve an empty event ``username`` from names this app already stores.

A link-layer event can arrive with a ``user_id`` and no name: TikTok names a
guest in the roster side channel, and a bare join/leave frame carries only the
id. The daemon resolves what the frame itself offers (see
``ingest/src/link_events.js``) and stamps ``data.name_source``. When even that
fails, the name may still exist in our own history -- an earlier event or a
``viewer_activity`` row for the same uid -- so the read path fills it in here.

Design constraints, both load-bearing:

* **One query per page.** Every missing name on a page is resolved in a single
  ``IN (...)`` statement, never one query per row.
* **Never invented.** Only a non-empty name already stored for that exact uid
  is used. Nothing is derived from the id and the anchor's name is never
  borrowed.

``name_source`` on each returned item is therefore ``roster``/``frame`` (from
the stored payload's ``data.name_source``), ``history`` (resolved below) or
``none`` (nothing derivable). A still-empty username is a visible answer, not
a reason to drop the row.
"""

import logging

logger = logging.getLogger("tikbox.names")

NAME_SOURCE_HISTORY = "history"
NAME_SOURCE_NONE = "none"
#: The default provenance for a name that rode in on the event frame itself.
NAME_SOURCE_FRAME = "frame"


def _missing_user_ids(items):
    ids = []
    seen = set()
    for item in items:
        uid = item.get("user_id")
        if uid in (None, ""):
            continue
        if (item.get("username") or "").strip():
            continue
        key = str(uid)
        if key in seen:
            continue
        seen.add(key)
        ids.append(key)
    return ids


def resolve_page_names(conn, items):
    """Fill empty usernames on a page of event items in ONE query.

    ``items`` are the response dicts (mutated in place): each must carry
    ``user_id``, ``username`` and ``display_name``; ``name_source`` is set when
    the caller has not already provided one.

    Returns the number of items whose name was filled from history.
    """
    ids = _missing_user_ids(items)
    found = {}
    if ids:
        placeholders = ", ".join("?" for _ in ids)
        # Both stores, one statement. viewer_activity is keyed by
        # (stream_id, user_id) and may hold a name for a uid whose events are
        # older than the retained window; events is the longer history. ts is
        # only an ordering key so the latest stored event name wins.
        sql = (
            "SELECT user_id, username, display_name FROM ("
            " SELECT user_id, username, display_name, timestamp AS ts FROM events"
            f" WHERE user_id IN ({placeholders})"
            " AND username IS NOT NULL AND username <> ''"
            " UNION ALL"
            " SELECT user_id, username, display_name, 0 AS ts FROM viewer_activity"
            f" WHERE user_id IN ({placeholders})"
            " AND username IS NOT NULL AND username <> ''"
            ") WHERE username IS NOT NULL AND username <> ''"
            " ORDER BY ts ASC"
        )
        for row in conn.execute(sql, ids + ids).fetchall():
            found[str(row["user_id"])] = (
                row["username"],
                row["display_name"],
            )

    filled = 0
    for item in items:
        uid = item.get("user_id")
        has_name = bool((item.get("username") or "").strip())
        if has_name:
            if not item.get("name_source"):
                item["name_source"] = NAME_SOURCE_FRAME
            continue
        key = str(uid) if uid not in (None, "") else ""
        resolved = found.get(key) if key else None
        if resolved:
            item["username"] = resolved[0]
            if not item.get("display_name") and resolved[1]:
                item["display_name"] = resolved[1]
            item["name_source"] = NAME_SOURCE_HISTORY
            filled += 1
        else:
            # Explicitly empty: the nameless join is still emitted, and the
            # reason it is nameless is auditable rather than invisible.
            if not item.get("name_source"):
                item["name_source"] = NAME_SOURCE_NONE
    return filled
