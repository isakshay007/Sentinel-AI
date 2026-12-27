"""The live evaluation's scenarios point at real faults and services."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend import telemetry
from evaluation import live_eval
from faults import catalog


def test_every_scenario_runs_a_known_fault_on_a_watched_service() -> None:
    for scenario in live_eval.LIVE_SCENARIOS:
        fault = catalog.get(scenario["fault"])
        assert scenario["target"] == fault.target
        assert fault.target in scenario["services"]
        assert set(scenario["services"]) <= set(telemetry.SERVICES)


def test_scenarios_cover_the_v1_fault_types_and_a_bad_deploy() -> None:
    names = {s["name"] for s in live_eval.LIVE_SCENARIOS}
    v1 = {f.v1 for f in catalog.FAULTS if f.v1}
    assert v1 | {"bad_deployment"} == names


def test_v1_scenarios_use_the_fault_mapped_to_them() -> None:
    for scenario in live_eval.LIVE_SCENARIOS:
        fault = catalog.get(scenario["fault"])
        if fault.v1:
            assert fault.v1 == scenario["name"]


def test_an_incident_open_before_the_fault_does_not_count_as_detection(monkeypatch) -> None:
    """bad_deployment once "passed" in 5 s on a checkout incident left open by an earlier scenario."""
    old = {"id": "old", "metadata": {"service": "checkout"}, "status": "investigating"}
    calls = {"incidents": 0}

    def api_get(path: str) -> dict:
        if path == "/api/incidents":
            calls["incidents"] += 1
            return {"incidents": [old]}
        return {}

    monkeypatch.setattr(live_eval, "api_get", api_get)
    monkeypatch.setattr(live_eval, "DETECTION_TIMEOUT", 0.05)
    monkeypatch.setattr(live_eval, "POLL_INTERVAL", 0.01)
    monkeypatch.setattr(live_eval.runner, "inject", lambda fault, kubectl: None)
    monkeypatch.setattr(live_eval.runner, "recover", lambda fault, kubectl: None)
    scenario = next(s for s in live_eval.LIVE_SCENARIOS if s["name"] == "bad_deployment")
    result = live_eval.run_scenario(scenario, kubectl=None)  # type: ignore[arg-type]
    assert result["incident_detected"] is False
    assert calls["incidents"] >= 2


def test_an_old_incident_does_not_count_even_if_the_first_listing_failed(monkeypatch) -> None:
    """bad_deployment once "passed" in 42 s: the backend timed out listing incidents before the fault, so an
    18-minute-old checkout incident looked new."""
    old = {"id": "old", "metadata": {"service": "checkout"}, "status": "resolved", "detected_at": "2026-01-01T00:00:00"}
    replies = iter([{"error": "timed out"}, {"incidents": []}])

    def api_get(path: str) -> dict:
        return next(replies, {"incidents": [old]})

    monkeypatch.setattr(live_eval, "api_get", api_get)
    monkeypatch.setattr(live_eval.time, "sleep", lambda s: None)
    monkeypatch.setattr(live_eval, "DETECTION_TIMEOUT", 0.05)
    monkeypatch.setattr(live_eval.runner, "inject", lambda fault, kubectl: None)
    monkeypatch.setattr(live_eval.runner, "recover", lambda fault, kubectl: None)
    scenario = next(s for s in live_eval.LIVE_SCENARIOS if s["name"] == "bad_deployment")
    result = live_eval.run_scenario(scenario, kubectl=None)  # type: ignore[arg-type]
    assert result["incident_detected"] is False


def test_no_fault_goes_in_when_the_backend_cannot_list_incidents(monkeypatch) -> None:
    injected: list = []
    monkeypatch.setattr(live_eval, "api_get", lambda path: {"error": "timed out"})
    monkeypatch.setattr(live_eval.time, "sleep", lambda s: None)
    monkeypatch.setattr(live_eval.runner, "inject", lambda fault, kubectl: injected.append(fault))
    scenario = next(s for s in live_eval.LIVE_SCENARIOS if s["name"] == "bad_deployment")
    result = live_eval.run_scenario(scenario, kubectl=None)  # type: ignore[arg-type]
    assert injected == [] and result["incident_detected"] is False


def test_the_next_fault_waits_until_incidents_close_and_services_are_healthy(monkeypatch) -> None:
    open_inc = {"incidents": [{"id": "a", "status": "investigating", "metadata": {"service": "cart"}}]}
    closed = {"incidents": [{"id": "a", "status": "resolved", "metadata": {"service": "cart"}}]}
    sick = {"services": [{"name": "cart", "status": "warning"}, {"name": "frontend", "status": "healthy"}]}
    well = {"services": [{"name": "cart", "status": "healthy"}, {"name": "frontend", "status": "healthy"}]}
    # incidents, health per check: open+sick, closed+sick, closed+well, closed+well
    replies = iter([open_inc, sick, closed, sick, closed, well, closed, well])
    sleeps: list[float] = []
    monkeypatch.setattr(live_eval, "api_get", lambda path: next(replies))
    monkeypatch.setattr(live_eval.time, "sleep", sleeps.append)
    assert live_eval._wait_for_stabilisation(45) is True
    assert sleeps == [45, 30, 30, 30]


@pytest.mark.parametrize("status", ["escalated", "queued", "awaiting_approval", "verifying", "detected"])
def test_every_incident_that_is_not_over_blocks_the_next_fault(monkeypatch, status: str) -> None:
    """Phase 4: only the v1 states counted, so an escalated incident hid the next scenario's fault."""
    replies = {
        "/api/incidents": {"incidents": [{"id": "a", "status": status, "metadata": {"service": "cart"}}]},
        "/api/services/health": {"services": [{"name": "cart", "status": "healthy"}]},
    }
    monkeypatch.setattr(live_eval, "api_get", replies.__getitem__)
    assert live_eval._not_quiet() == ["cart"]


def test_leftover_incidents_of_this_run_are_closed_once_services_are_healthy(monkeypatch) -> None:
    since = datetime(2027, 1, 1, 12)
    health = {"services": [{"name": "cart", "status": "warning"}]}
    replies = {
        "/api/services/health": health,
        "/api/incidents": {
            "incidents": [
                {"id": "ours", "status": "escalated", "detected_at": "2027-01-01T12:05:00"},
                {"id": "waiting", "status": "awaiting_approval", "detected_at": "2027-01-01T12:06:00"},
                {"id": "older", "status": "escalated", "detected_at": "2027-01-01T11:00:00"},
            ]
        },
        "/api/approvals": {
            "approvals": [
                {"id": "p1", "incident_id": "waiting", "status": "pending"},
                {"id": "p2", "incident_id": "older", "status": "pending"},
            ]
        },
    }
    posts: list[str] = []
    monkeypatch.setattr(live_eval, "api_get", replies.__getitem__)
    monkeypatch.setattr(live_eval, "api_post", lambda path, body=None: posts.append(path) or {})
    live_eval._close_leftovers(since)
    assert posts == []  # still unwell: closing now would only reopen it
    health["services"][0]["status"] = "healthy"
    live_eval._close_leftovers(since)
    assert posts == ["/api/reject/p1", "/api/incidents/ours/decide"]


def test_actions_come_from_the_incidents_audit_log_oldest_first(monkeypatch) -> None:
    asked: list[str] = []

    def api_get(path: str) -> dict:
        asked.append(path)
        return {"logs": [{"tool_name": "rollback_workload"}, {"tool_name": None}, {"tool_name": "restart_workload"}]}

    monkeypatch.setattr(live_eval, "api_get", api_get)
    assert live_eval._tools_used("inc-1") == ["restart_workload", "rollback_workload"]
    assert "incident_id=inc-1" in asked[0]


def test_every_live_scenario_is_a_generated_one_too() -> None:
    from evaluation.scenarios import BY_ID

    for s in live_eval.LIVE_SCENARIOS:
        twin = BY_ID[s["id"]]
        fault = catalog.get(s["fault"])
        assert twin.target == fault.target and twin.category == fault.category
        assert twin.fault is not None and twin.fault.mechanism == fault.mechanism
        assert twin.fault.bad_env == fault.bad_env
        assert set(s["services"]) <= twin.detects


def test_a_live_run_is_written_as_a_replay_would_be(db: None, monkeypatch, tmp_path) -> None:
    from backend.database import SessionLocal
    from backend.models import Incident
    from evaluation.metrics import score
    from evaluation.replay import read_results
    from evaluation.scenarios import BY_ID

    began = datetime(2027, 1, 1, 12)
    rows = [("old", -600, 0), ("ours", 90, 400), ("handed over", 120, 700)]
    with SessionLocal() as s:
        for iid, opened, resolved in rows:
            at = [began + timedelta(seconds=x) for x in (opened, resolved)]
            meta = {"service": "checkout", "llm": {"cost_usd": 0.002, "calls": 3, "input_tokens": 10}}
            if iid == "handed over":
                meta = {"service": "checkout", "escalation": "3 fixes tried"}  # the script closed it afterwards
            s.add(
                Incident(
                    id=iid,
                    title="",
                    severity="high",
                    status="resolved",
                    detected_at=at[0],
                    resolved_at=at[1],
                    metadata_=meta,
                )
            )
        s.commit()
    listed = [
        {
            "id": iid,
            "status": "resolved",
            "detected_at": (began + timedelta(seconds=a)).isoformat(),
            "resolved_at": (began + timedelta(seconds=b)).isoformat(),
        }
        for iid, a, b in rows
    ]
    monkeypatch.setattr(live_eval, "api_get", lambda path: {"incidents": listed})
    scenario = next(s for s in live_eval.LIVE_SCENARIOS if s["name"] == "bad_deployment")
    result = {"injected_at": began.isoformat(), "recovered_at": (began + timedelta(seconds=500)).isoformat()}
    live_eval.record_outcome(scenario, result, 2, tmp_path / "live.jsonl")
    [o] = read_results(tmp_path / "live.jsonl")
    assert (
        o.run == 2
        and o.usd == 0.002
        and [(i.opened_s, i.end, i.resolved_s) for i in o.incidents]
        == [
            (90, "resolved", 400),
            (120, "escalated", None),
        ]
    )
    s = score(o, BY_ID[o.scenario])
    assert s["detected"] == 1 and s["recover_s"] == 400


def test_a_restarted_job_does_only_the_missing_runs(monkeypatch, tmp_path) -> None:
    """The node was taken away after two runs: the next pod undoes every fault first, then does the third."""
    ran: list[str] = []
    undone: list[str] = []
    kept = {"memory_leak-1", "cpu_spike-1"}

    class Shelf:
        def __init__(self, uri: str) -> None:
            assert uri == "gs://b/live"

        def done(self) -> set[str]:
            return set(kept)

    def run(scenario: dict, _: object) -> dict:
        assert undone[:2] == ["recommendation-memory", "frontend-cpu"]
        ran.append(scenario["name"])
        return {"scenario": scenario["name"], "injected_at": "2026-12-27T00:00:00"}

    saved: list[tuple[str, int]] = []
    monkeypatch.setattr(live_eval, "Shelf", Shelf)
    monkeypatch.setattr(live_eval, "run_scenario", run)
    monkeypatch.setattr(live_eval, "record_outcome", lambda s, r, n, path, shelf: saved.append((s["name"], n)))
    monkeypatch.setattr(live_eval, "_recover", lambda fault, kubectl, name: undone.append(fault.id))
    monkeypatch.setattr(live_eval, "_wait_for_stabilisation", lambda seconds, since: True)
    monkeypatch.setattr(live_eval, "api_get", lambda path: {"services": []})
    monkeypatch.setattr(live_eval.journal, "record_now", lambda *a, **k: {"session_id": "s"})
    monkeypatch.setattr(live_eval, "RESULTS_DIR", tmp_path / "new" / "results")
    argv = [
        "live_eval",
        "--context",
        "",
        "--scenario",
        "memory_leak,cpu_spike",
        "--runs",
        "2",
        "--store",
        "gs://b/live",
    ]
    monkeypatch.setattr("sys.argv", argv)
    live_eval.main()
    assert ran == ["memory_leak", "cpu_spike"] and saved == [("memory_leak", 2), ("cpu_spike", 2)]
