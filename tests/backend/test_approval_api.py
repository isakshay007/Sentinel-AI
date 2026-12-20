"""Human-in-the-loop approvals: the gate between a risky plan and the cluster."""

import threading
import time

import pytest

from backend.approval import add_approval_request, clear_approval_store, get_all, get_pending
from backend.database import SessionLocal
from backend.models import AgentDecision, Approval, AuditLog, Incident


def incident(status: str = "investigating") -> str:
    with SessionLocal() as s:
        inc = Incident(title="memory leak", severity="high", status=status)
        s.add(inc)
        s.commit()
        return inc.id


def approval(iid: str | None, tool: str = "restart_service", action_id: str | None = None):
    return add_approval_request(
        iid, "strategist", f"run {tool}", tool, {"service": "user-service"}, "risky", "user-service", id=action_id
    )


def test_add_is_idempotent_on_id(db) -> None:
    first = approval(None, action_id="fixed-id")
    again = approval(None, tool="scale_service", action_id="fixed-id")
    assert again.tool == first.tool == "restart_service"
    assert len(get_all()) == 1


def test_list_pending(client) -> None:
    approval(None)
    body = client.get("/api/approvals").json()
    assert body["total_pending"] == 1
    assert body["approvals"][0]["status"] == "pending"


def test_approve_runs_executor_audits_and_resolves_incident(client, executor) -> None:
    iid = incident()
    a = approval(iid)
    body = client.post(f"/api/approve/{a.id}", json={"decided_by": "akshay", "reason": "looks right"}).json()

    assert body["status"] == "approved"
    assert body["incident_resolved"] is True
    assert executor["calls"] == [("restart_service", {"service": "user-service"})]
    with SessionLocal() as s:
        row = s.get(Approval, a.id)
        assert (row.status, row.decided_by, row.reason) == ("approved", "akshay", "looks right")
        assert s.get(Incident, iid).status == "resolved"
        audit = s.query(AuditLog).one()
        assert (audit.tool_name, audit.mcp_server) == ("restart_service", "infra_server")
        assert s.query(AgentDecision).one().confidence == 1.0


def test_incident_stays_open_while_other_approvals_pend(client, executor) -> None:
    iid = incident()
    first, _second = approval(iid), approval(iid, tool="scale_service")
    body = client.post(f"/api/approve/{first.id}").json()
    assert body["incident_resolved"] is False
    with SessionLocal() as s:
        assert s.get(Incident, iid).status == "investigating"


def test_failed_execution_does_not_resolve(client, executor) -> None:
    executor["result"] = {"status": "failed", "error": "container not found"}
    iid = incident()
    a = approval(iid)
    body = client.post(f"/api/approve/{a.id}").json()
    assert body["incident_resolved"] is False
    with SessionLocal() as s:
        assert s.get(Incident, iid).status == "investigating"
        assert s.query(AgentDecision).one().confidence == 0.0


def test_executor_exception_is_reported(client, executor) -> None:
    executor["error"] = RuntimeError("mcp crashed")
    a = approval(incident())
    body = client.post(f"/api/approve/{a.id}").json()
    assert body["execution_result"] == {"error": "mcp crashed", "status": "failed"}


def test_alert_tools_are_audited_against_alert_server(client, executor) -> None:
    a = approval(None, tool="send_notification")
    client.post(f"/api/approve/{a.id}")
    with SessionLocal() as s:
        assert s.query(AuditLog).one().mcp_server == "alert_server"


def test_approval_for_resolved_incident_is_cancelled_not_executed(client, executor) -> None:
    a = approval(incident(status="resolved"))
    body = client.post(f"/api/approve/{a.id}").json()
    assert body["status"] == "cancelled"
    assert executor["calls"] == []


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_unknown_action_is_404(client, verb) -> None:
    assert client.post(f"/api/{verb}/nope").status_code == 404


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_decided_action_cannot_be_decided_again(client, executor, verb) -> None:
    a = approval(None)
    client.post(f"/api/reject/{a.id}")
    resp = client.post(f"/api/{verb}/{a.id}")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Action already rejected"
    assert executor["calls"] == []


def test_concurrent_approvals_execute_once(client, executor, monkeypatch) -> None:
    """Two operators click Approve at once: the per-action lock lets exactly one through."""
    import backend.incident_service as svc

    real = svc.is_last_pending_for_incident

    def slow_check(iid, aid):
        time.sleep(0.2)  # widen the window between the status check and the status update
        return real(iid, aid)

    monkeypatch.setattr(svc, "is_last_pending_for_incident", slow_check)
    a = approval(incident())
    start = threading.Barrier(2)
    codes: list[int] = []

    def click() -> None:
        start.wait()
        codes.append(client.post(f"/api/approve/{a.id}").status_code)

    threads = [threading.Thread(target=click) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(codes) == [200, 400]
    assert len(executor["calls"]) == 1


def test_reject_records_reason_and_default(client) -> None:
    a, b = approval(None), approval(None)
    assert client.post(f"/api/reject/{a.id}", json={"reason": "too risky"}).json()["reason"] == "too risky"
    assert client.post(f"/api/reject/{b.id}").json()["reason"] == "Rejected by operator"


def test_reject_survives_event_store_failure(client, monkeypatch) -> None:
    def boom(*_):
        raise RuntimeError("event store down")

    monkeypatch.setattr("backend.incident_service.emit_incident_event", boom)
    a = approval(None)
    assert client.post(f"/api/reject/{a.id}").json()["status"] == "rejected"


def test_history_counts(client, executor) -> None:
    a, b, _c = approval(None), approval(None), approval(None)
    client.post(f"/api/approve/{a.id}")
    client.post(f"/api/reject/{b.id}")
    body = client.get("/api/approvals/history").json()
    assert (body["total"], body["pending"], body["approved"], body["rejected"]) == (3, 1, 1, 1)


def test_clear_store_pending_only_or_all(db) -> None:
    approval(None)
    a = approval(None)
    from backend.approval import update_approval_status

    update_approval_status(a.id, "approved", "x")
    clear_approval_store()
    assert get_pending() == [] and len(get_all()) == 1
    clear_approval_store(all_=True)
    assert get_all() == []


def test_update_unknown_approval(db) -> None:
    from backend.approval import update_approval_status

    assert update_approval_status("missing", "approved", "x") is False


def test_approve_endpoint_is_rate_limited(client, executor) -> None:
    codes = [client.post("/api/approve/does-not-exist").status_code for _ in range(31)]
    assert codes[:30] == [404] * 30
    assert codes[30] == 429
