from fastapi import APIRouter, Depends, Request

from app.api.middleware.auth import require_user

router = APIRouter()


@router.get("/admin/usage")
async def usage(request: Request, user_id: str = Depends(require_user)):
    """The caller's own current rate-limit and token-quota usage."""
    limiter = request.app.state.rate_limiter
    quota = request.app.state.token_quota

    body: dict = {"user_id": user_id}
    if limiter is not None:
        body["requests"] = {
            "used": await limiter.current(user_id),
            "limit": limiter.limit,
            "window_seconds": limiter.window,
        }
    if quota is not None:
        body["tokens"] = {
            "used": await quota.used(user_id),
            "limit": quota.limit,
            "resets_in_seconds": quota.seconds_until_reset(),
        }
    return body
