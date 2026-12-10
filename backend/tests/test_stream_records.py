"""A streamed reply that was cut short must not look complete in our own
records: the Langfuse trace says it is incomplete, and why.

The client side of the same problem (closing chunk and error event) is
covered in test_request_timeout.py.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from backend.services import langfuse_service, usage_service
from backend.services.llm_service import response_generator

CHUNK = b'data: {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "par"}}]}'
FINISH = b'data: {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}'
DONE = b"data: [DONE]"
UPSTREAM_ERROR = b'data: {"error": {"message": "boom"}}'


def _ctx(level="metadata"):
    return {
        "email": "a@ethz.ch",
        "level": level,
        "is_default": True,
        "model": "SwissAI-Research/org/m",
        "app_title": "",
        "start_time": time.time(),
    }


async def _aiter(lines, exc=None):
    for line in lines:
        yield line
    if exc is not None:
        raise exc


@pytest.fixture
def recorded():
    """What response_generator hands to the Langfuse and usage recorders."""
    calls = {"trace": [], "usage": []}
    with (
        patch.object(
            langfuse_service,
            "record_stream_result",
            lambda ctx, **kw: calls["trace"].append(kw),
        ),
        patch.object(
            usage_service, "record_usage", lambda **kw: calls["usage"].append(kw)
        ),
    ):
        yield calls


def _run(lines, exc=None):
    async def run():
        return [
            c async for c in response_generator(_aiter(lines, exc), trace_ctx=_ctx())
        ]

    return asyncio.run(run())


@pytest.mark.parametrize(
    "lines, exc, reason",
    [
        ([CHUNK, FINISH, DONE], None, None),
        ([CHUNK, FINISH], None, None),  # every choice finished, no [DONE]
        ([CHUNK], None, "upstream_closed"),
        (
            [CHUNK],
            aiohttp.ClientPayloadError("payload not completed"),
            "upstream_broke: ClientPayloadError",
        ),
        ([CHUNK, UPSTREAM_ERROR], None, "upstream_error"),
        # An error event is not a finished answer, even with [DONE] after it.
        ([CHUNK, UPSTREAM_ERROR, DONE], None, "upstream_error"),
    ],
)
def test_trace_says_whether_and_why_the_reply_is_incomplete(
    recorded, lines, exc, reason
):
    _run(lines, exc)
    assert [c["incomplete"] for c in recorded["trace"]] == [reason]


def test_client_disconnect_is_recorded_as_incomplete(recorded):
    async def run():
        gen = response_generator(_aiter([CHUNK, CHUNK, DONE]), trace_ctx=_ctx())
        await gen.__anext__()
        await gen.aclose()  # what Starlette does when the client goes away

    asyncio.run(run())
    assert [c["incomplete"] for c in recorded["trace"]] == ["client_disconnected"]


def test_cut_stream_still_counts_as_a_request_with_zero_tokens(recorded):
    """Unchanged accounting policy: the counts come with the last chunk, so
    a stream cut before it is a request with zero tokens, not an estimate."""
    _run([CHUNK])
    assert [
        (c["prompt_tokens"], c["completion_tokens"]) for c in recorded["usage"]
    ] == [(0, 0)]


def _posted(incomplete):
    post = AsyncMock()

    async def run():
        with patch.object(langfuse_service, "_post_ingestion", post):
            langfuse_service.record_stream_result(
                _ctx(), output_text="par", incomplete=incomplete
            )
            await asyncio.sleep(0)

    asyncio.run(run())
    trace, generation = post.await_args.args[0]
    return trace["body"], generation["body"]


def test_incomplete_trace_is_marked_on_trace_and_generation():
    trace, generation = _posted("upstream_closed")
    assert trace["metadata"]["incomplete"] == "upstream_closed"
    assert generation["level"] == "WARNING"
    assert generation["statusMessage"] == "incomplete: upstream_closed"


def test_complete_trace_carries_no_marker():
    trace, generation = _posted(None)
    assert "incomplete" not in trace["metadata"]
    assert "level" not in generation and "statusMessage" not in generation
