import hmac

from fastapi import HTTPException, Request


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"error": "unauthorized", "message": message},
        headers={"WWW-Authenticate": "Bearer"},
    )


async def authenticate(request: Request) -> str | None:
    """Resolve the caller's user_id from a Bearer API key.

    Returns None when no keys are configured (auth disabled); callers then fall
    back to whatever identity the request itself carries.
    """
    api_keys: dict[str, str] = request.app.state.api_keys
    if not api_keys:
        return None

    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized("missing or malformed Authorization header")

    # Compare against every key in constant time so the match position doesn't leak.
    user_id = None
    for key, owner in api_keys.items():
        if hmac.compare_digest(token.encode(), key.encode()):
            user_id = owner
    if user_id is None:
        raise _unauthorized("invalid API key")
    return user_id


async def require_user(request: Request) -> str:
    """Like authenticate, but for endpoints that are meaningless without an identity."""
    user_id = await authenticate(request)
    if user_id is None:
        raise HTTPException(
            status_code=403,
            detail={"error": "auth_not_configured", "message": "set API_KEYS to use this endpoint"},
        )
    return user_id
