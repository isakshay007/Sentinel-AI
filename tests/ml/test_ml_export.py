"""P4-T1: BigQuery client, metrics and incident export, fault journal, collector and December backfill."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from backend import models as _models  # noqa: F401 - registers the tables the db fixture empties
from backend import telemetry
from faults import catalog, journal
from ml import backfill, bq, collect, export
from tests.ml.fake_bigquery import FakeBigQuery

T0 = datetime(2026, 12, 22, 18, 0, tzinfo=UTC)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBigQuery:
    """BigQuery and Managed Prometheus in memory. Prometheus answers every range query with one series per
    service: value = minutes since T0 (so each metric of each minute is distinct and checkable)."""
    bigquery = FakeBigQuery()
    monkeypatch.setattr(telemetry, "PROJECT", "test-project")
    monkeypatch.setattr(bq, "configured", lambda: True)
    monkeypatch.setattr(bq, "POLL_S", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "bigquery.googleapis.com":
            return bigquery.handler(request)
        p = request.url.params
        start, end, step = float(p["start"]), float(p["end"]), int(p["step"].rstrip("s"))
        label = (
            "job"
            if "span_metrics" in p["query"]
            else ("k8s_deployment_name" if "deployment_available" in p["query"] else "container_name")
        )
        result = []
        for svc in ("checkout", "payment", "not-watched"):
            name = f"opentelemetry-demo/{svc}" if label == "job" else svc
            values = [[t, str((t - T0.timestamp()) / 60)] for t in range(int(start), int(end) + 1, step)]
            result.append({"metric": {label: name}, "values": values})
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": result}})

    async def client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(telemetry, "_async_client", client)
    return bigquery


# --- metrics ---------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_one_row_per_watched_service_and_minute_with_all_six_values(fake: FakeBigQuery) -> None:
    rows = await export.metric_rows(T0, T0 + timedelta(minutes=5))
    assert {r["service"] for r in rows} == {"checkout", "payment"}  # not-watched is dropped
    assert len(rows) == 10  # 5 minutes x 2 services: the range end is exclusive
    first = rows[0]
    assert first["ts"] == T0 and all(first[m] == 0.0 for m in export.METRICS)


@pytest.mark.anyio
async def test_exporting_the_same_minutes_twice_leaves_one_row_each(fake: FakeBigQuery) -> None:
    await export.export_metrics(T0, T0 + timedelta(minutes=10))
    await export.export_metrics(T0 + timedelta(minutes=5), T0 + timedelta(minutes=15))  # overlaps 5 minutes
    stored = fake.tables["metrics"]
    keys = [(r["ts"], r["service"]) for r in stored]
    assert len(keys) == len(set(keys)) == 30
    assert not [t for t in fake.tables if t.startswith("_load_")]  # scratch tables are dropped


@pytest.mark.anyio
async def test_long_ranges_go_in_chunks_without_gaps_or_overlap(fake: FakeBigQuery) -> None:
    rows = await export.metric_rows(T0, T0 + timedelta(hours=13))
    minutes = sorted({r["ts"] for r in rows})
    assert len(minutes) == 13 * 60
    assert all(b - a == timedelta(minutes=1) for a, b in itertools.pairwise(minutes))


def test_chunks_cover_the_range_exactly() -> None:
    parts = list(export.chunks(T0, T0 + timedelta(hours=7), timedelta(hours=3)))
    assert parts[0][0] == T0 and parts[-1][1] == T0 + timedelta(hours=7) and len(parts) == 3


# --- incidents -------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_incidents_update_in_place_and_events_are_added_once(fake: FakeBigQuery, db) -> None:
    from backend.database import SessionLocal
    from backend.models import Incident, IncidentEvent

    naive = (datetime.now(UTC) - timedelta(minutes=5)).replace(tzinfo=None)
    s = SessionLocal()
    s.add(
        Incident(
            id="i1",
            title="payment down",
            status="investigating",
            detected_at=naive,
            metadata_={"service": "payment", "source": "liveness"},
        )
    )
    s.add(
        IncidentEvent(
            id="e1", incident_id="i1", event_type="status_transition", payload={"to": "investigating"}, created_at=naive
        )
    )
    s.commit()
    since = datetime.now(UTC) - timedelta(minutes=30)
    assert await export.export_incidents(since) == (1, 1)

    inc = s.get(Incident, "i1")
    assert inc is not None
    inc.status, inc.resolved_at = "resolved", datetime.now(UTC).replace(tzinfo=None)
    s.commit()
    s.close()
    await export.export_incidents(since)

    assert len(fake.tables["incidents"]) == 1 and fake.tables["incidents"][0]["status"] == "resolved"
    assert fake.tables["incidents"][0]["service"] == "payment"
    assert len(fake.tables["incident_events"]) == 1


# --- fault journal ---------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_journal_writes_locally_and_to_bigquery_once(fake: FakeBigQuery, tmp_path: Path) -> None:
    fault = catalog.get("payment-down")
    path = tmp_path / "j.jsonl"
    row = await journal.record("inject", fault, source="cli", path=path)
    assert row["category"] == "service_down" and row["target"] == "payment"
    assert journal.read_local(path) == [row]
    assert await journal.sync(path) == 1  # uploading the file again changes nothing
    assert len(fake.tables["fault_events"]) == 1


@pytest.mark.anyio
async def test_a_bigquery_failure_never_fails_the_fault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def broken(rows):
        raise RuntimeError("BigQuery down")

    monkeypatch.setattr(journal, "upload", broken)
    row = await journal.record("recover", catalog.get("cache-down"), path=tmp_path / "j.jsonl")
    assert journal.read_local(tmp_path / "j.jsonl") == [row]


@pytest.mark.anyio
async def test_a_session_has_an_id_and_closes_even_on_error(tmp_path: Path) -> None:
    path = tmp_path / "j.jsonl"
    with pytest.raises(RuntimeError):
        async with journal.session("collector", path=path) as sid:
            raise RuntimeError("stopped")
    events = journal.read_local(path)
    assert [e["event"] for e in events] == ["session_start", "session_end"]
    assert {e["session_id"] for e in events} == {sid}


def test_every_catalog_fault_has_a_known_category() -> None:
    assert {f.category for f in catalog.FAULTS} <= set(catalog.CATEGORIES)
    assert {f.category for f in catalog.FAULTS} == set(catalog.CATEGORIES)  # every label has a fault behind it


# --- collector -------------------------------------------------------------------------------------------


class FakeKubectl:
    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.fail_on = fail_on

    def __call__(self, *args: str, stdin: str | None = None) -> str:
        self.calls.append(args)
        return ""


def _records() -> tuple[list[dict], object]:
    out: list[dict] = []

    def record(event, fault=None, source="cli", session_id=None, note=None, path=None):
        out.append(journal.entry(event, fault, source, session_id, note))
        return out[-1]

    return out, record


def test_collector_records_every_run_inside_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    done: list[str] = []
    monkeypatch.setattr(collect.runner, "inject", lambda f, k: done.append(f"+{f.id}"))
    monkeypatch.setattr(collect.runner, "recover", lambda f, k: done.append(f"-{f.id}"))
    records, record = _records()
    slept: list[float] = []
    schedule = collect.Schedule(catalog.FAULTS[:3], rounds=2, fault_minutes=1, gap_minutes=2, baseline_minutes=5)
    n = collect.collect(schedule, FakeKubectl(), sleep=slept.append, record=record)  # type: ignore[arg-type]
    assert n == 6
    events = [r["event"] for r in records]
    assert events[0] == "session_start" and events[-1] == "session_end"
    assert events.count("inject") == events.count("recover") == 6
    assert len({r["session_id"] for r in records}) == 1
    assert sum(slept) == 5 * 60 + 6 * 3 * 60


def test_stopping_the_collector_recovers_the_fault_in_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    recovered: list[str] = []
    monkeypatch.setattr(collect.runner, "inject", lambda f, k: None)
    monkeypatch.setattr(collect.runner, "recover", lambda f, k: recovered.append(f.id))
    records, record = _records()
    calls = {"n": 0}

    def sleep(seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # during the first fault
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect.collect(collect.Schedule(catalog.FAULTS[:2]), FakeKubectl(), sleep=sleep, record=record)  # type: ignore[arg-type]
    assert len(recovered) == 1
    assert [r["event"] for r in records][-2:] == ["recover", "session_end"]


def test_the_schedule_is_shuffled_per_round_but_repeatable() -> None:
    a = collect.Schedule(catalog.FAULTS, rounds=2, seed=1).order()
    assert a == collect.Schedule(catalog.FAULTS, rounds=2, seed=1).order()
    assert sorted(f.id for f in a[:11]) == sorted(f.id for f in catalog.FAULTS)


# --- December backfill -----------------------------------------------------------------------------------


def _results(tmp_path: Path, name: str, scenarios: list[dict], ts: str) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps({"timestamp": ts, "scenarios": scenarios}))
    return path


def test_backfill_turns_an_eval_file_into_a_session_with_fault_runs(tmp_path: Path) -> None:
    path = _results(
        tmp_path,
        "live_eval_20261222_190021.json",
        [
            {
                "scenario": "memory_leak",
                "fault": "recommendation-memory",
                "started_at": "2026-12-22T18:13:35+00:00",
                "completed_at": "2026-12-22T18:17:45+00:00",
                "errors": [],
            },
            {"scenario": "cpu_spike", "started_at": "2026-12-22T18:20:49+00:00", "errors": ["Detection timeout"]},
            {
                "scenario": "kill_service",
                "started_at": "2026-12-22T18:30:00+00:00",
                "errors": ["Backend did not list its incidents before the fault"],
            },
        ],
        "2026-12-22T18:40:00+00:00",
    )
    rows = backfill.rows_from(path)
    events = [(r["event"], r["fault_id"]) for r in rows]
    assert events == [
        ("session_start", None),
        ("inject", "recommendation-memory"),
        ("recover", "recommendation-memory"),
        ("inject", "frontend-cpu"),
        ("recover", "frontend-cpu"),
        ("session_end", None),
    ]  # kill_service never went in
    estimated = rows[4]
    assert estimated["note"] == "recover time estimated"
    assert estimated["ts"] == "2026-12-22T18:29:15+00:00"  # the next start minus the 45 s pause
    assert backfill.rows_from(path) == rows  # same session id every time: uploading twice changes nothing


def test_backfill_ignores_the_v1_windows(tmp_path: Path) -> None:
    path = _results(
        tmp_path,
        "live_eval_20260303_184121.json",
        [{"scenario": "memory_leak", "started_at": "2026-03-03T18:00:00+00:00"}],
        "2026-03-03T18:41:21+00:00",
    )
    assert backfill.rows_from(path) == []
