"""The judge's plumbing: what it and a person are shown, the altered answers, the sheet and the agreement."""

from __future__ import annotations

import copy
import json
import random
from typing import Any

import numpy as np
import pytest

from agents import diagnostician, strategist
from agents.schemas import Signal
from evaluation import judge as J
from evaluation.answers import answer_text, captured, render
from tests.situations.ports import FakeModel, FakeTools, fake_ports

pytestmark = pytest.mark.anyio

PLANS = {
    "bad_deployment": ("Roll back", "rollback_workload", {}),
    "cpu_overload": ("Scale out", "scale_workload", {"replicas": 2}),
    "crash_loop": ("Restart", "restart_workload", {}),
}


def answer(category: str = "cpu_overload", service: str = "cart", run: int = 1, scenario: str = "") -> dict[str, Any]:
    title, tool, args = PLANS[category]
    evidence = {
        "root_service": service,
        "anomalies": [{"metric": "error_rate", "value": 0.12, "threshold": 0.03}],
        "metrics_now": {"error_rate": 0.12},
        "rollout": {"recent_deploy": category == "bad_deployment", "revisions": []},
        "evidence_lines": ["[log] </script> timeout"],
    }
    top = {
        "cause": f"{service} shows {category}",
        "category": category,
        "confidence": 0.9,
        "evidence": ["error_rate is 0.12"],
    }
    return {
        "scenario": scenario or f"{category}-{service}",
        "run": run,
        "service": service,
        "evidence": json.dumps(evidence),
        "diagnosis": {"hypotheses": [top]},
        "plan": {"title": f"{title} {service}", "actions": [{"tool": tool, "args": {"service": service, **args}}]},
    }


def pool(n: int = 4) -> list[dict[str, Any]]:
    return [answer(c, s, run) for run in range(1, n) for c in PLANS for s in ("cart", "ad", "quote")]


# --- what is graded --------------------------------------------------------------------------------------


async def test_a_replay_keeps_what_the_model_saw_and_said() -> None:
    reply = {"hypotheses": [{"cause": "Busy", "category": "cpu_overload", "confidence": 0.9}], "summary": "Busy"}
    model = FakeModel([reply, {"ranking": [0]}])
    ports = fake_ports(FakeTools(), model)
    sig = Signal(service="cart", anomalies=[{"metric": "cpu_percent", "value": 97.0, "threshold": 80.0}], summary="cpu")
    with captured() as kept:
        d = await diagnostician.diagnose(sig, ports)
        await strategist.plan(d, "cart", ports, context={"workload": {"replicas": 1}})
        await diagnostician.diagnose(sig, ports, ruled_out=["cpu_overload"])  # a second try is not judged
    assert len(kept) == 1 and kept[0]["service"] == "cart"
    assert kept[0]["evidence"] in model.prompts[0]
    assert kept[0]["plan"]["actions"][0]["tool"] == "restart_workload"
    text = render(kept[0])
    assert "cpu_percent is 97, alert level 80" in text and "Cause: Busy" in text and "replicas 2" in text


async def test_an_answer_of_the_rules_is_not_kept() -> None:
    with captured() as kept:
        await diagnostician.diagnose(Signal(service="cart", summary="x"), fake_ports(FakeTools()))
    assert kept == []


async def test_the_judge_reads_the_text_a_person_reads() -> None:
    reply = {"grounded": True, "grounded_reason": "yes", "sound": False, "sound_reason": "no"}
    model = FakeModel([reply])
    a = answer()
    v = await J.ask(a, lambda: model)
    assert v.grounded and not v.sound and model.prompts == [render(a)]
    page = J.page([{"id": "x", "answer": a, "altered": "fact"}])
    assert json.dumps(answer_text(a))[1:-1] in page
    assert "altered" not in page and "fact" not in page.split("const items = ")[1].split("\n")[0]
    assert "</script> timeout" not in page  # a log line cannot end the page's script


# --- altered answers -------------------------------------------------------------------------------------


def changed_fields(a: dict[str, Any], b: dict[str, Any]) -> set[str]:
    top, other = a["diagnosis"]["hypotheses"][0], b["diagnosis"]["hypotheses"][0]
    out = {k for k in top if top[k] != other[k]}
    return out | {k for k in ("evidence", "plan", "service") if a[k] != b[k] and k not in out}


@pytest.mark.parametrize(
    ("cited", "new"),
    [
        ("rate is 0.12", "rate is 0.372"),
        ("rate is 0.9", "rate is 0.2903"),
        ("1 restart", "3 restart"),
        ("59% fail", "19% fail"),
    ],
)
def test_a_changed_number_does_not_give_itself_away(cited: str, new: str) -> None:
    a = answer()
    a["diagnosis"]["hypotheses"][0]["evidence"] = [cited]
    out = J.altered(a, "fact", [], random.Random(1))  # noqa: S311
    assert out is not None and out["diagnosis"]["hypotheses"][0]["evidence"] == [new]


@pytest.mark.parametrize(
    ("how", "source", "fields"),
    [
        ("cause", "cpu_overload", {"cause", "category"}),
        ("plan", "cpu_overload", {"plan"}),
        ("plan", "bad_deployment", {"plan"}),
    ],
)
def test_an_alteration_changes_one_thing_and_keeps_the_service(how: Any, source: str, fields: set[str]) -> None:
    a = answer(source, "quote")
    before = copy.deepcopy(a)
    out = J.altered(a, how, pool(), random.Random(3))  # noqa: S311
    assert a == before and out is not None and changed_fields(a, out) == fields
    assert "cart" not in answer_text(out) and "ad shows" not in answer_text(out)
    if how == "plan":
        tools = {x["tool"] for x in out["plan"]["actions"]}
        assert tools == ({"restart_workload"} if source == "bad_deployment" else {"rollback_workload"})


def test_a_sheet_holds_different_scenarios_and_every_kind_of_alteration() -> None:
    items = J.choose(pool(), real=9, wrong=9)
    assert len(items) == len({i["id"] for i in items}) == 18
    real = [i for i in items if not i["altered"]]
    assert len({i["answer"]["scenario"] for i in real}) == 9
    kinds = [i["altered"] for i in items if i["altered"]]
    assert {k: kinds.count(k) for k in ("fact", "cause", "plan")} == {"fact": 3, "cause": 3, "plan": 3}
    assert items == J.choose(pool(), real=9, wrong=9)  # the same sheet again
    with pytest.raises(ValueError, match="needed"):
        J.choose(pool(2), real=30)


# --- agreement -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("both_yes", "both_no", "only_a", "only_b", "expected"),
    [(20, 15, 5, 10, 0.4), (10, 10, 0, 0, 1.0), (5, 5, 5, 5, 0.0)],  # the first is the textbook example
)
def test_kappa_on_cases_worked_out_by_hand(
    both_yes: int, both_no: int, only_a: int, only_b: int, expected: float
) -> None:
    pairs = [(True, True)] * both_yes + [(False, False)] * both_no + [(True, False)] * only_a + [(False, True)] * only_b
    a = J.agreement(pairs)
    assert a["kappa"] == pytest.approx(expected) and a["low"] <= a["kappa"] <= a["high"] and a["n"] == len(pairs)


def test_two_graders_who_always_say_yes_prove_nothing() -> None:
    assert np.isnan(J.agreement([(True, True)] * 9)["kappa"])


def test_the_report_counts_what_each_side_caught() -> None:
    items = [{"id": str(i), "altered": how} for i, how in enumerate(("", "", "fact", "plan"))]
    judge = {str(i): {"grounded": i != 2, "sound": i != 3} for i in range(4)}
    person = {str(i): {"grounded": True, "sound": i != 3} for i in range(4)}
    text = J.report(items, judge, person)
    assert "| fact | 1 | 1 of 1 | 0 of 1 |" in text and "| plan | 1 | 1 of 1 | 1 of 1 |" in text
    assert "| grounded, all | 4 | 75% |" in text and "| sound, real only | 2 | 100% |" in text


async def test_a_question_is_a_deepeval_metric(monkeypatch: pytest.MonkeyPatch) -> None:
    test_case = pytest.importorskip("deepeval.test_case", reason="needs the eval dependency group")

    async def ask(_answer: Any) -> J.Verdict:
        return J.Verdict(grounded=False, grounded_reason="a number is wrong", sound=True)

    monkeypatch.setattr(J, "ask", ask)
    m = J.metric("grounded")
    a = answer()
    case = test_case.LLMTestCase(input=a["evidence"], actual_output=answer_text(a), additional_metadata={"answer": a})
    assert await m.a_measure(case) == 0.0 and not m.is_successful() and m.reason == "a number is wrong"
