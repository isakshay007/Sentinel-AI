"""Who does what when two Sentinels run at once (P6-T4): leases on Postgres advisory locks.

During a canary release, and for a moment in every rollout, two backends share one database. Two leases keep them apart:

- ``watcher``: its holder polls, sweeps approvals and picks up incidents nobody works on. The other instance serves the
  API and keeps watching silently, so it can take over within seconds and shows that its Watcher works.
- ``incident:<id>``: held while a process moves that incident forward. An approval may arrive at either instance, and
  the one that got it does the work.

An advisory lock belongs to its database connection: a process that dies, or loses the database, loses its leases at
once and without anybody cleaning up. A process that loses the connection in the middle of an incident may go on for
some seconds next to the one that took over; the Executor's idempotency keys keep an action from running twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import psycopg

logger = logging.getLogger(__name__)

WATCHER = "watcher"
# A dead peer is noticed after about 25 s without an answer, on both sides of a broken network
CONNECTION: dict[str, Any] = {
    "application_name": "sentinel-leases",
    "connect_timeout": 5,
    "keepalives": 1,
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
}


class Leases:
    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo
        self.held: set[str] = set()
        self._conn: psycopg.AsyncConnection[Any] | None = None
        self._lock = asyncio.Lock()  # one statement at a time on the connection

    async def _ask(self, sql: str, *args: Any) -> Any:
        if self._conn is None or self._conn.closed:
            self.held.clear()
            self._conn = await psycopg.AsyncConnection.connect(self.conninfo, autocommit=True, **CONNECTION)
        row = await (await self._conn.execute(sql, args)).fetchone()
        return row[0] if row else None

    async def take(self, name: str) -> bool:
        """Whether this process holds the lease now, taking it if nobody does. False when the database is away: what
        was held is lost with the connection."""
        async with self._lock:
            try:
                if name in self.held:
                    await self._ask("SELECT 1")
                    if name in self.held:  # not after a reconnect
                        return True
                if await self._ask("SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", f"sentinel:{name}"):
                    self.held.add(name)
                    return True
                return False
            except (psycopg.Error, OSError) as exc:
                logger.warning("[LEASES] database away, %d lease(s) lost: %s", len(self.held), str(exc)[:120])
                await self._forget()
                return False

    async def drop(self, name: str) -> None:
        async with self._lock:
            if name not in self.held:
                return
            self.held.discard(name)
            try:
                await self._ask("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", f"sentinel:{name}")
            except (psycopg.Error, OSError):
                await self._forget()

    async def close(self) -> None:
        async with self._lock:
            await self._forget()

    async def _forget(self) -> None:
        self.held.clear()
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(psycopg.Error, OSError):
                await conn.close()
