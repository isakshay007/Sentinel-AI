"""Human-in-the-loop API: approvals and escalations resume the incident's graph with the human's answer."""

import threading
from typing import Any

import pytest

from agents import commander as commander_mod
from backend.approval import add_approval_request, clear_approval_store, get_all, get_pending
from backend.database import SessionLocal
from backend.models import Approval, Incident, IncidentEvent


class FakeCommander:
    """Records what the API hands to the graph."""

    def __init__(self) -> None:
        self.resumed: list[tuple[str, Any]] = []
        self.waiting: dict[str, Any] | None = None
        self.nudged = 0
        self.taken = False

    def nudge(self) -> None:
        self.nudged += 1

    async def answer(self, incident_id: str, value: Any) -> bool:
        if self.taken:
            return False
        self.resumed.append((incident_id, value))
        return True

    async def waiting_on(self, incident_id: str) -> dict[str, Any] | None:
        return self.waiting


@pytest.fixture
def graph(client) -> FakeCommander:
    fake = FakeCommander()
    commander_mod.install(fake)  # type: ignore[arg-type]  # duck-typed stand-in
    return fake


def incident(status: str = "awaiting_approval") -> str:
    with SessionLocal() as s:
        inc = Incident(title="memory leak", severity="high", status=status)
        s.add(inc)
        s.commit()
        return inc.id


def approval(iid: str | None, tool: str = "restart_workload", action_id: str | None = None):
    return add_approval_request(
        iid, "strategist", f"run {tool}", tool, {"service": "checkout"}, "risky", "checkout", id=action_id
    )


def test_add_is_idempotent_on_id(db) -> None:
    first = approval(None, action_id="fixed-id")
    again = approval(None, tool="scale_workload", action_id="fixed-id")
    assert again.tool == first.tool == "restart_workload"
    assert len(get_all()) == 1


def test_list_pending(client) -> None:
    approval(None)
    body = client.get("/api/approvals").json()
    assert body["total_pending"] == 1
    assert body["approvals"][0]["status"] == "pending"


def test_approve_records_the_decision_and_resumes_the_incident(client, graph) -> None:
    iid = incident()
    a = approval(iid)
    body = client.post(f"/api/approve/{a.id}", json={"decided_by": "akshay", "reason": "looks right"}).json()

    assert body["status"] == "approved" and body["incident_id"] == iid
    assert graph.nudged == 1  # the acting process reads the answer from the row
    with SessionLocal() as s:
        row = s.get(Approval, a.id)
        assert (row.status, row.decided_by, row.reason) == ("approved", "akshay", "looks right")
        event = s.query(IncidentEvent).filter(IncidentEvent.event_type == "approval").one()
        assert event.payload["status"] == "approved"


def test_reject_resumes_with_approved_false(client, graph) -> None:
    iid = incident()
    a = approval(iid)
    assert client.post(f"/api/reject/{a.id}", json={"reason": "too risky"}).json()["reason"] == "too risky"
    assert graph.nudged == 1
    with SessionLocal() as s:
        assert (row := s.get(Approval, a.id)) and row.status == "rejected"


def test_without_a_commander_nothing_is_decided(client) -> None:
    commander_mod.install(None)
    a = approval(incident())
    assert client.post(f"/api/approve/{a.id}").status_code == 503
    assert get_pending()[0].id == a.id


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_unknown_action_is_404(client, graph, verb) -> None:
    assert client.post(f"/api/{verb}/nope").status_code == 404


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_decided_action_cannot_be_decided_again(client, graph, verb) -> None:
    a = approval(incident())
    client.post(f"/api/reject/{a.id}")
    resp = client.post(f"/api/{verb}/{a.id}")
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Action already rejected"
    assert graph.nudged == 1


def test_concurrent_approvals_resume_once(client, graph) -> None:
    """Two operators click Approve at once: the conditional update lets exactly one through."""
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
    assert graph.nudged == 1


def test_reject_default_reason(client, graph) -> None:
    a = approval(None)
    assert client.post(f"/api/reject/{a.id}").json()["reason"] == "Rejected by operator"
    assert graph.nudged == 0  # no incident to go on with


def test_reject_survives_event_store_failure(client, graph, monkeypatch) -> None:
    def boom(*_):
        raise RuntimeError("event store down")

    monkeypatch.setattr("backend.incident_service.emit_incident_event", boom)
    a = approval(None)
    assert client.post(f"/api/reject/{a.id}").json()["status"] == "rejected"


def test_history_counts(client, graph) -> None:
    a, b, _c = approval(None), approval(None), approval(None)
    client.post(f"/api/approve/{a.id}")
    client.post(f"/api/reject/{b.id}")
    body = client.get("/api/approvals/history").json()
    assert (body["total"], body["pending"], body["approved"], body["rejected"]) == (3, 1, 1, 1)


def test_escalated_incident_takes_a_human_decision(client, graph) -> None:
    iid = incident("escalated")
    graph.waiting = {"type": "escalation", "reason": "low confidence"}
    assert client.get(f"/api/incidents/{iid}/waiting").json()["waiting"]["type"] == "escalation"
    body = client.post(f"/api/incidents/{iid}/decide", json={"action": "plan", "plan": 1, "decided_by": "akshay"})
    assert body.json()["status"] == "accepted"
    graph.taken = True  # somebody else was a moment quicker
    late = client.post(f"/api/incidents/{iid}/decide", json={"action": "resolved"})
    assert late.status_code == 409 and "Somebody else" in late.json()["detail"]
    assert graph.resumed == [(iid, {"action": "plan", "plan": 1, "by": "akshay", "note": None})]


def test_decision_for_an_incident_not_waiting_is_409(client, graph) -> None:
    graph.waiting = {"type": "approval"}
    assert client.post("/api/incidents/x/decide", json={"action": "resolved"}).status_code == 409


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


def test_approve_endpoint_is_rate_limited(client, graph) -> None:
    codes = [client.post("/api/approve/does-not-exist").status_code for _ in range(31)]
    assert codes[:30] == [404] * 30
    assert codes[30] == 429
