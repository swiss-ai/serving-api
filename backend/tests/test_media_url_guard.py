"""Media must be sent inline on every JSON inference route."""

import asyncio

import pytest
from fastapi import HTTPException

from backend.config import get_settings
from backend.middleware.body import json_body
from backend.services.media_url_guard import find_remote_media_url

INLINE = "data:image/png;base64,iVBORw0KGgo="
REMOTE = "https://media.example.org/picture.png"


def _chat(part):
    return {"model": "m", "messages": [{"role": "user", "content": [part]}]}


@pytest.mark.parametrize(
    "body, field",
    [
        # The four URL-fetching part types of vLLM, object and string forms.
        (_chat({"type": "image_url", "image_url": {"url": REMOTE}}), "image_url"),
        (_chat({"type": "image_url", "image_url": REMOTE}), "image_url"),
        (_chat({"type": "audio_url", "audio_url": {"url": REMOTE}}), "audio_url"),
        (_chat({"type": "video_url", "video_url": {"url": REMOTE}}), "video_url"),
        (_chat({"type": "input_image", "image_url": REMOTE}), "image_url"),
        # No "type": vLLM infers the part type from the key.
        (_chat({"image_url": {"url": REMOTE}}), "image_url"),
        # Responses API: content under "input", and a file by URL.
        (
            {
                "model": "m",
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": REMOTE}],
                    }
                ],
            },
            "image_url",
        ),
        (
            {
                "model": "m",
                "input": [
                    {
                        "role": "user",
                        "content": [{"type": "input_file", "file_url": REMOTE}],
                    }
                ],
            },
            "file_url",
        ),
        # Multimodal documents on the scoring routes.
        (
            {
                "model": "m",
                "query": "q",
                "documents": [
                    {"content": [{"type": "image_url", "image_url": {"url": REMOTE}}]}
                ],
            },
            "image_url",
        ),
        # A part type no current server knows is still caught by its shape.
        (
            _chat({"type": "pointcloud_url", "pointcloud_url": {"url": REMOTE}}),
            "pointcloud_url",
        ),
        # Anything that is not inline is refused, not only http(s).
        (
            _chat({"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}),
            "image_url",
        ),
        (
            _chat({"type": "image_url", "image_url": {"url": "//host/x.png"}}),
            "image_url",
        ),
        (
            _chat({"type": "image_url", "image_url": {"url": " HTTPS://h/x.png"}}),
            "image_url",
        ),
        # Key spelling is the caller's; servers are not all case-strict.
        (_chat({"type": "image_url", "Image_URL": {"url": REMOTE}}), "Image_URL"),
    ],
)
def test_remote_media_url_is_found(body, field):
    assert find_remote_media_url(body) == field


@pytest.mark.parametrize(
    "body",
    [
        {"model": "m", "messages": [{"role": "user", "content": "hello"}]},
        _chat({"type": "text", "text": "see https://example.org/picture.png"}),
        _chat({"type": "image_url", "image_url": {"url": INLINE}}),
        _chat({"type": "image_url", "image_url": INLINE}),
        _chat(
            {"type": "image_url", "image_url": {"url": "  DATA:image/png;base64,AAAA"}}
        ),
        _chat(
            {"type": "input_audio", "input_audio": {"data": "AAAA", "format": "wav"}}
        ),
        _chat({"type": "image_url", "image_url": {"url": ""}}),
        _chat({"type": "image_url", "image_url": None}),
        {"model": "m", "input": ["https://example.org is a URL in plain text"]},
        # A tool that takes an image_url parameter is a schema, not content.
        {
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "fetch",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "image_url": {"type": "string", "default": REMOTE}
                            },
                        },
                    },
                }
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"schema": {"properties": {"source_url": "x"}}},
            },
        },
        # Tool-call arguments are an opaque JSON string, never fetched.
        {
            "model": "m",
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "1",
                            "type": "function",
                            "function": {
                                "name": "fetch",
                                "arguments": '{"image_url": "http://x/y.png"}',
                            },
                        }
                    ],
                }
            ],
        },
    ],
)
def test_inline_and_text_requests_pass(body):
    assert find_remote_media_url(body) is None


def test_url_is_never_echoed():
    """The field name comes back, the URL does not."""
    found = find_remote_media_url(_chat({"type": "image_url", "image_url": REMOTE}))
    assert found == "image_url"
    assert "media.example.org" not in found


def test_deep_nesting_does_not_raise():
    body = node = {}
    for _ in range(5000):
        node["a"] = {}
        node = node["a"]
    node["image_url"] = REMOTE
    assert find_remote_media_url(body) is None  # beyond the depth limit; no crash


class _FakeRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def test_json_body_rejects_remote_media_url_with_400():
    req = _FakeRequest(_chat({"type": "image_url", "image_url": {"url": REMOTE}}))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(json_body(req))
    assert exc.value.status_code == 400
    assert "image_url" in exc.value.detail
    assert "data:" in exc.value.detail
    assert "media.example.org" not in exc.value.detail


def test_json_body_passes_inline_media():
    body = _chat({"type": "image_url", "image_url": {"url": INLINE}})
    assert asyncio.run(json_body(_FakeRequest(body))) == body


def test_remote_media_urls_are_blocked_by_default():
    assert get_settings().remote_media_urls_allowed is False


def test_setting_allows_remote_media_urls(monkeypatch):
    monkeypatch.setenv("REMOTE_MEDIA_URLS_ALLOWED", "true")
    get_settings.cache_clear()
    try:
        body = _chat({"type": "image_url", "image_url": {"url": REMOTE}})
        assert asyncio.run(json_body(_FakeRequest(body))) == body
    finally:
        monkeypatch.delenv("REMOTE_MEDIA_URLS_ALLOWED")
        get_settings.cache_clear()


JSON_INFERENCE_ROUTES = [
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/responses",
    "/v1/embeddings",
    "/v1/rerank",
    "/v1/score",
    "/v1/classify",
    "/v1/tokenize",
    "/v1/detokenize",
]


_ROUTER_MODULES = (
    "completions",
    "responses",
    "embeddings",
    "rerank",
    "classify",
    "tokenization",
)


def _routers():
    import importlib

    return [
        importlib.import_module(f"backend.routers.{name}").router
        for name in _ROUTER_MODULES
    ]


def _all_routes_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.middleware.auth import require_auth

    app = FastAPI()
    for router in _routers():
        app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: "test-token"
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("path", JSON_INFERENCE_ROUTES)
def test_every_json_inference_route_refuses_remote_media(path):
    """The rule lives in the shared body parser; each route is checked."""
    client = _all_routes_client()
    body = _chat({"type": "image_url", "image_url": {"url": REMOTE}})
    body["model"] = "SwissAI-Research/org/model"
    resp = client.post(path, json=body)
    assert resp.status_code == 400, resp.text
    assert "Remote URLs are not accepted" in resp.json()["detail"]


def test_route_list_is_complete():
    """A JSON inference route added later must be added to the list above."""
    posts = {
        route.path
        for router in _routers()
        for route in router.routes
        if "POST" in (getattr(route, "methods", None) or set())
    }
    assert posts == set(JSON_INFERENCE_ROUTES)
