"""Every inference route counts its requests, wherever the upstream puts the
token counts. Before this, only chat and text completions were counted, so
Responses, embeddings, rerank, score, classify and audio traffic was missing
from the usage page and from per-user totals."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.middleware.auth import require_auth
from backend.services import usage_recording
from backend.services.usage_recording import (
    extract_token_usage,
    record_response_usage,
    record_streamed_response_usage,
)

MODEL = "CSCS-Inference/org/model"


@pytest.mark.parametrize(
    "reply, expected",
    [
        # chat / text completions
        ({"usage": {"prompt_tokens": 12, "completion_tokens": 5}}, (12, 5)),
        # Responses API
        (
            {"usage": {"input_tokens": 30, "output_tokens": 7, "total_tokens": 37}},
            (30, 7),
        ),
        # embeddings / score / classify: no completion side
        ({"usage": {"prompt_tokens": 9, "total_tokens": 9}}, (9, 0)),
        # only a total: an input-only endpoint
        ({"usage": {"total_tokens": 21}}, (21, 0)),
        # rerank, Cohere/Jina shape
        ({"meta": {"tokens": {"input_tokens": 44}}}, (44, 0)),
        # wrapper around a raw JSON body
        (
            SimpleNamespace(data={"usage": {"input_tokens": 3, "output_tokens": 2}}),
            (3, 2),
        ),
        # model object with attributes; .data is the embedding list, not a body
        (
            SimpleNamespace(
                data=[{"embedding": [0.1]}],
                usage=SimpleNamespace(prompt_tokens=8, completion_tokens=None),
            ),
            (8, 0),
        ),
        # zero is a count, not a missing field
        ({"usage": {"prompt_tokens": 0, "completion_tokens": 0}}, (0, 0)),
    ],
)
def test_token_counts_are_found(reply, expected):
    assert extract_token_usage(reply) == expected


@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"usage": None},
        {"usage": {}},
        {"usage": {"type": "duration", "seconds": 12}},  # audio billed by time
        {"usage": {"prompt_tokens": "many"}},
        {"usage": {"prompt_tokens": True}},
        SimpleNamespace(data="plain text"),
    ],
)
def test_no_token_counts(reply):
    assert extract_token_usage(reply) is None


@pytest.fixture
def recorded(monkeypatch):
    calls = []
    monkeypatch.setattr(
        usage_recording, "resolve_owner_email", lambda engine, token: "a@ethz.ch"
    )
    monkeypatch.setattr(
        usage_recording, "record_usage", lambda **kwargs: calls.append(kwargs)
    )
    return calls


def test_request_without_counts_is_still_a_request(recorded):
    record_response_usage(None, "key", MODEL, None)
    assert recorded == [
        {
            "owner_email": "a@ethz.ch",
            "model": MODEL,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "engine": None,
        }
    ]


def test_chat_keeps_its_behaviour_without_counts(recorded):
    record_response_usage(None, "key", MODEL, {}, count_without_usage=False)
    assert recorded == []


def test_unknown_key_is_not_counted(monkeypatch, recorded):
    monkeypatch.setattr(usage_recording, "resolve_owner_email", lambda e, t: None)
    record_response_usage(None, "key", MODEL, {"usage": {"prompt_tokens": 1}})
    assert recorded == []


def test_accounting_never_raises(monkeypatch):
    def boom(engine, token):
        raise RuntimeError("database down")

    monkeypatch.setattr(usage_recording, "resolve_owner_email", boom)
    record_response_usage(None, "key", MODEL, {"usage": {"prompt_tokens": 1}})


def _collect(agen):
    async def run():
        return [item async for item in agen]

    return asyncio.run(run())


async def _lines(items):
    for item in items:
        yield item


def test_streamed_response_is_counted_from_its_closing_event(recorded):
    final = {
        "type": "response.completed",
        "response": {"id": "r1", "usage": {"input_tokens": 120, "output_tokens": 45}},
    }
    stream = [
        "event: response.created\n",
        'data: {"type":"response.created","response":{"id":"r1"}}\n',
        'data: {"type":"response.output_text.delta","delta":"usage"}\n',
        "event: response.completed\n",
        "data: " + json.dumps(final) + "\n",
    ]
    out = _collect(record_streamed_response_usage(_lines(stream), None, "key", MODEL))
    assert out == stream  # passed through unchanged
    assert [(c["prompt_tokens"], c["completion_tokens"]) for c in recorded] == [
        (120, 45)
    ]


def test_interrupted_stream_is_counted_once_with_zero_tokens(recorded):
    async def cut_short():
        yield 'data: {"type":"response.created","response":{"id":"r1"}}\n'
        raise ConnectionError("client went away")

    with pytest.raises(ConnectionError):
        _collect(record_streamed_response_usage(cut_short(), None, "key", MODEL))
    assert [(c["prompt_tokens"], c["completion_tokens"]) for c in recorded] == [(0, 0)]


def test_text_that_mentions_the_event_name_is_not_mistaken_for_it(recorded):
    stream = [
        'data: {"type":"response.output_text.delta","delta":"response.completed \\"usage\\""}\n'
    ]
    _collect(record_streamed_response_usage(_lines(stream), None, "key", MODEL))
    assert [(c["prompt_tokens"], c["completion_tokens"]) for c in recorded] == [(0, 0)]


# ---- route level: each route calls the accounting with the public model id ----

ROUTES = [
    ("responses", "/v1/responses", "llm_proxy_responses", {"input": "hi"}),
    ("rerank", "/v1/rerank", "llm_proxy_rerank", {"query": "q", "documents": ["d"]}),
    ("rerank", "/v1/score", "llm_proxy_score", {"text_1": "a", "text_2": "b"}),
    ("classify", "/v1/classify", "llm_proxy_classify", {"input": "x"}),
]


@pytest.mark.parametrize("module_name, path, proxy_name, extra", ROUTES)
def test_route_counts_the_request(module_name, path, proxy_name, extra, recorded):
    import importlib

    module = importlib.import_module(f"backend.routers.{module_name}")
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[require_auth] = lambda: "user-key"
    app.state.engine = None

    reply = SimpleNamespace(
        data={"id": "x", "usage": {"input_tokens": 11, "output_tokens": 4}}, headers={}
    )
    route = SimpleNamespace(
        endpoint="http://upstream/v1/",
        api_key="provider-key",
        provider_label="cscs",
        upstream_model=lambda public: "org/model",
        restore_public_id=lambda data: data,
        resolved=None,
    )
    with (
        patch.object(module, "resolve_route", new=AsyncMock(return_value=route)),
        patch.object(module, "ensure_model_access", new=AsyncMock()),
        patch.object(module, proxy_name, new=AsyncMock(return_value=reply)),
    ):
        resp = TestClient(app).post(path, json={"model": MODEL, **extra})
    assert resp.status_code == 200, resp.text
    assert len(recorded) == 1
    assert recorded[0]["model"] == MODEL  # the id the caller used, not the upstream's
    assert (recorded[0]["prompt_tokens"], recorded[0]["completion_tokens"]) == (11, 4)


def test_embeddings_route_counts_the_request(recorded):
    from backend.routers import embeddings

    app = FastAPI()
    app.include_router(embeddings.router)
    app.dependency_overrides[require_auth] = lambda: "user-key"
    app.state.engine = None
    reply = SimpleNamespace(
        model="org/model",
        data=[],
        usage=SimpleNamespace(prompt_tokens=6, completion_tokens=None, total_tokens=6),
    )
    route = SimpleNamespace(
        endpoint="http://upstream/v1/",
        api_key="provider-key",
        provider_label="cscs",
        upstream_model=lambda public: "org/model",
        resolved=None,
    )
    with (
        patch.object(embeddings, "resolve_route", new=AsyncMock(return_value=route)),
        patch.object(embeddings, "ensure_model_access", new=AsyncMock()),
        patch.object(
            embeddings, "llm_proxy_embeddings", new=AsyncMock(return_value=reply)
        ),
    ):
        resp = TestClient(app).post(
            "/v1/embeddings", json={"model": MODEL, "input": "x"}
        )
    assert resp.status_code == 200, resp.text
    assert [
        (c["model"], c["prompt_tokens"], c["completion_tokens"]) for c in recorded
    ] == [(MODEL, 6, 0)]
