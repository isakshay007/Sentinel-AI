"""Verifier: did the fix work? Deterministic, no model.

Waits the plan's verification window, reads the service's metrics again and compares them with what the
Watcher saw at detection. Recovered: no threshold breached and the service is up. Worse: the plan's metric
grew by more than a quarter, or the service went down. Unknown telemetry is neither: the Commander escalates
rather than calling the fix a failure and trying another (situation 16).
"""

from __future__ import annotations

from typing import Any

from agents.ports import Ports
from agents.schemas import Plan, Signal, Verification
from backend.telemetry import thresholds

WORSE_FACTOR = 1.25


def _metrics(out: dict[str, Any]) -> dict[str, Any]:
    """get_current_metrics: ``{"metrics": {...}, "up": .., "health_status": ..}``."""
    m = dict(out.get("metrics") or {})
    for key in ("up", "health_status"):
        if key in out:
            m[key] = out[key]
    return m


def breaches(service: str, metrics: dict[str, Any]) -> list[str]:
    out = [
        f"{name} {value} >= {limit}"
        for name, limit in thresholds(service).items()
        if isinstance(value := metrics.get(name), int | float) and value >= limit
    ]
    if metrics.get("up") == 0:
        out.insert(0, "no available replica")
    return out


async def verify(plan: Plan, signal: Signal, service: str, ports: Ports) -> Verification:
    await ports.clock.sleep(plan.verification.window_seconds)
    out = await ports.tools.call("get_current_metrics", {"service": service})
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
    if not still:
        return Verification(recovered=True, before=before, after=after, reason=f"{service} back under every threshold")
    reason = ("worse: " if worse else "not recovered: ") + "; ".join(still)
    return Verification(recovered=False, worse=worse, before=before, after=after, reason=reason)
