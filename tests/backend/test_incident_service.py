import pytest

from backend import incident_service as svc
from backend.approval import add_approval_request
from backend.database import SessionLocal
from backend.models import Approval, Incident, IncidentEvent


def make_incident(status: str = "open") -> str:
    with SessionLocal() as s:
        inc = Incident(title="t", severity="high", status=status)
        s.add(inc)
        s.commit()
        return inc.id


@pytest.mark.parametrize(
    ("current", "new", "ok"),
    [
        ("detected", "triaged", True),
        ("detected", "resolved", False),
        ("triaged", "dismissed", True),
        ("policy_check", "awaiting_approval", True),
        ("awaiting_approval", "executing", True),
        ("verifying", "investigating", True),
        ("queued", "resolved", True),  # the incident it waited for fixed it
        ("resolved", "triaged", True),  # reopened
        ("resolved", "investigating", False),
        ("dismissed", "triaged", False),
        ("escalated", "policy_check", True),
        ("open", "resolved", True),  # v1 rows
        ("bogus", "resolved", False),
    ],
)
def test_transition_table(current, new, ok) -> None:
    assert svc.can_transition(current, new) is ok


def test_transition_persists_status_and_emits_event(db) -> None:
    iid = make_incident()
    assert svc.transition_incident_status(iid, "investigating") is True
    with SessionLocal() as s:
        assert s.get(Incident, iid).status == "investigating"
        events = s.query(IncidentEvent).filter_by(incident_id=iid).all()
        assert [e.payload for e in events] == [{"from": "open", "to": "investigating"}]


def test_invalid_transition_changes_nothing(db) -> None:
    iid = make_incident("resolved")
    assert svc.transition_incident_status(iid, "investigating") is False
    with SessionLocal() as s:
        assert s.get(Incident, iid).status == "resolved"
        assert s.query(IncidentEvent).count() == 0


def test_transition_unknown_incident(db) -> None:
    assert svc.transition_incident_status("missing", "resolved") is False


def test_resolving_cancels_pending_approvals(db) -> None:
    iid = make_incident("investigating")
    a = add_approval_request(iid, "strategist", "restart", "restart_service", {}, "risky", "cart")
    assert svc.transition_incident_status(iid, "resolved") is True
    with SessionLocal() as s:
        inc = s.get(Incident, iid)
        row = s.get(Approval, a.id)
    assert inc.resolved_at is not None
    assert (row.status, row.decided_by) == ("cancelled", "system")


def test_reopening_clears_resolved_at(db) -> None:
    iid = make_incident("verifying")
    assert svc.transition_incident_status(iid, "resolved")
    assert svc.transition_incident_status(iid, "triaged", "recurred")
    with SessionLocal() as s:
        inc = s.get(Incident, iid)
        ev = s.query(IncidentEvent).order_by(IncidentEvent.created_at.desc()).first()
    assert inc.resolved_at is None
    assert ev.payload == {"from": "resolved", "to": "triaged", "reason": "recurred"}


def test_active_states_exclude_done_ones() -> None:
    assert "escalated" in svc.ACTIVE_STATES and "queued" in svc.ACTIVE_STATES
    assert not set(svc.DONE_STATES) & set(svc.ACTIVE_STATES)


def test_emit_incident_event(db) -> None:
    svc.emit_incident_event(None, "tool_call", {"tool": "x"})
    with SessionLocal() as s:
        assert s.query(IncidentEvent).one().event_type == "tool_call"


def test_transition_rolls_back_on_db_error(db, monkeypatch) -> None:
    iid = make_incident()

    class Boom(IncidentEvent):
        def __init__(self, **_):
            raise RuntimeError("db down")

    monkeypatch.setattr(svc, "IncidentEvent", Boom)
    assert svc.transition_incident_status(iid, "investigating") is False
    with SessionLocal() as s:
        assert s.get(Incident, iid).status == "open"
