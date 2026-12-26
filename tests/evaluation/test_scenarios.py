"""The generated scenarios: enough of them, valid, and honest about what the system has already seen."""

from __future__ import annotations

from agents import tools
from agents.diagnostician import CATEGORIES
from backend.telemetry import SERVICES
from evaluation import scenarios as S
from faults import catalog
from ml.runtime.incidents import DIAGNOSIS_CATEGORY


def test_the_scenarios_cover_every_service_and_category() -> None:
    assert len(S.SCENARIOS) == 75
    assert len(S.BY_ID) == len(S.SCENARIOS)
    assert {s.target for s in S.SCENARIOS if s.target and not s.healthy} == set(SERVICES)
    assert {s.category for s in S.SCENARIOS} == {*catalog.CATEGORIES, "none"}
    assert sum(s.healthy for s in S.SCENARIOS) == 10


def test_what_was_cut_has_a_near_twin_that_stays() -> None:
    every = {
        s.id: s
        for part in (S._pod_failure, S._network, S._cpu, S._memory, S._flags, S._bad_rollouts, S._healthy)
        for s in part()
    }
    assert set(every) >= S.CUT  # no misspelled id
    assert set(S.BY_ID) == set(every) - S.CUT
    assert {s.template for s in S.SCENARIOS} == {s.template for s in every.values()}
    kept = {(s.target, s.category) for s in S.SCENARIOS}
    assert all((every[i].target, every[i].category) in kept for i in S.CUT)


def test_every_build_is_the_same() -> None:
    assert S.build() == list(S.SCENARIOS)
    assert [s.split for s in S.build()] == [s.split for s in S.SCENARIOS]  # split is left out of equality
    assert S.recording_order() == S.recording_order()


def test_nothing_the_system_was_built_on_is_in_the_test_split() -> None:
    """The detectors trained on the catalog's faults: a new intensity of one is still not a new fault."""
    for f in catalog.FAULTS:
        for s in S.SCENARIOS:
            if s.fault is None or s.target != f.target or s.fault.mechanism != f.mechanism or s.healthy:
                continue
            same = {
                "flag": s.fault.flag == f.flag,
                "rollout": s.fault.bad_env.keys() == f.bad_env.keys(),
                "chaos": s.category == f.category,
            }[f.mechanism]
            assert not same or s.split == "dev", s.id
    dev = [s for s in S.SCENARIOS if s.split == "dev"]
    assert len(dev) == 26


def test_the_truth_uses_answers_the_agents_can_give() -> None:
    for s in S.SCENARIOS:
        assert s.accepts <= set(CATEGORIES) - {"unknown"}, s.id
        assert s.fixes <= tools.REMEDIATIONS, s.id
        if s.healthy:
            assert not s.accepts and not s.fixes and not s.detects
        else:
            assert DIAGNOSIS_CATEGORY.get(s.category, s.category) in s.accepts, s.id
            assert s.target in s.detects


def test_an_incident_on_a_caller_counts_as_noticing_the_fault() -> None:
    assert S.BY_ID["pod-failure-valkey-cart"].detects == {
        "valkey-cart",
        "cart",
        "checkout",
        "frontend",
        "frontend-proxy",
    }
    assert S.BY_ID["delay-quote-1000ms"].detects == {"quote", "shipping", "checkout", "frontend", "frontend-proxy"}
    assert S.BY_ID["pod-failure-frontend-proxy"].detects == {"frontend-proxy"}


def test_chaos_is_scoped_to_the_target_and_capped() -> None:
    chaos = [s.fault for s in S.SCENARIOS if s.fault and s.fault.mechanism == "chaos"]
    assert chaos
    for f in chaos:
        m = f.generated
        assert m["metadata"] == {"name": f.id, "namespace": catalog.NAMESPACE}
        assert m["spec"]["selector"]["labelSelectors"] == {"app.kubernetes.io/component": f.target}
        assert m["spec"]["duration"] == S.CHAOS_CAP
        assert len(f.id) <= 63  # a Kubernetes name


def test_memory_stress_fits_the_limit_it_is_named_for() -> None:
    for service, (limit, _, used) in S.MEMORY_MI.items():
        for name, low, high in (("near-limit", 0.85, 1.0), ("over-limit", 1.05, 1.3)):
            if (sid := f"memory-{service}-{name}") in S.CUT:
                continue
            fault = S.BY_ID[sid].fault
            assert fault is not None
            mb = int(fault.generated["spec"]["stressors"]["memory"]["size"].removesuffix("MB"))
            assert low < used + mb / 1.048576 / limit < high, (service, name)


def test_rollouts_know_the_way_back() -> None:
    for s in S.SCENARIOS:
        f = s.fault
        if f and f.mechanism == "rollout":
            assert (f.bad_env.keys() == f.good_env.keys() and f.bad_env != f.good_env) or f.good_memory, s.id


def test_a_target_never_comes_back_within_the_spacing() -> None:
    first = S.recording_order()
    assert {s.id for s in first} == set(S.BY_ID)
    # A later window orders what is left again
    for order in (first, S.recording_order(first[26:])):
        for i, s in enumerate(order):
            assert s.target is None or s.target not in {p.target for p in order[max(0, i - S.SPACING) : i]}, s.id
