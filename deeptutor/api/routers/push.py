"""Web Push subscription API.

Mounted at ``/api/push`` with the "authenticated" policy (module manifest),
so every endpoint already runs inside a per-user scope. Subscription storage
lives in the current user's data dir; no cross-user lookup is possible.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Header
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter()


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=1)
    auth: str = Field(min_length=1)


class PushSubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1)
    keys: PushKeys


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(min_length=1)


def _validate_endpoint(endpoint: str) -> str:
    endpoint = endpoint.strip()
    if not endpoint.startswith("https://"):
        raise ValueError("Push endpoints must be https")
    return endpoint


@router.get("/vapid-public-key")
async def vapid_public_key() -> dict[str, str]:
    from deeptutor.services.path_service import get_path_service
    from deeptutor.services.push.service import load_or_create_vapid_keys

    public, _ = load_or_create_vapid_keys(get_path_service().user_data_dir)
    return {"public_key": public}


@router.post("/subscribe")
async def subscribe(
    request: PushSubscribeRequest,
    user_agent: str | None = Header(default=None, alias="User-Agent"),
) -> dict[str, object]:
    from deeptutor.services.path_service import get_path_service
    from deeptutor.services.push.service import subscription_store

    try:
        endpoint = _validate_endpoint(request.endpoint)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    store = subscription_store(get_path_service().user_data_dir)
    await store.upsert(endpoint, request.keys.model_dump(), user_agent=user_agent or "")
    subs = await store.list_all()
    logger.debug("Push subscription registered for endpoint %s…", endpoint[:60])
    return {"ok": True, "devices": len(subs)}


@router.post("/unsubscribe")
async def unsubscribe(request: PushUnsubscribeRequest) -> dict[str, object]:
    from deeptutor.services.path_service import get_path_service
    from deeptutor.services.push.service import subscription_store

    store = subscription_store(get_path_service().user_data_dir)
    removed = await store.remove(request.endpoint.strip())
    return {"ok": True, "removed": removed}


__all__ = ["router"]
