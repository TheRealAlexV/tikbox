"""Visible accounting for frames the /ingest loop rejects.

The loop used to catch every per-frame exception, log ``Error parsing ingested
event`` and move on. A shape drift (a numeric ``user_id`` was the real case)
then emptied every overlay board and every points write while the stream looked
merely quiet; the only trace was a journal line nobody watches. This guard
makes the drop countable on ``/healthz`` and rate-limits the journal.

The counter is per process and resets on restart: a drift is a per-deployment
event, and a restart is exactly when a fresh count is meaningful.
"""

import logging
from typing import Dict, Tuple

from pydantic import ValidationError

logger = logging.getLogger("tikbox.ingest")

#: (exception type, field that failed, validation error type). Never a value:
#: frames carry usernames and comments, which must not reach the journal.
Signature = Tuple[str, str, str]


def failure_signature(exc: BaseException) -> Signature:
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        if errors:
            first = errors[0]
            field = ".".join(str(part) for part in first.get("loc", ())) or "<root>"
            return (type(exc).__name__, field, str(first.get("type", "validation_error")))
    return (type(exc).__name__, "-", "-")


class DroppedFrameGuard:
    def __init__(self) -> None:
        self.dropped_frames = 0
        self._by_signature: Dict[Signature, int] = {}

    def record(self, exc: BaseException) -> None:
        """Count one rejected frame; log only the first of each signature."""
        self.dropped_frames += 1
        signature = failure_signature(exc)
        previous = self._by_signature.get(signature, 0)
        self._by_signature[signature] = previous + 1
        if previous == 0:
            logger.warning(
                "Dropped ingest frame: type=%s field=%s error=%s count=%d "
                "(first of this signature; repeats are counted on /healthz, "
                "total dropped=%d)",
                signature[0],
                signature[1],
                signature[2],
                previous + 1,
                self.dropped_frames,
            )


dropped_frame_guard = DroppedFrameGuard()
