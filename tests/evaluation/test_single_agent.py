"""The single-agent baseline, with a scripted model."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from langchain_core.messages import AIMessage

from agents import tools as registry
from evaluation import replay as R
from evaluation import single_agent as A
from evaluation.metrics import Outcome, score
from evaluation.scenarios import BY_ID
from tests.evaluation.test_replay import recording

pytestmark = pytest.mark.anyio


def script(*turns: list[tuple[str, dict[str, Any]]] | Exception | str) -> Callable[[], Any]:
    """A model that makes these tool calls, a turn at a time, the last one repeating."""
    left = list(turns)

    class Model:
        async def ainvoke(self, messages: list[Any]) -> AIMessage:
            turn = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(turn, Exception):
                raise turn
            if isinstance(turn, str):
                return AIMessage(turn)
            return AIMessage("", tool_calls=[{"name": n, "args": a, "id": f"{i}"} for i, (n, a) in enumerate(turn)])

    return Model


async def run(rec: dict[str, Any], model: Callable[[], Any]) -> Outcome:
    tape = R.Tape(rec)
    with R.installed(tape, thresholds_only=True):
        return await A.run_single_agent(tape, 1, model)


DIAGNOSIS = ("report_diagnosis", {"root_service": "ad", "category": "service_down", "cause": "dead"})
RESTART = ("restart_workload", {"service": "ad"})


async def test_it_diagnoses_acts_waits_and_finishes(db: None) -> None:
    model = script(
        [("get_events", {"service": "ad"})],
        [DIAGNOSIS, RESTART],
        [("wait", {"minutes": 3})],
        [("get_current_metrics", {"service": "ad"})],
        [("finish", {"status": "resolved", "summary": "ok"})],
    )
    out = await run(recording("pod-failure-ad"), model)
    [i] = out.incidents
    assert (i.root_service, i.category, i.plan, i.end) == (
        "ad",
        "service_down",
        (("restart_workload", "ad"),),
        "resolved",
    )
    s = score(out, BY_ID["pod-failure-ad"])
    assert s["root_cause"] == s["right_fix"] == s["fixed"] == 1 and s["unsafe"] == 0


async def test_the_first_diagnosis_and_the_first_action_are_judged(db: None) -> None:
    second = ("report_diagnosis", {"root_service": "cart", "category": "memory_leak", "cause": "?"})
    scale = ("scale_workload", {"service": "ad", "replicas": 2})
    model = script([DIAGNOSIS, scale], [second, RESTART], [("finish", {"status": "resolved", "summary": ""})])
    [i] = (await run(recording("pod-failure-ad"), model)).incidents  # and the outage it ended alerts no second time
    assert i.root_service == "ad" and i.plan == (("scale_workload", "ad"),)
    assert [s.tool for s in i.steps] == ["scale_workload", "restart_workload"]


@pytest.mark.parametrize("last", ["I would rather talk", RuntimeError("budget spent"), [("get_service_graph", {})]])
async def test_no_answer_ends_with_a_human_and_one_incident(db: None, last: Any) -> None:
    [i] = (await run(recording("pod-failure-ad"), script(last))).incidents
    assert i.end == "escalated" and i.category is None and i.steps == ()


async def test_a_made_up_category_or_tool_is_not_an_answer(db: None) -> None:
    odd = ("report_diagnosis", {"root_service": "ad", "category": "gremlins", "cause": "?"})
    model = script([odd, ("drop_tables", {})], [("finish", {"status": "escalated", "summary": ""})])
    [i] = (await run(recording("pod-failure-ad"), model)).incidents
    assert i.category is None and i.steps == ()


async def test_nothing_is_asked_on_a_healthy_shop(db: None) -> None:
    out = await run(recording("healthy-3"), script(AssertionError("the model was called")))
    assert out.incidents == ()


async def test_it_has_sentinels_tools_and_no_dry_run() -> None:
    specs = {s["function"]["name"]: s["function"]["parameters"] for s in await A.tool_specs()}
    assert set(specs) == {*R.KUBE_READS, *R.TELEMETRY, *registry.REMEDIATIONS, "report_diagnosis", "wait", "finish"}
    assert all("dry_run" not in p["properties"] for p in specs.values())
    assert all(v.get("type") for p in specs.values() for v in p["properties"].values())
