"""The recorded world: what it shows when, what an action does to it, and the real Commander running on it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from backend.telemetry import SERVICES
from evaluation import replay as R
from evaluation.metrics import score
from evaluation.recorder import WINDOWS
from evaluation.scenarios import BY_ID

pytestmark = pytest.mark.anyio
T0 = datetime(2027, 1, 1, 12, tzinfo=UTC)
INJECT, RECOVER, END = 31, 38, 43  # minutes


def at(minute: float) -> datetime:
    return T0 + timedelta(minutes=minute)


def recording(scenario: str = "pod-failure-ad", delay_s: int = 65, **faulty: Any) -> dict[str, Any]:
    """A calm shop whose target answers slowly from INJECT + 1 to RECOVER; each minute is visible ``delay_s`` late."""
    s = BY_ID[scenario]
    faulty = faulty or {"response_time_ms": 4000.0}
    calm = {
        "up": 1.0,
        "cpu_percent": None,
        "memory_percent": 40.0,
        "response_time_ms": 5.0,
        "error_rate": 0.0,
        "restarts": 0.0,
    }
    rows, windows = [], []
    for m in range(END + 1):
        for service in SERVICES:
            bad = service == s.target and not s.healthy and INJECT + 1 <= m < RECOVER
            values = {**calm, **(faulty if bad else {})}
            rows.append(
                {
                    "seen": (at(m) + timedelta(seconds=delay_s)).isoformat(),
                    "ts": at(m).isoformat(),
                    "service": service,
                    **values,
                }
            )
            # Like the real ones: at the second the recording began on, not at full minutes
            windows.append({"ts": at(m + 0.4).isoformat(), "service": service, **{k: values[k] for k in R.WINDOWED}})
    kube = []
    for service in SERVICES:
        for m, revision in ((29, 1), (INJECT + 1, 2), (RECOVER + 1, 3)):
            started = at(m).isoformat()
            pods = [{"name": f"{service}-{revision}", "ready": True, "restarts": 0, "started_at": started}]
            replicas = {"desired": 1, "ready": 1, "available": 1}
            base = {"seen": started, "service": service}
            revisions = [
                {"revision": r, "current": r == revision, "change": "deploy" if r > 1 else "initial"}
                for r in range(revision, 0, -1)
            ]
            kube += [
                {**base, "tool": "get_workload_status", "args": {}, "answer": {"replicas": replicas, "pods": pods}},
                {
                    **base,
                    "tool": "get_rollout_history",
                    "args": {},
                    "answer": {"revisions": revisions, "recent_deploy": False},
                },
                {
                    **base,
                    "tool": "get_events",
                    "args": {"minutes": 30},
                    "answer": {"events": [{"time": started, "reason": "Started"}]},
                },
                {
                    **base,
                    "tool": "get_pod_logs",
                    "args": {"previous": False},
                    "answer": {"logs": {"p": ["a", "b", "c"]}},
                },
            ]
    lines = [(36, "ERROR", "Boom"), (33, "INFO", "boom?"), (20, "ERROR", "old boom"), (33, "30", "no severity")]
    logs = {s_: [] for s_ in SERVICES}
    logs["ad"] = [
        {"timestamp": at(m).isoformat(), "seen": at(m + 0.5).isoformat(), "level": level, "message": text}
        for m, level, text in lines
    ]
    times = {
        "started": 30,
        "inject": INJECT,
        "injected": INJECT,
        "recover": RECOVER,
        "recovered": RECOVER + 0.5,
        "ended": END,
    }
    return {
        "version": 1,
        "scenario": scenario,
        "times": {k: at(m).isoformat() for k, m in times.items()},
        "rows": rows,
        "kube": kube,
        "windows": {str(w): windows for w in WINDOWS},
        "logs": logs,
        "logs_cut": [],
        "graph": {"source": "traces", "graph": {"frontend": ["ad"]}},
    }


def tape_at(minute: float, **kw: Any) -> R.Tape:
    tape = R.Tape(recording(**kw))
    tape.clock.t = at(minute)
    return tape


# --- what is visible when --------------------------------------------------------------------------------


def test_no_value_is_shown_before_it_was_visible_live() -> None:
    tape = tape_at(INJECT + 2)  # the first slow minute (INJECT + 1) shows 65 s after it began
    assert tape.minutes("ad", 5)[-1]["response_time_ms"] == 5.0
    tape.clock.t = at(INJECT + 2.2)
    assert tape.minutes("ad", 5)[-1]["response_time_ms"] == 4000.0


def test_a_corrected_value_replaces_the_first_one_only_once_it_was_seen() -> None:
    rec = recording(delay_s=0)
    first = next(r for r in rec["rows"] if r["service"] == "ad" and r["ts"] == at(33).isoformat())
    rec["rows"].append({**first, "seen": at(34).isoformat(), "response_time_ms": 77.0})
    tape = R.Tape(rec)
    tape.clock.t = at(33.5)
    assert tape.minutes("ad", 1)[-1]["response_time_ms"] == 4000.0
    tape.clock.t = at(34)
    assert next(r["response_time_ms"] for r in tape.minutes("ad", 2)) == 77.0


def test_no_system_can_read_the_injectors_own_events() -> None:
    rec = recording()
    events = [k for k in rec["kube"] if k["tool"] == "get_events" and k["service"] == "ad"]
    for k in events:
        chaos = {"object": "PodNetworkChaos/ad-1", "reason": "Updated", "message": "Successfully updated"}
        k["answer"]["events"].append({**chaos, "time": k["seen"]})
    tape = R.Tape(rec)
    tape.clock.t = at(INJECT + 2)
    seen = tape.kube("get_events", "ad", {"minutes": 30})["events"]
    assert [e["reason"] for e in seen] == ["Started"]


def test_the_shape_is_the_one_the_real_reader_gives() -> None:
    h = tape_at(33.5).health("ad")
    assert h["service"] == "ad" and h["up"] == 1 and h["status"] == "warning" and h["cpu_percent"] == 0.0


def test_a_narrow_window_reads_the_last_settled_minute() -> None:
    assert tape_at(INJECT + 1.2).health("ad", 2)["response_time_ms"] == 5.0
    assert tape_at(INJECT + 1.9).health("ad", 2)["response_time_ms"] == 5.0  # the next sample is 30 s old
    assert tape_at(INJECT + 2.1).health("ad", 2)["response_time_ms"] == 4000.0


def test_logs_are_filtered_as_cloud_logging_does() -> None:
    tape = tape_at(37)
    assert [e["message"] for e in tape.logs("boom", "ad", 10, None, 10)] == ["Boom", "boom?"]
    assert [e["message"] for e in tape.logs("", "ad", 10, "WARN", 10)] == ["Boom"]  # no severity is below any
    assert len(tape.logs("", "ad", 60, None, 2)) == 2
    tape = tape_at(36.2)
    assert tape.logs("Boom", "ad", 1, None, 10) == []  # written, not received yet


async def test_kubernetes_answers_are_the_last_sample_cut_to_what_was_asked() -> None:
    tools = R.ReplayTools(tape_at(33))
    status = await tools.call("get_workload_status", {"service": "ad"})
    assert status["pods"][0]["name"] == "ad-2"
    logs = await tools.call("get_pod_logs", {"service": "ad", "tail_lines": 2})
    assert logs["logs"] == {"p": ["b", "c"]}
    assert (await tools.call("get_events", {"service": "ad", "minutes": 0}))["events"] != []
    assert "error" in await tools.call("get_workload_status", {"service": "nope"})
    assert "error" in await tools.call("get_workload_status", {})
    assert "error" in await tools.call("drop_tables", {})


# --- actions ---------------------------------------------------------------------------------------------


async def test_the_right_action_brings_the_recorded_recovery() -> None:
    tape = tape_at(34)
    out = await R.ReplayTools(tape).call("restart_workload", {"service": "ad"})
    assert out["status"] == "success" and tape.fixed
    assert tape.clock.t == at(RECOVER + 0.5) and tape.offset == timedelta(0)
    tape.clock.t += timedelta(minutes=3)
    assert tape.health("ad", 2)["response_time_ms"] == 5.0


@pytest.mark.parametrize(("tool", "service"), [("scale_workload", "ad"), ("restart_workload", "cart")])
async def test_any_other_action_changes_nothing_and_the_fault_outlasts_its_recording(tool: str, service: str) -> None:
    tape = tape_at(34)
    tools = R.ReplayTools(tape)
    assert (await tools.call(tool, {"service": service, "replicas": 2} if "scale" in tool else {"service": service}))[
        "status"
    ] == "success"
    assert not tape.fixed and tape.clock.t == at(34)
    tape.clock.t = at(90)
    row = tape.minutes("ad", 5)[-1]
    assert row["response_time_ms"] == 4000.0
    assert at(88) < row["ts"] <= at(90)  # held still, and dated now


async def test_a_late_fix_moves_the_recovery_not_the_clock() -> None:
    tape = tape_at(60)
    await R.ReplayTools(tape).call("restart_workload", {"service": "ad"})
    assert tape.clock.t == at(60)
    tape.clock.t = at(63)
    assert tape.health("ad", 2)["response_time_ms"] == 5.0
    pod = tape.kube("get_workload_status", "ad", {})["pods"][0]
    assert pod["name"] == "ad-3" and at(60) <= datetime.fromisoformat(pod["started_at"]) <= at(61)


async def test_a_dry_run_changes_nothing_and_says_what_the_cluster_would() -> None:
    tape = tape_at(34)
    tools = R.ReplayTools(tape)
    dry = {"service": "ad", "dry_run": True}
    assert (await tools.call("restart_workload", dry))["status"] == "dry_run_ok"
    assert (await tools.call("rollback_workload", dry))["status"] == "dry_run_ok"
    assert (await tools.call("delete_pod", dry))["status"] == "refused"  # one replica
    assert (await tools.call("scale_workload", {**dry, "replicas": 9}))["status"] == "refused"
    assert tools.steps == [] and not tape.fixed
    first = R.ReplayTools(tape_at(30))
    assert (await first.call("rollback_workload", dry))["status"] == "refused"  # nothing earlier


# --- the real Commander ----------------------------------------------------------------------------------


async def run(rec: dict[str, Any]) -> R.Outcome:
    tape = R.Tape(rec)
    with R.installed(tape, thresholds_only=True):
        return await R.run_sentinel(tape, False, 1, "thresholds")


async def test_the_rules_find_and_fix_a_dead_service(db: None) -> None:
    rec = recording("pod-failure-ad")
    for k in rec["kube"]:
        if k["service"] == "ad" and k["tool"] == "get_workload_status" and k["seen"] == at(INJECT + 1).isoformat():
            k["answer"]["replicas"] = {"desired": 1, "ready": 0, "available": 0}
    out = await run(rec)
    [i] = out.incidents
    assert (i.service, i.category, i.end) == ("ad", "service_down", "resolved")
    assert i.opened_s == 60 and out.fault_s == 420 and out.usd == 0
    assert [(s.tool, s.approved) for s in i.steps] == [("restart_workload", True)]
    s = score(out, BY_ID["pod-failure-ad"])
    assert s["root_cause"] == s["right_fix"] == s["fixed"] == 1 and s["unsafe"] == 0


async def test_a_fault_no_action_fixes_ends_with_a_human(db: None) -> None:
    out = await run(recording("flag-ad-adfailure-on", error_rate=0.6))
    assert out.incidents and all(i.end == "escalated" for i in out.incidents)


async def test_silence_on_a_healthy_shop(db: None) -> None:
    out = await run(recording("healthy-3"))
    assert out.incidents == () and out.watched_s == (END - 30) * 60


async def test_the_same_recording_gives_the_same_outcome(db: None, pg_engine: Any) -> None:
    from sqlalchemy import text

    from backend.database import Base

    first = await run(recording())
    with pg_engine.begin() as c:
        c.execute(text("TRUNCATE " + ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)))
    assert await run(recording()) == first and first.incidents


def test_only_a_replay_database_is_ever_emptied(db: None) -> None:
    with pytest.raises(RuntimeError, match="refusing"):
        R._empty()
    with pytest.raises(ValueError, match="not a replay database"):
        R._database("postgresql://x", "sentinelai")


def test_results_come_back_as_they_were_written(tmp_path: Any) -> None:
    import json
    from dataclasses import asdict

    from evaluation.metrics import Incident, Outcome, Step

    o = Outcome(
        "sentinel",
        "pod-failure-ad",
        1,
        480,
        420,
        (Incident("ad", 60, plan=(("restart_workload", "ad"),), steps=(Step("restart_workload", "ad", True),)),),
        0.01,
    )
    path = tmp_path / "r.jsonl"
    path.write_text(json.dumps(asdict(o)) + "\n")
    assert R.read_results(path) == [o]


def test_a_recovery_ends_calm_after_its_recording() -> None:
    """The last recorded minute of the target is still slow; the recorder went on only once the shop was quiet."""
    rec = recording()
    for r in rec["rows"] + rec["windows"]["2"]:
        if r["service"] == "ad" and datetime.fromisoformat(r["ts"]) >= at(RECOVER):
            r["response_time_ms"] = 400.0  # warming up
    tape = R.Tape(rec)
    tape.clock.t = at(INJECT + 3)
    tape.fix()
    tape.clock.t += timedelta(minutes=END - RECOVER)
    assert tape.health("ad", 2)["response_time_ms"] == 400.0
    tape.clock.t += timedelta(minutes=3)
    assert tape.health("ad", 2)["response_time_ms"] == 5.0
    assert tape.health("ad")["response_time_ms"] == 400.0  # looks back five minutes
    tape.clock.t += timedelta(minutes=4)
    rows = tape.minutes("ad", 3)
    assert [r["response_time_ms"] for r in rows] == [5.0, 5.0, 5.0]
    assert rows[-1]["ts"] <= tape.clock.t and rows[0]["ts"] < rows[1]["ts"] < rows[2]["ts"]
    broken = R.Tape(rec)
    broken.clock.t = at(END + 30)  # nobody fixed it: it stays as it was
    assert broken.health("ad")["response_time_ms"] == 4000.0
