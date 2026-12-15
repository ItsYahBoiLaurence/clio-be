import math
from dataclasses import dataclass
from typing import Annotated

import httpx
from clerk_backend_api.security.authenticaterequest import authenticate_request_async
from clerk_backend_api.security.types import AuthenticateRequestOptions, TokenVerificationErrorReason
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings, get_settings

bearer = HTTPBearer(auto_error=False, scheme_name="ClerkSession")


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    session_id: str


async def require_auth(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AuthenticatedUser:
    unauthorized = HTTPException(
        status_code=401, detail="Authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None or len(credentials.credentials.split()) != 1:
        raise unauthorized
    # Normalize the scheme and omit cookies: this API accepts Bearer headers only.
    auth_request = httpx.Request(
        "GET", str(request.url),
        headers={"Authorization": f"Bearer {credentials.credentials}"},
    )
    unavailable = HTTPException(status_code=503, detail="Authentication service unavailable")
    try:
        state = await authenticate_request_async(
            auth_request,
            AuthenticateRequestOptions(
                secret_key=settings.clerk_secret_key.get_secret_value(),
                authorized_parties=settings.clerk_authorized_parties,
                accepts_token=["session_token"],
                clock_skew_in_ms=5000,
            ),
        )
    except httpx.RequestError:
        raise unavailable from None
    if not state.is_signed_in:
        if state.reason in {
            TokenVerificationErrorReason.JWK_FAILED_TO_LOAD,
            TokenVerificationErrorReason.JWK_REMOTE_INVALID,
            TokenVerificationErrorReason.SERVER_ERROR,
        }:
            raise unavailable
        raise unauthorized
    claims = state.payload or {}
    expiry = claims.get("exp")
    if (claims.get("iss") != settings.clerk_issuer_url
            or claims.get("azp") not in settings.clerk_authorized_parties
            or any(not isinstance(claims.get(key), str) or not claims[key].strip()
                   for key in ("sub", "sid"))
            or isinstance(expiry, bool) or not isinstance(expiry, (int, float))
            or not math.isfinite(expiry)):
        raise unauthorized
    return AuthenticatedUser(user_id=claims["sub"], session_id=claims["sid"])


CurrentUser = Annotated[AuthenticatedUser, Depends(require_auth)]
