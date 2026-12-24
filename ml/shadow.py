"""The challenger in shadow (P4-T7): every time the Watcher asks the champion about a service, the challenger is
scored on the same minutes; only the champion decides. One row per service and minute goes to the BigQuery table
``shadow``, buffered and merged every few minutes (load jobs are free; a table takes 1,500 a day), and the
training pipeline's promotion gate reads the challenger's record from it (ml/promotion.py).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA = [
    {"name": "ts", "type": "TIMESTAMP", "mode": "REQUIRED"},
    {"name": "service", "type": "STRING", "mode": "REQUIRED"},
    {"name": "champion_version", "type": "STRING", "mode": "NULLABLE"},
    {"name": "challenger_version", "type": "STRING", "mode": "REQUIRED"},
    {"name": "champion_score", "type": "FLOAT", "mode": "NULLABLE"},
    {"name": "champion_alarm", "type": "BOOLEAN", "mode": "NULLABLE"},
    {"name": "challenger_score", "type": "FLOAT", "mode": "NULLABLE"},
    {"name": "challenger_alarm", "type": "BOOLEAN", "mode": "NULLABLE"},
    {"name": "recorded_at", "type": "TIMESTAMP", "mode": "NULLABLE"},
]
KEYS = ("ts", "service", "challenger_version")
MAX_BUFFER = 5000  # minutes kept while BigQuery cannot be reached; the oldest go first

_buffer: dict[tuple[str, str, str], dict[str, Any]] = {}


def observe(
    service: str,
    minute: datetime,
    champion_version: str | None,
    champion: tuple[float, bool],
    challenger_version: str,
    challenger: tuple[float, bool],
) -> None:
    """Keep the latest verdicts of this service-minute (the Watcher asks several times a minute)."""
    key = (minute.isoformat(), service, challenger_version)
    _buffer[key] = {
        "ts": minute,
        "service": service,
        "champion_version": champion_version,
        "challenger_version": challenger_version,
        "champion_score": round(champion[0], 6),
        "champion_alarm": champion[1],
        "challenger_score": round(challenger[0], 6),
        "challenger_alarm": challenger[1],
        "recorded_at": datetime.now(UTC),
    }
    while len(_buffer) > MAX_BUFFER:
        _buffer.pop(next(iter(_buffer)))


def pending() -> list[dict[str, Any]]:
    return list(_buffer.values())


async def flush() -> int:
    """Merge the buffered minutes into BigQuery; the buffer empties only when that worked."""
    from ml import bq

    rows = pending()
    if not rows or not bq.configured():
        return 0
    async with bq.BigQuery() as client:
        n = await client.merge("shadow", rows, SCHEMA, keys=KEYS, update=True)
    for r in rows:
        _buffer.pop((r["ts"].isoformat(), r["service"], r["challenger_version"]), None)
    return n


async def record(challenger_version: str) -> dict[str, Any]:
    """The challenger's live record against the champion: minutes seen and alarms raised by one but not the other."""
    from ml import bq

    counts = (
        "COUNT(*) AS polls,"
        " COUNTIF(champion_alarm AND NOT challenger_alarm) AS champion_only_alarms,"
        " COUNTIF(challenger_alarm AND NOT champion_alarm) AS challenger_only_alarms,"
        " COUNTIF(champion_alarm AND challenger_alarm) AS both_alarms"
    )
    sql = f"SELECT {counts} FROM {bq.table_ref('shadow')} WHERE challenger_version = @version"  # noqa: S608
    async with bq.BigQuery() as client:
        rows = await client.query(sql, {"version": challenger_version})
    return {**(rows[0] if rows else {"polls": 0}), "challenger_version": challenger_version}
