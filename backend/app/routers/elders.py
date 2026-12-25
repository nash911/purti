from uuid import UUID

from fastapi import APIRouter, HTTPException

from purti_shared.models import Elder

from ..deps import AppSettings, InternalRequest, Store

router = APIRouter(prefix="/api/elders")


@router.get("/{elder_id}")
async def get_elder(
    elder_id: UUID, store: Store, settings: AppSettings, internal: InternalRequest
) -> Elder:
    """Profiles hold health details, so only the fictional demo elder is public."""
    if not internal and elder_id != UUID(settings.demo_elder_id):
        raise HTTPException(404, "Elder not found")
    result = await store.fetch("elders", {"id": str(elder_id)}, limit=1)
    if result.rows:
        return Elder.model_validate(result.rows[0])
    if result.source == "memory":
        raise HTTPException(503, "The database is unavailable, please try again shortly")
    raise HTTPException(404, "Elder not found")
