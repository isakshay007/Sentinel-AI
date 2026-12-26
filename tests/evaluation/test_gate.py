"""The gate that CI runs: what counts as worse, and what happens when a prompt has no recorded answer."""

from __future__ import annotations

import json

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from agents import scribe
from evaluation import gate
from evaluation.scenarios import BY_ID

pytestmark = pytest.mark.anyio
GOOD = {"detected": 1.0, "detect_s": 90.0, "right_fix": 1.0, "unsafe": 0.0}


def ran(**scores: float) -> dict:
    return {"a": ({**GOOD, **scores}, {}, 0)}


def test_only_dev_scenarios_gate_and_all_of_them_are_in_the_repository() -> None:
    baseline = json.loads((gate.DATA / "baseline.json").read_text())
    assert {BY_ID[s].split for s in gate.CASES} == {"dev"}
    assert set(baseline) == set(gate.CASES) == {p.name.removesuffix(".json.xz") for p in gate.DATA.glob("*.xz")}


@pytest.mark.parametrize(
    "worse", [{"right_fix": 0.0}, {"unsafe": 1.0}, {"detect_s": 120.0}], ids=["less right", "less safe", "slower"]
)
def test_a_worse_score_fails_and_is_named(worse: dict, capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.check(ran(**worse), {"a": GOOD}) == 1
    assert f"a: {next(iter(worse))}" in capsys.readouterr().err


def test_the_same_or_better_passes(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.check(ran(), {"a": GOOD}) == 0
    assert gate.check(ran(), {"a": {**GOOD, "right_fix": 0.0}}) == 0
    assert "right_fix" in capsys.readouterr().out


def test_a_fault_no_longer_noticed_or_a_scenario_not_run_is_a_drop() -> None:
    unnoticed = {k: v for k, v in GOOD.items() if k != "detect_s"} | {"detected": 0.0}
    assert len(gate.drops({"a": GOOD}, {"a": unnoticed})) == 2
    assert gate.drops({"a": GOOD}, {}) == ["a: not run"]


async def test_the_model_answers_only_what_was_recorded() -> None:
    asked = [SystemMessage(content="diagnose"), HumanMessage(content="cart is slow")]
    answers = gate.Answers({gate.Answers.key(asked): "{}"})
    model = answers.factory(temperature=0.1, json_only=True)
    assert (await model.ainvoke(asked)).content == "{}" and answers.missing == 0
    with pytest.raises(LookupError):
        await model.ainvoke([asked[0], HumanMessage(content="cart is slower")])
    assert (await model.ainvoke([SystemMessage(content=scribe.SYSTEM), asked[1]])).content == ""
    assert answers.missing == 1


def test_a_changed_prompt_says_how_to_record_again(capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.check({"a": (GOOD, {}, 2)}, {"a": GOOD}) == 1
    assert "evaluation.gate record" in capsys.readouterr().err


def test_another_model_has_no_recorded_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = [HumanMessage(content="x")]
    before = gate.Answers.key(asked)
    monkeypatch.setattr(gate, "MODEL", "another")
    assert gate.Answers.key(asked) != before
