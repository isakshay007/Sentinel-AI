"""Who does what when two Sentinels run at once (P6-T4, ADR-0012): leases on Postgres advisory locks.

During a canary release, and for a moment in every rollout, two backends share one database. Two leases keep them apart:

- ``watcher``: its holder polls, sweeps approvals and picks up incidents nobody works on. The other instance serves the
  API and keeps watching silently, so it can take over within seconds and shows that its Watcher works.
- ``incident:<id>``: held while a process moves that incident forward.

An advisory lock belongs to its database connection, so a process that dies loses its leases without anybody cleaning up.
A connection also breaks for less: ``take`` then connects again and takes back what was held, unless another process
was quicker. A machine that vanishes says no goodbye; the keepalives below, set on both ends, find that out in 25 s
(the server's own default is two hours).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import psycopg

logger = logging.getLogger(__name__)

WATCHER = "watcher"
ANSWER_WITHIN = 10.0  # seconds for one statement; after that the connection counts as dead
CONNECTION: dict[str, Any] = {
    "application_name": "sentinel-leases",
    "connect_timeout": 5,
    "keepalives": 1,
    "keepalives_idle": 10,
    "keepalives_interval": 5,
    "keepalives_count": 3,
    "tcp_user_timeout": 25_000,
    # The same on the server's end: it is the one that has to notice a client that is gone
    "options": "-c tcp_keepalives_idle=10 -c tcp_keepalives_interval=5 -c tcp_keepalives_count=3",
}
LOCK = "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))"
UNLOCK = "SELECT pg_advisory_unlock(hashtextextended(%s, 0))"


class Away(Exception):
    """The database does not answer: nobody can say who holds a lease."""


class Leases:
    def __init__(self, conninfo: str) -> None:
        self.conninfo = conninfo
        self.held: set[str] = set()
        self._conn: psycopg.AsyncConnection[Any] | None = None
        self._lock = asyncio.Lock()  # one statement at a time on the connection

    async def take(self, name: str) -> bool:
        """Whether this process holds the lease now, taking it if nobody does; False: another process has it. Raises
        ``Away`` without a database. Asking for a lease that is held checks that it still is."""
        had = name in self.held
        work = asyncio.ensure_future(self._take(name))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            if not had:  # nobody is left to give it back
                work.add_done_callback(lambda _: asyncio.ensure_future(self.drop(name)))
            raise

    async def drop(self, name: str) -> None:
        await asyncio.shield(self._drop(name))

    async def close(self) -> None:
        async with self._lock:
            self.held.clear()
            await self._hang_up()

    async def _take(self, name: str) -> bool:
        async with self._lock:
            if name in self.held:
                await self._ask("SELECT 1")  # a broken connection comes back with what could be taken back
                if name in self.held:
                    return True
            if await self._ask(LOCK, f"sentinel:{name}"):
                self.held.add(name)
                return True
            return False

    async def _drop(self, name: str) -> None:
        async with self._lock:
            if name in self.held:
                self.held.discard(name)
                with contextlib.suppress(Away):  # then the lock is gone with the connection
                    await self._ask(UNLOCK, f"sentinel:{name}")

    async def _ask(self, sql: str, *args: Any) -> Any:
        """One statement; after a broken connection once more on a new one."""
        for last in (False, True):
            try:
                async with asyncio.timeout(ANSWER_WITHIN):
                    if self._conn is None or self._conn.closed:
                        await self._connect()
                    return await self._value(sql, *args)
            except (psycopg.Error, OSError, TimeoutError) as exc:
                await self._hang_up()
                if last:
                    self.held.clear()
                    raise Away(str(exc)[:160] or type(exc).__name__) from exc

    async def _value(self, sql: str, *args: Any) -> Any:
        assert self._conn is not None  # noqa: S101 - for the type checker; _ask connects first
        row = await (await self._conn.execute(sql, args)).fetchone()
        return row[0] if row else None

    async def _connect(self) -> None:
        self._conn = await psycopg.AsyncConnection.connect(self.conninfo, autocommit=True, **CONNECTION)
        for name in sorted(self.held):
            if not await self._value(LOCK, f"sentinel:{name}"):
                logger.warning("[LEASES] %s went to another process while the connection was broken", name)
                self.held.discard(name)

    async def _hang_up(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(psycopg.Error, OSError):
                await conn.close()
