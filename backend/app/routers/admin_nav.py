"""``GET /admin-nav`` — which operator pages exist on the origin that asked.

Two listeners answer for this box and they do not serve the same pages. The
``:443`` vhost proxies everything to the app, so ``/``, ``/settings``,
``/events`` and ``/overlays/`` all answer there. The ``:80`` vhost is firewalled
to the rig and serves a short allow-list only: ``/`` and ``/settings`` are a 404
by design (nginx ``location / { return 404; }``).

A navigation rendered on the rig that offers Settings sends the operator to a
404, which is worse than having no navigation at all. So the origin is decided
here, server-side, and the client only draws what it is given.

How the origin is recognised
----------------------------
The vhost sets ``X-Forwarded-Proto`` on every proxied location: ``$scheme`` on
``:443`` (so ``https``) and the literal ``http`` on each ``:80`` location.
``Host`` is forwarded on both listeners and is the same name on either side
(``$host``, and ``:80`` also answers for ``10.100.0.46``), so it carries no
signal — the scheme header is the only discriminator. ``X-Auth-Request-Email``
is a second, weaker signal (``:80`` never forwards it) but it is an identity
claim, not a transport fact, and it is absent whenever the edge is not in front.

Fail closed
-----------
Only an explicit ``https`` selects the SSO set. ``http``, an empty header, a
malformed one, or a request that reached the app directly (developer run,
``127.0.0.1:8980``, no proxy) all select the smaller LAN set. A missing link is
an inconvenience; a link that 404s is a bug the operator cannot see.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["admin-nav"])

# Order is the order an operator reads the box: what it is, what happened, what
# it shows, how it is configured.
SSO_ITEMS: tuple[tuple[str, str], ...] = (
    ("Home", "/"),
    ("Event log", "/events"),
    ("Gifts", "/gifts"),
    ("Overlay hub", "/overlays/"),
    ("Settings", "/settings"),
)

# Only what nginx :80 actually proxies. ``/events``, ``/gifts`` and ``/overlays/``.
LAN_ITEMS: tuple[tuple[str, str], ...] = (
    ("Event log", "/events"),
    ("Gifts", "/gifts"),
    ("Overlay hub", "/overlays/"),
)

ORIGIN_HEADER = "x-forwarded-proto"


def origin_for(request: Request) -> str:
    """``"sso"`` only for a forwarded ``https``; everything else is ``"lan"``.

    The comparison is exact on purpose. A comma-joined value (two proxies in a
    row, ``"https, http"``) has no single answer -- which hop's scheme counts is
    a convention, not a fact -- so it lands in the fail-closed branch with an
    empty, missing or malformed header.
    """
    proto = request.headers.get(ORIGIN_HEADER, "").strip().lower()
    return "sso" if proto == "https" else "lan"


@router.get("/admin-nav", include_in_schema=False)
async def admin_nav(request: Request) -> JSONResponse:
    origin = origin_for(request)
    items = SSO_ITEMS if origin == "sso" else LAN_ITEMS
    return JSONResponse(
        {"origin": origin, "items": [{"label": label, "href": href} for label, href in items]},
        headers={
            # The answer depends on a request header, and it is worthless once
            # stale: a cached "lan" body would hide Settings on the SSO origin.
            "Cache-Control": "no-store",
            "Vary": "X-Forwarded-Proto",
        },
    )
