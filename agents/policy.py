"""Policy Guard: what may run. Deterministic, no model.

P3-T1 baseline: the plan's risk tier decides (safe runs, risky and dangerous wait for a human, ARCHITECTURE.md
"Risk tiers"); a plan a human picked runs. P3-T7 adds policy as code: freeze windows, rate limits and the
injection check.
"""

from __future__ import annotations

from agents.schemas import Plan, PolicyDecision


def decide(plan: Plan, *, human_approved: bool = False) -> PolicyDecision:
    if not plan.actions:
        return PolicyDecision(verdict="block", reasons=["the plan has no action"], tier=plan.tier)
    if plan.tier == "safe":
        return PolicyDecision(verdict="allow", reasons=["safe tier"], tier=plan.tier)
    if human_approved:
        return PolicyDecision(verdict="allow", reasons=[f"{plan.tier} tier, approved by a human"], tier=plan.tier)
    return PolicyDecision(verdict="approve", reasons=[f"{plan.tier} tier needs a human"], tier=plan.tier)
