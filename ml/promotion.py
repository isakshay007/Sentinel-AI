"""Which detector a training run offers, and whether it replaces the champion (P4-T6).

A candidate is promoted only when it is no worse than the champion on any gate, beyond a small tolerance, with
both scored by the same runtime on the same fault runs and the same held-out test minutes (ml/evaluate.py).
Before there is a champion, today's threshold rules stand in for it, so the first model must match them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# metric: (direction, tolerance). "up": higher is better; the candidate may be at most `tolerance` worse.
GATES: dict[str, tuple[str, float]] = {
    "detection_rate": ("up", 0.05),
    "false_alarms_per_day": ("down", 0.5),
    "median_delay_min": ("down", 1.0),
}
TYPE_GATE = ("run_accuracy", 0.05)
SHADOW_MIN_POLLS = 100  # a challenger's shadow record counts only once it has seen this many polls (P4-T7)


@dataclass
class Decision:
    promote: bool
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"promote": self.promote, "reasons": self.reasons}


def pick(reports: dict[str, dict[str, Any]]) -> str:
    """The detector a run offers: highest detection rate; within 0.02 of it, fewest false alarms, then fastest."""
    rated = {k: r for k, r in reports.items() if r.get("detection_rate") is not None}
    if not rated:
        raise ValueError("no detector has an evaluation")
    best = max(r["detection_rate"] for r in rated.values())
    close = [k for k, r in rated.items() if r["detection_rate"] >= best - 0.02]
    return min(
        close,
        key=lambda k: (rated[k].get("false_alarms_per_day") or 0.0, rated[k].get("median_delay_min") or 0.0, k),
    )


def _compare(metric: str, candidate: Any, champion: Any) -> str | None:
    """A failure reason, or None when the candidate passes this gate (a missing number passes: nothing to compare)."""
    if candidate is None or champion is None:
        return None
    direction, tolerance = GATES[metric]
    worse = champion - candidate if direction == "up" else candidate - champion
    if worse > tolerance:
        return f"{metric} {candidate} vs {champion} (allowed {tolerance} worse)"
    return None


def decide(
    candidate: dict[str, Any],
    champion: dict[str, Any],
    candidate_type: dict[str, Any] | None = None,
    champion_type: dict[str, Any] | None = None,
    shadow: dict[str, Any] | None = None,
    against: str = "champion",
) -> Decision:
    """``candidate`` and ``champion``: ml/evaluate.py reports on the same data; ``*_type``: the incident-type
    evaluations; ``shadow``: the challenger's live record (P4-T7), when it has one."""
    reasons = []
    for metric in GATES:
        failure = _compare(metric, candidate.get(metric), champion.get(metric))
        reasons.append(
            f"FAIL {failure}" if failure else f"ok {metric} {candidate.get(metric)} vs {champion.get(metric)}"
        )
    if candidate_type and champion_type:
        metric, tolerance = TYPE_GATE
        c, k = candidate_type.get(metric), champion_type.get(metric)
        if c is not None and k is not None and k - c > tolerance:
            reasons.append(f"FAIL incident type {metric} {c} vs {k} (allowed {tolerance} worse)")
        else:
            reasons.append(f"ok incident type {metric} {c} vs {k}")
    if shadow and shadow.get("polls", 0) >= SHADOW_MIN_POLLS:
        extra = shadow.get("challenger_only_alarms", 0) - shadow.get("champion_only_alarms", 0)
        if extra > shadow.get("polls", 0) * 0.01:
            reasons.append(f"FAIL shadow: {extra} more alarms than the champion over {shadow['polls']} polls")
        else:
            reasons.append(f"ok shadow over {shadow['polls']} polls")
    promote = not any(r.startswith("FAIL") for r in reasons)
    reasons.insert(0, f"against the {against}")
    return Decision(promote, reasons)
