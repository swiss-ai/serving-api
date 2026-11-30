import logging
from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from backend.services.auth_service import (
    SignupsClosedError,
    get_email_for_token,
    get_profile_from_accesstoken,
    get_or_create_apikey,
    rotate_key_by_email,
)
from backend.config import get_settings
from backend.services.address_service import addresses_for_user
from backend.services.usage_service import usage_for_user
from backend.services.monitoring_service import (
    TTL_CHOICES,
    LEVEL_RANK,
    delete_rule,
    get_rules_for,
    resolve_trace_level,
    upsert_rule,
)

router = APIRouter()
security = HTTPBearer()
logger = logging.getLogger(__name__)


def _email_from_credentials(credentials) -> str:
    try:
        return get_profile_from_accesstoken(credentials.credentials)["email"]
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid access token")


@router.get("/v1/whoami")
async def whoami(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """Resolve an API key (sk-rc-...) to its owner's email.

    SML calls this before launch to turn `--authorization private` into the
    launcher's own email, so the literal "private" never reaches OpenTela.
    """
    email = get_email_for_token(request.app.state.engine, credentials.credentials)
    if email is None:
        raise HTTPException(status_code=401, detail="Invalid access token")
    return {"email": email}


@router.get("/v1/profile")
async def get_profile(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    # Only the token check maps to 401. A failure after it (DB down, a
    # dependency change breaking the insert) must surface as a 500: it used
    # to be reported as "Invalid access token", which hid the sqlmodel 0.0.46
    # break behind what looked like expired logins.
    try:
        user_profile = get_profile_from_accesstoken(credentials.credentials)
        email = user_profile["email"]
    except Exception:
        logger.warning("GET /v1/profile: token rejected", exc_info=True)
        raise HTTPException(status_code=401, detail="Invalid access token")

    try:
        # The `name` claim comes along so the model catalogue can credit
        # this user's launches by name instead of by email address.
        api_key = get_or_create_apikey(
            request.app.state.engine, email, user_profile.get("name", "")
        )
    except SignupsClosedError:
        logger.info("GET /v1/profile: sign-up refused, sign-ups are closed")
        raise HTTPException(
            status_code=403,
            detail="Sign-ups are closed on this deployment. Existing accounts are not affected.",
        )
    except Exception:
        logger.exception("GET /v1/profile: API key lookup/create failed")
        raise HTTPException(
            status_code=500, detail="Could not load or create your API key"
        )

    user_profile["api_key"] = api_key.key
    user_profile["budget"] = api_key.budget
    # Lets the UI decide whether to offer the admin menu. Endpoints
    # still check for themselves — this is presentation, not access
    # control.
    user_profile["is_admin"] = bool(api_key.is_admin)
    user_profile["is_superadmin"] = bool(api_key.is_superadmin)
    return user_profile


@router.post("/v1/profile/rotate")
async def rotate_profile_key(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """Reset the caller's API key.

    Authenticates with the Auth0 access token (not the API key itself), looks
    up the user's key by email, generates a fresh one, and invalidates the old
    key in the Redis token cache. The new key is cached lazily on its first
    request, so no full cache flush is needed.
    """
    try:
        user_profile = get_profile_from_accesstoken(credentials.credentials)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid access token")

    engine = request.app.state.engine
    try:
        api_key = rotate_key_by_email(engine, user_profile["email"])
    except ValueError:
        raise HTTPException(status_code=404, detail="No API key found for this user")

    user_profile["api_key"] = api_key.key
    user_profile["budget"] = api_key.budget
    user_profile["is_admin"] = bool(api_key.is_admin)
    return user_profile


class SelfMonitoringIn(BaseModel):
    level: str  # 'metadata' | 'full'
    ttl: str  # '1h' | '6h' | '1d' | '7d' | '90d'


@router.get("/v1/profile/monitoring")
async def get_own_monitoring(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """The caller's own monitoring state: their opt-in rule (if any) and the
    effective level currently applied to their traffic (which may also come
    from an admin rule)."""
    email = _email_from_credentials(credentials)
    engine = request.app.state.engine
    self_rules = [
        r
        for r in get_rules_for(engine, email, active_only=False)
        if r["source"] == "self"
    ]
    # resolve_trace_level knows the metadata-for-everyone default, so this
    # reports what is actually applied to the caller's traffic.
    level, is_default = resolve_trace_level(engine, email)
    return {
        "self_rule": self_rules[0] if self_rules else None,
        "effective_level": level,
        "default": is_default,
        "levels": sorted(LEVEL_RANK),
        "ttls": sorted(TTL_CHOICES),
    }


@router.put("/v1/profile/monitoring")
async def set_own_monitoring(
    request: Request,
    body: SelfMonitoringIn,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """Opt in to recording of your own requests until the TTL lapses."""
    email = _email_from_credentials(credentials)
    try:
        rule = upsert_rule(
            request.app.state.engine,
            owner_email=email,
            level=body.level,
            source="self",
            ttl=body.ttl,
            created_by=email,
            note="self opt-in",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return rule.model_dump()


@router.delete("/v1/profile/monitoring")
async def delete_own_monitoring(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """Withdraw your opt-in. Does not affect any admin-created rule."""
    email = _email_from_credentials(credentials)
    removed = delete_rule(request.app.state.engine, email, source="self")
    return {"removed": removed}


@router.get("/v1/profile/usage")
async def get_own_usage(
    request: Request,
    days: int = 30,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """The caller's own token usage, broken down by model.

    Scoped to the caller by construction — no admin rights needed and no
    other user's data is reachable, which is why this is open to everyone
    while /v1/admin/metrics/users is not.
    """
    email = _email_from_credentials(credentials)
    if days < 1 or days > 365:
        raise HTTPException(status_code=422, detail="days must be 1..365")
    models = usage_for_user(request.app.state.engine, email, days)
    return {
        "days": days,
        "user": email,
        "models": models,
        "totals": {
            "requests": sum(m["requests"] for m in models),
            "prompt_tokens": sum(m["prompt_tokens"] for m in models),
            "completion_tokens": sum(m["completion_tokens"] for m in models),
            "total_tokens": sum(m["total_tokens"] for m in models),
        },
    }


@router.get("/v1/profile/addresses")
async def get_own_addresses(
    request: Request,
    days: int = 30,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)] = None,
):
    """The network addresses the caller's own API key was used from.

    Scoped to the caller by construction, like /v1/profile/usage: the email
    comes from the caller's own access token, so no other user's addresses
    are reachable and no admin rights are needed.
    """
    email = _email_from_credentials(credentials)
    if days < 1 or days > 365:
        raise HTTPException(status_code=422, detail="days must be 1..365")
    addresses = addresses_for_user(request.app.state.engine, email, days)
    return {
        "days": days,
        "user": email,
        "addresses": addresses,
        "geo_attribution": get_settings().geoip_attribution,
    }
