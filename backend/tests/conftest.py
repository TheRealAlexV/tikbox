"""Shared pytest fixtures for the TikBox backend tests.
The admin-auth gate (``app/auth.py``) is enforced on every mutating route. The
older suites (test_repair, test_simulator, test_overlays, ...) exercise those
routes without an ``Authorization`` header, so they would all 401 once the gate
is applied. Rather than thread a token through dozens of call sites, this
autouse fixture overrides the ``require_admin`` (and the simulator-only
``require_simulator``) dependency for every test module
*except* ``test_auth.py``.

``test_auth.py`` deliberately opts out so it exercises the real dependency and
proves the gate actually rejects unauthenticated callers -- the override here
must never leak into that module or the regression guard becomes meaningless.

Note: some legacy suites import ``app.main`` while others import
``backend.app.main``. Those are two distinct module objects with two distinct
``require_admin`` callables, so the override has to be installed on every loaded
copy or ``dependency_overrides`` silently misses it.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# --- Environment pin: the suite must not inherit the developer's .env ---------
# ``config.IS_PRODUCTION`` and ``config.DOCS_ENABLED`` are both derived from
# ``TIKBOX_ENV`` at import. Unpinned, a machine whose .env says production runs a
# different suite than a development host -- ``test_auth_verify_fallback`` fails
# there, so "all green" would only ever be true on one kind of box. Set it here,
# before any test module imports app.*, so the result is the same everywhere.
os.environ["TIKBOX_ENV"] = "development"

# --- Live-DB isolation (must run before any test module imports app.*) --------
# ``app.config`` reads ``TIKBOX_DB_PATH`` once, at import, and ``app.db`` binds
# that value as the default argument of ``init_db()``/``get_connection()``. A
# ``config.DB_PATH = ...`` assignment made after those imports (what some suites
# attempt) therefore reaches nothing: the lifespan's ``init_db()`` and every
# request-time connection keep using the captured live path and rewrite
# ``data/tikbox.db``. Setting the env var here, while this conftest is being
# loaded and before any test module is imported, is the only point early enough
# to redirect both. ``load_dotenv()`` does not override an existing env var, so
# a developer's ``.env`` cannot undo this.
_LIVE_DB_PATH = (Path(__file__).resolve().parents[2] / "data" / "tikbox.db").resolve()
TEST_DB_PATH = Path(tempfile.mkdtemp(prefix="tikbox-test-db-")) / "tikbox.db"
if TEST_DB_PATH.resolve() == _LIVE_DB_PATH:  # pragma: no cover - paranoia
    raise RuntimeError(f"refusing to run tests against the live DB: {TEST_DB_PATH}")
os.environ["TIKBOX_DB_PATH"] = str(TEST_DB_PATH)
os.environ["TIKBOX_TEST_DB_PATH"] = str(TEST_DB_PATH)

# --- Dev-token opt-in (same import-order trap as TIKBOX_DB_PATH above) --------
# ``config.DEV_TOKENS_ENABLED`` is read once, at import, from TIKBOX_DEV_TOKENS.
# Setting it inside a test body would reach nothing, so it is set here while the
# conftest is being loaded, before any test module imports app.*. The suite runs
# with the opt-in ON so the dev fallback can be exercised at all (the gate tests
# flip the flag per case with monkeypatch). ``load_dotenv()`` does not override an
# already-set env var, so a developer's .env cannot turn this off, and the live
# box -- which sets neither variable -- stays refused by default.
os.environ["TIKBOX_DEV_TOKENS"] = "1"


@pytest.fixture(scope="session", autouse=True)
def _isolated_database():
    """Prove the redirect reached the module that actually opens connections.

    ``app.db`` captures ``config.DB_PATH`` at import; asserting on ``db.DB_PATH``
    (not just ``config.DB_PATH``) catches the case where a suite re-assigns the
    config value and believes it redirected the database. Then create the schema
    in the temp file: the lifespan does this for context-managed clients, but
    ``test_overlays`` builds a bare ``TestClient`` and would otherwise hit an
    empty file.
    """
    from backend.app import config, db

    assert Path(config.DB_PATH).resolve() == TEST_DB_PATH.resolve(), (
        f"tests are pointed at {config.DB_PATH}, not the temp DB {TEST_DB_PATH}"
    )
    assert Path(db.DB_PATH).resolve() == TEST_DB_PATH.resolve(), (
        f"db connections are pointed at {db.DB_PATH}, not the temp DB {TEST_DB_PATH}"
    )
    db.init_db()
    yield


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
        for dep_name in ("require_admin", "require_simulator"):
            dep = getattr(auth_module, dep_name, None)
            if dep is not None:
                found.append((app_obj, dep))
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
def _empty_translation_cache():
    """Start every test with a cold durable translation cache.

    The suite shares one temp SQLite file for the whole session, so a row written
    by one test would otherwise turn another test's expected upstream call into a
    cache hit.  Cleared here for every suite, not just the cache tests.
    """
    try:
        from backend.app import translate_cache

        translate_cache.clear_all()
    except Exception:  # table/import unavailable: nothing to clear
        pass
    yield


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


@pytest.fixture(scope="session")
def _absent_jockeybox_endpoint(tmp_path_factory):
    """A path no endpoint file ever occupies, so discovery is deterministic."""
    return str(tmp_path_factory.mktemp("jockeybox-endpoint") / "absent.json")


@pytest.fixture(autouse=True)
def _isolate_jockeybox_discovery(monkeypatch, _absent_jockeybox_endpoint):
    """Keep JockeyBox port/token discovery off the host and per-test clean.

    ``jockeybox_client`` memoises the parsed endpoint file and every base URL
    that answered ``/cues`` at module level (a fresh client is built per poll,
    so per-instance memo would re-probe). Those caches must not leak between
    tests, and a developer's real ``%APPDATA%`` file must not change results.
    """
    monkeypatch.setenv("TIKBOX_JOCKEYBOX_ENDPOINT", _absent_jockeybox_endpoint)
    for name in (
        "backend.app.livebox.jockeybox_client",
        "app.livebox.jockeybox_client",
    ):
        module = sys.modules.get(name)
        if module is None:
            continue
        monkeypatch.setattr(module, "_endpoint_value", None)
        monkeypatch.setattr(module, "_endpoint_checked", False)
        monkeypatch.setattr(module, "_endpoint_checked_at", 0.0)
        monkeypatch.setattr(module, "_resolved_bases", {})
        monkeypatch.setattr(module, "_last_logged_source", None)
    yield


# --- JockeyBox transport boundary -------------------------------------------
# ``POST /api/jockeybox/skip`` and ``/toggle-pause`` build a JockeyBoxClient and
# forward to the real app over HTTP. The route degrades a transport failure into
# a 200, so a test that only checks the status code cannot tell a working
# forward from a silent no-op -- and it scans real ports while trying. Replacing
# the client's session keeps the client's own code (``base()`` discovery plus
# the transport request) in the path, records the exact request issued, and
# touches no socket.


class _FakeJockeyBoxResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self):
        return self._body

    async def json(self, content_type=None):
        import json

        return json.loads(self._body)


class FakeJockeyBoxSession:
    """aiohttp-shaped session that answers locally and records ``(method, url)``.

    Set ``down = True`` to make every request raise ``ClientConnectionError``,
    which is the degraded case (no JockeyBox answering).
    """

    closed = False

    def __init__(self):
        self.calls = []
        self.down = False

    def _respond(self, url):
        import aiohttp

        if self.down:
            raise aiohttp.ClientConnectionError(f"connection refused: {url}")
        return _FakeJockeyBoxResponse(200, "{}")

    def get(self, url, headers=None):
        self.calls.append(("GET", url))
        return self._respond(url)

    def request(self, method, url, json=None, headers=None):
        self.calls.append((method, url))
        return self._respond(url)

    async def close(self):
        pass


@pytest.fixture
def jockeybox_session(monkeypatch):
    """Pin the JockeyBox boundary; returns the recorder for assertions."""
    import backend.app.livebox.jockeybox_client as jockeybox_client

    session = FakeJockeyBoxSession()

    async def _fake_get_session(self):
        return session

    monkeypatch.setattr(
        jockeybox_client.JockeyBoxClient, "_get_session", _fake_get_session
    )
    return session
