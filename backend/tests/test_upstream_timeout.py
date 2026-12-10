from unittest.mock import patch

from backend.services import llm_service
from backend.services.llm_service import _upstream_timeout


def _settings(total: int, stall: int):
    class _S:
        upstream_timeout_seconds = total
        upstream_stream_stall_seconds = stall

    return patch.object(llm_service, "get_settings", return_value=_S())


def test_streaming_has_no_total_cap():
    """A long generation is not a failure. aiohttp's ``total`` spans every
    streamed chunk, so any total at all caps output length — bound the gap
    between chunks instead."""
    with _settings(3600, 300):
        timeout = _upstream_timeout(stream=True)
    assert timeout.total is None
    assert timeout.sock_read == 300


def test_non_streaming_caps_total():
    """Nothing arrives until the completion is done, so there is no chunk gap
    to measure and an overall cap is the only available bound."""
    with _settings(3600, 300):
        timeout = _upstream_timeout(stream=False)
    assert timeout.total == 3600
    assert timeout.sock_read is None


def test_never_inherits_the_aiohttp_default():
    """Regression guard for the bug this replaced: a bare ClientSession()
    inherits total=300 and silently truncates every generation past five
    minutes, streaming included."""
    with _settings(3600, 300):
        assert _upstream_timeout(stream=True).total != 300
        assert _upstream_timeout(stream=False).total != 300


def test_connect_stays_bounded():
    """An unreachable upstream must fail fast even though the response
    itself is allowed to take a long time."""
    with _settings(3600, 300):
        assert _upstream_timeout(stream=True).sock_connect == 30
        assert _upstream_timeout(stream=False).sock_connect == 30


def _proxy_that_times_out(stream: bool):
    import asyncio

    from backend.services.llm_service import _shared_proxy_handler

    async def _never_answers(**_kwargs):
        raise asyncio.TimeoutError

    async def _call():
        with patch.object(llm_service, "_execute_http_request", _never_answers):
            return await _shared_proxy_handler(
                endpoint="http://upstream.invalid/v1",
                api_key="k",
                payload={},
                headers_extra={},
                stream=stream,
                full_url="http://upstream.invalid/v1/chat/completions",
                model="ns/org/model",
            )

    return asyncio.run(_call())


def test_timeout_is_a_504_not_a_500():
    """A reply that does not arrive in time is the upstream's failure: the
    client gets 504 and is told to stream, not an "Internal server error"."""
    import pytest
    from fastapi import HTTPException

    before = llm_service.active_requests
    with _settings(1, 1), pytest.raises(HTTPException) as exc:
        _proxy_that_times_out(stream=False)
    assert exc.value.status_code == 504
    assert "ns/org/model" in exc.value.detail
    assert '"stream": true' in exc.value.detail
    assert llm_service.active_requests == before


def test_streamed_timeout_does_not_suggest_streaming():
    import pytest
    from fastapi import HTTPException

    with _settings(1, 1), pytest.raises(HTTPException) as exc:
        _proxy_that_times_out(stream=True)
    assert exc.value.status_code == 504
    assert "stream" not in exc.value.detail
