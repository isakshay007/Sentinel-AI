"""The fault journal: every fault injected or recovered, and every labelled session, with its time (P4-T1).

Phase 4's models learn from these records: a minute inside a fault run is labelled with the fault's category,
a minute inside a session but outside every run is normal, and minutes outside any session are not used (a fault
injected by hand and never recorded would otherwise pass as normal). A disruption nobody injected (a Spot node
preempted, a cluster upgrade) is recorded too, after the fact, so its minutes and any fault run it cut short are
left out instead of mislabelled.

Each record goes to a local JSONL file and, when a project is configured, to BigQuery (``fault_events``). A
failure to record never fails the fault itself: it is logged, and ``python -m faults sync`` uploads the local
file later (records are keyed on time and event, so uploading twice changes nothing).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from faults.catalog import Fault

logger = logging.getLogger(__name__)

Event = Literal["inject", "recover", "session_start", "session_end", "disruption_start", "disruption_end"]
LOCAL = Path(
    os.getenv("SENTINEL_FAULT_JOURNAL", Path(__file__).resolve().parent.parent / "data" / "fault_events.jsonl")
)
TABLE = "fault_events"
SCHEMA = [
    {"name": "ts", "type": "TIMESTAMP"},
    {"name": "event", "type": "STRING"},
    {"name": "fault_id", "type": "STRING"},
    {"name": "target", "type": "STRING"},
    {"name": "category", "type": "STRING"},
    {"name": "mechanism", "type": "STRING"},
    {"name": "source", "type": "STRING"},
    {"name": "session_id", "type": "STRING"},
    {"name": "note", "type": "STRING"},
]
KEYS = ("ts", "event")


def entry(
    event: Event,
    fault: Fault | None = None,
    source: str = "cli",
    session_id: str | None = None,
    note: str | None = None,
    ts: datetime | None = None,
) -> dict[str, Any]:
    if event == "session_start" and session_id is None:
        session_id = uuid.uuid4().hex[:12]
    return {
        "ts": (ts or datetime.now(UTC)).isoformat(),
        "event": event,
        "fault_id": fault.id if fault else None,
        "target": fault.target if fault else None,
        "category": fault.category if fault else None,
        "mechanism": fault.mechanism if fault else None,
        "source": source,
        "session_id": session_id,
        "note": note,
    }


def _append(rows: list[dict[str, Any]], path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    except OSError as exc:  # a read-only filesystem in the pod: BigQuery is the record there
        logger.info("fault journal: no local copy (%s)", exc)


async def upload(rows: list[dict[str, Any]]) -> int:
    """Send rows to BigQuery; 0 when no project is configured."""
    from ml import bq

    if not rows or not bq.configured():
        return 0
    async with bq.BigQuery() as client:
        return await client.merge(TABLE, rows, SCHEMA, KEYS)


async def record(
    event: Event,
    fault: Fault | None = None,
    source: str = "cli",
    session_id: str | None = None,
    note: str | None = None,
    path: Path | None = None,
    ts: datetime | None = None,
) -> dict[str, Any]:
    row = entry(event, fault, source, session_id, note, ts)
    _append([row], path or LOCAL)
    try:
        await upload([row])
    except Exception as exc:
        logger.warning(
            "fault journal: %s %s not in BigQuery yet (%s); run python -m faults sync", event, row["fault_id"], exc
        )
    return row


def record_now(
    event: Event,
    fault: Fault | None = None,
    source: str = "cli",
    session_id: str | None = None,
    note: str | None = None,
    path: Path | None = None,
    ts: datetime | None = None,
) -> dict[str, Any]:
    """``record`` for code that is not async (the CLI, the live eval)."""
    return asyncio.run(record(event, fault, source, session_id, note, path, ts))


@asynccontextmanager
async def session(source: str, note: str | None = None, path: Path | None = None) -> AsyncIterator[str]:
    """A labelled session: every minute between its start and end is either inside a recorded fault run or
    normal. Yields the session id to pass to ``record``."""
    sid = uuid.uuid4().hex[:12]
    await record("session_start", source=source, session_id=sid, note=note, path=path)
    try:
        yield sid
    finally:
        await record("session_end", source=source, session_id=sid, note=note, path=path)


def read_local(path: Path | None = None) -> list[dict[str, Any]]:
    p = path or LOCAL
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


async def sync(path: Path | None = None) -> int:
    """Upload the whole local journal (idempotent)."""
    return await upload(read_local(path))
