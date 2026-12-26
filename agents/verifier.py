"""Verifier: did the fix work? Deterministic, no model.

Waits the plan's verification window, reads the service's metrics again and compares them with what the
Watcher saw at detection. Recovered: no threshold breached and the service is up. Worse: the plan's metric
grew by more than a quarter, or the service went down. ``restarts`` is a five-minute counter that still holds
the restarts from before the fix, so when it is the only breach the pods decide: all ready, none waiting, none
restarted since the fix. Unknown telemetry is neither: the Commander escalates
rather than calling the fix a failure and trying another (situation 16).

Two ways a first look is wrong, both found by replay (P5-T3): the last minutes of an outage arrive late, so a fix
that seems to have failed is looked at once more; and a service that answers nothing has no slow request and no
error either, so silence where there was traffic before is not recovery.

A fault can also be real and stay below the fixed limits: 7% errors, limit 10%. Those limits then prove nothing, and
the metric must be back under the level that raised the alert.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from agents.ports import Ports
from agents.schemas import Plan, Signal, Verification
from backend.telemetry import thresholds

WORSE_FACTOR = 1.25
RECENT_MINUTES = 2  # short enough to leave out an outage that a fix has just ended
BUSY_MINUTES = 30
SILENT_AFTER = 360  # seconds since the fix: the five-minute windows then hold nothing from before it


def _metrics(out: dict[str, Any]) -> dict[str, Any]:
    """get_current_metrics: ``{"metrics": {...}, "up": .., "health_status": ..}``."""
    m = dict(out.get("metrics") or {})
    for key in ("up", "health_status"):
        if key in out:
            m[key] = out[key]
    return m


def steady_memory(anomalies: list[dict[str, Any]], limit: float) -> bool:
    """The alert is about nothing but memory, and it is below its limit. A service settles at a new level after a restart
    or with more traffic (56% before, 65% after): that is a fault only while it goes on growing (``grew``)."""
    return bool(anomalies) and all(
        a.get("metric") == "memory_percent" and float(a.get("value") or 0.0) < limit for a in anomalies
    )


def grew(values: list[Any], by: float) -> bool:
    """Whether a series ends ``by`` higher than it began, half against half, so that one noisy minute decides nothing.
    Yes when there is too little to tell. ``values``: numbers, or (time, number) as the telemetry tools give them."""
    v = [float(x[1] if isinstance(x, list | tuple) else x) for x in values]
    half = len(v) // 2
    return half == 0 or sum(v[-half:]) / half - sum(v[:half]) / half >= by


def breaches(service: str, metrics: dict[str, Any]) -> list[str]:
    out = [
        f"{name} {value} >= {limit}"
        for name, limit in thresholds(service).items()
        if isinstance(value := metrics.get(name), int | float) and value >= limit
    ]
    if metrics.get("up") == 0:
        out.insert(0, "no available replica")
    return out


def unmoved(service: str, signal: Signal, after: dict[str, Any]) -> list[str]:
    """Metrics that raised the alert below the fixed limit and are still over the alert's own level. Not memory: a
    service rests at its own level, which can be over the alert's (``email`` at 70%, alert at 60%), and what makes a
    leak is growth. Not restarts: a counter that remembers those before the fix."""
    fixed = thresholds(service)
    out = []
    for a in signal.anomalies:
        metric = str(a.get("metric"))
        if metric not in fixed or metric in ("restarts", "memory_percent") or signal.service != service:
            continue
        level, before, now = a.get("threshold"), a.get("value"), after.get(metric)
        if (
            not isinstance(level, int | float)
            or not isinstance(before, int | float)
            or not isinstance(now, int | float)
        ):
            continue
        if before < fixed[metric] and level <= now < fixed[metric]:
            out.append(f"{metric} {now} >= {level}, the level that raised the alert")
    return out


def healthy(service: str, out: dict[str, Any]) -> bool:
    """Whether a get_current_metrics answer shows the service under every threshold. No telemetry is not healthy."""
    metrics = _metrics(out)
    return not out.get("error") and metrics.get("health_status") != "unknown" and not breaches(service, metrics)


def _started(pod: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(pod.get("started_at")).replace("Z", "+00:00"))
    except ValueError:
        return None


def settled(workload: dict[str, Any], fixed_at: datetime) -> bool:
    """Every pod ready and running, and none that started after the fix has restarted since."""
    pods = workload.get("pods") or []
    if workload.get("error") or not pods:
        return False
    for p in pods:
        if not p.get("ready") or p.get("waiting_reason"):
            return False
        started = _started(p)
        if started is not None and started >= fixed_at and (p.get("restarts") or 0) > 0:
            return False
    return True


async def _busy(service: str, ports: Ports) -> bool:
    """Whether the service answered requests in most of the last half hour. Some never report latency."""
    seen = await ports.tools.call(
        "get_metric_history", {"service": service, "metric": "response_time_ms", "minutes": BUSY_MINUTES}
    )
    return not seen.get("error") and int(seen.get("data_points") or 0) >= BUSY_MINUTES // 2


async def verify(plan: Plan, signal: Signal, service: str, ports: Ports, recheck_seconds: int = 0) -> Verification:
    """``recheck_seconds``: how much longer a fix gets that does not seem to have worked."""
    fixed_at = ports.clock.now()
    await ports.clock.sleep(plan.verification.window_seconds)
    v = await _look(plan, signal, service, ports, fixed_at)
    if recheck_seconds and not (v.recovered or v.unknown or v.worse):
        await ports.clock.sleep(recheck_seconds)
        v = await _look(plan, signal, service, ports, fixed_at)
    if v.recovered and not v.after.get("response_time_ms") and await _busy(service, ports):
        waited = (ports.clock.now() - fixed_at).total_seconds()
        await ports.clock.sleep(max(0.0, SILENT_AFTER - waited))
        out = await ports.tools.call("get_current_metrics", {"service": service})
        if not out.get("error") and not _metrics(out).get("response_time_ms"):
            reason = f"not recovered: {service} has answered no request since the fix"
            return Verification(recovered=False, before=v.before, after=_metrics(out), reason=reason)
    return v


async def _look(plan: Plan, signal: Signal, service: str, ports: Ports, fixed_at: datetime) -> Verification:
    # Only the minutes since the fix: the default five-minute windows would still average in the outage.
    minutes = max(1, min(5, plan.verification.window_seconds // 60 - 1))
    out = await ports.tools.call("get_current_metrics", {"service": service, "window_minutes": minutes})
    before = dict(signal.metrics)
    if out.get("error"):
        return Verification(recovered=False, unknown=True, before=before, reason=f"metrics unavailable: {out['error']}")
    after = _metrics(out)
    if after.get("health_status") == "unknown":
        return Verification(
            recovered=False, unknown=True, before=before, after=after, reason="no telemetry after the fix"
        )
    metric = plan.verification.metric
    b, a = before.get(metric), after.get(metric)
    worse = after.get("up") == 0 and before.get("up") != 0
    if isinstance(b, int | float) and isinstance(a, int | float) and b > 0 and a > b * WORSE_FACTOR:
        worse = True
    still = breaches(service, after)
    if still and all(b.startswith("restarts ") for b in still):
        workload = await ports.tools.call("get_workload_status", {"service": service})
        if settled(workload, fixed_at):
            reason = f"{service} back under every threshold; its pods are ready and none restarted since the fix"
            return Verification(recovered=True, before=before, after=after, reason=reason)
    still += unmoved(service, signal, after)
    if not still:
        return Verification(recovered=True, before=before, after=after, reason=f"{service} back under every threshold")
    reason = ("worse: " if worse else "not recovered: ") + "; ".join(still)
    return Verification(recovered=False, worse=worse, before=before, after=after, reason=reason)
