"""Records call events, which drive the judges' live transcript panel."""

from datetime import UTC, datetime

from .db import ResilientStore
from .models import CallEvent


async def record_event(store: ResilientStore, event: CallEvent) -> None:
    # Timestamped here so events queued during an outage keep their real order.
    row = event.model_dump(mode="json") | {"created_at": datetime.now(UTC).isoformat()}
    await store.insert("call_events", row)
