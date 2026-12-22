"""Kubernetes MCP server against an in-memory fake of the apps/v1 and core/v1 APIs."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from kubernetes import client as k
from kubernetes.client.exceptions import ApiException

from mcp_servers import k8s_server as ks

NOW = datetime.now(UTC)
LABELS = {"app.kubernetes.io/component": "checkout"}


def template(image: str, hash_: str = "") -> k.V1PodTemplateSpec:
    labels = {**LABELS, **({"pod-template-hash": hash_} if hash_ else {})}
    return k.V1PodTemplateSpec(
        metadata=k.V1ObjectMeta(labels=labels),
        spec=k.V1PodSpec(containers=[k.V1Container(name="checkout", image=image)]),
    )


def deployment(replicas: int = 2, ready: int = 2, revision: int = 2) -> k.V1Deployment:
    return k.V1Deployment(
        metadata=k.V1ObjectMeta(name="checkout", uid="dep-uid", generation=3, annotations={ks.REVISION: str(revision)}),
        spec=k.V1DeploymentSpec(
            replicas=replicas, selector=k.V1LabelSelector(match_labels=LABELS), template=template("checkout:v2")
        ),
        status=k.V1DeploymentStatus(
            observed_generation=3,
            replicas=replicas,
            ready_replicas=ready,
            available_replicas=ready,
            updated_replicas=replicas,
        ),
    )


def replica_set(revision: int, image: str, age_min: int, owner: str = "dep-uid", restarted: str = "") -> k.V1ReplicaSet:
    tmpl = template(image, f"h{revision}")
    if restarted:
        tmpl.metadata.annotations = {"kubectl.kubernetes.io/restartedAt": restarted}
    return k.V1ReplicaSet(
        metadata=k.V1ObjectMeta(
            name=f"checkout-rs{revision}",
            annotations={ks.REVISION: str(revision), ks.CHANGE_CAUSE: f"deploy {image}"},
            creation_timestamp=NOW - timedelta(minutes=age_min),
            owner_references=[k.V1OwnerReference(api_version="apps/v1", kind="Deployment", name="checkout", uid=owner)],
        ),
        spec=k.V1ReplicaSetSpec(selector=k.V1LabelSelector(match_labels=LABELS), template=tmpl),
        status=k.V1ReplicaSetStatus(replicas=2 if revision == 2 else 0),
    )


def pod(name: str, ready: bool = True, restarts: int = 0, last: str | None = None) -> k.V1Pod:
    terminated = k.V1ContainerStateTerminated(exit_code=137, reason=last) if last else None
    return k.V1Pod(
        metadata=k.V1ObjectMeta(name=name, labels=LABELS),
        spec=k.V1PodSpec(containers=[k.V1Container(name="otel-sidecar"), k.V1Container(name="checkout")]),
        status=k.V1PodStatus(
            phase="Running",
            start_time=NOW,
            conditions=[k.V1PodCondition(type="Ready", status="True" if ready else "False")],
            container_statuses=[
                k.V1ContainerStatus(
                    name="checkout",
                    image="checkout:v2",
                    image_id="x",
                    ready=ready,
                    restart_count=restarts,
                    last_state=k.V1ContainerState(terminated=terminated),
                )
            ],
        ),
    )


def event(name: str, reason: str, age_min: int, kind: str = "Pod") -> k.CoreV1Event:
    return k.CoreV1Event(
        metadata=k.V1ObjectMeta(name=f"{name}.1"),
        involved_object=k.V1ObjectReference(kind=kind, name=name),
        reason=reason,
        message=f"{reason} on {name}",
        type="Warning",
        last_timestamp=NOW - timedelta(minutes=age_min),
        count=2,
    )


class FakeApps:
    def __init__(self, cluster):
        self.c = cluster

    def read_namespaced_deployment(self, name, namespace, **_):
        self.c.calls.append(("read", name, namespace))
        if name not in self.c.deployments:
            raise ApiException(status=404, reason="Not Found")
        return self.c.deployments[name]

    def list_namespaced_replica_set(self, namespace, label_selector, **_):
        return SimpleNamespace(items=self.c.replica_sets)

    def patch_namespaced_deployment(self, name, namespace, body, _content_type=None, dry_run=None, **_):
        if self.c.forbid_patch:
            raise ApiException(status=403, reason="Forbidden")
        if dry_run == "All":
            self.c.dry.append(("patch", name, body))
            return self.c.deployments[name]
        self.c.patches.append((name, namespace, body, _content_type))
        return self.c.deployments[name]


class FakeCore:
    def __init__(self, cluster):
        self.c = cluster

    def list_namespaced_pod(self, namespace, label_selector, **_):
        self.c.selectors.append(label_selector)
        return SimpleNamespace(items=self.c.pods)

    def read_namespaced_pod_log(self, name, namespace, container, tail_lines, previous, **_):
        self.c.log_calls.append((name, container, tail_lines, previous))
        if previous and self.c.no_previous:
            raise ApiException(status=400, reason="Bad Request")
        return f"{name} line 1\n{name} line 2\n"

    def list_namespaced_event(self, namespace, **_):
        return SimpleNamespace(items=self.c.events)

    def delete_namespaced_pod(self, name, namespace, dry_run=None, **_):
        (self.c.dry if dry_run == "All" else self.c.deleted).append((name, namespace))


@pytest.fixture
def cluster(monkeypatch):
    c = SimpleNamespace(
        deployments={"checkout": deployment()},
        replica_sets=[replica_set(2, "checkout:v2", 5), replica_set(1, "checkout:v1", 600)],
        pods=[pod("checkout-b", restarts=1), pod("checkout-a", restarts=4, last="OOMKilled")],
        events=[],
        calls=[],
        patches=[],
        selectors=[],
        log_calls=[],
        deleted=[],
        dry=[],
        forbid_patch=False,
        no_previous=False,
    )
    monkeypatch.setattr(ks, "_apis", lambda: (FakeApps(c), FakeCore(c)))
    monkeypatch.setattr(ks.time, "sleep", lambda s: None)
    return c


def call(tool, *args, **kwargs) -> dict:
    return json.loads(tool(*args, **kwargs))


def test_workload_status_summarises_deployment_and_pods(cluster) -> None:
    out = call(ks.get_workload_status, "checkout")
    assert (out["risk_level"], out["revision"], out["images"]) == ("safe", 2, ["checkout:v2"])
    assert out["replicas"]["desired"] == 2 and out["replicas"]["ready"] == 2
    assert [p["name"] for p in out["pods"]] == ["checkout-a", "checkout-b"]
    assert out["pods"][0]["last_termination_reason"] == "OOMKilled"
    assert out["pods"][0]["restarts"] == 4
    assert cluster.selectors == ["app.kubernetes.io/component=checkout"]
    assert cluster.calls == [("read", "checkout", "otel-demo")]


def test_unknown_service_is_reported_not_raised(cluster) -> None:
    out = call(ks.get_workload_status, "nope")
    assert out["status"] == "failed"
    assert out["error"] == "Kubernetes API 404: not found"


@pytest.mark.parametrize("name", ['checkout"', "../kube-system", "Checkout"])
def test_names_that_are_not_kubernetes_names_never_reach_the_api(cluster, name) -> None:
    out = call(ks.restart_workload, name)
    assert "invalid service name" in out["error"]
    assert cluster.calls == [] and cluster.patches == []


def test_rollout_history_flags_recent_deploy(cluster) -> None:
    out = call(ks.get_rollout_history, "checkout")
    assert out["current_revision"] == 2
    assert out["recent_deploy"] is True
    assert [(r["revision"], r["current"], r["change"], r["images"]) for r in out["revisions"]] == [
        (2, True, "deploy", ["checkout:v2"]),
        (1, False, "initial", ["checkout:v1"]),
    ]


def test_restarts_are_not_deploys(cluster) -> None:
    cluster.deployments["checkout"] = deployment(revision=2)
    cluster.replica_sets = [
        replica_set(1, "checkout:v1", 600),
        replica_set(2, "checkout:v1", 5, restarted="t1"),  # a restart, 5 minutes ago
    ]
    out = call(ks.get_rollout_history, "checkout")
    assert [r["change"] for r in out["revisions"]] == ["restart", "initial"]
    assert out["recent_deploy"] is False


def test_a_restart_after_a_bad_deploy_keeps_it_recent(cluster) -> None:
    cluster.deployments["checkout"] = deployment(revision=3)
    cluster.replica_sets = [
        replica_set(1, "checkout:v1", 600),
        replica_set(2, "checkout:v2", 10),
        replica_set(3, "checkout:v2", 2, restarted="t1"),
    ]
    out = call(ks.get_rollout_history, "checkout")
    assert [r["change"] for r in out["revisions"]] == ["restart", "deploy", "initial"]
    assert out["recent_deploy"] is True


def test_a_deploy_that_reuses_an_old_replica_set_counts_from_its_pods(cluster) -> None:
    # The same bad spec deployed again: Kubernetes reuses its 2-hour-old ReplicaSet, the pods are new.
    cluster.deployments["checkout"] = deployment(revision=3)
    cluster.replica_sets = [replica_set(1, "checkout:v1", 600), replica_set(3, "checkout:v2", 120)]
    fresh = pod("checkout-new")
    fresh.metadata.labels = {**LABELS, "pod-template-hash": "h3"}
    fresh.metadata.creation_timestamp = NOW - timedelta(minutes=4)
    cluster.pods = [fresh]
    assert call(ks.get_rollout_history, "checkout")["recent_deploy"] is True

    fresh.metadata.creation_timestamp = NOW - timedelta(minutes=90)
    assert call(ks.get_rollout_history, "checkout")["recent_deploy"] is False


def test_rollout_history_ignores_other_owners_and_old_deploys(cluster) -> None:
    cluster.replica_sets = [replica_set(2, "checkout:v2", 120), replica_set(7, "other:v7", 1, owner="other-uid")]
    out = call(ks.get_rollout_history, "checkout")
    assert out["recent_deploy"] is False
    assert [r["revision"] for r in out["revisions"]] == [2]


def test_pod_logs_read_the_service_container_and_clamp_lines(cluster) -> None:
    out = call(ks.get_pod_logs, "checkout", tail_lines=9999)
    assert out["logs"]["checkout-a"] == ["checkout-a line 1", "checkout-a line 2"]
    assert cluster.log_calls[0] == ("checkout-a", "checkout", 500, False)


def test_previous_logs_missing_is_empty_not_an_error(cluster) -> None:
    cluster.no_previous = True
    out = call(ks.get_pod_logs, "checkout", previous=True)
    assert out["logs"] == {"checkout-a": [], "checkout-b": []}


def test_events_keep_the_workloads_recent_events_newest_first(cluster) -> None:
    cluster.events = [
        event("checkout-a", "BackOff", 2),
        event("checkout-rs2", "SuccessfulCreate", 10, kind="ReplicaSet"),
        event("checkout-a", "OOMKilling", 1),
        event("frontend-x", "BackOff", 1),  # another workload
        event("checkout-b", "Pulled", 90),  # too old
    ]
    out = call(ks.get_events, "checkout", minutes=30)
    assert [(e["reason"], e["object"]) for e in out["events"]] == [
        ("OOMKilling", "Pod/checkout-a"),
        ("BackOff", "Pod/checkout-a"),
        ("SuccessfulCreate", "ReplicaSet/checkout-rs2"),
    ]


def test_delete_pod_picks_the_worst_pod(cluster) -> None:
    out = call(ks.delete_pod, "checkout")
    assert (out["status"], out["pod"], out["risk_level"]) == ("success", "checkout-a", "safe")
    assert cluster.deleted == [("checkout-a", "otel-demo")]


def test_delete_pod_refuses_when_it_would_take_the_service_down(cluster) -> None:
    cluster.deployments["checkout"] = deployment(replicas=1, ready=1)
    out = call(ks.delete_pod, "checkout")
    assert out["status"] == "refused"
    assert cluster.deleted == []


def test_delete_pod_refuses_another_workloads_pod(cluster) -> None:
    out = call(ks.delete_pod, "checkout", pod="payment-xyz")
    assert out["status"] == "refused"
    assert cluster.deleted == []


def test_restart_patches_the_template_annotation(cluster) -> None:
    out = call(ks.restart_workload, "checkout", reason="memory leak")
    assert (out["status"], out["risk_level"]) == ("success", "risky")
    name, ns, body, content_type = cluster.patches[0]
    assert (name, ns, content_type) == ("checkout", "otel-demo", ks.MERGE)
    assert "kubectl.kubernetes.io/restartedAt" in body["spec"]["template"]["metadata"]["annotations"]


def test_restart_reports_in_progress_when_rollout_is_slow(cluster, monkeypatch) -> None:
    cluster.deployments["checkout"] = deployment(ready=1)
    monkeypatch.setattr(ks, "WAIT_SECONDS", 0)
    assert call(ks.restart_workload, "checkout")["status"] == "in_progress"


def test_restart_forbidden_by_rbac_is_reported(cluster) -> None:
    cluster.forbid_patch = True
    out = call(ks.restart_workload, "checkout")
    assert out["error"] == "Kubernetes API 403: forbidden by Sentinel's RBAC"


@pytest.mark.parametrize("replicas", [0, 6, -1])
def test_scale_refuses_out_of_range(cluster, replicas) -> None:
    out = call(ks.scale_workload, "checkout", replicas)
    assert out["status"] == "refused"
    assert cluster.patches == []


def test_scale_patches_replicas(cluster) -> None:
    out = call(ks.scale_workload, "checkout", 2, reason="cpu")
    assert (out["previous_replicas"], out["replicas"], out["status"]) == (2, 2, "success")
    assert cluster.patches[0][2] == {"spec": {"replicas": 2}}


def test_rollback_restores_previous_template_without_hash_label(cluster) -> None:
    out = call(ks.rollback_workload, "checkout", reason="bad deploy")
    assert (out["from_revision"], out["to_revision"], out["risk_level"]) == (2, 1, "dangerous")
    _, _, body, content_type = cluster.patches[0]
    assert content_type == ks.JSON_PATCH
    assert body[0]["op"] == "replace" and body[0]["path"] == "/spec/template"
    value = body[0]["value"]
    assert value["spec"]["containers"][0]["image"] == "checkout:v1"
    assert value["metadata"]["labels"] == LABELS


def test_rollback_skips_restarts_of_the_bad_revision(cluster) -> None:
    cluster.deployments["checkout"] = deployment(revision=3)
    cluster.replica_sets = [
        replica_set(1, "checkout:v1", 600),
        replica_set(2, "checkout:v2", 10),
        replica_set(3, "checkout:v2", 2, restarted="t1"),
    ]
    out = call(ks.rollback_workload, "checkout")
    assert (out["from_revision"], out["to_revision"], out["images"]) == (3, 1, ["checkout:v1"])


def test_rollback_refuses_after_only_restarts(cluster) -> None:
    cluster.replica_sets = [replica_set(1, "checkout:v2", 600), replica_set(2, "checkout:v2", 5, restarted="t1")]
    assert call(ks.rollback_workload, "checkout")["status"] == "refused"


def test_rollback_refuses_without_previous_revision(cluster) -> None:
    cluster.replica_sets = [replica_set(2, "checkout:v2", 5)]
    out = call(ks.rollback_workload, "checkout")
    assert (out["status"], out["error"]) == ("refused", "no previous revision")
    assert cluster.patches == []


# --- dry run ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (ks.delete_pod, ("checkout",)),
        (ks.restart_workload, ("checkout",)),
        (ks.scale_workload, ("checkout", 3)),
        (ks.rollback_workload, ("checkout",)),
    ],
)
def test_dry_run_validates_without_changing_anything(cluster, tool, args) -> None:
    out = call(tool, *args, dry_run=True)
    assert out["status"] == "dry_run_ok"
    assert len(cluster.dry) == 1
    assert cluster.patches == [] and cluster.deleted == []


def test_dry_run_reports_what_the_real_call_would_refuse(cluster) -> None:
    cluster.forbid_patch = True
    assert "403" in call(ks.restart_workload, "checkout", dry_run=True)["error"]
    cluster.deployments["checkout"] = deployment(replicas=1, ready=1)
    assert call(ks.delete_pod, "checkout", dry_run=True)["status"] == "refused"


@pytest.mark.anyio
async def test_server_registers_the_tools_with_descriptions() -> None:
    tools = {t.name: t for t in await ks.mcp.list_tools()}
    assert set(tools) == {
        "get_workload_status",
        "get_rollout_history",
        "get_pod_logs",
        "get_events",
        "delete_pod",
        "restart_workload",
        "scale_workload",
        "rollback_workload",
    }
    assert all(t.description for t in tools.values())
    assert tools["scale_workload"].inputSchema["required"] == ["service", "replicas"]


def test_outside_a_cluster_it_needs_sentinels_kubeconfig(monkeypatch) -> None:
    """Never the default kubeconfig: that is usually the operator's admin context."""
    from kubernetes import config

    def not_in_cluster() -> None:
        raise config.ConfigException("not in a cluster")

    loaded: list[str] = []
    monkeypatch.setattr(config, "load_incluster_config", not_in_cluster)
    monkeypatch.setattr(config, "load_kube_config", lambda config_file, context: loaded.append(config_file))
    monkeypatch.delenv("SENTINEL_KUBECONFIG", raising=False)
    ks._apis.cache_clear()
    with pytest.raises(RuntimeError, match="SENTINEL_KUBECONFIG"):
        ks._apis()
    assert loaded == []

    monkeypatch.setenv("SENTINEL_KUBECONFIG", "sentinel-kubeconfig")
    ks._apis()
    assert loaded == ["sentinel-kubeconfig"]
    ks._apis.cache_clear()
