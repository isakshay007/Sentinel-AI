import datetime as dt
from typing import Any

from infra.window_reaper.reaper import Action, plan

NOW = dt.datetime(2026, 12, 22, 20, 0, tzinfo=dt.UTC)


def cluster(hours_ago: float, status: str = "RUNNING") -> dict:
    created = (NOW - dt.timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    return {"name": "sentinel", "location": "us-central1-a", "createTime": created, "status": status}


def disk(name: str, users: list[str] | None = None) -> dict:
    d = {"name": name, "zone": "https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a"}
    if users:
        d["users"] = users
    return d


POLICY = {"name": "projects/p/alertPolicies/1", "userLabels": {"window": "true"}}
OTHER_POLICY = {"name": "projects/p/alertPolicies/2", "userLabels": {}}


def run(**kw: Any) -> list[Action]:
    args: dict[str, Any] = {"clusters": [], "disks": [], "alert_policies": [], "now": NOW, "max_hours": 10.0}
    args.update(kw)
    return plan(**args)


def test_young_cluster_is_left_alone() -> None:
    assert run(clusters=[cluster(9.5)], disks=[disk("pvc-1")], alert_policies=[POLICY]) == []


def test_old_cluster_is_deleted_but_its_disks_wait() -> None:
    actions = run(clusters=[cluster(10.2)], disks=[disk("pvc-1")], alert_policies=[POLICY])
    assert [(a.kind, a.target) for a in actions] == [("cluster", "locations/us-central1-a/clusters/sentinel")]
    assert "10.2 h" in actions[0].reason


def test_cluster_already_stopping_is_not_deleted_again() -> None:
    assert run(clusters=[cluster(12, status="STOPPING")], disks=[disk("pvc-1")]) == []


def test_without_a_cluster_leftover_volume_disks_and_window_policies_go() -> None:
    actions = run(
        disks=[disk("pvc-1"), disk("pvc-2", users=["instances/vm"]), disk("boot-disk")],
        alert_policies=[POLICY, OTHER_POLICY],
    )
    assert [(a.kind, a.target) for a in actions] == [
        ("disk", "zones/us-central1-a/disks/pvc-1"),
        ("alert_policy", "projects/p/alertPolicies/1"),
    ]


def test_nothing_left_means_nothing_to_do() -> None:
    assert run() == []


def lb(collection: str, name: str, zone: str | None = None) -> dict:
    scope = f"zones/{zone}" if zone else "global"
    return {"name": name, "selfLink": f"https://www.googleapis.com/compute/v1/projects/p/{scope}/{collection}/{name}"}


LOAD_BALANCER = [
    lb("forwardingRules", "k8s2-fs-abc"),
    lb("forwardingRules", "k8s2-fr-abc"),
    lb("targetHttpsProxies", "k8s2-ts-abc"),
    lb("targetHttpProxies", "k8s2-tp-abc"),
    lb("urlMaps", "k8s2-um-abc"),
    lb("backendServices", "k8s1-abc-sentinel-sentinel-console-3000-x"),
    lb("healthChecks", "k8s1-abc-sentinel-sentinel-console-3000-x"),
    lb("sslCertificates", "mcrt-1234"),
    lb("networkEndpointGroups", "k8s1-abc-sentinel-sentinel-console-3000-x", zone="us-central1-a"),
]


def address(status: str, labels: dict | None = None) -> dict:
    link = "https://www.googleapis.com/compute/v1/projects/p/global/addresses/sentinel-console"
    return {"name": "sentinel-console", "selfLink": link, "status": status, "labels": labels or {}}


def test_load_balancer_waits_for_the_cluster_to_go() -> None:
    assert run(clusters=[cluster(10.2)], lb_resources=LOAD_BALANCER)[1:] == []


def test_load_balancer_goes_one_layer_per_run_forwarding_rules_first() -> None:
    remaining = list(LOAD_BALANCER)
    layers = []
    while actions := run(lb_resources=remaining):
        layers.append(sorted(a.target.split("/")[1] for a in actions))
        gone = {a.target for a in actions}
        remaining = [r for r in remaining if r["selfLink"].split("/projects/p/")[1] not in gone]
    assert layers == [
        ["forwardingRules", "forwardingRules"],
        ["targetHttpProxies", "targetHttpsProxies"],
        ["urlMaps"],
        ["backendServices"],
        ["healthChecks", "sslCertificates", "us-central1-a"],
    ]
    assert run(lb_resources=[LOAD_BALANCER[-1]])[0].target == (
        "zones/us-central1-a/networkEndpointGroups/k8s1-abc-sentinel-sentinel-console-3000-x"
    )


def test_only_gke_named_load_balancer_pieces_are_touched() -> None:
    assert run(lb_resources=[lb("forwardingRules", "my-own-lb"), lb("urlMaps", "website")]) == []


def test_window_address_is_released_once_unused() -> None:
    assert run(addresses=[address("IN_USE", {"window": "true"})]) == []
    assert run(addresses=[address("RESERVED")]) == []  # not a window address
    assert [(a.kind, a.target) for a in run(addresses=[address("RESERVED", {"window": "true"})])] == [
        ("address", "global/addresses/sentinel-console")
    ]
