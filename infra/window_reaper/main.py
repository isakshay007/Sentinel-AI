"""Cloud Run function: close a GKE work window nobody closed, and clean up what it left behind.

Triggered every 30 minutes by Cloud Scheduler through Pub/Sub. Deletes a cluster older than MAX_HOURS, then
(on later runs, once the cluster is gone) its leftover volume disks and window alert policies. Terraform's
state catches up on the next `infra/env/up.sh` or `down.sh`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from typing import Any

import functions_framework
import google.auth
from cloudevents.http import CloudEvent
from google.auth.transport.requests import AuthorizedSession
from reaper import LB_LAYERS, plan

PROJECT_ID = os.environ["PROJECT_ID"]
MAX_HOURS = float(os.environ["MAX_HOURS"])

CONTAINER = f"https://container.googleapis.com/v1/projects/{PROJECT_ID}"
COMPUTE = f"https://compute.googleapis.com/compute/v1/projects/{PROJECT_ID}"
MONITORING = "https://monitoring.googleapis.com/v3"


def log(severity: str, message: str) -> None:
    print(json.dumps({"severity": severity, "message": message, "component": "window_reaper"}), flush=True)


def _items(session: AuthorizedSession, collection: str) -> list[dict[str, Any]]:
    """A compute collection: `global/<name>`, or every zone's for an aggregated one."""
    body = _get(session, f"{COMPUTE}/{collection}")
    if collection.startswith("aggregated/"):
        key = collection.split("/", 1)[1]
        return [i for scope in body.get("items", {}).values() for i in scope.get(key, [])]
    items: list[dict[str, Any]] = body.get("items", [])
    return items


def _get(session: AuthorizedSession, url: str) -> dict[str, Any]:
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    body: dict[str, Any] = resp.json()
    return body


@functions_framework.cloud_event
def on_tick(event: CloudEvent) -> None:
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    session = AuthorizedSession(credentials)

    clusters = _get(session, f"{CONTAINER}/locations/-/clusters").get("clusters", [])
    disks = [
        d
        for scope in _get(session, f"{COMPUTE}/aggregated/disks").get("items", {}).values()
        for d in scope.get("disks", [])
    ]
    policies = _get(session, f"{MONITORING}/projects/{PROJECT_ID}/alertPolicies").get("alertPolicies", [])

    lb_resources: list[dict[str, Any]] = []
    addresses: list[dict[str, Any]] = []
    if not clusters:  # the load balancer and address matter only once the cluster is gone
        for layer in LB_LAYERS:
            for name in layer:
                scope = "aggregated" if name == "networkEndpointGroups" else "global"
                lb_resources += _items(session, f"{scope}/{name}")
        addresses = _items(session, "global/addresses")

    actions = plan(
        clusters=clusters,
        disks=disks,
        alert_policies=policies,
        now=dt.datetime.now(dt.UTC),
        max_hours=MAX_HOURS,
        lb_resources=lb_resources,
        addresses=addresses,
    )
    if not actions:
        log("INFO", f"nothing to close: {len(clusters)} cluster(s), limit {MAX_HOURS:g} h")
        return
    for a in actions:
        url = {
            "cluster": f"{CONTAINER}/{a.target}",
            "disk": f"{COMPUTE}/{a.target}",
            "load_balancer": f"{COMPUTE}/{a.target}",
            "address": f"{COMPUTE}/{a.target}",
            "alert_policy": f"{MONITORING}/{a.target}",
        }[a.kind]
        resp = session.delete(url, timeout=30)
        severity = "WARNING" if resp.ok else "ERROR"
        log(severity, f"delete {a.kind} {a.target} ({a.reason}): HTTP {resp.status_code}")
