"""Labelled service-minutes from BigQuery (P4-T3; tables in docs/ml/data.md).

Every metrics row inside a labelled session gets a label:
- the fault's category, on the faulted service from inject until LAG after recover (the 5-minute rate windows
  keep showing a fault that long);
- ``other_fault`` on every other service in that span: a cascade is real, so these minutes are neither normal
  training data nor false alarms;
- ``normal`` otherwise, except in a session's first SETTLE minutes: a session can start right after the demo was
  deployed, and its cold start (errors and slow requests for a few minutes) is not what normal looks like.
Rows outside every session stay unlabelled (``None``) and are not used, and so do the minutes of a recorded
disruption (a Spot node preempted: every pod went down, though the metrics barely show it) and every minute of a
fault run one cut short (it began before the recover): its label would describe a fault that never ran its course.

``python -m ml.dataset`` caches the rows under data/cache/ so training runs offline after one download.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

LAG = timedelta(minutes=5)
SETTLE = timedelta(minutes=10)
CACHE = Path(__file__).resolve().parent.parent / "data" / "cache" / "dataset.json"
METRIC_COLUMNS = ("up", "cpu_percent", "memory_percent", "response_time_ms", "error_rate", "restarts")


@dataclass(frozen=True)
class Run:
    fault_id: str
    target: str
    category: str
    start: datetime
    end: datetime
    session_id: str | None
    source: str

    def covers(self, t: datetime, lag: timedelta = LAG) -> bool:
        return self.start <= t < self.end + lag

    @property
    def key(self) -> str:
        return f"{self.fault_id}@{self.start.isoformat()}"


@dataclass
class Dataset:
    rows: list[dict[str, Any]]  # metrics rows with label, run, session added; sorted by service, then ts
    runs: list[Run]
    sessions: dict[str, tuple[datetime, datetime, str]] = field(default_factory=dict)  # id -> start, end, source
    incidents: list[dict[str, Any]] = field(default_factory=list)  # the incidents table (time to recover)

    def labelled(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["label"] is not None]

    def by_service(self) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        for r in self.rows:
            out.setdefault(r["service"], []).append(r)
        return out


def _t(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, int | float):
        return datetime.fromtimestamp(float(value), UTC)
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def sessions_of(events: Sequence[dict[str, Any]]) -> dict[str, tuple[datetime, datetime, str]]:
    starts = {e["session_id"]: e for e in events if e["event"] == "session_start" and e.get("session_id")}
    ends = {e["session_id"]: e for e in events if e["event"] == "session_end" and e.get("session_id")}
    return {
        sid: (_t(s["ts"]), _t(ends[sid]["ts"]), str(s.get("source")))
        for sid, s in starts.items()
        if sid in ends and _t(ends[sid]["ts"]) > _t(s["ts"])
    }


def disruptions_of(events: Sequence[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    """Each disruption_start paired with the next disruption_end."""
    ordered = sorted((e for e in events if e["event"].startswith("disruption_")), key=lambda e: _t(e["ts"]))
    out = []
    for i, e in enumerate(ordered):
        if e["event"] == "disruption_start":
            end = next((_t(x["ts"]) for x in ordered[i + 1 :] if x["event"] == "disruption_end"), None)
            if end is not None:
                out.append((_t(e["ts"]), end))
    return out


def runs_of(events: Sequence[dict[str, Any]]) -> list[Run]:
    """Each inject paired with the next recover of the same fault (the fault_runs view, in Python)."""
    ordered = sorted(events, key=lambda e: _t(e["ts"]))
    runs = []
    for i, e in enumerate(ordered):
        if e["event"] != "inject":
            continue
        end = next(
            (_t(r["ts"]) for r in ordered[i + 1 :] if r["event"] == "recover" and r["fault_id"] == e["fault_id"]),
            None,
        )
        if end is not None:
            runs.append(
                Run(
                    e["fault_id"],
                    e["target"],
                    e["category"],
                    _t(e["ts"]),
                    end,
                    e.get("session_id"),
                    str(e.get("source")),
                )
            )
    return runs


def label(
    rows: Sequence[dict[str, Any]], events: Sequence[dict[str, Any]], incidents: Sequence[dict[str, Any]] = ()
) -> Dataset:
    sessions = sessions_of(events)
    disrupted = [(a, b + LAG) for a, b in disruptions_of(events)]
    runs: list[Run] = []
    spoiled: list[Run] = []
    for run in runs_of(events):
        cut = any(run.start < b and a < run.end for a, b in disrupted)  # the fault itself, not its lag
        (spoiled if cut else runs).append(run)
    void = disrupted + [(run.start, run.end + LAG) for run in spoiled]
    out = []
    for raw in rows:
        r = {k: raw.get(k) for k in ("ts", "service", *METRIC_COLUMNS)}
        t = _t(r["ts"])
        r["ts"] = t
        session, settling = next(
            ((sid, t < a + SETTLE) for sid, (a, b, _) in sessions.items() if a <= t < b), (None, False)
        )
        own = next((run for run in runs if run.target == r["service"] and run.covers(t)), None)
        other = own is None and any(run.covers(t) for run in runs)
        if session is None or any(a <= t < b for a, b in void):
            r["label"] = None
            own = None
        elif own is not None:
            r["label"] = own.category
        elif other:
            r["label"] = "other_fault"
        elif settling:
            r["label"] = None
        else:
            r["label"] = "normal"
        r["run"] = own.key if own else None
        # By any recorded fault, whatever its session: the evaluation's recordings (P5-T1) are journalled without
        # one, so their minutes are never training data, but they are not normal either (ml/drift.py)
        r["faulted"] = any(run.covers(t) for run in (*runs, *spoiled))
        r["session"] = session
        out.append(r)
    out.sort(key=lambda r: (r["service"], r["ts"]))
    found = [
        {
            **i,
            "detected_at": _t(i["detected_at"]) if i.get("detected_at") else None,
            "resolved_at": _t(i["resolved_at"]) if i.get("resolved_at") else None,
        }
        for i in incidents
    ]
    return Dataset(out, runs, sessions, found)


class Split(NamedTuple):
    train: list[dict[str, Any]]  # fit the detectors
    calibration: list[dict[str, Any]]  # set their thresholds
    test: list[dict[str, Any]]  # count false alarms: never used to fit or calibrate any version


def split(rows: Sequence[dict[str, Any]]) -> Split:
    """Normal minutes into train, calibration and test by 30-minute block of a service (neighbouring minutes are
    nearly the same, so a split by minute would leak). A stable hash sends 3 blocks in 5 to train and 1 each to
    calibration and test, so every version of a model sees the same test blocks."""
    out = Split([], [], [])
    for r in rows:
        if r["label"] != "normal":
            continue
        block = f"{r['service']}|{int(r['ts'].timestamp() // 1800)}"
        bucket = int(hashlib.sha256(block.encode()).hexdigest(), 16) % 5
        (out.test if bucket == 0 else out.calibration if bucket == 1 else out.train).append(r)
    return out


async def download() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    from ml import bq

    async with bq.BigQuery() as client:
        metrics = await client.query(f"SELECT * FROM {bq.table_ref('metrics')} ORDER BY service, ts")  # noqa: S608
        events = await client.query(f"SELECT * FROM {bq.table_ref('fault_events')} ORDER BY ts")  # noqa: S608
        columns = "id, service, status, detected_at, resolved_at, metadata"
        incidents = await client.query(f"SELECT {columns} FROM {bq.table_ref('incidents')}")  # noqa: S608
    return metrics, events, incidents


def _json(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def save_cache(
    metrics: list[dict[str, Any]],
    events: list[dict[str, Any]],
    path: Path = CACHE,
    incidents: list[dict[str, Any]] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "metrics": [{k: _json(v) for k, v in r.items()} for r in metrics],
        "events": [{k: _json(v) for k, v in e.items()} for e in events],
        "incidents": [{k: _json(v) for k, v in i.items()} for i in incidents or []],
    }
    path.write_text(json.dumps(data))


def load(path: Path = CACHE) -> Dataset:
    data = json.loads(path.read_text())
    return label(data["metrics"], data["events"], data.get("incidents", []))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.dataset", description="Download and cache the dataset")
    parser.add_argument("--out", type=Path, default=CACHE)
    args = parser.parse_args(argv)
    metrics, events, incidents = asyncio.run(download())
    save_cache(metrics, events, args.out, incidents)
    ds = label(metrics, events, incidents)
    counts: dict[str, int] = {}
    for r in ds.rows:
        counts[str(r["label"])] = counts.get(str(r["label"]), 0) + 1
    print(
        f"{len(ds.rows)} rows, {len(ds.runs)} fault runs, {len(ds.sessions)} sessions, {len(ds.incidents)} incidents;"
        f" labels: {counts}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
