"""Routing every inference endpoint through the passthrough registry.

Regression for the RCP embeddings report: ``RCP-AIaaS/Qwen/Qwen3-Embedding-8B``
was listed in /v1/models but /v1/embeddings forwarded the prefixed id
verbatim to OpenTela, which answered 503 "No provider found for the
requested service". Only chat/completions/responses consulted the registry.
Now embeddings and the whole pooling family (rerank, score, classify,
tokenize, detokenize) resolve through ``route_service.resolve_route``: the
request goes to the provider with its key and un-prefixed id, the response
carries the public id again, and the passthrough rate limit applies."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.middleware.auth import require_auth
from backend.models.protocols import ModelResponse
from backend.services.llm_service import RawResponse
from backend.routers import classify, embeddings, rerank, responses, tokenization
from backend.services import route_service
from backend.services.passthrough_service import (
    Provider,
    ResolvedModel,
)

RCP = Provider(
    name="rcp",
    base_url="https://rcp.example/v1",
    api_key="provider-key",
    device="EPFL RCP",
    prefix="RCP-AIaaS",
)
EMBED_PUBLIC = "RCP-AIaaS/Qwen/Qwen3-Embedding-8B"
EMBED_UPSTREAM = "Qwen/Qwen3-Embedding-8B"
RCP_RESOLVED = ResolvedModel(
    provider=RCP, upstream_id=EMBED_UPSTREAM, public_id=EMBED_PUBLIC
)
PLATFORM_RESOLVED = ResolvedModel(
    provider=None,
    upstream_id="SwissAI-Research/org/model",
    public_id="SwissAI-Research/org/model",
)


class _Settings:
    otela_head_addr = "http://otela"


@pytest.fixture(autouse=True)
def _no_rate_limit():
    """Rate limiting has its own tests; here it must simply not block."""
    with (
        patch.object(route_service, "enforce_rate_limit") as limiter,
        patch.object(route_service, "get_settings", return_value=_Settings()),
    ):
        yield limiter


_ROUTER_MODULES = (classify, embeddings, rerank, responses, tokenization)


@pytest.fixture(autouse=True)
def _access_gate():
    """Authorization has its own tests (test_authorization_routes.py); here
    it must simply allow. The stub still records what it was asked, so the
    routing tests below can hold each route to checking the id the client
    sent — not the upstream id resolve_route rewrites it to."""
    gate = AsyncMock(return_value=None)
    patches = [patch.object(m, "ensure_model_access", gate) for m in _ROUTER_MODULES]
    for p in patches:
        p.start()
    yield gate
    for p in patches:
        p.stop()


def _resolve(resolved):
    return patch.object(
        route_service, "resolve_model", new=AsyncMock(return_value=resolved)
    )


# ── resolve_route ────────────────────────────────────────────────────────────


def test_passthrough_route_uses_provider_base_and_key(_no_rate_limit):
    with _resolve(RCP_RESOLVED):
        route = asyncio.run(route_service.resolve_route(EMBED_PUBLIC, "user-tok"))
    assert route.endpoint == "https://rcp.example/v1"
    assert route.api_key == "provider-key"
    assert route.provider_label == "EPFL RCP"
    assert route.is_passthrough
    assert route.upstream_model(EMBED_PUBLIC) == EMBED_UPSTREAM
    _no_rate_limit.assert_called_once_with("user-tok")


def test_passthrough_route_ignores_server_root(_no_rate_limit):
    """server_root only applies to OpenTela: a provider gets the path as called."""
    with _resolve(RCP_RESOLVED):
        route = asyncio.run(
            route_service.resolve_route(EMBED_PUBLIC, "user-tok", server_root=True)
        )
    assert route.endpoint == "https://rcp.example/v1"


def test_opentela_route_keeps_user_token(_no_rate_limit):
    with _resolve(None):
        openai = asyncio.run(route_service.resolve_route("user/org/m", "user-tok"))
        root = asyncio.run(
            route_service.resolve_route("user/org/m", "user-tok", server_root=True)
        )
    assert openai.endpoint == "http://otela/v1/service/llm/v1/"
    assert root.endpoint == "http://otela/v1/service/llm/"
    assert openai.api_key == root.api_key == "user-tok"
    assert openai.provider_label is None
    assert not openai.is_passthrough
    assert openai.upstream_model("user/org/m") == "user/org/m"
    _no_rate_limit.assert_not_called()


def test_platform_namespace_forwards_full_id(_no_rate_limit):
    with _resolve(PLATFORM_RESOLVED):
        route = asyncio.run(
            route_service.resolve_route("SwissAI-Research/org/model", "tok")
        )
    assert route.endpoint.startswith("http://otela/")
    assert route.api_key == "tok"
    assert route.upstream_model("SwissAI-Research/org/model") == (
        "SwissAI-Research/org/model"
    )
    _no_rate_limit.assert_not_called()


# ── several OpenTela heads ───────────────────────────────────────────────────


class _TwoHeads:
    otela_head_addr = "http://otela"
    otela_extra_head_addrs = "http://otela2/"


def _table(*model_ids):
    return {
        f"w{i}": {"service": [{"identity_group": [f"model={model_id}"]}]}
        for i, model_id in enumerate(model_ids)
    }


@pytest.fixture
def two_heads():
    """Two heads whose DNT tables the test fills in; ``calls`` counts the
    table fetches."""
    tables: dict[str, dict | None] = {}
    fetch = AsyncMock(side_effect=lambda endpoint: tables.get(endpoint))
    route_service._head_map = None
    with (
        patch.object(route_service, "get_settings", return_value=_TwoHeads()),
        patch(
            "backend.services.authorization_service.fetch_dnt_table",
            new=fetch,
        ),
        _resolve(None),
    ):
        yield tables, fetch
    route_service._head_map = None


V1_TABLE = "http://otela/v1/dnt/table"
V2_TABLE = "http://otela2/v1/dnt/table"


def _endpoint_for(model, **kwargs):
    return asyncio.run(route_service.resolve_route(model, "tok", **kwargs)).endpoint


def test_single_head_makes_no_table_fetch():
    fetch = AsyncMock()
    with (
        _resolve(None),
        patch("backend.services.authorization_service.fetch_dnt_table", new=fetch),
    ):
        assert _endpoint_for("u/org/m") == "http://otela/v1/service/llm/v1/"
    fetch.assert_not_called()


def test_model_on_second_head_routes_there(two_heads):
    tables, _ = two_heads
    tables[V1_TABLE] = _table("u/org/old")
    tables[V2_TABLE] = _table("u/org/moved")
    assert _endpoint_for("u/org/moved") == "http://otela2/v1/service/llm/v1/"
    assert _endpoint_for("u/org/moved", server_root=True) == (
        "http://otela2/v1/service/llm/"
    )
    assert _endpoint_for("u/org/old") == "http://otela/v1/service/llm/v1/"


def test_model_on_both_heads_prefers_the_first(two_heads):
    tables, _ = two_heads
    tables[V1_TABLE] = _table("u/org/m")
    tables[V2_TABLE] = _table("u/org/m")
    assert _endpoint_for("u/org/m") == "http://otela/v1/service/llm/v1/"


def test_unknown_model_falls_back_to_primary(two_heads):
    tables, _ = two_heads
    tables[V1_TABLE] = _table("u/org/a")
    tables[V2_TABLE] = _table("u/org/b")
    assert _endpoint_for("u/org/nowhere") == "http://otela/v1/service/llm/v1/"


def test_unreadable_heads_fall_back_to_primary(two_heads):
    """Both tables unreachable: route as a single-head deployment would."""
    assert _endpoint_for("u/org/m") == "http://otela/v1/service/llm/v1/"


def test_head_map_is_cached_between_requests(two_heads):
    tables, fetch = two_heads
    tables[V1_TABLE] = _table()
    tables[V2_TABLE] = _table("u/org/m")
    for _ in range(3):
        assert _endpoint_for("u/org/m") == "http://otela2/v1/service/llm/v1/"
    assert fetch.await_count == 2  # one per head, once


def test_expired_map_is_served_while_it_refreshes(two_heads):
    """Past the TTL the request is answered from the map in hand and the
    refresh runs in the background; a head that then fails to answer keeps
    the models it last listed."""
    tables, fetch = two_heads
    tables[V1_TABLE] = _table()
    tables[V2_TABLE] = _table("u/org/m")

    async def scenario():
        first = await route_service.resolve_route("u/org/m", "tok")
        route_service._head_map.expires = 0
        tables[V2_TABLE] = None
        stale = await route_service.resolve_route("u/org/m", "tok")
        await route_service._head_map_refresh
        after = await route_service.resolve_route("u/org/m", "tok")
        return first, stale, after

    for route in asyncio.run(scenario()):
        assert route.endpoint == "http://otela2/v1/service/llm/v1/"
    assert fetch.await_count == 4


def test_restore_public_id_only_touches_dict_with_model():
    with _resolve(RCP_RESOLVED):
        route = asyncio.run(route_service.resolve_route(EMBED_PUBLIC, "tok"))
    assert route.restore_public_id({"model": EMBED_UPSTREAM, "x": 1}) == {
        "model": EMBED_PUBLIC,
        "x": 1,
    }
    assert route.restore_public_id({"tokens": [1]}) == {"tokens": [1]}
    assert route.restore_public_id([1, 2]) == [1, 2]


# ── routers ──────────────────────────────────────────────────────────────────


def _client(module) -> TestClient:
    app = FastAPI()
    app.include_router(module.router)
    # The routes hand the engine to the (stubbed) authorization gate.
    app.state.engine = None
    app.dependency_overrides[require_auth] = lambda: "user-tok"
    return TestClient(app, raise_server_exceptions=False)


def test_embeddings_routes_prefixed_id_to_provider(_access_gate):
    """The reported failure: an RCP embedding model must reach RCP with
    the provider key and un-prefixed id, and come back under its public
    id."""
    proxy = AsyncMock(
        return_value=ModelResponse(
            object="list", model=EMBED_UPSTREAM, data=[], choices=[]
        )
    )
    with (
        _resolve(RCP_RESOLVED),
        patch.object(embeddings, "llm_proxy_embeddings", proxy),
    ):
        resp = _client(embeddings).post(
            "/v1/embeddings", json={"model": EMBED_PUBLIC, "input": "hello"}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == EMBED_PUBLIC
    kwargs = proxy.await_args.kwargs
    assert kwargs["endpoint"] == "https://rcp.example/v1"
    assert kwargs["api_key"] == "provider-key"
    assert kwargs["provider_label"] == "EPFL RCP"
    assert kwargs["model"] == EMBED_UPSTREAM
    assert kwargs["input"] == "hello"
    _access_gate.assert_awaited_once_with(None, "user-tok", EMBED_PUBLIC)


def test_embeddings_opentela_arm_unchanged():
    proxy = AsyncMock(
        return_value=ModelResponse(object="list", model="u/org/m", data=[], choices=[])
    )
    with _resolve(None), patch.object(embeddings, "llm_proxy_embeddings", proxy):
        resp = _client(embeddings).post(
            "/v1/embeddings", json={"model": "u/org/m", "input": "hello"}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == "u/org/m"
    kwargs = proxy.await_args.kwargs
    assert kwargs["endpoint"] == "http://otela/v1/service/llm/v1/"
    assert kwargs["api_key"] == "user-tok"
    assert kwargs["provider_label"] is None
    assert kwargs["model"] == "u/org/m"


POOLING_ROUTES = [
    (rerank, "llm_proxy_rerank", "/v1/rerank", {"query": "q", "documents": ["a"]}),
    (rerank, "llm_proxy_score", "/v1/score", {"text_1": "a", "text_2": "b"}),
    (classify, "llm_proxy_classify", "/v1/classify", {"input": "a"}),
    (tokenization, "llm_proxy_tokenize", "/v1/tokenize", {"prompt": "a"}),
    (tokenization, "llm_proxy_detokenize", "/v1/detokenize", {"tokens": [1]}),
]


@pytest.mark.parametrize("module, proxy_name, path, body", POOLING_ROUTES)
def test_pooling_routes_prefixed_id_to_provider_v1(
    module, proxy_name, path, body, _access_gate
):
    """A provider gets the path as called: the base keeps its /v1, with
    key + id swapped."""
    proxy = AsyncMock(
        return_value=RawResponse(data={"model": EMBED_UPSTREAM, "ok": True})
    )
    with _resolve(RCP_RESOLVED), patch.object(module, proxy_name, proxy):
        resp = _client(module).post(path, json={"model": EMBED_PUBLIC, **body})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"model": EMBED_PUBLIC, "ok": True}
    kwargs = proxy.await_args.kwargs
    assert kwargs["endpoint"] == "https://rcp.example/v1"
    assert kwargs["api_key"] == "provider-key"
    assert kwargs["provider_label"] == "EPFL RCP"
    assert kwargs["model"] == EMBED_UPSTREAM
    assert kwargs["payload"]["model"] == EMBED_UPSTREAM
    for key, value in body.items():
        assert kwargs["payload"][key] == value
    _access_gate.assert_awaited_once_with(None, "user-tok", EMBED_PUBLIC)


@pytest.mark.parametrize("module, proxy_name, path, body", POOLING_ROUTES)
def test_pooling_routes_opentela_arm_unchanged(module, proxy_name, path, body):
    proxy = AsyncMock(return_value=RawResponse(data={"model": "u/org/m", "ok": True}))
    with _resolve(None), patch.object(module, proxy_name, proxy):
        resp = _client(module).post(path, json={"model": "u/org/m", **body})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"model": "u/org/m", "ok": True}
    kwargs = proxy.await_args.kwargs
    assert kwargs["endpoint"] == "http://otela/v1/service/llm/"
    assert kwargs["api_key"] == "user-tok"
    assert kwargs["payload"]["model"] == "u/org/m"


def test_responses_routes_prefixed_id_to_provider(_access_gate):
    proxy = AsyncMock(
        return_value=RawResponse(data={"model": EMBED_UPSTREAM, "output": []})
    )
    with _resolve(RCP_RESOLVED), patch.object(responses, "llm_proxy_responses", proxy):
        resp = _client(responses).post(
            "/v1/responses", json={"model": EMBED_PUBLIC, "input": "hi"}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["model"] == EMBED_PUBLIC
    kwargs = proxy.await_args.kwargs
    assert kwargs["endpoint"] == "https://rcp.example/v1"
    assert kwargs["api_key"] == "provider-key"
    assert kwargs["provider_label"] == "EPFL RCP"
    assert kwargs["payload"]["model"] == EMBED_UPSTREAM
    _access_gate.assert_awaited_once_with(None, "user-tok", EMBED_PUBLIC)
