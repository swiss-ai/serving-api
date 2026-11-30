"""Count a finished request against its owner, whatever route it came in on.

``usage_service.record_usage`` is the store; this module is the part every
router shares: finding the token counts in an upstream reply and resolving
the API key to its owner.

Upstreams do not agree on where the counts live:

- chat and text completions: ``usage.prompt_tokens`` / ``completion_tokens``
- the Responses API: ``usage.input_tokens`` / ``output_tokens``
- embeddings, score, classify: ``usage.prompt_tokens`` and ``total_tokens``,
  no completion side
- rerank (Cohere/Jina shape): ``meta.tokens.input_tokens``, or only
  ``usage.total_tokens``
- audio: ``usage.input_tokens`` / ``output_tokens`` when the reply is JSON

A request whose reply carries no counts at all (an audio transcript returned
as plain text, say) is still a request: it is counted with zero tokens, so
the per-user request totals are right even where token totals cannot be.
"""

import json
import logging
from typing import Any, AsyncIterator, Optional

from backend.services.monitoring_service import resolve_owner_email
from backend.services.usage_service import record_usage

logger = logging.getLogger(__name__)

# Streamed Responses events that end a response and carry its final usage.
_FINAL_RESPONSE_EVENTS = (
    "response.completed",
    "response.incomplete",
    "response.failed",
)


def _get(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _count(value: Any) -> Optional[int]:
    """A token count, or None when the field is absent or not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(int(value), 0)


def extract_token_usage(reply: Any) -> Optional[tuple[int, int]]:
    """(prompt_tokens, completion_tokens) from an upstream reply, or None when
    it reports no token counts. Accepts a parsed JSON body, a response wrapper
    with ``.data`` or ``.usage``, or a model object with attributes."""
    if reply is None:
        return None
    data = _get(reply, "data")
    body = data if isinstance(data, dict) and not _get(reply, "usage") else reply

    usage = _get(body, "usage")
    if usage is None:
        usage = _get(_get(body, "meta"), "tokens")
    if usage is None:
        return None

    prompt = _count(_get(usage, "prompt_tokens"))
    if prompt is None:
        prompt = _count(_get(usage, "input_tokens"))
    completion = _count(_get(usage, "completion_tokens"))
    if completion is None:
        completion = _count(_get(usage, "output_tokens"))
    if prompt is None and completion is None:
        # Only a total: an input-only endpoint, so all of it is prompt.
        prompt = _count(_get(usage, "total_tokens"))
        if prompt is None:
            return None
    return prompt or 0, completion or 0


def record_response_usage(
    engine, token: str, public_model: str, reply: Any, *, count_without_usage=True
) -> None:
    """Count one request for the owner of ``token``. Never raises: accounting
    must not break serving.

    ``count_without_usage=False`` keeps the request uncounted when the reply
    has no token counts, which is what the chat routes have always done.
    """
    try:
        usage = extract_token_usage(reply)
        if usage is None and not count_without_usage:
            return
        email = resolve_owner_email(engine, token)
        if not email:
            return
        prompt, completion = usage or (0, 0)
        record_usage(
            owner_email=email,
            model=public_model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            engine=engine,
        )
    except Exception:
        logger.exception("usage accounting failed")


def _final_usage_in_sse_line(line: str) -> Optional[dict]:
    """The final ``response`` object of a streamed Responses event line, when
    the line is one of the events that end a response."""
    if not line.startswith("data:") or '"usage"' not in line:
        return None
    if not any(event in line for event in _FINAL_RESPONSE_EVENTS):
        return None
    try:
        event = json.loads(line[len("data:") :])
    except ValueError:
        return None
    if not isinstance(event, dict) or event.get("type") not in _FINAL_RESPONSE_EVENTS:
        return None
    response = event.get("response")
    return response if isinstance(response, dict) else None


async def record_streamed_response_usage(
    lines: AsyncIterator[str], engine, token: str, public_model: str
) -> AsyncIterator[str]:
    """Pass a streamed Responses reply through unchanged and count it once it
    ends. The token counts arrive in the closing event; a stream that is cut
    short before then is counted as a request with zero tokens."""
    final = None
    try:
        async for line in lines:
            found = _final_usage_in_sse_line(line)
            if found is not None:
                final = found
            yield line
    finally:
        record_response_usage(engine, token, public_model, final)
