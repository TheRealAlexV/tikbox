"""On a public host the interactive docs and the schema are an information leak.

``/openapi.json`` lists every route, including the mutating ones and the shape of
the auth gate, so non-development boxes switch docs_url/redoc_url/openapi_url off
and all three 404. The gate fails CLOSED: only an explicit development value for
``TIKBOX_ENV`` keeps them, and an absent variable hides them too. The front door
and the health route must answer in both modes -- that is the part that must
never regress.

The flag is patched on ``config``, never on ``main``: ``main`` imports the module
and reads ``config.DOCS_ENABLED`` when ``create_app()`` runs. Patching a name in
``main``'s namespace would prove nothing about the configuration the app uses.
"""

import pytest
from fastapi.testclient import TestClient

from backend.app import config, main


def _client(monkeypatch, *, enabled: bool) -> TestClient:
    monkeypatch.setattr(config, "DOCS_ENABLED", enabled)
    return TestClient(main.create_app())


def test_docs_urls_follow_the_config_flag(monkeypatch):
    monkeypatch.setattr(config, "DOCS_ENABLED", False)
    assert main._docs_urls() == {
        "docs_url": None,
        "redoc_url": None,
        "openapi_url": None,
    }
    monkeypatch.setattr(config, "DOCS_ENABLED", True)
    assert main._docs_urls() == {}


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_are_hidden_when_the_gate_is_shut(monkeypatch, path):
    assert _client(monkeypatch, enabled=False).get(path).status_code == 404


@pytest.mark.parametrize("path", ["/docs", "/openapi.json"])
def test_explicit_development_still_serves_docs_and_schema(monkeypatch, path):
    assert _client(monkeypatch, enabled=True).get(path).status_code == 200


@pytest.mark.parametrize(
    "raw_env,enabled",
    [
        (None, False),  # absent is not development: fail closed
        ("", False),
        ("production", False),
        ("staging", False),  # any unknown value counts as production
        ("nonsense", False),
        ("development", True),
        ("dev", True),
        ("test", True),
        ("DEVELOPMENT", True),  # case-insensitive
        ("  Test  ", True),  # surrounding whitespace
    ],
)
def test_the_gate_is_derived_only_from_an_explicit_development_value(raw_env, enabled):
    assert config._docs_enabled(raw_env) is enabled


@pytest.mark.parametrize("path", ["/", "/healthz"])
def test_front_door_and_health_answer_in_both_modes(monkeypatch, path):
    assert _client(monkeypatch, enabled=False).get(path).status_code == 200
    assert _client(monkeypatch, enabled=True).get(path).status_code == 200
