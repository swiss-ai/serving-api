# `client` comes from conftest.py (shared, alembic-migrated Postgres).
import pytest


def test_app_starts(client):
    """App boots and responds to requests."""
    response = client.get("/openapi.json")
    assert response.status_code == 200


def test_app_routes_registered(client):
    """All expected routes are registered."""
    response = client.get("/openapi.json")
    paths = response.json()["paths"]
    expected = [
        "/v1/chat/completions",
        "/v1/completions",
        "/v1/responses",
        "/v1/embeddings",
        "/v1/models",
        "/v1/models_detailed",
        "/v1/profile",
        "/v1/leaderboard",
        "/v1/leaderboard/institutions",
        "/v1/platform/usage",
        "/v1/perf",
        "/v1/rerank",
        "/v1/score",
        "/v1/classify",
        "/v1/tokenize",
        "/v1/detokenize",
        "/v1/profile/rotate",
        "/v1/whoami",
    ]
    for path in expected:
        assert path in paths, f"Missing route: {path}"


def test_models_endpoint_no_auth(client):
    """/v1/models should return 200 even when OpenTela is unreachable."""
    response = client.get("/v1/models")
    assert response.status_code == 200
    assert response.json()["object"] == "list"


def test_chat_completions_requires_auth(client):
    """/v1/chat/completions should reject unauthenticated requests."""
    response = client.post(
        "/v1/chat/completions", json={"model": "test", "messages": []}
    )
    assert response.status_code in (401, 403)


def test_gateway_error_uses_openai_envelope(client):
    response = client.post(
        "/v1/chat/completions", json={"model": "test", "messages": []}
    )
    assert response.status_code in (401, 403)
    body = response.json()
    assert "detail" not in body
    assert set(body["error"]) >= {"message", "type", "param", "code"}
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]


def test_unhandled_exception_handler_registered(client):
    assert Exception in client.app.exception_handlers


def test_responses_requires_auth(client):
    """/v1/responses should reject unauthenticated requests."""
    response = client.post("/v1/responses", json={"model": "test", "input": "hello"})
    assert response.status_code in (401, 403)


def test_rerank_requires_auth(client):
    """/v1/rerank should reject unauthenticated requests."""
    response = client.post(
        "/v1/rerank", json={"model": "test", "query": "q", "documents": []}
    )
    assert response.status_code in (401, 403)


def test_score_requires_auth(client):
    """/v1/score should reject unauthenticated requests."""
    response = client.post(
        "/v1/score", json={"model": "test", "text_1": "a", "text_2": "b"}
    )
    assert response.status_code in (401, 403)


def test_classify_requires_auth(client):
    """/v1/classify should reject unauthenticated requests."""
    response = client.post("/v1/classify", json={"model": "test", "input": "hello"})
    assert response.status_code in (401, 403)


def test_classify_forwards_to_pod_root(client, monkeypatch):
    """/v1/classify must forward to the vLLM pod root (/classify), not /v1/classify.
    vLLM serves classify without the /v1 prefix used by chat/completions/embeddings,
    so the upstream base must stop at ".../v1/service/llm/"."""
    import types

    import backend.routers.classify as classify_router
    from backend.middleware.auth import require_auth
    from backend.config import get_settings

    captured = {}

    async def fake_classify(*, endpoint, api_key, payload, model, provider_label):
        captured["endpoint"] = endpoint
        return types.SimpleNamespace(data={"ok": True})

    monkeypatch.setattr(classify_router, "llm_proxy_classify", fake_classify)
    client.app.dependency_overrides[require_auth] = lambda: "test-token"
    try:
        response = client.post(
            "/v1/classify",
            json={"model": "SwissAI-Research/org/m", "input": "hello"},
        )
    finally:
        client.app.dependency_overrides.pop(require_auth, None)

    assert response.status_code == 200
    base = get_settings().otela_head_addr
    assert captured["endpoint"] == base + "/v1/service/llm/"
    upstream = captured["endpoint"].rstrip("/") + "/classify"
    assert "/service/llm/v1/" not in upstream, upstream


def test_tokenize_requires_auth(client):
    """/v1/tokenize should reject unauthenticated requests."""
    response = client.post("/v1/tokenize", json={"model": "test", "prompt": "hello"})
    assert response.status_code in (401, 403)


def test_detokenize_requires_auth(client):
    """/v1/detokenize should reject unauthenticated requests."""
    response = client.post(
        "/v1/detokenize", json={"model": "test", "tokens": [1, 2, 3]}
    )
    assert response.status_code in (401, 403)


def test_leaderboard_no_auth(client):
    """/v1/leaderboard is public — the leaderboard page has no session."""
    response = client.get("/v1/leaderboard")
    assert response.status_code == 200
    body = response.json()
    assert body["days"] == 30
    assert isinstance(body["models"], list)
    assert client.get("/v1/leaderboard?days=0").status_code == 422


def test_institution_leaderboard_no_auth(client):
    response = client.get("/v1/leaderboard/institutions")
    assert response.status_code == 200
    body = response.json()
    assert body["days"] == 30
    assert isinstance(body["institutions"], list)
    assert client.get("/v1/leaderboard/institutions?days=0").status_code == 422


def test_platform_usage_no_auth(client):
    response = client.get("/v1/platform/usage?days=7")
    assert response.status_code == 200
    body = response.json()
    assert len(body["series"]) == 7
    assert set(body["windows"]) == {"day", "week", "month"}
    assert client.get("/v1/platform/usage?days=366").status_code == 422


@pytest.mark.parametrize(
    "path,module_path,fn_name,payload",
    [
        (
            "/v1/score",
            "backend.routers.rerank",
            "llm_proxy_score",
            {"model": "SwissAI-Research/org/m", "text_1": "a", "text_2": "b"},
        ),
        (
            "/v1/rerank",
            "backend.routers.rerank",
            "llm_proxy_rerank",
            {"model": "SwissAI-Research/org/m", "query": "q", "documents": ["a"]},
        ),
        (
            "/v1/tokenize",
            "backend.routers.tokenization",
            "llm_proxy_tokenize",
            {"model": "SwissAI-Research/org/m", "prompt": "hello"},
        ),
        (
            "/v1/detokenize",
            "backend.routers.tokenization",
            "llm_proxy_detokenize",
            {"model": "SwissAI-Research/org/m", "tokens": [1, 2, 3]},
        ),
    ],
)
def test_pooling_endpoints_forward_to_pod_root(
    client, monkeypatch, path, module_path, fn_name, payload
):
    """Regression: pooling-family endpoints must forward to the vLLM pod root
    (e.g. /score), not /v1/score. vLLM serves these without the /v1 prefix used
    by chat/completions/embeddings, so the upstream base must stop at
    ".../v1/service/llm/". A stray "/v1/" here makes the pod 404."""
    import importlib
    import types

    from backend.middleware.auth import require_auth
    from backend.config import get_settings

    module = importlib.import_module(module_path)
    captured = {}

    async def fake_proxy(*, endpoint, api_key, payload, model, provider_label):
        captured["endpoint"] = endpoint
        return types.SimpleNamespace(data={"ok": True})

    monkeypatch.setattr(module, fn_name, fake_proxy)
    client.app.dependency_overrides[require_auth] = lambda: "test-token"
    try:
        response = client.post(path, json=payload)
    finally:
        client.app.dependency_overrides.pop(require_auth, None)

    assert response.status_code == 200
    base = get_settings().otela_head_addr
    assert captured["endpoint"] == base + "/v1/service/llm/"
    # The composed upstream URL must hit the pod root, never a double-/v1 path.
    upstream = captured["endpoint"].rstrip("/") + path[len("/v1") :]
    assert "/service/llm/v1/" not in upstream, upstream


def test_profile_rotate_requires_auth(client):
    """/v1/profile/rotate should reject unauthenticated requests."""
    response = client.post("/v1/profile/rotate")
    assert response.status_code in (401, 403)


def test_profile_rotate_invalid_access_token(client, monkeypatch):
    """An invalid Auth0 access token should yield 401, not rotate anything."""
    from backend.routers import profile as profile_router

    def fake_userinfo(access_token):
        raise Exception("Invalid access token")

    monkeypatch.setattr(profile_router, "get_profile_from_accesstoken", fake_userinfo)
    response = client.post(
        "/v1/profile/rotate", headers={"Authorization": "Bearer bad-token"}
    )
    assert response.status_code == 401


def test_profile_rotate_no_key_for_user(client, monkeypatch):
    """Rotating when the user has no API key yields 404."""
    from backend.routers import profile as profile_router

    monkeypatch.setattr(
        profile_router,
        "get_profile_from_accesstoken",
        lambda access_token: {"email": "nobody@ethz.ch"},
    )
    response = client.post(
        "/v1/profile/rotate", headers={"Authorization": "Bearer good-token"}
    )
    assert response.status_code == 404


def test_profile_rotate_replaces_key_and_clears_cache(client, monkeypatch):
    """Rotating issues a new key, removes the old DB row, and evicts the old
    token from the Redis cache (no full flush needed)."""
    from sqlmodel import Session, select
    from backend.models.entities import APIKey
    from backend.routers import profile as profile_router
    from backend.redis_cache import get_token_cache

    email = "rotate-me@ethz.ch"
    old_key = "sk-rc-oldkey-rotate-test"

    engine = client.app.state.engine
    with Session(engine) as session:
        session.add(APIKey(key=old_key, owner_email=email, budget=1000))
        session.commit()

    # Simulate the old key already being warm in the token cache.
    cache = get_token_cache()
    cache.add_token(old_key, ttl=3600)
    assert cache.has_token(old_key)

    monkeypatch.setattr(
        profile_router,
        "get_profile_from_accesstoken",
        lambda access_token: {"email": email},
    )
    response = client.post(
        "/v1/profile/rotate", headers={"Authorization": "Bearer good-token"}
    )
    assert response.status_code == 200

    new_key = response.json()["api_key"]
    assert new_key != old_key
    assert new_key.startswith("sk-rc-")

    # Old key evicted from cache; new key not cached until first use.
    assert not cache.has_token(old_key)
    assert not cache.has_token(new_key)

    # DB now holds only the new key for this user.
    with Session(engine) as session:
        assert session.exec(select(APIKey).where(APIKey.key == old_key)).first() is None
        row = session.exec(select(APIKey).where(APIKey.owner_email == email)).first()
        assert row.key == new_key


@pytest.mark.parametrize(
    "email", ["someone@ethz.ch", "someone@gmail.com", "someone@localhost"]
)
def test_first_signin_creates_an_active_key(client, email):
    """Provisioning no longer reads the email domain: whoever gets far enough to
    sign in gets a usable key, with no manual budget fix afterwards."""
    from backend.services.auth_service import get_or_create_apikey, verify_token

    engine = client.app.state.engine
    api_key = get_or_create_apikey(engine, email)

    assert api_key.budget > 0
    assert verify_token(engine, api_key.key)


def test_existing_budget_survives_later_signins(client):
    """Provisioning sets a budget only when it creates the row, so a suspended
    account is not silently reactivated on the owner's next sign-in."""
    from sqlmodel import Session
    from backend.models.entities import APIKey
    from backend.services.auth_service import get_or_create_apikey

    email = "suspended@example.org"
    engine = client.app.state.engine
    with Session(engine) as session:
        session.add(APIKey(key="sk-rc-suspended-test", owner_email=email, budget=0))
        session.commit()

    assert get_or_create_apikey(engine, email).budget == 0
