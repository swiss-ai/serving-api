"""Admin CRUD over per-user monitoring rules.

Admins are apikey rows with is_admin = true (bootstrap the first one via
SQL). The bearer token may be either the admin's serving API key
(curl-friendly) or their IdP access token (frontend-friendly) — both resolve
to an apikey row whose flag decides. When the IdP exposes a group claim
(Authentik), an admin-group check can be OR-ed in here later; the DB flag
stays the durable base.
"""

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from backend.services.auth_service import get_profile_from_accesstoken
from backend.services.monitoring_service import (
    SOURCES,
    TTL_CHOICES,
    LEVEL_RANK,
    delete_rule,
    is_admin,
    is_superadmin,
    list_rules,
    resolve_owner_email,
    upsert_rule,
)
from backend.services.rate_limit_service import list_user_limits, set_user_limit

logger = logging.getLogger(__name__)

router = APIRouter()
security = HTTPBearer()


async def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)],
) -> str:
    """Resolve the caller (API key or IdP token) and require is_admin."""
    engine = request.app.state.engine
    token = credentials.credentials

    email = resolve_owner_email(engine, token)
    if email is not None:
        # Bearer is a serving API key.
        if is_admin(engine, api_key=token):
            return email
        raise HTTPException(status_code=403, detail="Admin access required")

    # Bearer may be an IdP access token.
    try:
        email = get_profile_from_accesstoken(token).get("email")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid access token")
    if email and is_admin(engine, email=email):
        return email
    raise HTTPException(status_code=403, detail="Admin access required")


async def require_superadmin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)],
) -> str:
    """Resolve the caller and require is_superadmin — the gate on recording
    OTHER users' traffic. Held far more narrowly than is_admin (self-serve
    opt-in via /v1/profile/monitoring is unaffected)."""
    engine = request.app.state.engine
    token = credentials.credentials

    email = resolve_owner_email(engine, token)
    if email is not None:
        if is_superadmin(engine, api_key=token):
            return email
        raise HTTPException(status_code=403, detail="Superadmin access required")

    try:
        email = get_profile_from_accesstoken(token).get("email")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid access token")
    if email and is_superadmin(engine, email=email):
        return email
    raise HTTPException(status_code=403, detail="Superadmin access required")


# Most rows the user-activity endpoint returns in one response.
USER_ACTIVITY_CAP = 500


class MonitoringRuleIn(BaseModel):
    owner_email: str
    level: str  # 'metadata' | 'full'
    ttl: str  # '1h' | '6h' | '1d' | '7d' | '90d'
    note: str = ""


class RateLimitIn(BaseModel):
    rpm: int = Field(ge=0)  # passthrough requests/minute; 0 = unlimited


@router.get("/v1/admin/metrics/users")
async def user_activity(
    request: Request,
    admin: str = Depends(require_admin),
    days: int = 30,
):
    """Most-active users by requests and tokens. Admin only: pairing an
    email with behavioural data is personal information.

    Reads usage_daily rather than Langfuse. The previous implementation
    paginated the trace list and took ~85s against prod's volume while
    returning a 2.6% sample; this is an indexed GROUP BY.
    """
    from backend.services.usage_service import usage_by_user

    if days < 1 or days > 365:
        raise HTTPException(status_code=422, detail="days must be 1..365")
    users = usage_by_user(request.app.state.engine, days)
    # Rows are sorted by requests, so the cap keeps the most active users;
    # it bounds the payload, not the aggregation.
    return {
        "days": days,
        "users": users[:USER_ACTIVITY_CAP],
        "truncated": len(users) > USER_ACTIVITY_CAP,
    }


@router.get("/v1/admin/models")
async def all_models(
    request: Request,
    admin: str = Depends(require_admin),
):
    """Every model from every source, unfiltered — the "why is my model
    not listed?" debugging view. The public filters are listing-only, so
    everything here is running and routable by its id; hidden_reason says
    what keeps an entry off the public list (None = it is listed).
    """
    from backend.routers.models import _dnt_endpoint
    from backend.services.model_access_service import prune_dead_overrides
    from backend.services.model_service import get_all_models, listing_exclusion
    from backend.services.passthrough_service import admin_inventory

    # Read head by head so each row can say which OpenTela head serves it.
    peers = []
    every_head_answered = True
    for endpoint in _dnt_endpoint():
        head = endpoint.removesuffix("/v1/dnt/table")
        from_head = get_all_models(endpoint, with_details=True)
        every_head_answered = every_head_answered and bool(from_head)
        peers.extend({**peer, "head": head} for peer in from_head)

    # Housekeeping, hung off the one admin view that already reads the whole
    # DNT. An access override whose launch has ended is inert — nothing can
    # present that launch_id again — so this is only about not accumulating a
    # row per model whose access was ever changed. It no-ops on an empty read
    # rather than mistaking a failed DNT fetch for an empty mesh — and, with
    # several heads, is skipped unless every head listed something: a head
    # that is down for a while must not get its launches' overrides pruned.
    if every_head_answered:
        prune_dead_overrides(
            request.app.state.engine,
            {(p.get("labels") or {}).get("launch_id", "") for p in peers} - {""},
        )

    by_id: dict[str, dict] = {}
    for peer in peers:
        model_id = peer.get("id")
        if not model_id:
            continue
        row = by_id.setdefault(
            model_id,
            {
                "id": model_id,
                "source": "OpenTela",
                "head": peer["head"],
                "launched_by": peer.get("launched_by") or "",
                "otela_version": peer.get("otela_version") or "",
                "sml_version": peer.get("sml_version") or "",
                "status": peer.get("status") or "",
                "device": peer.get("device") or "",
                "peers": 0,
                "hidden_reason": listing_exclusion(peer),
            },
        )
        row["peers"] += 1
    models = list(by_id.values())
    for entry in await admin_inventory():
        models.append(
            {
                "id": entry["id"],
                "source": entry["source"],
                "head": "",
                "launched_by": entry["source"],
                "otela_version": "",
                # Passthrough models are hosted upstream, not launched by SML.
                "sml_version": "",
                "status": "ready",
                "device": entry["device"],
                "peers": 0,
                "hidden_reason": entry["hidden_reason"],
            }
        )
    # Hidden entries first — they are what this page exists to surface.
    models.sort(key=lambda m: (m["hidden_reason"] is None, m["id"]))
    return {"models": models, "count": len(models)}


@router.get("/v1/admin/monitoring/users")
async def list_monitoring_rules(
    request: Request,
    admin: str = Depends(require_admin),
    include_expired: bool = False,
):
    return {
        "rules": list_rules(request.app.state.engine, include_expired=include_expired),
        "levels": sorted(LEVEL_RANK),
        "ttls": sorted(TTL_CHOICES),
    }


@router.post("/v1/admin/monitoring/users")
async def create_monitoring_rule(
    request: Request,
    rule: MonitoringRuleIn,
    admin: str = Depends(require_superadmin),
):
    try:
        created = upsert_rule(
            request.app.state.engine,
            owner_email=rule.owner_email,
            level=rule.level,
            source="admin",
            ttl=rule.ttl,
            created_by=admin,
            note=rule.note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return created.model_dump()


@router.delete("/v1/admin/monitoring/users/{owner_email}")
async def delete_monitoring_rule(
    request: Request,
    owner_email: str,
    admin: str = Depends(require_superadmin),
    source: Optional[str] = None,
):
    """Remove monitoring for a user. By default only the admin rule; pass
    ?source=self to remove their opt-in, or ?source=all for both."""
    if source is None:
        source = "admin"
    if source not in (*SOURCES, "all"):
        raise HTTPException(status_code=422, detail="source must be admin|self|all")
    removed = delete_rule(
        request.app.state.engine,
        owner_email,
        source=None if source == "all" else source,
    )
    if removed == 0:
        raise HTTPException(status_code=404, detail="No matching rule")
    return {"removed": removed}


@router.get("/v1/admin/rate-limits")
async def list_rate_limits(
    request: Request,
    admin: str = Depends(require_admin),
):
    """Users with a durable per-user passthrough limit. Everyone else gets
    the default (rl:limit:default, else RATE_LIMIT_RPM)."""
    return {"users": list_user_limits(request.app.state.engine)}


@router.put("/v1/admin/rate-limits/{owner_email}")
async def set_rate_limit(
    request: Request,
    owner_email: str,
    body: RateLimitIn,
    admin: str = Depends(require_admin),
):
    """Durable per-user passthrough limit. Unlike a Redis rl:limit:<identity>
    override it survives Redis restarts and key rotation, and needs no key
    hash. Applies on every replica within a minute."""
    if set_user_limit(request.app.state.engine, owner_email, body.rpm) == 0:
        raise HTTPException(status_code=404, detail="No API key for this user")
    logger.info("%s set rate limit for %s to %d rpm", admin, owner_email, body.rpm)
    return {"owner_email": owner_email, "rate_limit_rpm": body.rpm}


@router.delete("/v1/admin/rate-limits/{owner_email}")
async def clear_rate_limit(
    request: Request,
    owner_email: str,
    admin: str = Depends(require_admin),
):
    """Drop the user's limit back to the default."""
    if set_user_limit(request.app.state.engine, owner_email, None) == 0:
        raise HTTPException(status_code=404, detail="No API key for this user")
    logger.info("%s cleared rate limit for %s", admin, owner_email)
    return {"owner_email": owner_email, "rate_limit_rpm": None}
