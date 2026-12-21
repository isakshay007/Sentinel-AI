import yaml

from faults import catalog

SLOS = {"S1", "S2", "S3", "S4", "S5"}
V1_FAULT_TYPES = {"memory_leak", "cpu_spike", "network_latency", "kill_service", "cache_failure"}


def test_ids_are_unique() -> None:
    assert len(catalog.BY_ID) == len(catalog.FAULTS)


def test_every_v1_fault_type_is_covered() -> None:
    assert {f.v1 for f in catalog.FAULTS if f.v1} == V1_FAULT_TYPES


def test_there_is_a_bad_deploy() -> None:
    assert any(f.mechanism == "rollout" for f in catalog.FAULTS)


def test_slos_exist() -> None:
    for f in catalog.FAULTS:
        assert f.slos and set(f.slos) <= SLOS, f.id


def test_chaos_manifests_are_scoped_and_capped() -> None:
    for f in catalog.FAULTS:
        if f.mechanism != "chaos":
            continue
        doc = yaml.safe_load(f.manifest_path.read_text())
        assert doc["apiVersion"] == "chaos-mesh.org/v1alpha1", f.id
        assert doc["metadata"]["namespace"] == catalog.NAMESPACE, f.id
        assert doc["spec"]["selector"]["labelSelectors"]["app.kubernetes.io/component"] == f.target, f.id
        assert "duration" in doc["spec"], f"{f.id} needs a duration safety cap"


def test_every_chaos_manifest_is_in_the_catalog() -> None:
    used = {f.manifest for f in catalog.FAULTS if f.manifest}
    assert {p.name for p in catalog.CHAOS_DIR.glob("*.yaml")} == used


def test_flag_and_rollout_entries_are_complete() -> None:
    for f in catalog.FAULTS:
        if f.mechanism == "flag":
            assert f.flag and f.variant and f.variant != "off", f.id
        if f.mechanism == "rollout":
            assert f.bad_env and f.bad_env.keys() == f.good_env.keys(), f.id


def test_get_unknown_fault() -> None:
    try:
        catalog.get("nope")
    except KeyError as e:
        assert "payment-down" in str(e)
    else:
        raise AssertionError("expected KeyError")
