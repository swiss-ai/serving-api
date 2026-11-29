"""SIGNUPS_ENABLED=false: nobody new gets a key, existing users are untouched.

Runs against an in-memory SQLite table, so it needs no Docker.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from backend.config import get_settings
from backend.models.entities import APIKey
from backend.routers import profile
from backend.services.auth_service import SignupsClosedError, get_or_create_apikey

EXISTING = "existing@example.org"
NEWCOMER = "newcomer@example.org"


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    APIKey.__table__.create(engine)
    with Session(engine) as session:
        session.add(APIKey(key="sk-rc-existing", owner_email=EXISTING, budget=1000))
        session.commit()
    return engine


@pytest.fixture
def signups_closed(monkeypatch):
    monkeypatch.setenv("SIGNUPS_ENABLED", "false")
    get_settings.cache_clear()
    yield
    # The env var is restored after this; the next get_settings() rebuilds.
    get_settings.cache_clear()


def _keys(engine) -> int:
    with Session(engine) as session:
        return len(session.exec(select(APIKey)).all())


def test_signups_are_open_by_default(engine, monkeypatch):
    monkeypatch.delenv("SIGNUPS_ENABLED", raising=False)
    get_settings.cache_clear()
    try:
        created = get_or_create_apikey(engine, NEWCOMER)
    finally:
        get_settings.cache_clear()
    assert created.key.startswith("sk-rc-")
    assert _keys(engine) == 2


def test_closed_signups_create_no_key(engine, signups_closed):
    with pytest.raises(SignupsClosedError):
        get_or_create_apikey(engine, NEWCOMER)
    assert _keys(engine) == 1


def test_closed_signups_leave_existing_users_alone(engine, signups_closed):
    assert get_or_create_apikey(engine, EXISTING).key == "sk-rc-existing"
    # The name claim is still refreshed for someone who already has a key.
    assert get_or_create_apikey(engine, EXISTING, "Existing User").owner_name == (
        "Existing User"
    )


def _client(engine, monkeypatch, email):
    monkeypatch.setattr(
        profile, "get_profile_from_accesstoken", lambda token: {"email": email}
    )
    app = FastAPI()
    app.include_router(profile.router)
    app.state.engine = engine
    return TestClient(app)


def test_profile_answers_403_to_a_newcomer_when_closed(
    engine, signups_closed, monkeypatch
):
    client = _client(engine, monkeypatch, NEWCOMER)
    response = client.get("/v1/profile", headers={"Authorization": "Bearer idp-token"})
    assert response.status_code == 403
    assert "Sign-ups are closed" in response.json()["detail"]
    assert _keys(engine) == 1


def test_profile_still_serves_an_existing_user_when_closed(
    engine, signups_closed, monkeypatch
):
    client = _client(engine, monkeypatch, EXISTING)
    response = client.get("/v1/profile", headers={"Authorization": "Bearer idp-token"})
    assert response.status_code == 200
    assert response.json()["api_key"] == "sk-rc-existing"
