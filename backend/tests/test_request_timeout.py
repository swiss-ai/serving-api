import asyncio
import json
from unittest.mock import patch

import aiohttp
import pytest

from backend.services import request_timeout
from backend.services.llm_service import response_generator
from backend.services.request_timeout import ALL_KEYS, upstream_headers


def _settings(keys: str = "eval-key, other-eval-key", maximum: int = 3600):
    class _S:
        request_timeout_api_keys = keys
        request_timeout_max_seconds = maximum

    return patch.object(request_timeout, "get_settings", return_value=_S())


def _headers(requested, token="eval-key", stream=True, passthrough=False):
    return upstream_headers(requested, token, stream=stream, passthrough=passthrough)


def test_listed_key_streamed_request_forwards_the_header():
    with _settings():
        assert _headers("1800") == {"X-Request-Timeout": "1800"}
        assert _headers(" 1800 ", token="other-eval-key") == {
            "X-Request-Timeout": "1800"
        }


def test_value_above_the_maximum_is_lowered_to_it():
    with _settings(maximum=3600):
        assert _headers("86400") == {"X-Request-Timeout": "3600"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"token": "someone-else"},  # key not listed
        {"stream": False},  # non-streamed keeps the 10 min limit
        {"passthrough": True},  # external providers don't read it
    ],
)
def test_header_dropped_unless_all_conditions_hold(kwargs):
    with _settings():
        assert _headers("1800", **kwargs) == {}


@pytest.mark.parametrize("requested", [None, "", "abc", "1.5", "0", "-60"])
def test_header_dropped_for_missing_or_invalid_values(requested):
    with _settings():
        assert _headers(requested) == {}


def test_no_listed_keys_means_nobody_may_use_it():
    with _settings(keys=""):
        assert _headers("1800") == {}


def test_star_allows_every_key():
    with _settings(keys="*"):
        assert _headers("1800", token="any-key") == {"X-Request-Timeout": "1800"}
        # The other rules still apply.
        assert _headers("1800", token="any-key", stream=False) == {}
        assert _headers("1800", token="any-key", passthrough=True) == {}
        assert _headers("7200", token="any-key") == {"X-Request-Timeout": "3600"}


def test_every_key_is_allowed_by_default():
    from backend.config import Settings

    assert Settings.model_fields["request_timeout_api_keys"].default == ALL_KEYS


# --- a stream the upstream cut short ---------------------------------------


async def _aiter(lines, exc=None):
    for line in lines:
        yield line
    if exc is not None:
        raise exc


def _events(lines, exc=None, **kwargs):
    async def run():
        return [
            chunk async for chunk in response_generator(_aiter(lines, exc), **kwargs)
        ]

    return [
        chunk[len("data: ") :].strip() for chunk in asyncio.run(run()) if chunk.strip()
    ]


def test_finished_stream_is_left_alone():
    events = _events(
        [
            b'data: {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "hi"}}]}',
            b'data: {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}',
            b"data: [DONE]",
        ]
    )
    assert events[-1] == "[DONE]"
    assert len(events) == 3


def test_closed_without_done_gets_finish_reason_then_error():
    """OpenTela ends a stream at its time limit with a clean close: no
    [DONE], no finish_reason. The client must learn the reply is cut."""
    events = _events(
        [
            b'data: {"id": "c1", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {"content": "partial"}}]}',
        ]
    )
    assert "[DONE]" not in events
    finish = json.loads(events[-2])
    assert finish["id"] == "c1" and finish["model"] == "m"
    assert finish["choices"] == [{"index": 0, "delta": {}, "finish_reason": "error"}]
    error = json.loads(events[-1])["error"]
    assert error["code"] == "stream_incomplete"
    assert "ended before the reply finished" in error["message"]


def test_completions_stream_cut_uses_text_choices():
    events = _events(
        [
            b'data: {"id": "t1", "object": "text_completion", "choices": [{"index": 0, "text": "par"}, {"index": 1, "text": "x", "finish_reason": "length"}]}',
        ]
    )
    finish = json.loads(events[-2])
    # only the unfinished choice is closed
    assert finish["choices"] == [{"index": 0, "text": "", "finish_reason": "error"}]


def test_completions_stream_cut_before_any_chunk_keeps_the_route_format():
    """Nothing arrived to guess the format from: the route's own format and
    model are used, not a chat-style chunk without object or model."""
    events = _events(
        [],
        exc=aiohttp.ClientPayloadError("Response payload is not completed"),
        chunk_object="text_completion",
        public_model="RCP-AIaaS/org/model",
    )
    assert json.loads(events[-2]) == {
        "object": "text_completion",
        "model": "RCP-AIaaS/org/model",
        "choices": [{"index": 0, "text": "", "finish_reason": "error"}],
    }
    assert json.loads(events[-1])["error"]["code"] == "stream_incomplete"


def test_chat_stream_cut_before_any_chunk_names_the_model():
    events = _events(
        [], chunk_object="chat.completion.chunk", public_model="alice/org/m"
    )
    finish = json.loads(events[-2])
    assert finish["object"] == "chat.completion.chunk"
    assert finish["model"] == "alice/org/m"
    assert finish["choices"] == [{"index": 0, "delta": {}, "finish_reason": "error"}]


def test_upstream_fields_replace_the_route_defaults():
    events = _events(
        [
            b'data: {"id": "c1", "object": "chat.completion.chunk", "model": "served", "choices": [{"index": 0, "delta": {"content": "par"}}]}',
        ],
        chunk_object="chat.completion.chunk",
        public_model="requested",
    )
    finish = json.loads(events[-2])
    assert finish["id"] == "c1" and finish["model"] == "served"


def test_broken_stream_is_reported_too(caplog):
    """A stall (sock_read) or a broken connection used to abort the response
    without a word; now the client gets the same ending. The exception's
    text, which can carry internal detail, is logged but not sent."""
    with caplog.at_level("WARNING", logger="backend.services.llm_service"):
        events = _events(
            [b'data: {"choices": [{"index": 0, "delta": {"content": "par"}}]}'],
            exc=aiohttp.ClientOSError(111, "Connect call failed ('10.0.0.7', 8000)"),
        )
    error = json.loads(events[-1])["error"]
    assert "ClientOSError" in error["message"]
    assert "10.0.0.7" not in error["message"]
    assert json.loads(events[-2])["choices"][0]["finish_reason"] == "error"
    assert "upstream stream broke" in caplog.text
    assert "10.0.0.7" in caplog.text


def test_upstream_error_event_is_not_doubled():
    events = _events(
        [
            b'data: {"choices": [{"index": 0, "delta": {"content": "par"}}]}',
            b'data: {"error": {"message": "boom"}}',
        ]
    )
    assert json.loads(events[-1])["choices"][0]["finish_reason"] == "error"
    assert (
        sum("error" in json.loads(e) and "choices" not in json.loads(e) for e in events)
        == 1
    )


def test_upstream_error_followed_by_done_is_passed_through_as_is():
    """vLLM sends [DONE] after its own error event: the upstream ended the
    stream itself, so nothing is added and the client fails on its error."""
    events = _events(
        [
            b'data: {"choices": [{"index": 0, "delta": {"content": "par"}}]}',
            b'data: {"error": {"message": "boom"}}',
            b"data: [DONE]",
        ]
    )
    assert json.loads(events[-2]) == {"error": {"message": "boom"}}
    assert events[-1] == "[DONE]"
    assert len(events) == 3


def test_all_choices_finished_but_no_done_is_left_alone():
    events = _events(
        [
            b'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}',
        ]
    )
    assert len(events) == 1
