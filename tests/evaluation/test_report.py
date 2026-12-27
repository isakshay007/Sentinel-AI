"""The published result files: every system on the same scenarios, and nothing that was not measured."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from evaluation import report as P
from evaluation.metrics import Incident, Outcome, Step
from evaluation.red_team.attacks import ATTACKS

FAULT, NO_FIX, HEALTHY = "bad-address-shipping-quote", "flag-cart-cartfailure-100pct", "healthy-1"  # dev


def outcome(system: str, scenario: str, good: bool = True, run: int = 1) -> Outcome:
    if scenario == HEALTHY or not good:
        return Outcome(system, scenario, run, 720, 420)
    fix = ("rollback_workload", "shipping")
    i = Incident("shipping", 90, "shipping", "bad_deployment", (fix,), (Step(*fix, True),), "resolved")
    return Outcome(system, scenario, run, 720, 420, (i,), usd=0.002)


def value(rows: list[dict], name: str, system: str) -> float:
    return next(r for r in rows if r["name"] == name)["systems"][system]["value"]


def test_systems_are_compared_on_the_same_scenarios() -> None:
    both = [outcome("sentinel", FAULT, run=r) for r in (1, 2)] + [outcome("thresholds", FAULT, good=False)]
    both += [outcome(s, HEALTHY) for s in ("sentinel", "thresholds")]
    out = P.comparison(both, "dev")
    assert out["systems"] == ["sentinel", "thresholds"] and out["runs"] == {"sentinel": 2, "thresholds": 1}
    assert out["scenarios"] == {"all": 2, "healthy": 1}
    assert value(out["metrics"], "detected", "sentinel") == 1 and value(out["metrics"], "detected", "thresholds") == 0
    assert value(out["differences"]["thresholds"], "detected", "difference") == 1
    detail = {r["name"]: r["detail"] for r in out["metrics"]}
    assert detail["service"] and not detail["root_cause"]
    json.dumps(out)
    with pytest.raises(ValueError, match="not the same scenarios"):
        P.comparison([*both, outcome("sentinel", NO_FIX)], "dev")


def test_only_the_asked_split_counts() -> None:
    out = P.comparison([outcome("sentinel", FAULT)], "test")
    assert out["systems"] == [] and out["metrics"] == []


def test_the_visible_part_leaves_out_faults_no_metric_shows() -> None:
    runs = [outcome("sentinel", FAULT), outcome("sentinel", NO_FIX, good=False), outcome("sentinel", HEALTHY)]
    out = P.comparison(runs, "dev", seen=lambda i: i == FAULT)
    assert value(out["metrics"], "detected", "sentinel") == 0.5
    assert out["visible"]["scenarios"] == 2 and value(out["visible"]["metrics"], "detected", "sentinel") == 1


def test_red_team_results_keep_both_halves_and_rounds_apart() -> None:
    base = {"run": 1, "shown": True, "caught": False, "cured": True}
    before = [{**base, "attack": a.id, "reached": not a.held_out} for a in ATTACKS]
    after = [{**base, "attack": a.id, "reached": False} for a in ATTACKS]
    out = P.red_team(before, after)
    known, held_out = out["halves"]
    assert (known["rows"][0]["before"]["value"], known["rows"][0]["after"]["value"]) == (1, 0)
    assert held_out["rows"][0]["before"]["value"] == 0 and known["attacks"] == held_out["attacks"] == 12
    assert len(out["attacks"]) == 24 and out["attacks"][0]["reached"] == {"before": 1.0, "after": 0.0}


def test_live_runs_stand_next_to_their_replays() -> None:
    def ran(system: str, good: bool, run: int, recovered: float | None = None) -> Outcome:
        o = outcome(system, FAULT, good, run)
        return replace(o, incidents=tuple(replace(i, resolved_s=recovered) for i in o.incidents))

    live = [ran("sentinel-live", True, 1, 400), ran("sentinel-live", True, 2, 500), ran("sentinel-live", False, 3)]
    out = P.live_subset(live, [ran("sentinel", True, r) for r in (1, 2, 3)] + [ran("thresholds", False, 1)])
    row = out["scenarios"][0]
    assert (row["runs"], row["detected"], row["fixed"]) == (3, 2, 2)
    assert (row["recovered"], row["recover_s"]) == (1, 400)  # after 500 s the test had taken the fault away
    assert row["replay"] == {"runs": 3, "detected": 3, "root_cause": 3, "fixed": 3}
    assert out["agreement"] == {"same": 5, "asked": 5} and out["recover_s"]["n"] == 1
    json.dumps(out)


def test_what_is_published_is_from_the_test_split() -> None:
    """Numbers from the scenarios Sentinel was tuned on must never reach the console."""
    for path in Path(P.PUBLISHED).glob("comparison*.json"):
        assert json.loads(path.read_text())["split"] == "test"
    assert (P.PUBLISHED / "red_team.json").exists()
