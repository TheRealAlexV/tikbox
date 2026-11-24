"""Shared pytest fixtures for the TikBox backend tests.

The admin-auth gate (``app/auth.py``) is enforced on every mutating route. The
older suites (test_repair, test_simulator, test_overlays, ...) exercise those
routes without an ``Authorization`` header, so they would all 401 once the gate
is applied. Rather than thread a token through dozens of call sites, this
autouse fixture overrides the ``require_admin`` dependency for every test module
*except* ``test_auth.py``.

``test_auth.py`` deliberately opts out so it exercises the real dependency and
proves the gate actually rejects unauthenticated callers -- the override here
must never leak into that module or the regression guard becomes meaningless.

Note: some legacy suites import ``app.main`` while others import
``backend.app.main``. Those are two distinct module objects with two distinct
``require_admin`` callables, so the override has to be installed on every loaded
copy or ``dependency_overrides`` silently misses it.
"""

import sys

import pytest
from fastapi.testclient import TestClient


def _loaded_backend_apps():
    """Return (app, require_admin) for every backend main module loaded so far."""
    found = []
    for name, module in list(sys.modules.items()):
        if not name.endswith(".main") or name not in ("app.main", "backend.app.main"):
            continue
        app_obj = getattr(module, "app", None)
        if app_obj is None:
            continue
        package = name.rsplit(".", 1)[0]  # "app" or "backend.app"
        auth_module = sys.modules.get(f"{package}.auth")
        require_admin = getattr(auth_module, "require_admin", None)
        if require_admin is not None:
            found.append((app_obj, require_admin))
    return found


@pytest.fixture(autouse=True)
def _bypass_admin_auth_unless_auth_suite(request):
    if "test_auth" in request.node.nodeid:
        # Real gate: no override, no default credential.
        yield
        return
    installed = []
    for app_obj, require_admin in _loaded_backend_apps():
        app_obj.dependency_overrides[require_admin] = lambda: None
        installed.append((app_obj, require_admin))
    try:
        yield
    finally:
        for app_obj, require_admin in installed:
            app_obj.dependency_overrides.pop(require_admin, None)


@pytest.fixture(autouse=True)
def _keep_tests_off_the_network(monkeypatch):
    """Never let the lifespan start the JockeyBox song poller during tests.

    The poller is real network I/O: it would hit a JockeyBox that happens to be
    running on the developer machine and could race the frame recorder in
    ``test_broadcast_targets``. Its own tests drive ``SongTickerPoller`` directly.
    """
    import backend.app.main as main_module

    monkeypatch.setattr(main_module, "SONG_TICKER_ENABLED", False, raising=False)


@pytest.fixture
def client():
    from backend.app.main import app

    with TestClient(app) as c:
        yield c
