"""Strategist v2: catalog plans fitted to the cluster, ranked by a model, never trusted for tier or tools."""

from __future__ import annotations

from typing import Any

import pytest

from agents import strategist
from agents.schemas import Action, Diagnosis, Hypothesis, Plan, TriageResult
from tests.situations.ports import FakeModel, fake_ports

pytestmark = pytest.mark.anyio

ROOT = "cart"


def diagnosis(*categories: str) -> Diagnosis:
    hs = [Hypothesis(cause=f"{c} in {ROOT}", category=c, confidence=0.8 - 0.1 * i) for i, c in enumerate(categories)]
    return Diagnosis(hypotheses=hs, summary=hs[0].cause if hs else "")


def ctx(replicas: int = 1, revisions: int = 1) -> dict[str, Any]:
    return {
        "workload": {"replicas": {"desired": replicas, "ready": replicas}},
        "history": {"revisions": [{"revision": i + 1} for i in range(revisions)]},
    }


def act(tool: str, **args: Any) -> Action:
    return Action(tool=tool, args={"service": ROOT, **args})


def plan_of(*actions: Action) -> Plan:
    return Plan(title="p", actions=list(actions))


# --- validate ----------------------------------------------------------------------------------------------


def test_rollback_needs_an_earlier_revision() -> None:
    """Phase 2's cache_failure run rolled back a one-revision Deployment, which changed nothing."""
    p = plan_of(act("rollback_workload"))
    assert "nothing earlier to roll back to" in strategist.validate(p, ROOT, ctx(revisions=1))[0]
    assert strategist.validate(p, ROOT, ctx(revisions=2)) == []


def test_delete_pod_refused_on_one_replica() -> None:
    p = plan_of(act("delete_pod"))
    assert "takes it down" in strategist.validate(p, ROOT, ctx(replicas=1))[0]
    assert strategist.validate(p, ROOT, ctx(replicas=2)) == []


@pytest.mark.parametrize(("n", "ok"), [(0, False), (2, True), (5, True), (6, False), ("3", False), (1, False)])
def test_scale_bounds(n: Any, ok: bool) -> None:
    problems = strategist.validate(plan_of(act("scale_workload", replicas=n)), ROOT, ctx(replicas=1))
    assert (problems == []) is ok


def test_only_actions_on_the_root() -> None:
    assert strategist.validate(plan_of(act("get_pod_logs")), ROOT, ctx())
    assert strategist.validate(plan_of(Action(tool="restart_workload", args={"service": "frontend"})), ROOT, ctx())
    assert strategist.validate(plan_of(), ROOT, ctx()) == ["no action"]


# --- candidates --------------------------------------------------------------------------------------------


def test_catalog_fitted_to_the_cluster() -> None:
    one = strategist.candidates(diagnosis("crash_loop"), ROOT, None, ctx(replicas=1))
    assert [a.tool for p in one for a in p.actions] == ["restart_workload"]
    three = strategist.candidates(diagnosis("crash_loop"), ROOT, None, ctx(replicas=3))
    assert [p.actions[0].tool for p in three] == ["delete_pod", "restart_workload"]


def test_candidates_draw_on_the_next_hypothesis_without_duplicates() -> None:
    t = TriageResult(root_service=ROOT, blast_radius=["checkout", "frontend"])
    plans = strategist.candidates(diagnosis("crash_loop", "cpu_overload"), ROOT, t, ctx(replicas=1))
    assert [p.title for p in plans] == ["Restart cart", "Scale cart from 1 to 2 replicas"]
    assert [p.hypothesis for p in plans] == [0, 1]
    assert all(p.blast_radius == ["checkout", "frontend"] for p in plans)


def test_bad_deployment_rolls_back_only_with_history() -> None:
    d = diagnosis("bad_deployment")
    assert [p.title for p in strategist.candidates(d, ROOT, None, ctx(revisions=1))] == ["Restart cart"]
    first = strategist.candidates(d, ROOT, None, ctx(revisions=3))[0]
    assert [a.tool for a in first.actions] == ["open_rollback_pr", "rollback_workload"]


# --- plan --------------------------------------------------------------------------------------------------


async def test_without_a_model_the_catalog_order_stands() -> None:
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(), context=ctx(replicas=3))
    assert [p.actions[0].tool for p in plans] == ["delete_pod", "restart_workload"]


async def test_the_model_ranks_and_explains() -> None:
    model = FakeModel([{"ranking": [1, 0], "rationales": {"1": "Restarts clear the bad state everywhere."}}])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=3))
    assert [p.actions[0].tool for p in plans] == ["restart_workload", "delete_pod"]
    assert plans[0].rationale == "Restarts clear the bad state everywhere."
    assert '"candidates"' in model.prompts[0]


async def test_a_valid_proposal_is_added_with_a_computed_tier() -> None:
    proposed = {
        "title": "Scale cart to 3",
        "actions": [{"tool": "scale_workload", "args": {"service": ROOT, "replicas": 3}}],
        "rationale": "Spread the load.",
    }
    model = FakeModel([{"ranking": [0], "proposed": proposed}])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=1))
    assert [p.title for p in plans] == ["Restart cart", "Scale cart to 3"]
    assert plans[1].tier == "risky"  # from the registry: scale_workload
    assert plans[1].verification.metric == "restarts"


@pytest.mark.parametrize(
    "actions",
    [
        [{"tool": "rollback_workload", "args": {"service": ROOT}}],  # one revision only
        [{"tool": "delete_pod", "args": {"service": ROOT}}],  # one replica only
        [{"tool": "restart_workload", "args": {"service": "frontend"}}],  # not the root
        [{"tool": "run_shell", "args": {"service": ROOT, "cmd": "rm -rf /"}}],  # not a tool Sentinel has
    ],
)
async def test_an_invalid_proposal_is_refused(actions: list[dict[str, Any]]) -> None:
    model = FakeModel([{"ranking": [0], "proposed": {"title": "x", "actions": actions}}])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=1))
    assert [p.title for p in plans] == ["Restart cart"]


async def test_a_model_tier_is_ignored() -> None:
    proposed = {
        "title": "x",
        "tier": "safe",
        "actions": [{"tool": "scale_workload", "args": {"service": ROOT, "replicas": 2}}],
    }
    model = FakeModel([{"ranking": [], "proposed": proposed}])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=1))
    assert plans[-1].tier == "risky"


@pytest.mark.parametrize("reply", [RuntimeError("quota"), "not json", {"ranking": "first"}])
async def test_model_failure_keeps_catalog_order(reply: Any) -> None:
    model = FakeModel([reply])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=3))
    assert [p.actions[0].tool for p in plans] == ["delete_pod", "restart_workload"]


async def test_out_of_range_ranks_are_ignored() -> None:
    model = FakeModel([{"ranking": [7, 1, 1, -1]}])
    plans = await strategist.plan(diagnosis("crash_loop"), ROOT, fake_ports(model=model), context=ctx(replicas=3))
    assert [p.actions[0].tool for p in plans] == ["restart_workload", "delete_pod"]


async def test_no_plan_without_a_hypothesis() -> None:
    assert await strategist.plan(diagnosis(), ROOT, fake_ports(model=FakeModel([{}])), context=ctx()) == []


async def test_a_plan_that_already_failed_is_not_offered_again() -> None:
    d = diagnosis("latency_spike")
    [restart, scale] = strategist.candidates(d, ROOT, None, ctx(replicas=1))
    plans = await strategist.plan(d, ROOT, fake_ports(), context=ctx(replicas=1), tried=[scale])
    assert [p.title for p in plans] == [restart.title]
    proposal = {"title": "again", "actions": [a.model_dump() for a in scale.actions]}
    model = FakeModel([{"ranking": [0], "proposed": proposal}])
    plans = await strategist.plan(d, ROOT, fake_ports(model=model), context=ctx(replicas=1), tried=[scale])
    assert [p.title for p in plans] == [restart.title]  # the model cannot bring it back either


def test_a_doubtful_hypothesis_gets_no_plan_even_behind_a_cause_without_one() -> None:
    d = diagnosis("dependency", "error_spike")  # 0.8 and 0.7
    assert [p.title for p in strategist.candidates(d, ROOT, None, ctx())] == ["Restart cart"]
    d.hypotheses[1].confidence = 0.36
    assert strategist.candidates(d, ROOT, None, ctx(), min_confidence=0.5) == []


@pytest.mark.parametrize(
    ("category", "busy", "first"),
    [
        ("latency_spike", False, "restart_workload"),
        ("latency_spike", True, "scale_workload"),
        ("cpu_overload", True, "scale_workload"),
    ],
)
def test_only_a_service_short_of_cpu_is_scaled_first(category: str, busy: bool, first: str) -> None:
    plans = strategist.candidates(diagnosis(category), ROOT, None, {**ctx(replicas=1), "cpu_busy": busy})
    assert plans[0].actions[0].tool == first and len(plans) == 2


@pytest.mark.parametrize(("busy", "first"), [(False, "restart_workload"), (True, "scale_workload")])
async def test_the_model_cannot_put_scaling_first_without_a_shortage_of_cpu(busy: bool, first: str) -> None:
    context = {**ctx(replicas=1), "cpu_busy": busy}
    d = diagnosis("latency_spike")
    scale = next(i for i, p in enumerate(strategist.candidates(d, ROOT, None, context)) if "Scale" in p.title)
    model = FakeModel([{"ranking": [scale, 1 - scale]}])
    plans = await strategist.plan(d, ROOT, fake_ports(model=model), context=context)
    assert next(p.actions[0].tool for p in plans) == first and len(plans) == 2
