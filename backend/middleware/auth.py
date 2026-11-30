import logging
from typing import Annotated
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from backend.services.address_service import client_address, record_address
from backend.services.auth_service import verify_token
from backend.services.monitoring_service import resolve_owner_email

security = HTTPBearer()
optional_security = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


async def require_auth(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(security)],
) -> str:
    engine = request.app.state.engine
    if not verify_token(engine, credentials.credentials):
        raise HTTPException(status_code=401, detail="Invalid access token")
    _record_address(request, engine, credentials.credentials)
    return credentials.credentials


def _record_address(request: Request, engine, token: str) -> None:
    """Note where this key was just used from, for the owner's own
    "Where your key was used" list (backend.services.address_service).

    Recorded here because require_auth is the one dependency every
    API-key-authenticated inference route shares (chat/completions,
    completions, responses, embeddings, rerank, score, classify, tokenize,
    detokenize, audio/*) and nothing else uses it: one hit per request that
    presented a valid key, none for a request that was rejected above, and
    no per-router call to forget when a route is added. AccessLogMiddleware
    sees the same requests but is only installed when ACCESS_LOG is set,
    and would have to re-derive which paths and keys count.

    The owner lookup is the cached one the usage accounting uses, so the
    steady state adds no DB query, and the hit itself only touches an
    in-process buffer. Never raises: this must not fail a request.
    """
    try:
        address = client_address(request)
        if address is None:
            return
        email = resolve_owner_email(engine, token)
        if email:
            record_address(email, address, engine=engine)
    except Exception:
        logger.warning("address recording failed", exc_info=True)
