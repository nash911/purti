import asyncio

import pytest
from postgrest.exceptions import APIError

from purti_shared.db import ResilientStore, is_transient
from purti_shared.events import record_event
from purti_shared.models import CallEvent


class FakeBackend:
    """An in-memory database that can be switched off or made to hang."""

    def __init__(self):
        self.tables: dict[str, list[dict]] = {}
        self.error: Exception | None = None
        self.hang = False
        self.calls = 0

    async def _gate(self):
        self.calls += 1
        if self.hang:
            await asyncio.sleep(60)
        if self.error:
            raise self.error

    async def select(self, table, filters, order_by, desc, limit):
        await self._gate()
        rows = [r for r in self.tables.get(table, []) if _match(r, filters)]
        if order_by:
            rows.sort(key=lambda r: r[order_by], reverse=desc)
        return [dict(r) for r in rows[:limit]]

    async def upsert(self, table, row):
        await self._gate()
        key = "event_uid" if table == "call_events" else "id"
        rows = self.tables.setdefault(table, [])
        existing = next((r for r in rows if r[key] == row[key]), None)
        existing.update(row) if existing else rows.append(dict(row))

    async def update(self, table, filters, values):
        await self._gate()
        for row in self.tables.get(table, []):
            if _match(row, filters):
                row.update(values)

    async def delete(self, table, filters):
        await self._gate()
        self.tables[table] = [r for r in self.tables.get(table, []) if not _match(r, filters)]


def _match(row, filters):
    return all(row.get(k) == v for k, v in filters.items())


@pytest.fixture
def backend():
    return FakeBackend()


@pytest.fixture
def store(backend):
    return ResilientStore(backend, timeout=0.05, cooldown=0)


async def test_reads_and_writes_reach_the_database(store, backend):
    row = await store.insert("memory_notes", {"elder_id": "e1", "content": "likes tea"})
    assert backend.tables["memory_notes"] == [row]
    result = await store.fetch("memory_notes", {"elder_id": "e1"})
    assert (result.rows, result.source) == ([row], "db")


@pytest.mark.parametrize("failure", ["connection error", "timeout"])
async def test_outage_uses_memory_then_replays_writes_in_order(store, backend, failure):
    backend.tables["elders"] = [{"id": "e1", "full_name": "Lakshmi"}]
    await store.fetch("elders", {"id": "e1"})

    if failure == "timeout":
        backend.hang = True
    else:
        backend.error = ConnectionError("down")
    result = await store.fetch("elders", {"id": "e1"})
    assert result.source == "memory"
    assert result.rows[0]["full_name"] == "Lakshmi"

    note = await store.insert("memory_notes", {"elder_id": "e1", "content": "first"})
    await store.update("memory_notes", {"id": note["id"]}, {"content": "second"})
    assert store.pending_writes == 2
    assert (await store.fetch("memory_notes", {"elder_id": "e1"})).rows[0]["content"] == "second"

    backend.error, backend.hang = None, False
    await store.flush()
    assert store.pending_writes == 0
    assert backend.tables["memory_notes"] == [{**note, "content": "second"}]


async def test_outage_does_not_slow_every_operation(backend):
    store = ResilientStore(backend, timeout=0.05, cooldown=60)
    backend.hang = True
    await store.fetch("elders", {"id": "e1"})
    for _ in range(20):
        await store.fetch("elders", {"id": "e1"})
        await store.insert("memory_notes", {"content": "x"})
    assert backend.calls == 1


async def test_write_that_timed_out_after_saving_is_not_duplicated(store, backend):
    real_upsert = backend.upsert

    async def save_then_hang(table, row):
        await real_upsert(table, row)
        await asyncio.sleep(60)

    backend.upsert = save_then_hang
    await record_event(store, CallEvent(session_id="s1", event_type="system", text="hi"))
    assert store.pending_writes == 1
    backend.upsert = real_upsert
    await store.flush()
    assert len(backend.tables["call_events"]) == 1


async def test_rejected_write_does_not_block_later_writes(store, backend):
    backend.error = APIError({"code": "23514", "message": "check constraint"})
    await store.insert("calls", {"status": "bogus"})
    backend.error = None
    await store.insert("calls", {"status": "active"})
    assert store.pending_writes == 0
    assert [row["status"] for row in backend.tables["calls"]] == ["active"]


async def test_deleted_rows_do_not_come_back_from_memory_or_stale_reads(store, backend):
    await store.insert("memory_notes", {"elder_id": "e1", "content": "health detail"})
    backend.error = ConnectionError("down")
    await store.delete("memory_notes", {"elder_id": "e1"})
    assert (await store.fetch("memory_notes", {"elder_id": "e1"})).rows == []

    # Reads work again, but the delete is still queued.
    backend.error = None
    result = await store.fetch("memory_notes", {"elder_id": "e1"})
    assert (result.rows, result.source) == ([], "db")
    await store.flush()
    assert backend.tables["memory_notes"] == []


async def test_background_task_recovers_without_new_writes(backend):
    store = ResilientStore(backend, timeout=0.05, cooldown=0.05)
    backend.error = ConnectionError("down")
    await store.start()
    await store.insert("memory_notes", {"content": "x"})
    backend.error = None
    await asyncio.sleep(0.3)
    assert len(backend.tables["memory_notes"]) == 1
    await store.stop()


async def test_changing_every_row_is_refused(store):
    with pytest.raises(ValueError):
        await store.delete("memory_notes", {})


async def test_works_without_a_database():
    store = ResilientStore(None)
    row = await store.insert("memory_notes", {"content": "x"})
    assert (await store.fetch("memory_notes")).rows == [row]
    assert await store.ping() is False


@pytest.mark.parametrize(
    ("code", "expected"),
    [("503", True), ("57P01", True), ("PGRST002", True), ("", True)]
    + [("23514", False), ("42P01", False), ("PGRST301", False), ("401", False)],
)
def test_is_transient(code, expected):
    assert is_transient(APIError({"code": code})) is expected
