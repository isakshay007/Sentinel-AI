"""Export what a window produced into BigQuery (P4-T1, docs/ml/data.md).

    python -m ml.export metrics --minutes 30          # the last 30 minutes
    python -m ml.export metrics --start 2026-12-22T18:00Z --end 2026-12-22T20:00Z
    python -m ml.export incidents --minutes 30        # needs the window's Postgres (DATABASE_URL)
    python -m ml.export all --minutes 30              # both (the Helm chart's CronJob, every 15 minutes)

Metrics are the Watcher's own PromQL (``backend.telemetry.batch_queries``) run as range queries at one-minute
steps, so a model trains on exactly the values the Watcher sees. Managed Prometheus keeps GKE's system metrics
(CPU, memory, restarts) 6 weeks and the demo's span metrics 24 months, so metrics can be exported after the
cluster is gone; incidents live in the window's Postgres and must be exported before ``down.sh`` deletes it.
Rows are merged on their keys: exporting the same minutes twice changes nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from backend import telemetry
from ml import bq

logger = logging.getLogger(__name__)

STEP_S = 60
CHUNK = timedelta(hours=6)  # well under the API's 11,000 points per series
METRICS = ("up", "cpu_percent", "memory_percent", "response_time_ms", "error_rate", "restarts")
METRIC_SCHEMA = [
    {"name": "ts", "type": "TIMESTAMP"},
    {"name": "service", "type": "STRING"},
    *({"name": m, "type": "FLOAT"} for m in METRICS),
    {"name": "exported_at", "type": "TIMESTAMP"},
]
INCIDENT_SCHEMA = [
    {"name": "id", "type": "STRING"},
    {"name": "service", "type": "STRING"},
    {"name": "source", "type": "STRING"},
    {"name": "title", "type": "STRING"},
    {"name": "severity", "type": "STRING"},
    {"name": "status", "type": "STRING"},
    {"name": "detected_at", "type": "TIMESTAMP"},
    {"name": "resolved_at", "type": "TIMESTAMP"},
    {"name": "root_cause", "type": "STRING"},
    {"name": "metadata", "type": "JSON"},
    {"name": "exported_at", "type": "TIMESTAMP"},
]
EVENT_SCHEMA = [
    {"name": "id", "type": "STRING"},
    {"name": "incident_id", "type": "STRING"},
    {"name": "event_type", "type": "STRING"},
    {"name": "payload", "type": "JSON"},
    {"name": "created_at", "type": "TIMESTAMP"},
]


def minute(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(second=0, microsecond=0)


def chunks(start: datetime, end: datetime, size: timedelta = CHUNK) -> Iterable[tuple[datetime, datetime]]:
    t = start
    while t < end:
        yield t, min(t + size, end)
        t += size


async def metric_rows(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """One row per watched service per minute in [start, end), with whatever of the six values exist."""
    start, end = minute(start), minute(end)
    rows: dict[tuple[str, datetime], dict[str, Any]] = {}
    queries = telemetry.batch_queries()
    now = datetime.now(UTC)
    for a, b in chunks(start, end):
        for metric in METRICS:
            query, label = queries[metric]
            # The range end is inclusive in PromQL; stop one step short so chunks do not overlap.
            series = await telemetry.prom_range_vector(query, label, a.timestamp(), b.timestamp() - STEP_S, STEP_S)
            for service, points in series.items():
                if service not in telemetry.SERVICES:
                    continue
                for ts, value in points:
                    t = minute(datetime.fromtimestamp(ts, UTC))
                    row = rows.setdefault((service, t), {"ts": t, "service": service, "exported_at": now})
                    row[metric] = value
    return [{m: None for m in METRICS} | r for r in sorted(rows.values(), key=lambda r: (r["ts"], r["service"]))]


async def export_metrics(start: datetime, end: datetime) -> int:
    rows = await metric_rows(start, end)
    async with bq.BigQuery() as client:
        return await client.merge("metrics", rows, METRIC_SCHEMA, keys=("ts", "service"))


def _utc(t: datetime | None) -> datetime | None:
    """Postgres stores naive UTC."""
    return t.replace(tzinfo=UTC) if t is not None and t.tzinfo is None else t


def incident_rows(since: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Incidents detected or resolved since ``since`` (with their current state) and events since then."""
    from sqlalchemy import or_

    from backend.database import SessionLocal
    from backend.models import Incident, IncidentEvent

    naive = since.astimezone(UTC).replace(tzinfo=None)
    now = datetime.now(UTC)
    db = SessionLocal()
    try:
        incidents = db.query(Incident).filter(or_(Incident.detected_at >= naive, Incident.resolved_at >= naive)).all()
        events = db.query(IncidentEvent).filter(IncidentEvent.created_at >= naive).all()
        inc_rows = [
            {
                "id": i.id,
                "service": (i.metadata_ or {}).get("service"),
                "source": (i.metadata_ or {}).get("source"),
                "title": i.title,
                "severity": i.severity,
                "status": i.status,
                "detected_at": _utc(i.detected_at),
                "resolved_at": _utc(i.resolved_at),
                "root_cause": i.root_cause,
                "metadata": i.metadata_ or {},
                "exported_at": now,
            }
            for i in incidents
        ]
        ev_rows = [
            {
                "id": e.id,
                "incident_id": e.incident_id,
                "event_type": e.event_type,
                "payload": e.payload or {},
                "created_at": _utc(e.created_at),
            }
            for e in events
        ]
        return inc_rows, ev_rows
    finally:
        db.close()


async def export_incidents(since: datetime) -> tuple[int, int]:
    incidents, events = incident_rows(since)
    async with bq.BigQuery() as client:
        n = await client.merge("incidents", incidents, INCIDENT_SCHEMA, keys=("id",), update=True)
        m = await client.merge("incident_events", events, EVENT_SCHEMA, keys=("id",))
    return n, m


def _when(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


async def run(what: str, start: datetime, end: datetime) -> dict[str, int]:
    out: dict[str, int] = {}
    if what in ("metrics", "all"):
        out["metrics"] = await export_metrics(start, end)
    if what in ("incidents", "all"):
        out["incidents"], out["incident_events"] = await export_incidents(start)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.export", description="Export a window's data to BigQuery")
    parser.add_argument("what", choices=("metrics", "incidents", "all"))
    parser.add_argument("--minutes", type=int, help="the last N minutes (default 30 without --start)")
    parser.add_argument("--start", type=_when, help="ISO time, e.g. 2026-12-22T18:00Z")
    parser.add_argument("--end", type=_when, help="ISO time (default now)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not bq.configured():
        parser.error("SENTINEL_GCP_PROJECT is not set")
    end = args.end or datetime.now(UTC)
    start = args.start or end - timedelta(minutes=args.minutes or 30)
    counts = asyncio.run(run(args.what, start, end))
    print(", ".join(f"{k}: {v} rows" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
