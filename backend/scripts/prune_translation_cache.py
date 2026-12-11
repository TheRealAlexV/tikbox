#!/usr/bin/env python3
"""Prune the durable translation cache.

    .venv/bin/python -m scripts.prune_translation_cache [db_path]

Deletes expired rows (older than the 30-day TTL) and then trims the table to
``MAX_ROWS`` (200,000) by dropping the least-recently-hit rows, using one ordered
DELETE.  The request path prunes opportunistically every ``PRUNE_EVERY`` stored
batches; this entry point is the manual / cron knob for large or idle tables.

Prints one JSON line: the DB path, rows removed and the row count afterwards.
"""

import json
import os
import sys

# Make ``app`` importable when this file is run directly from ``backend/``.
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.config import DB_PATH  # noqa: E402
from app.db import init_db  # noqa: E402
from app.translate_cache import MAX_ROWS, prune, stats  # noqa: E402


def main(argv):
    db_path = argv[1] if len(argv) > 1 else DB_PATH
    init_db(db_path)
    removed = prune(db_path)
    print(
        json.dumps(
            {
                "db": db_path,
                "cap": MAX_ROWS,
                "removed": removed,
                "entries_after": stats(db_path)["entries"],
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main(sys.argv)
