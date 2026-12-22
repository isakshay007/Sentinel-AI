"""
SentinelAI — Kubernetes MCP server.

Reads and changes the demo's Deployments through the Kubernetes API (ADR-0005). It works only in the target
namespace, and its ServiceAccount can do nothing else (deploy/helm/sentinel/templates/rbac.yaml).

Tools and risk tiers (docs/v2/ARCHITECTURE.md):
  get_workload_status, get_rollout_history, get_pod_logs, get_events   safe (read-only)
  delete_pod          safe: one pod of a Deployment that has another ready replica
  restart_workload    risky: rolling restart of every pod
  scale_workload      risky: 1 to 5 replicas
  rollback_workload   dangerous: back to the previous revision (needs approval)

Every write tool takes ``dry_run``: the API server validates the change (RBAC, admission, schema) without
persisting it, and the tool returns ``status: dry_run_ok``. The Executor dry-runs a plan before running it.

Run:
  python -m mcp_servers.k8s_server
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from functools import cache
from typing import Any

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from mcp.server.fastmcp import FastMCP

from backend.telemetry import check_service

logger = logging.getLogger(__name__)

mcp = FastMCP("SentinelAI-Kubernetes")

NAMESPACE = os.getenv("SENTINEL_TARGET_NAMESPACE", "otel-demo")
WAIT_SECONDS = int(os.getenv("SENTINEL_ROLLOUT_WAIT", "120"))
MAX_REPLICAS = 5
TIMEOUT = 10  # seconds per API call


def _dry(dry_run: bool) -> str | None:
    return "All" if dry_run else None  # server-side dry run: validated, admitted, not persisted


REVISION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"
# The generated client marks every field Optional; objects read back from the API server always carry the ones
# used here, so they are typed loosely instead of None-checked at each access.
Deployment = Any
Pod = Any
ReplicaSet = Any
PodTemplate = Any

MERGE = "application/merge-patch+json"
JSON_PATCH = "application/json-patch+json"


@cache
def _apis() -> tuple[client.AppsV1Api, client.CoreV1Api]:
    """In the cluster: the pod's ServiceAccount. Outside: SENTINEL_KUBECONFIG (scripts/sentinel_kubeconfig.sh),
    never the default kubeconfig, which usually holds the operator's admin context."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        kubeconfig = os.getenv("SENTINEL_KUBECONFIG")
        if not kubeconfig:
            raise RuntimeError(
                "SENTINEL_KUBECONFIG is not set: outside a cluster Sentinel acts only through its own ServiceAccount "
                "(scripts/sentinel_kubeconfig.sh), never your kubeconfig"
            ) from None
        config.load_kube_config(config_file=kubeconfig, context=os.getenv("SENTINEL_KUBE_CONTEXT") or None)
    return client.AppsV1Api(), client.CoreV1Api()


def _out(tool: str, **fields: Any) -> str:
    return json.dumps({"tool": tool, **fields}, indent=2, default=str)


def _error(tool: str, service: str, err: Exception) -> str:
    if isinstance(err, ApiException):
        reason = {403: "forbidden by Sentinel's RBAC", 404: "not found"}.get(err.status or 0, err.reason)
        message = f"Kubernetes API {err.status}: {reason}"
    else:
        message = str(err)
    logger.warning("[K8S_MCP] %s %s failed: %s", tool, service, message)
    return _out(tool, service=service, status="failed", error=message)


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


# --- reads -------------------------------------------------------------------------------------------


def _deployment(service: str) -> Deployment:
    apps, _ = _apis()
    return apps.read_namespaced_deployment(check_service(service), NAMESPACE, _request_timeout=TIMEOUT)


def _selector(dep: Deployment) -> str:
    labels = dep.spec.selector.match_labels or {}
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items()))


def _pods(dep: Deployment) -> list[Pod]:
    _, core = _apis()
    pods = core.list_namespaced_pod(NAMESPACE, label_selector=_selector(dep), _request_timeout=TIMEOUT).items
    return sorted(pods, key=lambda p: p.metadata.name)


def _replica_sets(dep: Deployment) -> list[ReplicaSet]:
    """The Deployment's ReplicaSets, oldest revision first."""
    apps, _ = _apis()
    items: list[ReplicaSet] = apps.list_namespaced_replica_set(
        NAMESPACE, label_selector=_selector(dep), _request_timeout=TIMEOUT
    ).items
    owned = [rs for rs in items if any(o.uid == dep.metadata.uid for o in rs.metadata.owner_references or [])]
    return sorted(owned, key=_revision)


def _revision(obj: Any) -> int:
    try:
        return int((obj.metadata.annotations or {}).get(REVISION, 0))
    except ValueError:
        return 0


def _pod_spec(template: PodTemplate) -> Any:
    """The pod spec as the API sees it; a restart changes only the template's annotations, not this."""
    return client.ApiClient().sanitize_for_serialization(template.spec)


def _changes(sets: list[ReplicaSet]) -> list[tuple[ReplicaSet, str]]:
    """Each revision (oldest first) with what made it: "initial", "deploy" (pod spec changed) or "restart"."""
    out: list[tuple[ReplicaSet, str]] = []
    for i, rs in enumerate(sets):
        if i == 0:
            out.append((rs, "initial"))
        else:
            same = _pod_spec(rs.spec.template) == _pod_spec(sets[i - 1].spec.template)
            out.append((rs, "restart" if same else "deploy"))
    return out


def _deployed_at(rs: ReplicaSet, pods: list[Pod]) -> datetime | None:
    """
    When a revision went live. Going back to an earlier pod spec (a rollback, or the same bad deploy again)
    reuses that spec's old ReplicaSet and its creation time, so take its oldest pod when that is newer.
    Replacing every pod of the revision (delete_pod on one replica) also moves this forward.
    """
    tmpl = rs.spec.template.metadata
    hash_ = ((tmpl.labels if tmpl else None) or {}).get("pod-template-hash")
    started = [
        p.metadata.creation_timestamp
        for p in pods
        if hash_ and (p.metadata.labels or {}).get("pod-template-hash") == hash_ and p.metadata.creation_timestamp
    ]
    times = [t for t in (rs.metadata.creation_timestamp, min(started, default=None)) if t]
    return max(times, default=None)


def _ready(pod: Pod) -> bool:
    return any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])


def _pod_summary(pod: Pod) -> dict[str, Any]:
    statuses = pod.status.container_statuses or []
    last = [
        s.last_state.terminated.reason
        for s in statuses
        if s.last_state and s.last_state.terminated and s.last_state.terminated.reason
    ]
    waiting = [s.state.waiting.reason for s in statuses if s.state and s.state.waiting and s.state.waiting.reason]
    return {
        "name": pod.metadata.name,
        "phase": pod.status.phase,
        "ready": _ready(pod),
        "restarts": sum(s.restart_count or 0 for s in statuses),
        "waiting_reason": waiting[0] if waiting else None,
        "last_termination_reason": last[0] if last else None,  # e.g. OOMKilled, Error
        "started_at": _iso(pod.status.start_time),
    }


def _images(template: PodTemplate) -> list[str]:
    return [c.image for c in template.spec.containers]


def _rollout(dep: Deployment) -> dict[str, Any]:
    st = dep.status
    return {
        "desired": dep.spec.replicas,
        "ready": st.ready_replicas or 0,
        "available": st.available_replicas or 0,
        "updated": st.updated_replicas or 0,
        "unavailable": st.unavailable_replicas or 0,
        "conditions": [
            {"type": c.type, "status": c.status, "reason": c.reason, "message": c.message} for c in st.conditions or []
        ],
    }


def _done(dep: Deployment) -> bool:
    st, want = dep.status, dep.spec.replicas
    return (
        (st.observed_generation or 0) >= (dep.metadata.generation or 0)
        and (st.updated_replicas or 0) == want
        and (st.available_replicas or 0) == want
        and (st.replicas or 0) == want
    )


def _wait(service: str) -> tuple[bool, float]:
    """Wait for the rollout to finish; (finished, seconds)."""
    start = time.monotonic()
    while True:
        if _done(_deployment(service)):
            return True, round(time.monotonic() - start, 1)
        if time.monotonic() - start >= WAIT_SECONDS:
            return False, round(time.monotonic() - start, 1)
        time.sleep(3)


def replica_counts(service: str) -> tuple[int, int]:
    """(available, desired) replicas of the service's Deployment; for the Watcher's liveness check."""
    dep = _deployment(service)
    return dep.status.available_replicas or 0, dep.spec.replicas or 0


@mcp.tool()
def get_workload_status(service: str) -> str:
    """
    Status of a service's Deployment and its pods: desired, ready and available replicas, images, rollout
    conditions, and per pod its phase, readiness, restarts and why its last container stopped (e.g. OOMKilled).

    Risk level: SAFE (read-only).
    """
    try:
        dep = _deployment(service)
        pods = _pods(dep)
    except Exception as e:
        return _error("get_workload_status", service, e)
    return _out(
        "get_workload_status",
        risk_level="safe",
        service=service,
        revision=_revision(dep),
        images=_images(dep.spec.template),
        replicas=_rollout(dep),
        pods=[_pod_summary(p) for p in pods],
    )


@mcp.tool()
def get_rollout_history(service: str) -> str:
    """
    The Deployment's revisions, newest first: image, creation time, change cause and what made each one
    ("deploy" when the pod spec changed, "restart" when only a restart did). `recent_deploy` is true when the
    last deploy went live less than 30 minutes ago (a reused ReplicaSet counts from its pods); restarts do not
    count.

    Risk level: SAFE (read-only).
    """
    try:
        dep = _deployment(service)
        sets = _replica_sets(dep)
    except Exception as e:
        return _error("get_rollout_history", service, e)
    current = _revision(dep)
    changes = _changes(sets)
    revisions = [
        {
            "revision": _revision(rs),
            "current": _revision(rs) == current,
            "change": change,
            "images": _images(rs.spec.template),
            "created_at": _iso(rs.metadata.creation_timestamp),
            "replicas": rs.status.replicas or 0,
            "change_cause": (rs.metadata.annotations or {}).get(CHANGE_CAUSE),
        }
        for rs, change in reversed(changes)
    ]
    deploys = [rs for rs, change in changes if change == "deploy"]
    try:
        last = _deployed_at(deploys[-1], _pods(dep)) if deploys else None
    except Exception:
        last = deploys[-1].metadata.creation_timestamp
    recent = bool(last and datetime.now(UTC) - last < timedelta(minutes=30))
    return _out(
        "get_rollout_history",
        risk_level="safe",
        service=service,
        current_revision=current,
        recent_deploy=recent,
        revisions=revisions,
    )


@mcp.tool()
def get_pod_logs(service: str, tail_lines: int = 100, previous: bool = False) -> str:
    """
    Last lines of the service container's logs, for up to 3 of its pods. `previous` reads the container
    instance that stopped last (useful after a crash or OOMKill). tail_lines: 1 to 500.

    Risk level: SAFE (read-only).
    """
    tail = max(1, min(int(tail_lines), 500))
    try:
        dep = _deployment(service)
        _, core = _apis()
        logs = {}
        for pod in _pods(dep)[:3]:
            names = [c.name for c in pod.spec.containers]
            container = service if service in names else names[0]
            try:
                text = core.read_namespaced_pod_log(
                    pod.metadata.name,
                    NAMESPACE,
                    container=container,
                    tail_lines=tail,
                    previous=previous,
                    limit_bytes=64_000,
                    _request_timeout=TIMEOUT,
                )
            except ApiException as e:
                if e.status != 400:  # 400: no previous container to read
                    raise
                text = ""
            logs[pod.metadata.name] = text.splitlines()
    except Exception as e:
        return _error("get_pod_logs", service, e)
    return _out("get_pod_logs", risk_level="safe", service=service, previous=previous, logs=logs)


@mcp.tool()
def get_events(service: str, minutes: int = 30) -> str:
    """
    Kubernetes events for the service's Deployment, ReplicaSets and pods in the last N minutes (scheduling,
    image pulls, probe failures, OOM kills, scaling), newest first, at most 50.

    Risk level: SAFE (read-only).
    """
    try:
        dep = _deployment(service)
        names = {dep.metadata.name} | {rs.metadata.name for rs in _replica_sets(dep)}
        names |= {p.metadata.name for p in _pods(dep)}
        _, core = _apis()
        items = core.list_namespaced_event(NAMESPACE, _request_timeout=TIMEOUT).items
    except Exception as e:
        return _error("get_events", service, e)
    since = datetime.now(UTC) - timedelta(minutes=max(1, minutes))
    events: list[dict[str, Any]] = []
    for ev in items:
        when = ev.last_timestamp or ev.event_time or ev.metadata.creation_timestamp
        if ev.involved_object.name in names and when and when >= since:
            events.append(
                {
                    "time": _iso(when),
                    "type": ev.type,
                    "reason": ev.reason,
                    "object": f"{ev.involved_object.kind}/{ev.involved_object.name}",
                    "message": ev.message,
                    "count": ev.count or 1,
                }
            )
    events.sort(key=lambda e: str(e["time"]), reverse=True)
    return _out("get_events", risk_level="safe", service=service, minutes=minutes, events=events[:50])


# --- actions -----------------------------------------------------------------------------------------


@mcp.tool()
def delete_pod(service: str, pod: str = "", reason: str = "", dry_run: bool = False) -> str:
    """
    Delete one pod of the service; its Deployment replaces it. Refused unless another replica is ready, so it
    never takes the service down. Without `pod`, picks the pod in the worst state (not ready, most restarts).

    Risk level: SAFE (one replica, others keep serving).
    """
    try:
        dep = _deployment(service)
        pods = _pods(dep)
        if (dep.status.ready_replicas or 0) < 2:
            return _out(
                "delete_pod",
                service=service,
                status="refused",
                error="fewer than 2 ready replicas: deleting a pod would take the service down; use restart_workload",
            )
        by_name = {p.metadata.name: p for p in pods}
        if pod and pod not in by_name:
            return _out("delete_pod", service=service, status="refused", error=f"pod {pod!r} is not one of {service}")
        target = by_name[pod] if pod else max(pods, key=lambda p: (not _ready(p), _pod_summary(p)["restarts"]))
        _, core = _apis()
        core.delete_namespaced_pod(target.metadata.name, NAMESPACE, dry_run=_dry(dry_run), _request_timeout=TIMEOUT)
    except Exception as e:
        return _error("delete_pod", service, e)
    if dry_run:
        return _out("delete_pod", status="dry_run_ok", service=service, pod=target.metadata.name)
    logger.info("[K8S_MCP] delete_pod %s/%s reason=%s", service, target.metadata.name, reason)
    return _out("delete_pod", risk_level="safe", status="success", service=service, pod=target.metadata.name)


@mcp.tool()
def restart_workload(service: str, reason: str = "", dry_run: bool = False) -> str:
    """
    Rolling restart of every pod of the service (like `kubectl rollout restart`), then wait for the rollout.
    Use for memory leaks, stuck processes or a dependency that came back.

    Risk level: RISKY (each pod restarts; a single-replica service is briefly down).
    """
    patch = {
        "spec": {
            "template": {
                "metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": datetime.now(UTC).isoformat()}}
            }
        }
    }
    try:
        apps, _ = _apis()
        apps.patch_namespaced_deployment(
            check_service(service),
            NAMESPACE,
            patch,
            dry_run=_dry(dry_run),
            _content_type=MERGE,
            _request_timeout=TIMEOUT,
        )
        if dry_run:
            return _out("restart_workload", status="dry_run_ok", service=service)
        finished, seconds = _wait(service)
    except Exception as e:
        return _error("restart_workload", service, e)
    logger.info("[K8S_MCP] restart_workload %s reason=%s finished=%s", service, reason, finished)
    return _out(
        "restart_workload",
        risk_level="risky",
        status="success" if finished else "in_progress",
        service=service,
        rollout_seconds=seconds,
        reason=reason,
    )


@mcp.tool()
def scale_workload(service: str, replicas: int, reason: str = "", dry_run: bool = False) -> str:
    """
    Set the service's replica count (1 to 5), then wait for the rollout. Use for load-driven CPU or latency.

    Risk level: RISKY (scaling down removes capacity; scaling up uses node capacity).
    """
    if not 1 <= int(replicas) <= MAX_REPLICAS:
        return _out("scale_workload", service=service, status="refused", error=f"replicas must be 1 to {MAX_REPLICAS}")
    try:
        before = _deployment(service).spec.replicas
        apps, _ = _apis()
        apps.patch_namespaced_deployment(
            service,
            NAMESPACE,
            {"spec": {"replicas": int(replicas)}},
            dry_run=_dry(dry_run),
            _content_type=MERGE,
            _request_timeout=TIMEOUT,
        )
        if dry_run:
            return _out("scale_workload", status="dry_run_ok", service=service, previous_replicas=before)
        finished, seconds = _wait(service)
    except Exception as e:
        return _error("scale_workload", service, e)
    logger.info("[K8S_MCP] scale_workload %s %s->%s reason=%s", service, before, replicas, reason)
    return _out(
        "scale_workload",
        risk_level="risky",
        status="success" if finished else "in_progress",
        service=service,
        previous_replicas=before,
        replicas=int(replicas),
        rollout_seconds=seconds,
        reason=reason,
    )


@mcp.tool()
def rollback_workload(service: str, reason: str = "", dry_run: bool = False) -> str:
    """
    Put the service back on the last revision whose pod spec differs from the current one (like
    `kubectl rollout undo`, but skipping revisions that were only restarts), then wait for the rollout. Use when
    a recent deploy caused the incident (see get_rollout_history).

    Risk level: DANGEROUS (changes what runs; needs human approval).
    """
    try:
        dep = _deployment(service)
        current = _revision(dep)
        sets = _replica_sets(dep)
        now = next((rs for rs in sets if _revision(rs) == current), None)
        spec = _pod_spec(now.spec.template if now else dep.spec.template)
        older = [rs for rs in sets if _revision(rs) < current and _pod_spec(rs.spec.template) != spec]
        if not older:
            return _out("rollback_workload", service=service, status="refused", error="no previous revision")
        target = older[-1]
        template = client.ApiClient().sanitize_for_serialization(target.spec.template)
        template.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
        apps, _ = _apis()
        apps.patch_namespaced_deployment(
            service,
            NAMESPACE,
            [{"op": "replace", "path": "/spec/template", "value": template}],
            dry_run=_dry(dry_run),
            _content_type=JSON_PATCH,
            _request_timeout=TIMEOUT,
        )
        if dry_run:
            return _out("rollback_workload", status="dry_run_ok", service=service, to_revision=_revision(target))
        finished, seconds = _wait(service)
    except Exception as e:
        return _error("rollback_workload", service, e)
    logger.info("[K8S_MCP] rollback_workload %s %s->%s reason=%s", service, current, _revision(target), reason)
    return _out(
        "rollback_workload",
        risk_level="dangerous",
        status="success" if finished else "in_progress",
        service=service,
        from_revision=current,
        to_revision=_revision(target),
        images=_images(target.spec.template),
        rollout_seconds=seconds,
        reason=reason,
    )


if __name__ == "__main__":
    mcp.run()
