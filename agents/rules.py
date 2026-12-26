"""Diagnosis and plans from rules alone: no model.

The Diagnostician and the Strategist start from these and use them unchanged when no model answers (rules-only
mode, situation 14). Every plan comes from this catalog or is checked against the same constraints, so its
tools, arguments and risk tier never depend on a model.
"""

from __future__ import annotations

from typing import Any

from agents import tools as registry
from agents.schemas import Action, Check, Diagnosis, Hypothesis, Plan, Signal, Tier
from backend.telemetry import thresholds

TIER_ORDER: dict[str, int] = {"safe": 0, "risky": 1, "dangerous": 2}

# How sure a rule may be. Rules see symptoms, not causes, so they stay below a model's best answers; a lone
# latency or error signal is too vague to act on without a model (Policy: diagnosis.min_confidence).
CONFIDENCE = {
    "bad_deployment": 0.8,
    "service_down": 0.8,
    "crash_loop": 0.75,
    "memory_leak": 0.7,
    "cpu_overload": 0.7,
    "latency_spike": 0.55,
    "error_spike": 0.45,
}


def _anomaly(signal: Signal, metric: str) -> dict[str, Any] | None:
    return next((a for a in signal.anomalies if a.get("metric") == metric), None)


def _evidence(a: dict[str, Any]) -> str:
    return f"{a.get('metric')} = {a.get('value')} (threshold {a.get('threshold')})"


def diagnose(signal: Signal, context: dict[str, Any] | None = None, ruled_out: list[str] | None = None) -> Diagnosis:
    """Hypotheses from the signal's anomalies and the context the Diagnostician gathered.

    ``context`` may hold ``recent_change`` (a rollout in the last minutes, from Triage) and ``workload``
    (get_workload_status). ``ruled_out`` lists categories an earlier fix already disproved.
    """
    context = context or {}
    skip = set(ruled_out or [])
    found: list[Hypothesis] = []

    def add(category: str, cause: str, evidence: list[str]) -> None:
        if category not in skip and all(h.category != category for h in found):
            found.append(Hypothesis(cause=cause, category=category, confidence=CONFIDENCE[category], evidence=evidence))

    change = context.get("recent_change")
    if change:
        add(
            "bad_deployment",
            f"The rollout of {signal.service} at {change.get('deployed_at', 'a recent time')} broke it",
            [f"revision {change.get('revision')} rolled out {change.get('minutes_ago', '?')} min before the alert"],
        )
    if (a := _anomaly(signal, "up")) or signal.source == "liveness":
        add("service_down", f"{signal.service} has no available replica", [_evidence(a)] if a else [signal.summary])
    if a := _anomaly(signal, "restarts"):
        mem = _anomaly(signal, "memory_percent")
        if mem:
            add("memory_leak", f"{signal.service} runs out of memory and is OOM-killed", [_evidence(a), _evidence(mem)])
        add("crash_loop", f"{signal.service}'s containers keep restarting", [_evidence(a)])
    if a := _anomaly(signal, "memory_percent"):
        add("memory_leak", f"{signal.service}'s memory keeps growing", [_evidence(a)])
    if a := _anomaly(signal, "cpu_percent"):
        add("cpu_overload", f"{signal.service} is CPU-bound", [_evidence(a)])
    if a := _anomaly(signal, "response_time_ms"):
        add("latency_spike", f"{signal.service} answers slowly", [_evidence(a)])
    if a := _anomaly(signal, "error_rate"):
        add("error_spike", f"{signal.service} returns errors", [_evidence(a)])

    found.sort(key=lambda h: h.confidence, reverse=True)
    for h in found:
        h.ruled_out = [f"{o.category}: lower prior from the same signals" for o in found if o is not h][:3]
    missing = signal.source == "missing_telemetry"
    summary = found[0].cause if found else "No rule matches these signals"
    return Diagnosis(hypotheses=found, summary=summary, missing_data=missing, degraded=True)


# --- plans -----------------------------------------------------------------------------------------------


def plan_tier(actions: list[Action]) -> Tier:
    """The highest tier among the plan's actions, from the tool registry. An unknown tool makes it dangerous."""
    worst = "safe"
    for a in actions:
        t = registry.tier(a.tool) or "dangerous"
        if TIER_ORDER[t] > TIER_ORDER[worst]:
            worst = t
    return worst  # type: ignore[return-value]  # one of the Tier literals by construction


def check_for(service: str, category: str) -> Check:
    metric = {
        "memory_leak": "memory_percent",
        "cpu_overload": "cpu_percent",
        "latency_spike": "response_time_ms",
        "crash_loop": "restarts",
    }.get(category, "error_rate")
    return Check(metric=metric, max_value=thresholds(service)[metric])


def replicas_of(context: dict[str, Any]) -> int | None:
    r = (context.get("workload") or {}).get("replicas")
    if isinstance(r, dict):  # get_workload_status: {"desired": n, "ready": n, ...}
        r = r.get("desired")
    return int(r) if isinstance(r, int | float) else None


SPECS = ("deploy", "initial")  # revisions that brought a pod spec (a restart only re-runs one)


def revisions_of(context: dict[str, Any]) -> int:
    """Distinct pod specs in get_rollout_history (the first one and each deploy): revisions made only by a restart
    add nothing to roll back to. A spec deployed again reuses its old revision, which may be the "initial" one."""
    revs = (context.get("history") or {}).get("revisions") or []
    return sum(1 for r in revs if r.get("change", "deploy") in SPECS)


def _images(context: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(images running now, images of the previous pod spec) from get_rollout_history, newest first. A deploy may
    change only configuration, so the images can be the same."""
    revs = (context.get("history") or {}).get("revisions") or []
    now: dict[str, Any] = next((r for r in revs if r.get("current")), revs[0] if revs else {})
    before: dict[str, Any] = next((r for r in revs if r is not now and r.get("change", "deploy") in SPECS), {})
    return list(now.get("images") or []), list(before.get("images") or [])


def plans_for(hypothesis: Hypothesis, index: int, service: str, context: dict[str, Any] | None = None) -> list[Plan]:
    """Catalog plans for one hypothesis, best first, each already valid for the cluster as ``context`` sees it."""
    context = context or {}
    replicas = replicas_of(context)
    cat = hypothesis.category
    reason = f"Sentinel: {hypothesis.cause}"[:200]
    check = check_for(service, cat)
    out: list[Plan] = []

    def plan(title: str, actions: list[Action], rollback: Action | None = None, rationale: str = "") -> None:
        out.append(
            Plan(
                title=title,
                hypothesis=index,
                actions=actions,
                tier=plan_tier(actions),
                rollback=rollback,
                verification=check,
                rationale=rationale,
            )
        )

    restart = Action(tool="restart_workload", args={"service": service, "reason": reason})
    delete = Action(tool="delete_pod", args={"service": service, "reason": reason})
    if cat == "bad_deployment":
        if revisions_of(context) >= 2:
            now, before = _images(context)
            record = {"service": service, "reason": reason, "from_images": now, "to_images": before}
            plan(
                f"Roll back {service} to its previous revision",
                [
                    Action(tool="open_rollback_pr", args=record),
                    Action(tool="rollback_workload", args={"service": service, "reason": reason}),
                ],
                rationale="The anomaly started right after a rollout; the previous revision was healthy.",
            )
        plan(f"Restart {service}", [restart], rationale="A restart clears a bad start-up state of the new revision.")
    elif cat in ("service_down", "crash_loop", "error_spike"):
        if replicas and replicas > 1:
            plan(f"Delete one failing pod of {service}", [delete], rationale="Other replicas keep serving.")
        plan(f"Restart {service}", [restart], rationale="New pods start from a clean state.")
    elif cat == "memory_leak":
        if replicas and replicas > 1:
            plan(f"Delete the leaking pod of {service}", [delete], rationale="Frees the memory; others keep serving.")
        plan(f"Restart {service}", [restart], rationale="Restarting frees the leaked memory until a code fix.")
    elif cat in ("cpu_overload", "latency_spike"):
        # More replicas help a service that is short of CPU, not one that is slow for another reason
        scale_first = cat == "cpu_overload" or bool(context.get("cpu_busy"))
        if not scale_first:
            plan(f"Restart {service}", [restart], rationale="It is slow with CPU to spare: new pods start afresh.")
        current = replicas or 1
        if current < registry.MAX_REPLICAS:
            plan(
                f"Scale {service} from {current} to {current + 1} replicas",
                [Action(tool="scale_workload", args={"service": service, "replicas": current + 1, "reason": reason})],
                rollback=Action(
                    tool="scale_workload", args={"service": service, "replicas": current, "reason": "undo"}
                ),
                rationale="More replicas share the load.",
            )
        if scale_first:
            plan(f"Restart {service}", [restart], rationale="Clears a stuck or overloaded process.")
    return out
