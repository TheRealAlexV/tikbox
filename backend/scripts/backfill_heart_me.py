#!/usr/bin/env python3
"""Seed ``viewer_heart_me`` from already-stored Heart Me gift rows.

    .venv/bin/python -m scripts.backfill_heart_me [db_path]

The table is inferred state (see app/heart_me.py): nothing on the wire says
"heart available today", so this fills it from our own ``events`` history --
rows whose stored gift id is 7934, or (for older rows with no id) whose gift
name is ``Heart Me`` case-insensitively. Re-runnable: counts are recomputed
from ``events``, never doubled.

Prints one JSON line: how many rows were touched, how many distinct users
those cover, and the table's row/user counts before and after.
"""

import json
import os
import sys

# Make ``app`` importable when this file is run directly from ``backend/``.
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.config import DB_PATH  # noqa: E402
from app.db import get_connection, init_db  # noqa: E402
from app.heart_me import backfill  # noqa: E402


def main(argv):
    db_path = argv[1] if len(argv) > 1 else DB_PATH
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        stats = backfill(conn)
        conn.commit()
    finally:
        conn.close()
    print(json.dumps({"db": db_path, **stats}, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv)
