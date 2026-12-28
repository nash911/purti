"""Supabase access that never interrupts a call.

`ResilientStore` does not raise when the database is slow or down. Reads fall back to
rows seen earlier in this process, and writes are queued and replayed in order.
"""

import asyncio
import logging
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import uuid4

import httpx
from postgrest.exceptions import APIError

from supabase import AsyncClient, AsyncClientOptions, acreate_client

from .config import Settings

logger = logging.getLogger(__name__)

Row = dict[str, Any]
Filters = Mapping[str, Any]

_KEEP_WARM_SECONDS = 30
_NOBODY = "00000000-0000-0000-0000-000000000000"

# Tables whose primary key is not a client-generated uuid named "id".
_KEY_COLUMNS = {"call_events": "event_uid"}

# HTTP 5xx, SQLSTATE and PostgREST codes that mean "try again later", not "bad request".
_TRANSIENT_CODES = ("08", "40001", "40P01", "50", "52", "53", "57", "58", "PGRST00")


def key_column(table: str) -> str:
    return _KEY_COLUMNS.get(table, "id")


def is_transient(error: BaseException) -> bool:
    """Whether retrying could succeed. Unknown errors count as transient."""
    if isinstance(error, APIError):
        code = str(error.code or "")
        return not code or code.startswith(_TRANSIENT_CODES)
    return True


class Backend(Protocol):
    async def select(
        self, table: str, filters: Filters, order_by: str | None, desc: bool, limit: int | None
    ) -> list[Row]: ...
    async def upsert(self, table: str, row: Row) -> None: ...
    async def update(self, table: str, filters: Filters, values: Row) -> None: ...
    async def delete(self, table: str, filters: Filters) -> None: ...


class SupabaseBackend:
    """Talks to Supabase with the service-role key, so it is for server-side use only."""

    def __init__(self, url: str, key: str, timeout: float):
        self._url, self._key, self._timeout = url, key, timeout
        self._client: AsyncClient | None = None

    async def _table(self, name: str):
        if self._client is None:
            options = AsyncClientOptions(
                postgrest_client_timeout=self._timeout,
                postgrest_client_retry=False,
                auto_refresh_token=False,
                persist_session=False,
                # A new connection can take a second, so keep it between calls.
                httpx_client=httpx.AsyncClient(
                    http2=True,
                    timeout=self._timeout,
                    follow_redirects=True,
                    limits=httpx.Limits(keepalive_expiry=4 * _KEEP_WARM_SECONDS),
                ),
            )
            self._client = await acreate_client(self._url, self._key, options)
        return self._client.table(name)

    async def select(self, table, filters, order_by, desc, limit):
        query = (await self._table(table)).select("*")
        for column, value in filters.items():
            query = query.eq(column, value)
        if order_by:
            query = query.order(order_by, desc=desc)
        if limit is not None:
            query = query.limit(limit)
        return (await query.execute()).data

    async def upsert(self, table, row):
        await (await self._table(table)).upsert(row, on_conflict=key_column(table)).execute()

    async def update(self, table, filters, values):
        query = (await self._table(table)).update(values)
        for column, value in filters.items():
            query = query.eq(column, value)
        await query.execute()

    async def delete(self, table, filters):
        query = (await self._table(table)).delete()
        for column, value in filters.items():
            query = query.eq(column, value)
        await query.execute()


@dataclass
class FetchResult:
    rows: list[Row]
    source: Literal["db", "memory"]


@dataclass
class _Write:
    kind: Literal["upsert", "update", "delete"]
    table: str
    filters: Row
    values: Row

    def apply_to(self, rows: "OrderedDict[str, Row]") -> None:
        """Replay this write on in-memory rows."""
        if self.kind == "upsert":
            key = str(self.values[key_column(self.table)])
            rows[key] = {**rows.get(key, {}), **self.values}
            return
        for key in [k for k, row in rows.items() if _matches(row, self.filters)]:
            if self.kind == "update":
                rows[key] = {**rows[key], **self.values}
            else:
                del rows[key]


def _matches(row: Row, filters: Filters) -> bool:
    return all(str(row.get(column)) == str(value) for column, value in filters.items())


class ResilientStore:
    def __init__(
        self,
        backend: Backend | None,
        *,
        timeout: float = 2.0,
        cooldown: float = 5.0,
        max_queue: int = 5000,
        max_cached_rows: int = 2000,
    ):
        """`backend=None` runs purely in memory, for when Supabase is not configured."""
        self._backend = backend
        self._timeout = timeout
        self._cooldown = cooldown
        self._max_queue = max_queue
        self._max_cached_rows = max_cached_rows
        self._memory: dict[str, OrderedDict[str, Row]] = {}
        self._queue: deque[_Write] = deque()
        self._write_lock = asyncio.Lock()
        self._down_until = 0.0
        self._last_used = -_KEEP_WARM_SECONDS
        self._flush_task: asyncio.Task | None = None

    @property
    def pending_writes(self) -> int:
        return len(self._queue)

    # --- lifecycle ---

    async def start(self) -> None:
        if self._backend is not None and self._flush_task is None:
            self._flush_task = asyncio.create_task(self._flush_forever())

    async def stop(self) -> None:
        if self._flush_task is not None:
            self._flush_task.cancel()
            await asyncio.gather(self._flush_task, return_exceptions=True)
            self._flush_task = None
        await self.flush()
        if self._queue:
            logger.error("Shutting down with %d database writes unsaved", len(self._queue))

    async def ping(self) -> bool:
        """Check the database itself, ignoring the cooldown."""
        if self._backend is None:
            return False
        try:
            await self._attempt(self._backend.select("elders", {"id": _NOBODY}, None, False, 1))
        except Exception as error:
            logger.warning("Database health check failed: %s", type(error).__name__)
            return False
        return True

    # --- reads ---

    async def fetch(
        self,
        table: str,
        filters: Filters | None = None,
        *,
        order_by: str | None = None,
        desc: bool = False,
        limit: int | None = None,
    ) -> FetchResult:
        filters = dict(filters or {})
        if self._available():
            try:
                rows = await self._attempt(
                    self._backend.select(table, filters, order_by, desc, limit)
                )
            except Exception as error:
                self._note_failure("read", table, error)
            else:
                return FetchResult(self._merge(table, filters, rows, order_by, desc, limit), "db")
        cached = list(self._memory.get(table, {}).values())
        found = [dict(row) for row in cached if _matches(row, filters)]
        return FetchResult(_sorted(found, order_by, desc)[:limit], "memory")

    def _merge(self, table, filters, rows, order_by, desc, limit) -> list[Row]:
        """Remember fetched rows, then replay queued writes the database has not seen."""
        key = key_column(table)
        merged = OrderedDict((str(row[key]), dict(row)) for row in rows)
        pending = [write for write in self._queue if write.table == table]
        for write in pending:
            write.apply_to(merged)
        for row_key, row in merged.items():
            self._remember(table, row_key, row)
        result = [dict(row) for row in merged.values() if _matches(row, filters)]
        return _sorted(result, order_by, desc)[:limit] if pending else result

    # --- writes ---

    async def insert(self, table: str, row: Row) -> Row:
        """Save a row, giving it an id if it has none. Safe to retry after a timeout."""
        row = {key_column(table): str(uuid4()), **row}
        await self._write(_Write("upsert", table, {}, row))
        return row

    async def update(self, table: str, filters: Filters, values: Row) -> None:
        await self._write(_Write("update", table, _required(filters), dict(values)))

    async def delete(self, table: str, filters: Filters) -> None:
        await self._write(_Write("delete", table, _required(filters), {}))

    async def _write(self, write: _Write) -> None:
        rows = self._memory.setdefault(write.table, OrderedDict())
        write.apply_to(rows)
        self._trim(rows)
        if self._backend is None:
            return
        if len(self._queue) >= self._max_queue:
            dropped = self._queue.popleft()
            logger.error("Write queue full, dropped oldest write to %s", dropped.table)
        # Everything goes through the queue, so writes reach the database in order.
        self._queue.append(write)
        await self.flush()

    async def flush(self) -> None:
        """Send queued writes until the queue is empty or the database is unavailable."""
        async with self._write_lock:
            while self._queue and self._available():
                write = self._queue[0]
                try:
                    await self._attempt(self._send(write))
                except Exception as error:
                    if is_transient(error):
                        self._note_failure(write.kind, write.table, error)
                        return
                    # Retrying a rejected write would block every write behind it.
                    code = getattr(error, "code", type(error).__name__)
                    logger.error("Database rejected %s on %s: %s", write.kind, write.table, code)
                if self._queue and self._queue[0] is write:
                    self._queue.popleft()

    def _send(self, write: _Write) -> Awaitable[None]:
        if write.kind == "upsert":
            return self._backend.upsert(write.table, write.values)
        if write.kind == "update":
            return self._backend.update(write.table, write.filters, write.values)
        return self._backend.delete(write.table, write.filters)

    async def _flush_forever(self) -> None:
        while True:
            if time.monotonic() - self._last_used >= _KEEP_WARM_SECONDS:
                await self.ping()
            await asyncio.sleep(max(self._cooldown, 0.05))
            await self.flush()

    # --- helpers ---

    async def _attempt(self, operation: Awaitable[Any]) -> Any:
        self._last_used = time.monotonic()
        return await asyncio.wait_for(operation, self._timeout)

    def _available(self) -> bool:
        """During an outage, skip the database briefly so callers do not wait each time."""
        return self._backend is not None and time.monotonic() >= self._down_until

    def _note_failure(self, action: str, table: str, error: Exception) -> None:
        if is_transient(error):
            self._down_until = time.monotonic() + self._cooldown
        # Log the type only: error details can contain personal data.
        logger.warning("Database %s on %s failed: %s", action, table, type(error).__name__)

    def _remember(self, table: str, row_key: str, row: Row) -> None:
        rows = self._memory.setdefault(table, OrderedDict())
        rows[row_key] = row
        rows.move_to_end(row_key)
        self._trim(rows)

    def _trim(self, rows: "OrderedDict[str, Row]") -> None:
        while len(rows) > self._max_cached_rows:
            rows.popitem(last=False)


def _required(filters: Filters) -> Row:
    if not filters:
        raise ValueError("Refusing to change every row: filters are required")
    return dict(filters)


def _sorted(rows: list[Row], order_by: str | None, desc: bool) -> list[Row]:
    if order_by is None:
        return rows
    present = [row for row in rows if row.get(order_by) is not None]
    missing = [row for row in rows if row.get(order_by) is None]
    return sorted(present, key=lambda row: row[order_by], reverse=desc) + missing


def create_store(settings: Settings) -> ResilientStore:
    if not settings.supabase_url or settings.supabase_service_role_key is None:
        logger.warning("Supabase is not configured: data will be kept in memory only")
        return ResilientStore(None)
    timeout = 2.0
    backend = SupabaseBackend(
        settings.supabase_url, settings.supabase_service_role_key.get_secret_value(), timeout
    )
    return ResilientStore(backend, timeout=timeout)
