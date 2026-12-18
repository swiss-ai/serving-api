"""Where an inference request goes: the OpenTela network or a passthrough
provider (CSCS L1, EPFL RCP, ...).

Every inference router — chat, completions, responses, embeddings and the
pooling family (rerank, score, classify, tokenize, detokenize) — resolves
the requested model id through ``resolve_route`` so the namespace rules,
the provider key swap, the upstream id rewrite and the passthrough-only
rate limit apply the same way on every endpoint. Until this module
existed only chat/completions/responses consulted the registry: a
prefixed id such as ``RCP-AIaaS/Qwen/Qwen3-Embedding-8B`` went verbatim
to OpenTela from ``/v1/embeddings``, which has no service by that name and
answered 503 "No provider found for the requested service".

A passthrough provider gets the path the client called: ``/v1/rerank``
on this API is ``/v1/rerank`` on the provider, for every route.

Only the OpenTela arm has two upstream base URLs, because vLLM serves the
pooling family at the server root, not under ``/v1`` like
chat/completions/embeddings:

- ``server_root=False`` → ``<head>/v1/service/llm/v1/``. Callers append
  ``/chat/completions``, ``/embeddings``, ...
- ``server_root=True`` → ``<head>/v1/service/llm/``. Callers append
  ``/rerank``, ``/score``, ``/classify``, ``/tokenize``, ``/detokenize``.
"""

import asyncio
import logging
import time
from dataclasses import dataclass

from backend.config import get_settings, otela_head_addrs
from backend.middleware.ratelimit import enforce_rate_limit
from backend.services.passthrough_service import (
    ResolvedModel,
    endpoint as passthrough_endpoint,
    resolve_model,
)

logger = logging.getLogger("backend")

# How long a model -> head map is served before it is refreshed. Short, so a
# model that moves between heads is followed within seconds.
_HEAD_MAP_TTL_SECONDS = 10


@dataclass
class _HeadMap:
    """Which head serves which model, for one configured list of heads."""

    heads: tuple[str, ...]
    expires: float
    served: dict[str, set[str]]  # head -> the model ids it last listed
    by_model: dict[str, str]  # model id -> the first head listing it


_head_map: _HeadMap | None = None
_head_map_refresh: asyncio.Task | None = None


def _served_models(table: dict) -> set[str]:
    """Model ids a head can route to right now: the ``model=`` identities of
    its peers' services, as in model_service.get_all_models. Pending peers
    (no service yet) are left out — they cannot take a request."""
    return {
        identity[len("model=") :]
        for node_info in table.values()
        for service in node_info.get("service") or []
        for identity in service.get("identity_group") or []
        if identity.startswith("model=")
    }


async def _refresh_head_map(heads: tuple[str, ...]) -> None:
    """Rebuild the model -> head map from every head's DNT table. A head
    whose table cannot be read keeps the models it last listed, so a blip on
    one head does not send its models to another."""
    global _head_map
    # Imported here: authorization_service pulls in the token cache and the
    # database layer, which this module otherwise has no need of.
    from backend.services.authorization_service import fetch_dnt_table

    previous = _head_map.served if _head_map and _head_map.heads == heads else {}
    tables = await asyncio.gather(
        *(fetch_dnt_table(head + "/v1/dnt/table") for head in heads)
    )
    served: dict[str, set[str]] = {}
    for head, table in zip(heads, tables):
        try:
            served[head] = _served_models(table)
        except Exception:
            logger.warning("DNT read failed for %s; keeping its last models", head)
            served[head] = previous.get(head, set())
    by_model: dict[str, str] = {}
    # Reversed, so the earliest head listing a model is the one that sticks.
    for head in reversed(heads):
        for model_id in served[head]:
            by_model[model_id] = head
    _head_map = _HeadMap(
        heads, time.monotonic() + _HEAD_MAP_TTL_SECONDS, served, by_model
    )


async def _head_for(model: str) -> str:
    """The OpenTela head to send ``model`` to.

    One configured head (or fixture mode): that head, with no lookup at all.
    Several: the first head, in configured order, whose DNT table lists the
    model; the primary when none does or nothing could be read, which is
    what a single-head deployment does for an unknown model (the gateway
    answers 503).

    The map is cached in-process and refreshed in the background once it is
    older than _HEAD_MAP_TTL_SECONDS, so only the very first request waits
    on the heads; every later one is answered from the map in hand."""
    global _head_map_refresh
    settings = get_settings()
    heads = tuple(otela_head_addrs(settings))
    if len(heads) < 2 or getattr(settings, "otela_fixture_path", ""):
        return settings.otela_head_addr
    current = _head_map if _head_map and _head_map.heads == heads else None
    if current is None or time.monotonic() >= current.expires:
        if _head_map_refresh is None or _head_map_refresh.done():
            _head_map_refresh = asyncio.ensure_future(_refresh_head_map(heads))
        if current is None:
            await asyncio.shield(_head_map_refresh)
            current = _head_map
    if current is None or not isinstance(model, str):
        return heads[0]
    return current.by_model.get(model, heads[0])


@dataclass(frozen=True)
class Route:
    """The outcome of routing one request.

    ``endpoint`` is the upstream base to append the operation path to,
    ``api_key`` the bearer to forward (the provider's shared key on the
    passthrough arm, the caller's own token on OpenTela), and
    ``provider_label`` the provider's display name — recorded as the perf
    "served on" dimension — or None for OpenTela. ``resolved`` is the
    namespace resolution (None for ids that fall through to OpenTela
    under an unknown namespace): callers forward ``upstream_id`` and
    surface ``public_id`` in responses.
    """

    endpoint: str
    api_key: str
    provider_label: str | None
    resolved: ResolvedModel | None

    @property
    def is_passthrough(self) -> bool:
        return self.resolved is not None and self.resolved.provider is not None

    def upstream_model(self, requested: str) -> str:
        """The id the serving side knows the model as."""
        return self.resolved.upstream_id if self.resolved is not None else requested

    def restore_public_id(self, payload):
        """Rewrite the ``model`` field of an upstream response body back
        to the prefixed id the client asked for. No-op for anything that
        isn't a dict carrying ``model`` or when nothing was resolved."""
        if (
            self.resolved is not None
            and isinstance(payload, dict)
            and "model" in payload
        ):
            payload["model"] = self.resolved.public_id
        return payload


async def resolve_route(
    model: str, user_token: str, *, server_root: bool = False
) -> Route:
    """Prefixed passthrough ids (CSCS-Inference/..., RCP-AIaaS/...) go to
    that provider's upstream endpoint with its shared key; SwissAI-Research/
    ids (this platform's own namespace) and bare ids stay on the OpenTela
    proxy with the user's bearer token forwarded as-is.

    Rate limiting happens here, only on the passthrough arm: external
    providers are a shared, platform-accountable resource (shared API
    key, external quota), while OpenTela models (bare or under
    SwissAI-Research/) run on the user's own GPU allocation and stay
    unlimited."""
    resolved = await resolve_model(model)
    if resolved is not None and resolved.provider is not None:
        enforce_rate_limit(user_token)
        provider = resolved.provider
        return Route(
            passthrough_endpoint(provider), provider.api_key, provider.device, resolved
        )
    head = await _head_for(resolved.upstream_id if resolved is not None else model)
    base = head + ("/v1/service/llm/" if server_root else "/v1/service/llm/v1/")
    return Route(base, user_token, None, resolved)
