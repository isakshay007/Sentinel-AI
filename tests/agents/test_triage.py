"""Triage on its own: graph walks, root choice, severity, recent change, the policy file."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agents import policy, triage
from agents.schemas import Signal
from backend.telemetry import DEPENDENCIES
from tests.situations.ports import BROKEN, FakeTools, fake_ports

pytestmark = pytest.mark.anyio

G = {k: list(v) for k, v in DEPENDENCIES.items()}


def test_callers_and_callees() -> None:
    assert triage.callees(G, "cart") == {"valkey-cart"}
    assert triage.callers(G, "cart") == {"checkout", "frontend", "frontend-proxy"}
    assert triage.callers(G, "frontend-proxy") == set()


@pytest.mark.parametrize(
    ("affected", "prefer", "root"),
    [
        (["frontend", "checkout", "cart"], "frontend", "cart"),
        (["checkout", "payment", "email"], "checkout", "email"),  # two independent roots: first by name
        (["ad", "quote"], "ad", "ad"),  # unrelated: keep the signal's own service
    ],
)
def test_root_is_the_anomalous_service_with_no_anomalous_dependency(affected, prefer, root) -> None:
    assert triage.root_of(G, affected, prefer) == root


async def test_recent_rollout_is_attached() -> None:
    tools = FakeTools(
        {
            "get_current_metrics": BROKEN,
            "get_rollout_history": {
                "current_revision": 7,
                "recent_deploy": True,
                "revisions": [
                    {"revision": 7, "change": "deploy", "created_at": "2027-03-10T11:55:00Z", "images": ["p:2"]},
                    {"revision": 6, "change": "deploy"},
                ],
            },
        }
    )
    result = await triage.triage(Signal(service="payment", severity="high"), fake_ports(tools))
    assert result.recent_change == {
        "revision": 7,
        "deployed_at": "2027-03-10T11:55:00Z",
        "images": ["p:2"],
        "revisions": 2,
    }
    assert "rolled out recently" in result.reason


async def test_graph_falls_back_when_the_telemetry_server_fails() -> None:
    tools = FakeTools({"get_current_metrics": BROKEN, "get_service_graph": {"error": "unavailable"}})
    sig = Signal(service="frontend", related=["cart"], source="liveness")
    result = await triage.triage(sig, fake_ports(tools))
    assert result.root_service == "cart" and "graph from static" in result.reason


async def test_down_service_is_critical_and_a_lone_warning_is_medium() -> None:
    tools = FakeTools({"get_current_metrics": BROKEN})
    down = await triage.triage(Signal(service="quote", source="liveness", severity="high"), fake_ports(tools))
    assert down.severity == "critical"
    warn = Signal(service="ad", severity="high", anomalies=[{"metric": "cpu_percent", "severity": "warning"}])
    assert (await triage.triage(warn, fake_ports(tools))).severity == "medium"
    user_facing = warn.model_copy(update={"service": "frontend"})
    assert (await triage.triage(user_facing, fake_ports(tools))).severity == "critical"


async def test_missing_telemetry_is_not_rechecked_or_dismissed() -> None:
    tools = FakeTools({"get_current_metrics": {"health_status": "unknown"}})
    result = await triage.triage(Signal(service="ad", source="missing_telemetry"), fake_ports(tools))
    assert result.real and result.recent_change is None


def test_policy_file_parses() -> None:
    p = policy.load()
    assert p.min_confidence == 0.5 and p.max_attempts == 3 and p.approval_timeout_minutes == 15
    assert p.injection_patterns and p.maintenance == () and p.freeze == ()


def test_windows_cover_their_services_and_time() -> None:
    now = datetime(2027, 3, 10, 2, 30, tzinfo=UTC)
    p = policy.parse(
        {
            "maintenance": [{"services": ["payment"], "start": "2027-03-10T02:00:00Z", "end": "2027-03-10T03:00:00Z"}],
            "freeze": [{"start": "2027-03-10T00:00:00Z", "end": "2027-03-11T00:00:00Z", "reason": "release"}],
        }
    )
    assert p.maintenance_for("payment", now) is not None
    assert p.maintenance_for("cart", now) is None
    assert p.maintenance_for("payment", now + timedelta(hours=1)) is None  # end is exclusive
    assert p.freeze_at(now) is not None and p.freeze_at(now).reason == "release"


def slow(service: str = "cart") -> Signal:
    return Signal(service=service, severity="high", anomalies=[{"metric": "response_time_ms", "severity": "warning"}])


async def test_a_signal_the_detector_no_longer_sees_is_dismissed_as_transient() -> None:
    tools = FakeTools({"get_current_metrics": BROKEN, "detect_anomaly": {"is_anomalous": False}})
    result = await triage.triage(slow(), fake_ports(tools))
    assert not result.real and "transient" in result.reason
    assert tools.called("detect_anomaly")[0] == {"service": "cart", "metric": "response_time_ms"}


@pytest.mark.parametrize("reply", [{"is_anomalous": True}, {"error": "timed out"}, {}])
async def test_a_signal_still_anomalous_or_unreadable_is_real(reply) -> None:
    tools = FakeTools({"get_current_metrics": BROKEN, "detect_anomaly": reply})
    assert (await triage.triage(slow(), fake_ports(tools))).real


async def test_the_type_prior_is_attached_for_the_diagnostician() -> None:
    prior = {
        "available": True,
        "probabilities": {"latency_spike": 0.8, "service_down": 0.2},
        "top": "latency_spike",
        "explanation": [{"feature": "latency_z_max5", "shap": 2.1}],
        "recovery": {"seconds": 180.0},
        "trained_on_runs": 40,
    }
    tools = FakeTools(
        {"get_current_metrics": BROKEN, "detect_anomaly": {"is_anomalous": True}, "classify_incident": prior}
    )
    result = await triage.triage(slow(), fake_ports(tools))
    assert result.type_prior is not None and result.type_prior["top"] == "latency_spike"
    assert "looks like latency_spike (80%)" in result.reason

    from agents.diagnostician import type_prior

    shown = type_prior(result)
    assert (
        shown is not None and shown["probabilities"]["latency_spike"] == 0.8 and "40 injected faults" in shown["note"]
    )


async def test_no_model_means_no_prior() -> None:
    tools = FakeTools({"get_current_metrics": BROKEN, "classify_incident": {"available": False}})
    assert (await triage.triage(slow(), fake_ports(tools))).type_prior is None


@pytest.mark.parametrize(
    ("recent", "over"),
    [
        ({"response_time_ms": 20.0, "error_rate": 0.0}, True),
        ({"response_time_ms": 400.0, "error_rate": 0.0}, False),
        ({"response_time_ms": 0.0, "error_rate": 0.0}, False),  # nothing answered: a service that hangs
    ],
)
async def test_what_ended_two_minutes_ago_is_over_though_the_detector_still_sees_it(recent: dict, over: bool) -> None:
    tools = FakeTools(
        {
            "get_current_metrics": {"up": 1, "metrics": recent},
            "detect_anomaly": {"is_anomalous": True, "evidence": {"current_value": 300.0, "threshold": 65.0}},
        }
    )
    assert (await triage.triage(slow(), fake_ports(tools))).real is not over
    assert {"service": "cart", "window_minutes": 2} in tools.called("get_current_metrics")


def test_only_a_service_that_still_works_can_be_watched() -> None:
    def sig(*metrics: str, source: str = "metrics") -> Signal:
        return Signal(service="cart", source=source, severity="high", anomalies=[{"metric": m} for m in metrics])  # type: ignore[arg-type]

    assert triage.can_wait(sig("response_time_ms", "error_rate"))
    assert not triage.can_wait(sig("error_rate", "restarts"))
    assert not triage.can_wait(sig("up", source="liveness"))
    assert not triage.can_wait(sig(source="missing_telemetry"))


async def test_looking_again_brings_the_values_up_to_date() -> None:
    def seen(args: dict) -> dict:
        value = {"cpu_percent": 96.0, "response_time_ms": 160.0}.get(args["metric"])
        return {
            "is_anomalous": value is not None,
            "severity": "critical",
            "evidence": {"current_value": value, "threshold": 9.0},
        }

    first = Signal(service="cart", severity="high", anomalies=[{"metric": "cpu_percent", "value": 10.2}])
    now = await triage.look_again(first, fake_ports(FakeTools({"get_current_metrics": BROKEN, "detect_anomaly": seen})))
    assert [(a["metric"], a["value"]) for a in now.anomalies] == [("cpu_percent", 96.0), ("response_time_ms", 160.0)]
    assert now.summary == "cpu_percent=96.0, response_time_ms=160.0" and now.severity == "critical"
    blind = FakeTools({"get_current_metrics": {"error": "timed out"}})
    assert await triage.look_again(first, fake_ports(blind)) == first


WATCHED = {"id": "cart-incident", "root_service": "cart", "signal": slow().model_dump(mode="json")}


@pytest.mark.parametrize(
    ("still_failing", "graph", "parent"),
    [
        (True, {"checkout": ["cart"]}, "cart-incident"),
        (False, {"checkout": ["cart"]}, None),  # cart's alert is already over
        (True, {"checkout": ["email"]}, None),  # checkout does not depend on cart
        (True, {"checkout": ["cart"], "cart": ["checkout"]}, None),  # each would wait for the other
    ],
)
async def test_a_dependency_that_alerted_while_this_one_was_watched_is_the_cause(
    still_failing: bool, graph: dict, parent: str | None
) -> None:
    tools = FakeTools(
        {
            "get_current_metrics": BROKEN,
            "get_service_graph": {"graph": graph},
            "detect_anomaly": lambda a: {"is_anomalous": a["service"] == "checkout" or still_failing},
        }
    )
    result = await triage.triage(slow("checkout"), fake_ports(tools), [WATCHED])
    assert result.parent_incident_id == parent
    assert result.root_service == ("cart" if parent else "checkout")


@pytest.mark.parametrize("fixing", [True, False])
async def test_a_symptom_joins_the_incident_whose_fix_is_being_verified(fixing: bool) -> None:
    """The root looks healthy the moment it is fixed; what depends on it takes minutes to follow."""
    tools = FakeTools(
        {
            "get_current_metrics": {"up": 1, "metrics": {"error_rate": 0.0, "response_time_ms": 20.0}},
            "get_service_graph": {"graph": {"checkout": ["cart"]}},
            "detect_anomaly": {"is_anomalous": True},
        }
    )
    active = [{"id": "cart-incident", "root_service": "cart", "fixing": fixing}]
    result = await triage.triage(slow("checkout"), fake_ports(tools), active)
    assert result.parent_incident_id == ("cart-incident" if fixing else None)


@pytest.mark.parametrize(
    ("minutes_ago", "metric", "joins"),
    [
        (2, "error_rate", True),  # the errors of the outage, still in the five-minute window
        (6, "error_rate", False),  # too late for an after-effect
        (2, "restarts", False),  # a service that restarts cannot wait
    ],
)
async def test_an_after_effect_joins_the_incident_just_fixed(minutes_ago: int, metric: str, joins: bool) -> None:
    tools = FakeTools(
        {
            "get_current_metrics": {"up": 1, "metrics": {"error_rate": 0.4, "response_time_ms": 20.0}},
            "get_service_graph": {"graph": {"checkout": ["cart"]}},
            "detect_anomaly": {"is_anomalous": True},
        }
    )
    ports = fake_ports(tools)
    fixed_at = (ports.clock.now() - timedelta(minutes=minutes_ago)).isoformat()
    active = [{"id": "cart-incident", "root_service": "cart", "fixed_at": fixed_at}]
    signal = slow("checkout").model_copy(update={"anomalies": [{"metric": metric, "value": 1.0}]})
    result = await triage.triage(signal, ports, active)
    assert result.parent_incident_id == ("cart-incident" if joins else None)


@pytest.mark.parametrize(
    ("values", "metric", "value", "real"),
    [
        ([65.2, 65.7, 64.8, 65.0], "memory_percent", 65.0, False),  # a new level after a restart
        ([66.6, 70.0, 73.4, 76.5], "memory_percent", 76.5, True),  # a leak
        ([97.0, 97.1, 97.0, 97.0], "memory_percent", 97.0, True),  # no growth left before the limit
        ([], "memory_percent", 65.0, True),  # nothing to tell from
        ([65.0, 65.0, 65.0, 65.0], "error_rate", 0.2, True),  # another metric
    ],
)
async def test_memory_that_has_settled_below_its_limit_is_no_fault(
    values: list[float], metric: str, value: float, real: bool
) -> None:
    tools = FakeTools(
        {
            "get_current_metrics": BROKEN,
            "get_metric_history": {"values": [[n, v] for n, v in enumerate(values)]},
            "detect_anomaly": {"is_anomalous": True},
        }
    )
    signal = slow("email").model_copy(update={"anomalies": [{"metric": metric, "value": value}]})
    assert (await triage.triage(signal, fake_ports(tools))).real is real
