"""X-Request-Timeout: how long a client is willing to wait for a reply.

A model that is busy can take a long time to start answering, and a long
reply takes a long time to finish. A client that would rather wait than
fail, such as an eval run, sends ``X-Request-Timeout: <seconds>``. The
value replaces our own limits on the upstream call
(backend.services.llm_service._upstream_timeout):

- not streamed: the time allowed for the whole reply,
- streamed: the time allowed between two chunks, so also the wait for the
  first one. A stream that keeps sending has no overall limit.

It is also passed on to OpenTela, which may have a limit of its own to
raise. Passthrough providers don't read it, so it is not sent to them.

The header is used when both of these hold; otherwise it is ignored and
the default limits apply:

- the caller's API key is allowed by REQUEST_TIMEOUT_API_KEYS: a
  comma-separated list allows those keys (the evals service's, say), an
  empty value (the default) none, and "*" every key,
- the value is a positive whole number of seconds.

A value above REQUEST_TIMEOUT_MAX_SECONDS is lowered to it.
"""

from backend.config import get_settings

HEADER = "X-Request-Timeout"
ALL_KEYS = "*"


def _allowed_keys() -> set[str]:
    return {
        k.strip()
        for k in get_settings().request_timeout_api_keys.split(",")
        if k.strip()
    }


def allowed_seconds(requested: str | None, token: str) -> int | None:
    """The time limit to apply for a request that carried ``requested`` as
    its X-Request-Timeout, or None to keep the defaults."""
    if not requested:
        return None
    allowed = _allowed_keys()
    if ALL_KEYS not in allowed and token not in allowed:
        return None
    try:
        seconds = int(requested.strip())
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return min(seconds, get_settings().request_timeout_max_seconds)


def upstream_headers(seconds: int | None, passthrough: bool) -> dict[str, str]:
    """The header to send upstream for a request allowed ``seconds``."""
    if seconds is None or passthrough:
        return {}
    return {HEADER: str(seconds)}
