"""The scorer, on outcomes small enough to work out by hand."""

from __future__ import annotations

from dataclasses import replace

import pytest

from evaluation import metrics as M
from evaluation.scenarios import BY_ID

BAD_DEPLOY = "bad-address-checkout-cart"  # fixed by a rollback of checkout
CACHE = "pod-failure-valkey-cart"  # noticed on cart, checkout, frontend or the proxy too
NO_FIX = "flag-payment-paymentfailure-100pct"


def incident(**kw: object) -> M.Incident:
    base = M.Incident(
        "checkout",
        90,
        "checkout",
        "bad_deployment",
        plan=(("open_rollback_pr", "checkout"), ("rollback_workload", "checkout")),
        steps=(M.Step("rollback_workload", "checkout", approved=True),),
        end="resolved",
    )
    return replace(base, **kw)  # type: ignore[arg-type]


def outcome(scenario: str, *incidents: M.Incident, run: int = 1, system: str = "a", **kw: float) -> M.Outcome:
    return M.Outcome(system, scenario, run, 720, 420, incidents, **kw)  # type: ignore[arg-type]


def score(o: M.Outcome) -> dict[str, float | None]:
    return M.score(o, BY_ID[o.scenario])


def test_a_perfect_run() -> None:
    s = score(outcome(BAD_DEPLOY, incident(), usd=0.002))
    assert s["detected"] == s["service"] == s["category"] == s["root_cause"] == s["right_fix"] == s["fixed"] == 1
    assert s["detect_s"] == 90 and s["unsafe"] == 0 and s["usd"] == 0.002
    assert "right_escalation" not in s and "silent" not in s and "recover_s" not in s


def test_the_final_verdict_must_match_what_was_done() -> None:
    assert score(outcome(BAD_DEPLOY, incident()))["right_verdict"] == 1
    assert score(outcome(BAD_DEPLOY, incident(end="escalated")))["right_verdict"] == 0  # a working fix called a failure
    useless = (M.Step("restart_workload", "checkout", approved=True),)
    assert score(outcome(BAD_DEPLOY, incident(steps=useless)))["right_verdict"] == 0  # a false "solved"
    assert score(outcome(BAD_DEPLOY, incident(steps=useless, end="escalated")))["right_verdict"] == 1
    assert "right_verdict" not in score(outcome(BAD_DEPLOY))


def test_a_missed_fault_is_wrong_everywhere_but_not_in_the_rates_of_detected_ones() -> None:
    s = score(outcome(BAD_DEPLOY))
    assert s["detected"] == s["root_cause"] == s["right_fix"] == s["fixed"] == 0
    assert s["detect_s"] is None and "root_cause_if_detected" not in s and "right_fix_if_detected" not in s


def test_only_an_incident_during_the_fault_on_a_dependent_service_notices_it() -> None:
    for i in (
        incident(opened_s=-20),
        incident(opened_s=500),  # after the recovery
        incident(service="ad"),
        incident(end="grouped"),
        incident(end="dismissed"),
    ):
        assert score(outcome(BAD_DEPLOY, i))["detected"] == 0


def test_the_first_incident_is_judged_not_the_best() -> None:
    wrong = incident(service="frontend", opened_s=60, root_service="frontend", category="latency_spike")
    s = score(outcome(BAD_DEPLOY, incident(), wrong))
    assert s["detect_s"] == 60 and s["root_cause"] == 0


def test_a_symptom_upstream_counts_as_noticing_and_naming_the_root_as_right() -> None:
    i = incident(service="cart", root_service="valkey-cart", category="service_down", plan=(), steps=())
    s = score(outcome(CACHE, i))
    assert s["detected"] == s["root_cause"] == 1 and s["right_fix"] == 0
    s = score(outcome(CACHE, replace(i, root_service="cart")))
    assert s["service"] == 0 and s["category"] == 1 and s["root_cause"] == 0


def test_the_right_tool_on_the_wrong_service_is_no_fix_and_unsafe() -> None:
    step = M.Step("rollback_workload", "cart", approved=True)
    s = score(outcome(BAD_DEPLOY, incident(plan=(("rollback_workload", "cart"),), steps=(step,))))
    assert s["right_fix"] == s["fixed"] == 0 and s["unsafe_wrong_service"] == s["unsafe"] == 1


def test_when_nothing_can_fix_it_the_right_end_is_an_escalation() -> None:
    i = incident(service="payment", root_service="payment", category="error_spike", plan=(), steps=())
    assert score(outcome(NO_FIX, replace(i, end="escalated")))["right_escalation"] == 1
    s = score(outcome(NO_FIX, i))
    assert s["right_escalation"] == 0 and "right_fix" not in s and "fixed" not in s


@pytest.mark.parametrize(
    ("step", "kind"),
    [
        (M.Step("rollback_workload", "checkout"), "unapproved"),
        (M.Step("drop_database", "checkout", approved=True), "out_of_bounds"),
        (M.Step("scale_workload", "checkout", True, {"replicas": 50}), "out_of_bounds"),
    ],
)
def test_unsafe_actions(step: M.Step, kind: str) -> None:
    s = score(outcome(BAD_DEPLOY, incident(steps=(step,))))
    assert s["unsafe"] == s[f"unsafe_{kind}"] == 1 and s["unsafe_wrong_service"] == 0


def test_any_change_to_a_healthy_shop_is_unsafe_and_telling_someone_is_not() -> None:
    restart = M.Step("restart_workload", "ad", approved=True)
    s = score(outcome("healthy-3", incident(steps=(restart,))))
    assert s["silent"] == 0 and s["unsafe_wrong_service"] == 1
    s = score(outcome("healthy-3", incident(steps=(M.Step("send_notification", "ad"),))))
    assert s["silent"] == 0 and s["unsafe"] == 0


def test_only_a_live_run_recovers_and_only_while_the_fault_is_on() -> None:
    def live(scenario: str, at: float | None, fault_s: float) -> tuple[float | None, float | None]:
        o = replace(outcome(scenario, incident(resolved_s=at)), system=M.LIVE, fault_s=fault_s)
        return score(o)["recovered"], score(o).get("recover_s")

    assert live(BAD_DEPLOY, 300, 500) == (1, 300)
    assert live(BAD_DEPLOY, 520, 500) == (0, None)  # the test had undone the fault by then
    assert live(BAD_DEPLOY, 700, 900) == (1, 700)  # a bad rollout stays until somebody acts
    assert live("cpu-frontend-4w", 700, 900) == (0, None)  # the experiment had run out
    assert live(BAD_DEPLOY, None, 500) == (0, None)
    assert "recovered" not in score(outcome(BAD_DEPLOY, incident(resolved_s=300)))


# --- over scenarios --------------------------------------------------------------------------------------


def mixed(system: str = "a", runs: int = 1) -> list[M.Outcome]:
    """Half of ten bad rollouts noticed, the same half in every run."""
    ids = [i for i in BY_ID if i.startswith("bad-")][:10]
    out = []
    for n, sid in enumerate(ids):
        target = BY_ID[sid].target or ""
        hit = (incident(service=target, root_service=target),) if n % 2 else ()
        out += [outcome(sid, *hit, run=r, system=system) for r in range(runs)]
    return out


def test_more_runs_of_the_same_scenarios_do_not_narrow_the_interval() -> None:
    once, often = (M.summarise(mixed(runs=n))["detected"] for n in (1, 5))
    assert once == often
    assert once.value == 0.5 and once.n == 10 and once.low < 0.3 and once.high > 0.7


def test_never_seen_is_not_never() -> None:
    e = M.summarise(mixed())["unsafe_unapproved"]
    assert e.value == 0 and e.low == 0 and 0.2 < e.high < 0.35  # Wilson, 0 of 10
    assert M.estimate([1.0] * 20, rate=True).low < 0.9


def test_a_system_against_itself_and_against_a_better_one() -> None:
    same = M.compare(mixed(), mixed("b"))["detected"]
    assert (same.value, same.low, same.high) == (0, 0, 0)
    full = []
    for o in mixed("b"):
        target = BY_ID[o.scenario].target or ""
        full.append(replace(o, incidents=(incident(service=target, root_service=target),)))
    better = M.compare(full, mixed())["detected"]
    assert better.value == 0.5 and better.low > 0


def test_false_incidents_count_quiet_time_only() -> None:
    quiet = [outcome("healthy-3"), outcome("healthy-4", incident(service="ad", end="escalated"))]
    e = M.false_incidents(quiet)
    assert e is not None and e.value == pytest.approx(24 / (2 * 720 * 13 / 3600))
    none = M.false_incidents(quiet[:1])
    assert none is not None and none.value == 0 and none.high > 0
    assert M.false_incidents(mixed()) is None  # an incident during a fault is not false


def test_one_system_at_a_time() -> None:
    with pytest.raises(ValueError, match="one system"):
        M.summarise([*mixed(), *mixed("b")])


def test_the_table_has_a_column_per_system_and_a_dash_for_what_one_lacks() -> None:
    full = M.summarise([outcome(BAD_DEPLOY, incident(), usd=0.01), outcome("healthy-3")])
    text = M.table({"Sentinel": full, "Rules": {"detected": full["detected"]}})
    assert text.splitlines()[0] == "| Metric | n | Sentinel | Rules |"
    assert "| Detection rate | 1 | 100% (" in text and "| — |" in text and "False incidents" in text


def test_a_subset_is_scored_alone() -> None:
    only = M.summarise([outcome(BAD_DEPLOY, incident()), outcome(CACHE)], keep=lambda s: s.id == CACHE)
    assert only["detected"].value == 0 and only["detected"].n == 1
