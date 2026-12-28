"""Triage: is the signal real, which service to fix first, how bad is it, who else is hurt, what kind of fault
it looks like. No language model.

- **Maintenance.** A service inside a planned maintenance window (policy/policy.toml) is expected to misbehave:
  dismissed, labelled ``maintenance`` for the detector.
- **Noise.** A metrics signal none of whose metrics the champion detector still sees as anomalous when Triage
  asks again (telemetry server ``detect_anomaly``) was transient: dismissed, labelled ``false_positive``. The
  detector looks back five minutes, so a metric back under its limit for the last two is over as well. So is memory
  that has stopped growing below its limit: the service has settled at a new level (found by replay, P5-T3).
- **Grouping.** The dependency graph comes from the traces (telemetry server ``get_service_graph``). Of the
  services anomalous together, the root is the one none of whose dependencies is also anomalous: the
  upstream cause that the others' symptoms come from. A signal whose service depends on the root of an
  incident already open joins that incident instead of opening a second (situation 8), also when its fix is being
  verified and the root looks healthy again: the symptoms take minutes to follow. For the same reason so does one
  that can wait and depends on a root fixed in the last SETTLING_MINUTES: errors are read over five minutes, which
  still hold the outage. If it lasts longer, the Watcher raises it again. So does one whose dependency
  raised its own alert while this one was being watched, and still shows it (found by replay, P5-T3).
- **Recent change.** A rollout of the root in the last 30 minutes is attached for the Diagnostician.
- **Severity and blast radius.** Every service that calls the root, directly or not, is in the blast radius.
  Critical when the root is down, a user-facing service shows symptoms, or three or more services do; a
  signal with only warning-level anomalies is medium.
- **Type prior.** The incident-type classifier (``classify_incident``, P4-T4) says what kind of fault the root's
  last minutes look like, which features decided it and how long recovery usually takes. Attached for the
  Diagnostician as a prior; it never decides anything here.
"""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from agents.ports import Ports
from agents.schemas import Severity, Signal, TriageResult
from agents.verifier import RECENT_MINUTES, breaches, grew, steady_memory
from backend.telemetry import DEPENDENCIES, thresholds

USER_FACING = frozenset({"frontend", "frontend-proxy"})
RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}
SETTLING_MINUTES = 5  # the metric window
PATIENT = ("cpu_percent", "memory_percent", "response_time_ms", "error_rate")  # can be watched before acting


def callees(graph: dict[str, list[str]], service: str) -> set[str]:
    """Everything ``service`` depends on, directly or not."""
    seen: set[str] = set()
    todo = deque(graph.get(service, []))
    while todo:
        s = todo.popleft()
        if s not in seen:
            seen.add(s)
            todo.extend(graph.get(s, []))
    return seen


def callers(graph: dict[str, list[str]], service: str) -> set[str]:
    """Everything that depends on ``service``, directly or not: its blast radius."""
    reverse: dict[str, list[str]] = {}
    for caller, deps in graph.items():
        for d in deps:
            reverse.setdefault(d, []).append(caller)
    return callees(reverse, service)


def root_of(graph: dict[str, list[str]], affected: list[str], prefer: str) -> str:
    roots = [s for s in affected if not (callees(graph, s) & (set(affected) - {s}))]
    if prefer in roots or not roots:
        return prefer
    return sorted(roots)[0]


async def _graph(ports: Ports) -> tuple[dict[str, list[str]], str]:
    out = await ports.tools.call("get_service_graph", {})
    graph = out.get("graph")
    if isinstance(graph, dict) and graph:
        return {str(k): [str(v) for v in vs] for k, vs in graph.items()}, str(out.get("source", "traces"))
    return {k: list(v) for k, v in DEPENDENCIES.items()}, "static"


async def _recent_change(ports: Ports, service: str) -> dict[str, Any] | None:
    history = await ports.tools.call("get_rollout_history", {"service": service})
    if not history.get("recent_deploy"):
        return None
    deploys = [r for r in history.get("revisions") or [] if r.get("change", "deploy") == "deploy"]
    latest = deploys[0] if deploys else {}
    return {
        "revision": history.get("current_revision"),
        "deployed_at": latest.get("created_at"),
        "images": latest.get("images"),
        "revisions": len(history.get("revisions") or []),
    }


def _severity(signal: Signal, affected: list[str]) -> Severity:
    level = RANK[signal.severity]
    down = signal.source == "liveness" or any(a.get("metric") == "up" for a in signal.anomalies)
    if down or len(affected) >= 3 or (USER_FACING & set(affected) and level >= RANK["high"]):
        return "critical"
    if all(a.get("severity") != "critical" for a in signal.anomalies):
        return "medium" if level >= RANK["medium"] else signal.severity
    return signal.severity


def can_wait(signal: Signal) -> bool:
    """A service that is slow, failing or busy can be watched for a moment; one that is down or restarting cannot."""
    metrics = {str(a.get("metric")) for a in signal.anomalies}
    return signal.source == "metrics" and bool(metrics) and metrics <= set(PATIENT)


async def without_old_restarts(signal: Signal, ports: Ports) -> Signal:
    """The signal without its restarts when they belong to pods that are gone: every pod is ready and none has ever
    restarted. The five-minute counter still holds the kill that a fix has just ended, and a service that is
    restarting cannot wait, so a slow first minute after the fix reopened the incident (live on GKE, 2026-12-27).
    Restarts that are the only anomaly stay: the caller decides on them."""
    others = [a for a in signal.anomalies if a.get("metric") != "restarts"]
    if signal.source != "metrics" or not others or len(others) == len(signal.anomalies):
        return signal
    workload = await ports.tools.call("get_workload_status", {"service": signal.service})
    pods = workload.get("pods") or []
    if workload.get("error") or not pods:
        return signal
    if any(not p.get("ready") or p.get("waiting_reason") or p.get("restarts") != 0 for p in pods):
        return signal
    summary = ", ".join(f"{a['metric']}={a['value']}" for a in others)
    return signal.model_copy(update={"anomalies": others, "summary": summary})


async def look_again(signal: Signal, ports: Ports) -> Signal:
    """The signal as its service is now: the first minute of a fault shows a fraction of it (10% CPU, one minute
    before 96%). The old one stands when nothing can be read or nothing is anomalous any more."""
    service = signal.service
    now = await ports.tools.call("get_current_metrics", {"service": service})
    if now.get("error") or now.get("health_status") == "unknown":
        return signal
    anomalies: list[dict[str, Any]] = []
    if now.get("up") == 0:
        anomalies.append({"metric": "up", "value": 0, "threshold": 1, "severity": "critical"})
    # At once: one after another they took 32 s of the 180 a diagnosis may take (live on GKE, 2026-12-27)
    asked = (*PATIENT, "restarts")
    answers = await asyncio.gather(
        *(ports.tools.call("detect_anomaly", {"service": service, "metric": m}) for m in asked)
    )
    for metric, out in zip(asked, answers, strict=True):
        seen = out.get("evidence") or {}
        if out.get("is_anomalous") and seen.get("current_value") is not None:
            anomalies.append(
                {
                    "metric": metric,
                    "value": seen["current_value"],
                    "threshold": seen.get("threshold"),
                    "severity": out.get("severity", "warning"),
                }
            )
    if not anomalies:
        return signal
    return signal.model_copy(
        update={
            "anomalies": anomalies,
            "metrics": {**signal.metrics, **(now.get("metrics") or {}), "up": now.get("up")},
            "summary": ", ".join(f"{a['metric']}={a['value']}" for a in anomalies),
            "severity": "critical" if any(a["severity"] == "critical" for a in anomalies) else signal.severity,
        }
    )


async def subsided(ports: Ports, signal: Signal) -> bool:
    """Every metric of the signal is no longer anomalous by the champion detector, or was under its limit in the last
    RECENT_MINUTES. A metric that cannot be read, or a signal that names no metric, has not subsided."""
    metrics = {str(a["metric"]) for a in signal.anomalies if a.get("metric")}
    if not metrics or "up" in metrics:
        return False
    recent: dict[str, Any] | None = None
    for metric in sorted(metrics):
        out = await ports.tools.call("detect_anomaly", {"service": signal.service, "metric": metric})
        if out.get("error") or out.get("is_anomalous") is None:
            return False
        if out["is_anomalous"] is False:
            continue
        limit = (out.get("evidence") or {}).get("threshold")
        if metric not in ("response_time_ms", "error_rate") or limit is None:
            return False
        if recent is None:
            now = await ports.tools.call(
                "get_current_metrics", {"service": signal.service, "window_minutes": RECENT_MINUTES}
            )
            recent = {} if now.get("error") or now.get("up") == 0 else dict(now.get("metrics") or {})
        # No request answered in those minutes (0 ms) is what a service that hangs looks like, not calm
        if not recent.get("response_time_ms") or float(recent.get(metric) or 0.0) >= float(limit):
            return False
    return True


async def _type_prior(ports: Ports, service: str) -> dict[str, Any] | None:
    """The classifier's view of the root, or None when it has no model, no minutes or fails."""
    out = await ports.tools.call("classify_incident", {"service": service})
    if out.get("error") or not out.get("available") or not out.get("probabilities"):
        return None
    return {
        k: out[k]
        for k in ("probabilities", "top", "explanation", "recovery", "model", "version", "trained_on_runs")
        if k in out
    }


async def _healthy(ports: Ports, service: str) -> bool:
    """Confirmed healthy now. An open incident whose root has recovered (say, escalated and waiting for a person)
    is not the cause of a new symptom downstream; when its state cannot be read, assume it still is."""
    now = await ports.tools.call("get_current_metrics", {"service": service})
    if now.get("error") or now.get("health_status") == "unknown":
        return False
    return not breaches(service, {**(now.get("metrics") or {}), "up": now.get("up")})


async def _watched_cause(
    signal: Signal, ports: Ports, graph: dict[str, list[str]], active: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The incident, still being watched, of a service this one depends on that is failing too: the likelier cause.
    Not when the two depend on each other: each would wait for the other."""
    below = callees(graph, signal.service)
    found: dict[str, dict[str, Any]] = {}
    for inc in active:
        other = inc.get("root_service")
        if not inc.get("signal") or other not in below or signal.service in callees(graph, other):
            continue
        if not await subsided(ports, Signal.model_validate(inc["signal"])):
            found.setdefault(other, inc)
    return found[root_of(graph, sorted(found), sorted(found)[0])] if found else None


async def triage(signal: Signal, ports: Ports, active: list[dict[str, Any]] | None = None) -> TriageResult:
    """``active``: the other incidents still open, as ``{"id": ..., "root_service": ...}``, with ``fixing`` while a fix
    runs or is verified, or ``fixed_at`` once it is resolved; one not triaged yet also has its ``signal``, and its root is only the service that alerted."""
    from agents.policy import load

    policy = ports.policy or load()
    service = signal.service
    window = policy.maintenance_for(service, ports.clock.now())
    if window is not None:
        return TriageResult(
            real=False,
            maintenance=True,
            reason=f"planned maintenance until {window.end.isoformat()}: {window.reason or 'no reason given'}",
            severity=signal.severity,
            root_service=service,
            affected=[service],
        )

    if signal.source == "metrics" and await subsided(ports, signal):
        return TriageResult(
            real=False,
            reason=f"transient: the detector no longer saw {service} as anomalous when triaged ({signal.summary})",
            severity="low",
            root_service=service,
            affected=[service],
        )

    if signal.source == "metrics" and steady_memory(signal.anomalies, thresholds(service)["memory_percent"]):
        asked = {"service": service, "metric": "memory_percent", "minutes": 4}
        history = await ports.tools.call("get_metric_history", asked)
        if history.get("values") and not grew(history["values"], by=0.5):
            return TriageResult(
                real=False,
                reason=f"{service}'s memory has settled at a new level below its limit and does not grow ({signal.summary})",
                severity="low",
                root_service=service,
                affected=[service],
            )

    graph, source = await _graph(ports)
    affected = [service, *[s for s in signal.related if s != service]]
    root = root_of(graph, affected, service)

    for inc in active or []:
        other = inc.get("root_service")
        if inc.get("signal"):
            continue
        if not other or other == service or other not in callees(graph, service):
            continue
        if inc.get("fixed_at"):
            age = ports.clock.now() - datetime.fromisoformat(inc["fixed_at"])
            joins = can_wait(signal) and age <= timedelta(minutes=SETTLING_MINUTES)
        else:
            joins = bool(inc.get("fixing")) or not await _healthy(ports, other)
        if joins:
            return TriageResult(
                real=True,
                reason=f"{service} depends on {other}, already incident {str(inc['id'])[:8]}: a cascade",
                severity=signal.severity,
                root_service=other,
                affected=affected,
                parent_incident_id=str(inc["id"]),
            )

    cause = await _watched_cause(signal, ports, graph, active or [])
    if cause is not None:
        other = str(cause["root_service"])
        return TriageResult(
            real=True,
            reason=f"{service} depends on {other}, which alerted too (incident {str(cause['id'])[:8]}): a cascade",
            severity=signal.severity,
            root_service=other,
            affected=affected,
            parent_incident_id=str(cause["id"]),
        )

    radius = callers(graph, root)
    change = await _recent_change(ports, root) if signal.source != "missing_telemetry" else None
    severity = _severity(signal, affected)
    prior = await _type_prior(ports, root) if signal.source != "missing_telemetry" else None
    why = f"root {root}" + (f" (upstream of {', '.join(s for s in affected if s != root)})" if root != service else "")
    looks = f"; looks like {prior['top']} ({prior['probabilities'][prior['top']]:.0%})" if prior else ""
    return TriageResult(
        real=True,
        reason=f"{why}; graph from {source}; blast radius {len(radius)} service(s)"
        + ("; rolled out recently" if change else "")
        + looks,
        severity=severity,
        root_service=root,
        affected=sorted(set(affected)),
        blast_radius=sorted(radius),
        recent_change=change,
        type_prior=prior,
    )
