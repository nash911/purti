from fastapi import APIRouter

from ..deps import Store

router = APIRouter()


@router.get("/health")
async def health(store: Store) -> dict[str, str]:
    # Still 200 when the database is down: calls keep working from memory, and a failing
    # health check would make Railway restart the service mid-call.
    return {"status": "ok", "service": "api", "db": "ok" if await store.ping() else "error"}
