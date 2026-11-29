"""MODEL_AUTHORIZATION_ENABLED=false: the feature is inert.

The rest of the suite runs with the flag on (see conftest.pytest_configure).
These cover the default deployment state: every model reads as public, the
inference gate does nothing, and the model-access routes do not exist.
"""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.config import get_settings
from backend.routers import model_access
from backend.services import authorization_service
from backend.services.authorization_service import (
    authorization_enabled,
    effective_authorization,
    ensure_model_access,
    grants_access,
)

RESTRICTED = {"authorization": "alice@example.org", "launch_id": "launch-1"}


@pytest.fixture
def authorization_off(monkeypatch):
    monkeypatch.setenv("MODEL_AUTHORIZATION_ENABLED", "false")
    get_settings.cache_clear()
    yield
    # The env var is restored after this; the next get_settings() rebuilds.
    get_settings.cache_clear()


def test_flag_defaults_to_off(monkeypatch):
    monkeypatch.delenv("MODEL_AUTHORIZATION_ENABLED", raising=False)
    get_settings.cache_clear()
    try:
        assert authorization_enabled() is False
    finally:
        get_settings.cache_clear()


def test_suite_runs_with_the_feature_on():
    assert authorization_enabled() is True
    assert effective_authorization(RESTRICTED, {}) == "alice@example.org"


def test_labels_and_overrides_read_as_public_when_off(authorization_off):
    assert effective_authorization(RESTRICTED, {}) == ""
    assert effective_authorization(RESTRICTED, {"launch-1": "bob@example.org"}) == ""
    # ...so a caller who is on nobody's list still sees and may use the model.
    assert grants_access(effective_authorization(RESTRICTED, {}), "eve@example.org")
    assert grants_access(effective_authorization(RESTRICTED, {}), None)


def test_inference_gate_is_a_noop_when_off(authorization_off, monkeypatch):
    async def must_not_run(*args, **kwargs):
        raise AssertionError("the mesh table must not be consulted when off")

    monkeypatch.setattr(authorization_service, "_dnt_keys_for", must_not_run)
    monkeypatch.setattr(authorization_service, "_get_dnt_view", must_not_run)
    asyncio.run(ensure_model_access(None, "sk-rc-anything", "ns/org/model"))


def test_model_access_routes_do_not_exist_when_off(authorization_off):
    app = FastAPI()
    app.include_router(model_access.router)
    client = TestClient(app)
    headers = {"Authorization": "Bearer sk-rc-anything"}

    assert (
        client.get("/v1/model-access/ns/org/model", headers=headers).status_code == 404
    )
    assert (
        client.put(
            "/v1/model-access/ns/org/model",
            headers=headers,
            json={"authorization": "public"},
        ).status_code
        == 404
    )
    assert (
        client.delete("/v1/model-access/ns/org/model", headers=headers).status_code
        == 404
    )
    # No credentials: still 404, not a 401/403 that would confirm the route.
    assert client.get("/v1/model-access/ns/org/model").status_code == 404
