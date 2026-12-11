"""Translation routes for the TikBox chat page.

Scope note (deliberate, not an oversight)
----------------------------------------
``POST /api/translate`` and ``GET /api/translate/languages`` turn caller-supplied
text into a translated copy and return it beside the original.  They read no
stream rows, no viewer identities and no tenant data, so they carry no
stream-scope guard and no stream data.  The only thing written anywhere is the
durable translation cache (``app/translate_cache.py``): its key is the caller's
own text plus the language pair, never a stream id or viewer identity.  If either
route ever starts reading stored chat, this comment stops being true and scoping
becomes mandatory.

Wiring (``main.py`` include_router) is owned by another lane; this module only
defines ``router``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import translate as engine
from .. import translate_cache
from ..auth import require_admin

logger = logging.getLogger(__name__)

router = APIRouter()

RATE_LIMIT = 60  # requests per IP ...
RATE_WINDOW_S = 60.0  # ... per this many seconds


class SlidingWindowLimiter:
    """Cheap per-key request limiter.  ``clock`` is injectable for tests."""

    def __init__(
        self,
        limit: int = RATE_LIMIT,
        window: float = RATE_WINDOW_S,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock or time.monotonic
        self._hits: dict[str, list[float]] = {}

    def hit(self, key: str) -> tuple[bool, int]:
        """Record a request.  Returns ``(allowed, retry_after_seconds)``."""
        now = self.clock()
        cutoff = now - self.window
        hits = self._hits.setdefault(key, [])
        while hits and hits[0] <= cutoff:
            hits.pop(0)
        if len(hits) >= self.limit:
            retry_after = max(1, int(math.ceil(hits[0] + self.window - now)))
            return False, retry_after
        hits.append(now)
        if len(self._hits) > 1024:
            self._prune(cutoff)
        return True, 0

    def _prune(self, cutoff: float) -> None:
        stale = [key for key, hits in self._hits.items() if not hits or hits[-1] <= cutoff]
        for key in stale:
            self._hits.pop(key, None)


_limiter = SlidingWindowLimiter()


def reset_limiter() -> None:
    """Test hook: forget every IP's budget."""
    _limiter._hits.clear()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client is not None:
        return request.client.host
    return "unknown"


class TranslateRequest(BaseModel):
    texts: list[str] = Field(min_length=1, max_length=engine.MAX_BATCH)
    target: str
    source: str = "auto"


def _bad_request(payload: dict[str, Any]) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": payload})


def _validate(body: TranslateRequest) -> Optional[JSONResponse]:
    target = engine.api_code(body.target)
    if target not in engine.ENGINE_LANGUAGES:
        return _bad_request(
            {
                "error": "unsupported_target",
                "target": body.target,
                "supported": sorted(engine.ENGINE_LANGUAGES),
            }
        )
    source = body.source
    if source not in ("", "auto") and engine.api_code(source) not in engine.ENGINE_LANGUAGES:
        return _bad_request(
            {
                "error": "unsupported_source",
                "source": source,
                "supported": ["auto", *sorted(engine.ENGINE_LANGUAGES)],
            }
        )
    total = 0
    for index, text in enumerate(body.texts):
        if len(text) > engine.MAX_CHARS:
            return _bad_request(
                {
                    "error": "text_too_long",
                    "index": index,
                    "length": len(text),
                    "max": engine.MAX_CHARS,
                }
            )
        total += len(text)
    if total > engine.MAX_BATCH_CHARS:
        return _bad_request(
            {"error": "batch_too_long", "total": total, "max": engine.MAX_BATCH_CHARS}
        )
    return None


@router.post("/api/translate")
async def translate_batch(body: TranslateRequest, request: Request):
    allowed, retry_after = _limiter.hit(_client_ip(request))
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={"detail": {"error": "rate_limited", "retry_after": retry_after}},
            headers={"Retry-After": str(retry_after)},
        )

    invalid = _validate(body)
    if invalid is not None:
        return invalid

    # The engine has four workers; do not let one 20-item batch claim all of
    # them at once.  Order is preserved regardless of completion order.
    gate = asyncio.Semaphore(4)

    async def _one(text: str) -> dict[str, Any]:
        async with gate:
            try:
                return await engine.translate(text, source=body.source, target=body.target)
            except engine.TranslateError as exc:
                return engine.build_result(
                    text, None, body.source, body.target, error=exc.code
                )
            except Exception:  # noqa: BLE001 - one bad item must not sink the batch
                logger.exception("translation item failed")
                return engine.build_result(
                    text, None, body.source, body.target, error="translate_failed"
                )

    # Key: normalised text + target + the caller's *explicit* source only.
    # "auto" contributes nothing, so a line that detects differently on two
    # calls shares one row.  The stored row keeps the resolved source as data.
    target = engine.api_code(body.target)
    explicit_source = (
        None if body.source in ("", "auto") else engine.api_code(body.source)
    )
    keys = [
        translate_cache.cache_key(text, target, explicit_source)
        for text in body.texts
    ]
    hits = await asyncio.to_thread(
        translate_cache.lookup_many,
        (
            (key, text, explicit_source or "auto", target)
            for key, text in zip(keys, body.texts)
        ),
    )

    miss_indexes = [index for index, key in enumerate(keys) if key not in hits]
    fetched = await asyncio.gather(
        *(_one(body.texts[index]) for index in miss_indexes)
    )

    results: list[Optional[dict[str, Any]]] = [None] * len(body.texts)
    fresh: list[dict[str, Any]] = []
    for index, result in zip(miss_indexes, fetched):
        results[index] = result
        if translate_cache.is_cacheable(result):
            fresh.append(
                {
                    "key": keys[index],
                    "text": body.texts[index],
                    "source": result["source"],
                    "target": target,
                    "translated": result["translated"],
                    "quality": result["quality"],
                }
            )

    miss_set = set(miss_indexes)
    for index, key in enumerate(keys):
        if index in miss_set:
            continue
        row = hits[key]
        results[index] = engine.build_result(
            body.texts[index],
            row["translated"],
            row["source"],
            target,
            cached=True,
        )

    # One batched upsert for this request's misses, in one transaction.
    if fresh:
        await asyncio.to_thread(translate_cache.store_many, fresh)

    final = [item for item in results if item is not None]
    degraded = any(item["quality"] == "degraded" for item in final)
    return {
        "results": final,
        "engine": engine.ENGINE_NAME,
        "degraded": degraded,
    }


@router.get("/api/translate/cache/stats", dependencies=[Depends(require_admin)])
async def translate_cache_stats():
    """Read-only durable cache totals (admin bearer required)."""
    return await asyncio.to_thread(translate_cache.stats)


@router.get("/api/translate/languages")
async def translate_languages(request: Request):
    allowed, retry_after = _limiter.hit(_client_ip(request))
    if not allowed:
        return JSONResponse(
            status_code=429,
            content={"detail": {"error": "rate_limited", "retry_after": retry_after}},
            headers={"Retry-After": str(retry_after)},
        )
    return {
        "engine": engine.ENGINE_NAME,
        "ui": [
            {
                "code": code,
                "name": name,
                "native": native,
                "quality": engine.quality_of(code),
            }
            for code, name, native in engine.UI_LANGUAGES
        ],
        "engine_languages": [
            {"code": code, "name": name}
            for code, name in engine.ENGINE_LANGUAGES.items()
        ],
        "degraded": sorted(engine.DEGRADED_LANGUAGES),
        "note": engine.DEGRADED_NOTE,
    }
