"""Backfill the fault journal from the live eval results of the December 2026 GKE windows (P4-T1).

    uv run python -m ml.backfill [--results evaluation/results] [--dry-run]

Each results file is one labelled session (first scenario start to the file's timestamp); each scenario is one
fault run. The eval started a run a few seconds before it injected and wrote ``completed_at`` right after it
recovered, so both are good to the minute. Older runs that timed out before detection have no
``completed_at``: their recovery is placed just before the next scenario started (the eval waited
STABILISE_WAIT between scenarios), or at the file's timestamp for the last one. Runs whose fault never went in
(the backend could not list incidents, or the injection failed) are skipped.

Only windows on the OpenTelemetry Demo count (files from 2026-12-20 on); the March files were the v1 stack.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from evaluation.live_eval import LIVE_SCENARIOS, STABILISE_WAIT
from faults import catalog, journal

RESULTS = Path(__file__).resolve().parent.parent / "evaluation" / "results"
FIRST = datetime(2026, 12, 20, tzinfo=UTC)
NOT_INJECTED = ("Backend did not list", "Injection failed")
FAULT_OF = {s["name"]: s["fault"] for s in LIVE_SCENARIOS}


def _t(text: str) -> datetime:
    t = datetime.fromisoformat(text)
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def rows_from(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text())
    end = _t(data["timestamp"])
    runs = [s for s in data.get("scenarios", []) if s.get("started_at")]
    if not runs or end < FIRST:
        return []
    sid = "bf" + hashlib.sha256(path.name.encode()).hexdigest()[:10]
    note = f"live_eval {path.name}, remediation on"
    rows = [journal.entry("session_start", source="backfill", session_id=sid, note=note, ts=_t(runs[0]["started_at"]))]
    for i, run in enumerate(runs):
        if any(e.startswith(NOT_INJECTED) for e in run.get("errors", [])):
            continue
        fault = catalog.get(run.get("fault") or FAULT_OF[run["scenario"]])
        started = _t(run["started_at"])
        if run.get("completed_at"):
            ended, how = _t(run["completed_at"]), None
        else:
            following = _t(runs[i + 1]["started_at"]) - timedelta(seconds=STABILISE_WAIT) if i + 1 < len(runs) else end
            ended, how = following, "recover time estimated"
        rows.append(journal.entry("inject", fault, source="backfill", session_id=sid, note=note, ts=started))
        rows.append(journal.entry("recover", fault, source="backfill", session_id=sid, note=how or note, ts=ended))
    rows.append(journal.entry("session_end", source="backfill", session_id=sid, note=note, ts=end))
    return rows


def incidents_from(path: Path) -> list[dict[str, Any]]:
    """The incidents Sentinel opened in a live eval, as the incidents table holds them (P4-T4's time-to-recover
    data): detected at start + detection time, resolved at start + total time when the run resolved."""
    data = json.loads(path.read_text())
    out = []
    for run in data.get("scenarios", []):
        if not run.get("started_at") or not run.get("incident_id") or _t(run["started_at"]) < FIRST:
            continue
        started = _t(run["started_at"])
        detected = started + timedelta(seconds=float(run.get("detection_time_s") or 0))
        resolved = run.get("final_status") == "resolved" and run.get("total_time_s")
        out.append(
            {
                "id": run["incident_id"],
                "service": run.get("target"),
                "source": "backfill",
                "title": f"live eval {run.get('scenario')}",
                "severity": None,
                "status": run.get("final_status"),
                "detected_at": detected,
                "resolved_at": started + timedelta(seconds=float(run["total_time_s"])) if resolved else None,
                "root_cause": run.get("root_cause_found"),
                "metadata": {
                    "fault": run.get("fault"),
                    "results": path.name,
                    "detection_time_s": run.get("detection_time_s"),
                },
                "exported_at": datetime.now(UTC),
            }
        )
    return out


def rows(results: Path = RESULTS) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(results.glob("live_eval_*.json")):
        out += rows_from(path)
    return out


async def _merge_incidents(incidents: list[dict[str, Any]]) -> int:
    from ml import bq
    from ml.export import INCIDENT_SCHEMA

    async with bq.BigQuery() as client:
        return await client.merge("incidents", incidents, INCIDENT_SCHEMA, keys=("id",), update=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.backfill", description=__doc__.split("\n")[0])
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    found = rows(args.results)
    runs = sum(1 for r in found if r["event"] == "inject")
    sessions = sum(1 for r in found if r["event"] == "session_start")
    print(f"{sessions} sessions, {runs} fault runs")
    incidents = [i for path in sorted(args.results.glob("live_eval_*.json")) for i in incidents_from(path)]
    print(f"{len(incidents)} incidents, {sum(1 for i in incidents if i['resolved_at'])} resolved")
    if not args.dry_run:
        print(f"uploaded {asyncio.run(journal.upload(found))} records")
        print(f"merged {asyncio.run(_merge_incidents(incidents))} incidents")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
