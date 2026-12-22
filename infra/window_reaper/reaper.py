"""Decide what a forgotten GKE work window has left running, and what to delete (ADR-0003).

Pure logic with no Google libraries, so it is unit-tested in `tests/infra/`. The Cloud Run function in
`main.py` lists clusters, disks and alert policies, calls `plan`, and deletes what it returns. It runs every
30 minutes from Cloud Scheduler.

- A cluster older than `max_hours` is deleted. `infra/env/down.sh` is the normal way to close a window; this
  is the safety net for a window nobody closed.
- Once no cluster exists, unattached disks that Kubernetes created for volumes (`pvc-*`) are deleted: they
  outlive a deleted cluster and keep billing. So are the SLO alert policies, which bill per condition.
- So is the console's load balancer (P2-T8), which GKE builds for the Ingress and removes only when the Ingress
  is deleted, not with the cluster. Its pieces reference each other, so one layer goes per run, from the
  forwarding rule (the part that bills) down to the network endpoint groups; then the window's reserved
  address, once nothing uses it.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

WINDOW_LABEL = "window"  # user label on resources that exist only during a window (infra/env)

# Load balancer pieces GKE names for an Ingress (k8s1-, k8s2-) and a ManagedCertificate (mcrt-), by compute
# collection, in the order they can be deleted: each layer is referenced only by the ones before it.
LB_LAYERS: tuple[tuple[str, ...], ...] = (
    ("forwardingRules",),
    ("targetHttpsProxies", "targetHttpProxies"),
    ("urlMaps",),
    ("backendServices",),
    ("healthChecks", "sslCertificates", "networkEndpointGroups"),
)
GKE_PREFIXES = ("k8s1-", "k8s2-", "mcrt-")


@dataclass(frozen=True)
class Action:
    kind: str  # "cluster", "disk", "alert_policy", "load_balancer" or "address"
    target: str  # resource path for the API call (compute: relative to the project)
    reason: str


def _parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def _compute_path(self_link: str) -> str:
    """`.../projects/p/global/urlMaps/x` -> `global/urlMaps/x`."""
    return self_link.split("/projects/", 1)[1].split("/", 1)[1]


def _collection(self_link: str) -> str:
    return self_link.rstrip("/").split("/")[-2]


def plan(
    *,
    clusters: list[dict[str, Any]],
    disks: list[dict[str, Any]],
    alert_policies: list[dict[str, Any]],
    now: dt.datetime,
    max_hours: float,
    lb_resources: list[dict[str, Any]] | None = None,
    addresses: list[dict[str, Any]] | None = None,
) -> list[Action]:
    actions: list[Action] = []
    live = [c for c in clusters if c.get("status") != "STOPPING"]
    for c in live:
        age = (now - _parse_time(c["createTime"])).total_seconds() / 3600
        if age >= max_hours:
            actions.append(
                Action(
                    "cluster",
                    f"locations/{c['location']}/clusters/{c['name']}",
                    f"up {age:.1f} h, limit {max_hours:g} h",
                )
            )

    if clusters:  # wait until the cluster is gone: its disks are still attached or about to be released
        return actions

    for d in disks:
        if d["name"].startswith("pvc-") and not d.get("users"):
            zone = d["zone"].rsplit("/", 1)[-1]
            actions.append(Action("disk", f"zones/{zone}/disks/{d['name']}", "volume disk left by a deleted cluster"))
    for p in alert_policies:
        if p.get("userLabels", {}).get(WINDOW_LABEL) == "true":
            actions.append(Action("alert_policy", p["name"], "window alert policy without a cluster"))

    gke = [r for r in lb_resources or [] if r["name"].startswith(GKE_PREFIXES)]
    for layer in LB_LAYERS:
        found = [r for r in gke if _collection(r["selfLink"]) in layer]
        if found:
            actions += [
                Action("load_balancer", _compute_path(r["selfLink"]), "Ingress load balancer left by a deleted cluster")
                for r in found
            ]
            break
    for a in addresses or []:
        if a.get("labels", {}).get(WINDOW_LABEL) == "true" and a.get("status") == "RESERVED":
            actions.append(Action("address", _compute_path(a["selfLink"]), "window address without a cluster"))
    return actions
