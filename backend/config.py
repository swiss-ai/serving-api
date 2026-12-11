from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings


@lru_cache()
def get_settings():
    return Settings()


def otela_head_addrs(settings=None) -> list[str]:
    """Every OpenTela gateway to list models from and route to, in priority
    order: OTELA_HEAD_ADDR first, then OTELA_EXTRA_HEAD_ADDRS. Trailing
    slashes stripped, blanks and duplicates dropped. A model served by more
    than one head is routed to the earliest one in this list."""
    settings = settings or get_settings()
    extra = getattr(settings, "otela_extra_head_addrs", "") or ""
    heads: list[str] = []
    for addr in [settings.otela_head_addr, *extra.split(",")]:
        addr = (addr or "").strip().rstrip("/")
        if addr and addr not in heads:
            heads.append(addr)
    return heads


def dnt_endpoints(settings=None) -> list[str]:
    """Where to read the DNT from: the fixture file alone when
    OTELA_FIXTURE_PATH is set (the dev path for iterating on the UI against
    synthesised payloads), otherwise ``<head>/v1/dnt/table`` for each head."""
    settings = settings or get_settings()
    if settings.otela_fixture_path:
        return [settings.otela_fixture_path]
    heads = otela_head_addrs(settings) or [settings.otela_head_addr]
    return [head + "/v1/dnt/table" for head in heads]


class Settings(BaseSettings):
    # Selects the active IdP. Both credential sets can be present at once; this
    # flag decides which one is live, so a prod cutover (or rollback) is a
    # single env change with no image rebuild. See issue #58.
    auth_provider: str = "auth0"
    auth0_domain: str = ""
    auth0_issuer: str = ""
    auth0_client_id: str = ""
    auth0_client_secret: str = ""
    # Authentik credential set (dormant until auth_provider=authentik). When
    # unset these fall back to the auth0_* values so environments that already
    # hold Authentik values under the legacy AUTH0_* names keep working.
    authentik_issuer: str = ""
    authentik_client_id: str = ""
    authentik_client_secret: str = ""
    database_url: str = ""
    auth_secret: str = ""
    # Label-based model authorization (ADR-0001/0002): per-caller filtering of
    # /v1/models*, the 403 gate on inference routes, /v1/model-access/* and the
    # "Manage access" menu. Experimental, so OFF unless a deployment opts in.
    # Off means every model is treated as public, exactly as before the
    # feature: `authorization` labels and stored overrides are ignored, not
    # enforced. The labels are self-asserted by mesh peers, so this is not a
    # confidentiality guarantee until the mesh authenticates its workers.
    model_authorization_enabled: bool = False
    auth_trust_host: bool = False
    # Whether a first sign-in creates an account (an API key). Set
    # SIGNUPS_ENABLED=false to close a deployment to new users: people who
    # already have a key are unaffected, anyone else gets a 403 from
    # /v1/profile and no key. Authentication is unchanged; this only stops
    # new keys being issued.
    signups_enabled: bool = True
    # Whether a request may carry a media URL (image_url, audio_url,
    # video_url, ...) for the model server to download, rather than inline
    # data. Off by default: media must be sent inline as a data: URI.
    remote_media_urls_allowed: bool = False
    # Accept the historical OCF_* env var names in addition to the canonical
    # OTELA_* ones so existing deployments keep working through the rename.
    # Python attribute access stays `settings.otela_*`.
    otela_head_addr: str = Field(
        default="",
        validation_alias=AliasChoices("otela_head_addr", "ocf_head_addr"),
    )
    # More OpenTela gateways to run next to otela_head_addr, as comma-separated
    # base URLs of the same form. Models are listed from every head and each
    # request goes to the head serving its model (see otela_head_addrs). Empty
    # means one head, exactly as before.
    otela_extra_head_addrs: str = ""
    # When set, /v1/models* reads this JSON file instead of calling
    # $otela_head_addr/v1/dnt/table. Used for UI iteration against synthesised
    # upgraded payloads (see backend/tests/fixtures/build_upgraded.py).
    otela_fixture_path: str = Field(
        default="",
        validation_alias=AliasChoices("otela_fixture_path", "ocf_fixture_path"),
    )
    # OpenAI-compatible passthrough providers — when a provider's pair is
    # set, inference requests (chat, completions, responses, embeddings and
    # the pooling family) for model ids that provider exposes are forwarded
    # to its endpoint instead of the OpenTela network. Lets us
    # surface upstream-hosted models without launching our own k8s pods.
    # Each pair must be provided via env in k8s secrets; registration +
    # discovery live in backend/services/passthrough_service.py.
    #   CSCS L1: Apertus 8B/70B from the CSCS L1 service.
    cscs_l1_base_url: str = ""
    cscs_l1_api_key: str = ""
    #   EPFL RCP: another OpenAI-compatible upstream.
    rcp_base_url: str = ""
    rcp_api_key: str = ""
    # Per-user request limit on traffic routed to external passthrough
    # providers (OpenTela-served models are not limited), requests/minute;
    # 0 disables. Per-user limits (apikey.rate_limit_rpm, set via
    # PUT /v1/admin/rate-limits/{email}) and Redis overrides
    # (rl:limit:<identity>, rl:limit:default) take precedence so admins can
    # adjust live without a redeploy — see
    # backend/services/rate_limit_service.py.
    rate_limit_rpm: int = 0
    # Comma-separated API keys of our chat UIs (Open WebUI). Never rate
    # limited: every chat user shares one connection key, so a per-key
    # limit would throttle the whole chat. In k8s, source it from the
    # Open WebUI secret so it always matches the key chat actually uses.
    chat_api_keys: str = ""
    # Upstream inference timeouts, always set explicitly (aiohttp's own
    # default, total=300s, would also cap streamed replies).
    # Non-streaming replies send nothing until the whole completion is
    # ready, so the only bound there is an overall cap: 5 minutes, enough
    # for interactive use. A caller that needs longer (eval suites with a
    # big max_gen_toks, reasoning traces) streams the reply or asks for
    # more with X-Request-Timeout (below).
    upstream_timeout_seconds: int = 300
    # Streaming replies arrive as a steady chunk flow, so silence — not
    # elapsed time — is what distinguishes a wedged upstream from a slow
    # one. Bounding the gap instead of the total lets a long generation run
    # to completion while still reaping dead connections.
    upstream_stream_stall_seconds: int = 300
    # X-Request-Timeout: <seconds> lets a client say how long it is willing
    # to wait (evals on a busy model, long replies). The value replaces the
    # two limits above for that request and is passed on to OpenTela. Any
    # API key may send it, but it is not in the user documentation. Capped
    # at this maximum (24 h, so that a mistyped value cannot hold a
    # connection for days). See backend/services/request_timeout.py.
    request_timeout_max_seconds: int = 86400
    # /v1/models* advertises only OpenTela ids under the platform
    # namespace, i.e. SwissAI-Research/<hf_org>/<hf_model>. User launches
    # carry their own first segment ($USERNAME/<hf_org>/<hf_model>) and are
    # not listed. Set false to advertise every launch (previous behaviour).
    enforce_model_namespace: bool = True
    # User launches (<username>/<hf_org>/<hf_model>) are advertised only
    # when the peer runs at least this OpenTela version — older nodes
    # predate namespaced ids and produce entries we don't want listed.
    min_user_otela_version: str = "sai-v0.0.6"
    # Same idea for the SML that rendered the launch (peer label
    # ``sml_version``), but OFF by default: empty means the check does not
    # run and nothing is excluded for it. Set MIN_SML_VERSION (e.g. "26.5.0")
    # to start requiring it. Before switching it on, check the admin
    # all-models page — the SML column shows what is out there, and every
    # peer that is blank or older would stop being listed.
    min_sml_version: str = ""
    # Named networks for the "Where your key was used" list on the usage
    # page: label -> CIDRs. An address inside one of them is shown with that
    # label so a user can recognise it at a glance. Presentation only, never
    # access control. Set KNOWN_NETWORKS to a JSON object to name a
    # deployment's own networks, e.g.
    #   KNOWN_NETWORKS='{"campus": ["192.0.2.0/24", "2001:db8::/32"]}'
    # The default names only the private (RFC 1918 / IPv6 unique-local)
    # ranges.
    # Optional country shown next to each address on the same list. Path to
    # a MaxMind-format (.mmdb) country database on local disk; lookups are
    # local, so no address is sent anywhere. Empty = no country column data.
    # GEOIP_ATTRIBUTION is the credit line the database's licence asks for,
    # shown under the list when set.
    geoip_db_path: str = ""
    geoip_attribution: str = ""
    known_networks: dict[str, list[str]] = {
        "internal": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"],
    }
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    vite_auth0_client_id: str = ""
    vite_auth0_domain: str = ""
    access_log: bool = False

    def active_issuer(self) -> str:
        """Issuer for the currently selected provider. Falls back to the
        auth0_* value when the authentik_* set is unset so legacy
        environments keep working. A provider flip is a hard cutover —
        only this issuer is trusted; users re-login after the flip."""
        if self.auth_provider == "authentik":
            return self.authentik_issuer or self.auth0_issuer
        return self.auth0_issuer

    class Config:
        env_file = ".env"
        populate_by_name = True
        # Deployments inject env vars that aren't modeled here (REDIS_*,
        # AUTH0_ALGORITHMS, AUTH0_API_AUDIENCE, ...). Ignore them instead of
        # crashing on startup — matches what the running prod image tolerates.
        extra = "ignore"

    @field_validator("database_url")
    @classmethod
    def name_the_postgres_driver(cls, url: str) -> str:
        """SQLAlchemy 2.1 made psycopg the default for postgresql:// URLs. We
        install psycopg2, so say so here, the one place every engine and
        alembic read the URL from, and DATABASE_URL values can stay as they
        are."""
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+psycopg2://", 1)
        return url


def parse_hardware_info(hardware_info):
    """
    Parse hardware information and return a string representation.

    Args:
        hardware_info (dict): Dictionary containing hardware information

    Returns:
        str: String representation of the hardware in the format "Nx[Spec]"
    """
    if not hardware_info or "gpus" not in hardware_info or not hardware_info["gpus"]:
        return "Unknown"
    # Group GPUs by name
    gpu_counts = {}
    for gpu in hardware_info["gpus"]:
        name = gpu.get("name", "Unknown GPU")
        gpu_counts[name] = gpu_counts.get(name, 0) + 1
    # Format the output
    result = []
    for gpu_name, count in gpu_counts.items():
        result.append(f"{count}x {gpu_name}")
    return ", ".join(result)
