import asyncio
import json
import logging
import aiohttp
from fastapi import HTTPException
from typing import Dict, Union
from backend.models.protocols import (
    ModelResponse,
    BackendHTTPError,
    LLMRequest,
    LLMCompletionsRequest,
)
from backend.config import get_settings
from backend.services.metrics_service import metrics_collector
import time

logger = logging.getLogger(__name__)

active_requests = 0


# finish_reason of a choice the upstream left unfinished. Not "stop" or
# "length": clients must not score a cut-off reply as a complete one.
CUT_FINISH_REASON = "error"


class _StreamEnding:
    """Notes how an upstream stream went, to end a cut one properly.

    An upstream can close a stream early without saying so: OpenTela ends a
    streamed request at its time limit (15 min, or X-Request-Timeout) with
    a normal close, no ``[DONE]`` and no ``finish_reason``. Some clients
    score whatever arrived as a complete reply. So when a stream ends, or
    breaks, before ``[DONE]`` with a choice still unfinished, the client
    gets a final chunk giving those choices ``finish_reason: "error"``,
    then an error event, and no ``[DONE]``.
    """

    def __init__(self, chunk_object=None, model=None):
        self.done = False
        self.failed = None
        self.upstream_error = False
        # What the route knows before any chunk arrives, so a stream cut
        # before its first chunk still ends in the route's own format.
        # Fields the upstream sends replace these.
        self.meta = {
            key: value
            for key, value in (("object", chunk_object), ("model", model))
            if value is not None
        }
        self.choices = {}  # index -> finish_reason (None while unfinished)
        self.client_gone = False

    def saw(self, data: dict) -> None:
        if data.get("error") or data.get("object") == "error":
            self.upstream_error = True
        for key in ("id", "object", "created", "model"):
            if data.get(key) is not None:
                self.meta[key] = data[key]
        for choice in data.get("choices") or []:
            index = choice.get("index", 0)
            reason = choice.get("finish_reason")
            if reason or index not in self.choices:
                self.choices[index] = reason

    @property
    def complete(self) -> bool:
        """The upstream finished the reply: [DONE], or every choice got a
        finish_reason."""
        unfinished = [i for i, reason in self.choices.items() if not reason]
        return self.done or bool(self.choices and not unfinished)

    def incomplete_reason(self):
        """Why the reply is incomplete, for our own records; None if it
        is complete. An upstream error event counts even when [DONE]
        followed it: the reply is not a finished answer."""
        if self.upstream_error:
            return "upstream_error"
        if self.complete:
            return None
        if self.client_gone:
            return "client_disconnected"
        if self.failed:
            return f"upstream_broke: {self.failed}"
        return "upstream_closed"

    def closing_events(self) -> list:
        unfinished = [i for i, reason in sorted(self.choices.items()) if not reason]
        if self.complete:
            return []
        events = []
        is_text = str(self.meta.get("object", "")).startswith("text_completion")
        choices = [
            {"index": i, "text": "", "finish_reason": CUT_FINISH_REASON}
            if is_text
            else {"index": i, "delta": {}, "finish_reason": CUT_FINISH_REASON}
            for i in (unfinished or [0])
        ]
        events.append(f"data: {json.dumps({**self.meta, 'choices': choices})}\n\n")
        if not self.upstream_error:
            reason = self.failed or "the upstream closed the stream"
            error = {
                "message": f"The response stream ended before the reply finished ({reason}).",
                "type": "upstream_error",
                "code": "stream_incomplete",
            }
            events.append(f"data: {json.dumps({'error': error})}\n\n")
        return events


async def response_generator(
    response,
    metrics_ctx=None,
    trace_ctx=None,
    model_override=None,
    chunk_object=None,
    public_model=None,
):
    """Relay an upstream SSE stream to the client.

    ``chunk_object`` (``"chat.completion.chunk"`` or ``"text_completion"``)
    and ``public_model`` describe the stream the route expects; they are
    only used to end a stream that was cut before the upstream said so.
    """
    accumulated_content = []
    has_started_content = False
    first_token_time = None
    token_count = 0
    last_usage = None

    start_time = None
    model = None
    node_id = None
    dnt_endpoint = None

    if metrics_ctx:
        start_time = metrics_ctx.get("start_time")
        model = metrics_ctx.get("model")
        node_id = metrics_ctx.get("node_id")
        dnt_endpoint = metrics_ctx.get("dnt_endpoint")

    ending = _StreamEnding(chunk_object=chunk_object, model=public_model)
    try:
        try:
            async for line in response:
                line = line.strip()
                if not line:
                    continue
                if not line.startswith(b"data: "):
                    continue
                data_str = line[6:].decode("utf-8")
                if data_str == "[DONE]":
                    ending.done = True
                    yield "data: [DONE]\n\n"
                    continue
                try:
                    data = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                # Passthrough models are namespaced on our side; the
                # upstream reports its own id, so restore the public
                # (prefixed) one the client actually requested.
                if model_override is not None and "model" in data:
                    data["model"] = model_override
                ending.saw(data)
                if "choices" in data and len(data["choices"]) > 0:
                    choice = data["choices"][0]
                    if "delta" in choice and "content" in choice["delta"]:
                        original_content = choice["delta"]["content"]
                        if original_content:
                            if (
                                not has_started_content
                                and original_content.strip() != ""
                            ):
                                if not first_token_time:
                                    first_token_time = time.time()
                                has_started_content = True
                            accumulated_content.append(original_content)

                    elif "text" in choice:
                        original_content = choice["text"]
                        if original_content:
                            if (
                                not has_started_content
                                and original_content.strip() != ""
                            ):
                                if not first_token_time:
                                    first_token_time = time.time()
                                has_started_content = True
                            accumulated_content.append(original_content)

                if data.get("usage", None) is not None:
                    last_usage = data["usage"]
                    if "completion_tokens" in data["usage"]:
                        token_count = data["usage"]["completion_tokens"]

                yield f"data: {json.dumps(data)}\n\n"
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            # The full text goes to our log only: an OS-level error can name
            # internal hosts and ports, so the client gets the class name.
            logger.warning(
                "upstream stream broke: model=%s node=%s endpoint=%s: %s: %s",
                model or model_override,
                node_id,
                dnt_endpoint,
                type(exc).__name__,
                exc,
            )
            ending.failed = type(exc).__name__
        for chunk in ending.closing_events():
            yield chunk
    except (GeneratorExit, asyncio.CancelledError):
        # The client went away; the reply it got is incomplete too.
        ending.client_gone = True
        raise
    finally:
        if trace_ctx:
            # Langfuse trace for the finished (or aborted) stream — reuses the
            # content/usage this generator already accumulates for metrics.
            # A cut reply is marked as such, so it is not read as a full one.
            from backend.services.langfuse_service import record_stream_result

            record_stream_result(
                trace_ctx,
                output_text="".join(accumulated_content),
                usage=last_usage,
                ttft_s=(first_token_time - trace_ctx["start_time"])
                if first_token_time
                else None,
                incomplete=ending.incomplete_reason(),
            )
            # Usage accounting, independent of tracing: every request is
            # counted. The token counts arrive with the last chunk, so a
            # stream cut before it counts as a request with zero tokens
            # (backend.services.usage_recording), never an estimate.
            from backend.services.usage_service import record_usage

            usage = last_usage or {}
            record_usage(
                owner_email=trace_ctx["email"],
                model=trace_ctx["model"],  # already the public, namespaced id
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", token_count),
            )
        if metrics_ctx and start_time and node_id:
            full_content = "".join(accumulated_content)
            end_time = time.time()
            latency = end_time - start_time
            ttft = (first_token_time - start_time) if first_token_time else latency

            if token_count == 0 and full_content:
                token_count = len(full_content) / 4.0

            throughput = token_count / latency if latency > 0 else 0

            metrics_collector.record(
                model=model,
                node_id=node_id,
                dnt_endpoint=dnt_endpoint,
                ttft=ttft,
                latency=latency,
                throughput=throughput,
                hardware=metrics_ctx.get("provider"),
            )

        global active_requests
        active_requests -= 1


async def response_generator_raw(response):
    """Raw SSE passthrough for the Responses API — no content parsing."""
    try:
        async for line in response:
            line = line.strip()
            if not line:
                continue
            yield line.decode("utf-8") + "\n"
    finally:
        global active_requests
        active_requests -= 1


async def response_passthrough(response):
    """Byte-for-byte stream passthrough. Unlike response_generator_raw it
    keeps the blank lines that delimit SSE events."""
    try:
        async for chunk in response:
            yield chunk
    finally:
        global active_requests
        active_requests -= 1


class StreamWrapper:
    def __init__(self, gen, headers=None):
        self.gen = gen
        self.headers = headers

    def __aiter__(self):
        return self.gen


class RawResponse:
    """Wrapper for raw (non-ModelResponse) JSON responses."""

    def __init__(self, data: dict, headers: dict = None):
        self.data = data
        self.headers = headers or {}


class BinaryResponse:
    """Wrapper for an upstream body passed through verbatim — the audio
    endpoints answer text/plain, SRT or VTT as well as JSON depending on
    ``response_format``, so the body can't be assumed to parse."""

    def __init__(self, body: bytes, media_type: str, headers: dict = None):
        self.body = body
        self.media_type = media_type
        self.headers = headers or {}


def _upstream_timeout(
    stream: bool, requested_seconds: int = None
) -> aiohttp.ClientTimeout:
    """Timeout for one upstream inference call.

    Must be passed explicitly: aiohttp's default is ``total=300``, and
    ``total`` spans the whole exchange including every streamed chunk, so
    the default quietly kills any generation past 5 minutes regardless of
    how healthy it is.

    Streaming gets ``sock_read`` and no total — chunks arrive continuously,
    so a gap means the upstream died while elapsed time means only that the
    answer is long. Non-streaming can't use that signal: nothing comes back
    until the completion is finished, so one long silence is the expected
    shape and an overall cap is all that's left.

    ``requested_seconds`` is what the client asked for with
    X-Request-Timeout (backend.services.request_timeout). It replaces the
    default of either limit: a busy model can stay silent for a long time
    before its first chunk, and the client has said how long it will wait.
    """
    settings = get_settings()
    if stream:
        return aiohttp.ClientTimeout(
            total=None,
            sock_connect=30,
            sock_read=requested_seconds or settings.upstream_stream_stall_seconds,
        )
    return aiohttp.ClientTimeout(
        total=requested_seconds or settings.upstream_timeout_seconds,
        sock_connect=30,
    )


async def _execute_http_request(
    session: aiohttp.ClientSession,
    url: str,
    headers: Dict,
    payload: Dict,
    stream: bool,
    raw_response: bool = False,
    form: aiohttp.FormData = None,
) -> Union[ModelResponse, StreamWrapper, RawResponse, BinaryResponse]:
    if form is not None:
        req_cm = session.post(url, data=form, headers=headers)
    else:
        req_cm = session.post(url, json=payload, headers=headers)
    try:
        resp = await req_cm.__aenter__()
    except Exception as e:
        await session.close()
        raise e

    if resp.status >= 400:
        try:
            text = await resp.text()
        except Exception:
            text = str(resp.status)
        await req_cm.__aexit__(None, None, None)
        await session.close()
        raise BackendHTTPError(status_code=resp.status, body=text)

    response_headers = dict(resp.headers)
    if stream:

        async def wrapped_content():
            try:
                async for chunk in resp.content:
                    yield chunk
            finally:
                await req_cm.__aexit__(None, None, None)
                await session.close()

        return StreamWrapper(wrapped_content(), headers=response_headers)
    elif form is not None:
        try:
            body = await resp.read()
        finally:
            await req_cm.__aexit__(None, None, None)
            await session.close()
        media_type = resp.headers.get("Content-Type", "application/json")
        return BinaryResponse(body, media_type, headers=response_headers)
    else:
        try:
            data = await resp.json()
        finally:
            await req_cm.__aexit__(None, None, None)
            await session.close()

        if raw_response:
            return RawResponse(data=data, headers=response_headers)

        model_response = ModelResponse(**data)
        model_response.headers = response_headers
        return model_response


async def _shared_proxy_handler(
    endpoint: str,
    api_key: str,
    payload: Dict,
    headers_extra: Dict,
    stream: bool,
    full_url: str,
    model: str,
    raw_response: bool = False,
    provider_label: str = None,
    form: aiohttp.FormData = None,
    timeout_seconds: int = None,
) -> Union[ModelResponse, StreamWrapper, RawResponse, BinaryResponse]:
    """``form`` sends a multipart body instead of the JSON ``payload`` and
    returns the upstream body untouched as a BinaryResponse (or a raw
    stream). ``timeout_seconds`` is the caller's X-Request-Timeout, if it
    was allowed one (see _upstream_timeout)."""
    global active_requests
    active_requests += 1
    start_time = time.time()

    headers = {"Authorization": f"Bearer {api_key}"}
    if form is None:
        # aiohttp sets the multipart Content-Type, boundary included.
        headers["Content-Type"] = "application/json"
    headers.update(headers_extra)

    session = aiohttp.ClientSession(timeout=_upstream_timeout(stream, timeout_seconds))
    try:
        resp = await _execute_http_request(
            session=session,
            url=full_url,
            headers=headers,
            payload=payload,
            stream=stream,
            raw_response=raw_response,
            form=form,
        )
        node_id = (
            resp.headers.get("X-Computing-Node", "unknown")
            if hasattr(resp, "headers")
            else "unknown"
        )
        dnt_endpoint = endpoint.split("/service")[0] + "/dnt/table"
        if stream and isinstance(resp, StreamWrapper):
            resp.metrics_ctx = {
                "start_time": start_time,
                "model": model,
                "node_id": node_id,
                "dnt_endpoint": dnt_endpoint,
                # Passthrough upstreams (CSCS L1, RCP) expose no node info;
                # their display label becomes the "served on" dimension.
                "provider": provider_label,
            }

        else:
            end_time = time.time()
            latency = end_time - start_time

            token_count = 0
            if isinstance(resp, ModelResponse) and resp.usage:
                token_count = resp.usage.completion_tokens
            elif isinstance(resp, RawResponse) and resp.data.get("usage"):
                token_count = resp.data["usage"].get("completion_tokens", 0)

            throughput = token_count / latency if latency > 0 else 0

            metrics_collector.record(
                model=model,
                node_id=node_id,
                dnt_endpoint=dnt_endpoint,
                ttft=latency,
                latency=latency,
                throughput=throughput,
                hardware=provider_label,
            )
            active_requests -= 1

        return resp

    except BackendHTTPError as e:
        e.model = model
        e.provider = provider_label
        active_requests -= 1
        if not session.closed:
            await session.close()
        raise
    except asyncio.TimeoutError as exc:
        # One of the limits of _upstream_timeout ran out before the reply
        # (or, streamed, before its first chunk). Left unhandled it reached
        # the client as an opaque 500; it is the upstream that was too slow,
        # so say that with a 504.
        active_requests -= 1
        if not session.closed:
            await session.close()
        waited = time.time() - start_time
        logger.warning(
            "upstream timed out: model=%s provider=%s stream=%s after %.0fs: %s",
            model,
            provider_label,
            stream,
            waited,
            type(exc).__name__,
        )
        detail = f"The model did not reply within {waited:.0f} s"
        if model:
            detail += f" (model {model})"
        detail += "."
        if not stream:
            detail += ' For a long reply, stream the request ("stream": true).'
        raise HTTPException(status_code=504, detail=detail) from None
    except Exception:
        active_requests -= 1
        if not session.closed:
            await session.close()
        raise


async def llm_proxy(
    endpoint,
    api_key,
    request: LLMRequest,
    provider_label: str = None,
    headers_extra: Dict = None,
    timeout_seconds: int = None,
) -> ModelResponse:
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=request.to_payload(),
        headers_extra=headers_extra or {},
        stream=request.stream,
        full_url=endpoint.rstrip("/") + "/chat/completions",
        model=request.model,
        provider_label=provider_label,
        timeout_seconds=timeout_seconds,
    )


async def llm_proxy_completions(
    endpoint,
    api_key,
    request: LLMCompletionsRequest,
    provider_label: str = None,
    headers_extra: Dict = None,
    timeout_seconds: int = None,
) -> ModelResponse:
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=request.to_payload(),
        headers_extra=headers_extra or {},
        stream=request.stream,
        full_url=endpoint.rstrip("/") + "/completions",
        model=request.model,
        provider_label=provider_label,
        timeout_seconds=timeout_seconds,
    )


async def llm_proxy_embeddings(
    endpoint, api_key, provider_label: str = None, **kwargs
) -> ModelResponse:
    embedding_params = {
        "model": kwargs.get("model"),
        "input": kwargs.get("input", []),
        "encoding_format": kwargs.get("encoding_format", "float"),
    }
    if kwargs.get("dimensions") is not None:
        embedding_params["dimensions"] = kwargs.get("dimensions")
    if kwargs.get("user") is not None:
        embedding_params["user"] = kwargs.get("user")

    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=embedding_params,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/embeddings",
        model=kwargs.get("model"),
        provider_label=provider_label,
    )


async def llm_proxy_responses(
    endpoint,
    api_key,
    payload: dict,
    stream: bool,
    model: str,
    provider_label: str = None,
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=stream,
        full_url=endpoint.rstrip("/") + "/responses",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_rerank(
    endpoint, api_key, payload: dict, model: str, provider_label: str = None
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/rerank",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_score(
    endpoint, api_key, payload: dict, model: str, provider_label: str = None
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/score",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_classify(
    endpoint, api_key, payload: dict, model: str, provider_label: str = None
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/classify",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_tokenize(
    endpoint, api_key, payload: dict, model: str, provider_label: str = None
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/tokenize",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_detokenize(
    endpoint, api_key, payload: dict, model: str, provider_label: str = None
):
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=payload,
        headers_extra={},
        stream=False,
        full_url=endpoint.rstrip("/") + "/detokenize",
        model=model,
        raw_response=True,
        provider_label=provider_label,
    )


async def llm_proxy_audio(
    endpoint,
    api_key,
    operation: str,
    form: aiohttp.FormData,
    stream: bool,
    model: str,
    provider_label: str = None,
):
    """``operation`` is ``transcriptions`` or ``translations``; the body is
    the caller's multipart form, re-encoded with the upstream model id."""
    return await _shared_proxy_handler(
        endpoint=endpoint,
        api_key=api_key,
        payload=None,
        headers_extra={},
        stream=stream,
        full_url=endpoint.rstrip("/") + "/audio/" + operation,
        model=model,
        provider_label=provider_label,
        form=form,
    )
