"""X-Request-Timeout: a longer time limit for a streamed request.

OpenTela ends a streamed request after 15 minutes. Evals with long replies
need more, so a client may send ``X-Request-Timeout: <seconds>``. It is
forwarded to OpenTela only when all of these hold; otherwise it is dropped
and OpenTela's defaults apply:

- the caller's API key is listed in REQUEST_TIMEOUT_API_KEYS,
- the request is streamed (non-streamed requests keep the 10 min limit),
- it goes to OpenTela, not a passthrough provider,
- the value is a positive whole number of seconds.

A value above REQUEST_TIMEOUT_MAX_SECONDS is lowered to it.
"""

from backend.config import get_settings

HEADER = "X-Request-Timeout"


def _allowed_keys() -> set[str]:
    return {
        k.strip()
        for k in get_settings().request_timeout_api_keys.split(",")
        if k.strip()
    }


def upstream_headers(
    requested: str | None, token: str, stream: bool, passthrough: bool
) -> dict[str, str]:
    """The header to send upstream for a request that carried ``requested``
    as its X-Request-Timeout, or nothing."""
    if not requested or not stream or passthrough:
        return {}
    if token not in _allowed_keys():
        return {}
    try:
        seconds = int(requested.strip())
    except ValueError:
        return {}
    if seconds <= 0:
        return {}
    seconds = min(seconds, get_settings().request_timeout_max_seconds)
    return {HEADER: str(seconds)}
