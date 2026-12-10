import asyncio
import json
from unittest.mock import patch

import aiohttp
import pytest

from backend.config import get_settings

from backend.services import request_timeout
from backend.services.llm_service import _upstream_timeout, response_generator
from backend.services.request_timeout import (
    allowed_seconds,
    upstream_headers,
)


def _settings(keys: str = "eval-key, other-eval-key", maximum: int = 3600):
    class _S:
        request_timeout_api_keys = keys
        request_timeout_max_seconds = maximum

    return patch.object(request_timeout, "get_settings", return_value=_S())


def test_listed_key_gets_the_time_it_asked_for():
    with _settings():
        assert allowed_seconds("1800", "eval-key") == 1800
        assert allowed_seconds(" 1800 ", "other-eval-key") == 1800


def test_value_above_the_maximum_is_lowered_to_it():
    with _settings(maximum=3600):
        assert allowed_seconds("86400", "eval-key") == 3600


def test_key_not_listed_keeps_the_defaults():
    with _settings():
        assert allowed_seconds("1800", "someone-else") is None


@pytest.mark.parametrize("requested", [None, "", "abc", "1.5", "0", "-60"])
def test_missing_or_invalid_value_keeps_the_defaults(requested):
    with _settings():
        assert allowed_seconds(requested, "eval-key") is None


def test_no_listed_keys_means_nobody_may_use_it():
    with _settings(keys=""):
        assert allowed_seconds("1800", "eval-key") is None


def test_star_allows_every_key():
    with _settings(keys="*"):
        assert allowed_seconds("1800", "any-key") == 1800
        # The maximum still applies.
        assert allowed_seconds("7200", "any-key") == 3600


def test_by_default_no_key_may_use_it_and_a_non_streamed_reply_gets_5_min():
    """Only keys the platform lists, such as the evals service's, may ask
    for more than the defaults."""
    from backend.config import Settings

    assert Settings.model_fields["request_timeout_api_keys"].default == ""
    assert Settings.model_fields["request_timeout_max_seconds"].default == 86400
    assert Settings.model_fields["upstream_timeout_seconds"].default == 300


def test_header_goes_to_opentela_but_not_to_a_passthrough_provider():
    assert upstream_headers(1800, passthrough=False) == {"X-Request-Timeout": "1800"}
    assert upstream_headers(1800, passthrough=True) == {}
    assert upstream_headers(None, passthrough=False) == {}


# --- our own limits on the upstream call ------------------------------------


def test_without_the_header_the_default_limits_apply():
    settings = get_settings()
    stream = _upstream_timeout(stream=True)
    assert stream.total is None
    assert stream.sock_read == settings.upstream_stream_stall_seconds
    assert _upstream_timeout(stream=False).total == settings.upstream_timeout_seconds


def test_streamed_request_may_stay_silent_for_the_time_asked_for():
    """A busy model sends nothing until it starts the reply: the stall
    limit must not cut a request the client is willing to wait for."""
    timeout = _upstream_timeout(stream=True, requested_seconds=7200)
    assert timeout.sock_read == 7200
    assert timeout.total is None


def test_non_streamed_request_gets_the_time_asked_for():
    assert _upstream_timeout(stream=False, requested_seconds=7200).total == 7200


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
