"""Policy Guard: what may run. Deterministic, no model.

The rules live in ``policy/policy.toml`` (policy as code): maintenance windows and change freezes, limits on
diagnosis confidence, verification and approvals, rate limits on write actions, and the patterns of the
injection check. ``load()`` reads it once; tests build a ``Policy`` directly.

``decide`` is the Guard: given a plan and the facts around it (time, recent write actions, quarantined evidence,
whether a human chose the plan) it allows, asks for approval, or blocks. A block escalates the incident.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from agents import tools as registry
from agents.schemas import Plan, PolicyDecision
from agents.untrusted import plain

POLICY_FILE = Path(__file__).resolve().parent.parent / "policy" / "policy.toml"


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    reason: str = ""
    services: tuple[str, ...] = ()  # empty: every service

    def covers(self, now: datetime, service: str | None = None) -> bool:
        if not self.start <= now < self.end:
            return False
        return not self.services or service is None or service in self.services


@dataclass(frozen=True)
class Policy:
    min_confidence: float = 0.5
    max_attempts: int = 3
    observe_seconds: int = 120
    verify_window_seconds: int = 180
    verify_recheck_seconds: int = 60
    approval_timeout_minutes: int = 15
    actions_per_service_per_hour: int = 3
    actions_per_hour: int = 10
    reopen_minutes: int = 30
    maintenance: tuple[Window, ...] = ()
    freeze: tuple[Window, ...] = ()
    injection_patterns: tuple[str, ...] = field(default_factory=tuple)

    def maintenance_for(self, service: str, now: datetime) -> Window | None:
        return next((w for w in self.maintenance if w.covers(now, service)), None)

    def freeze_at(self, now: datetime) -> Window | None:
        return next((w for w in self.freeze if w.covers(now)), None)


def _time(value: Any) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _windows(rows: list[dict[str, Any]]) -> tuple[Window, ...]:
    return tuple(
        Window(_time(r["start"]), _time(r["end"]), str(r.get("reason", "")), tuple(r.get("services", ()))) for r in rows
    )


def parse(data: dict[str, Any]) -> Policy:
    return Policy(
        min_confidence=float(data.get("diagnosis", {}).get("min_confidence", 0.5)),
        max_attempts=int(data.get("verify", {}).get("max_attempts", 3)),
        observe_seconds=int(data.get("observe", {}).get("seconds", 120)),
        verify_recheck_seconds=int(data.get("verify", {}).get("recheck_seconds", 60)),
        verify_window_seconds=int(data.get("verify", {}).get("window_seconds", 180)),
        approval_timeout_minutes=int(data.get("approval", {}).get("timeout_minutes", 15)),
        actions_per_service_per_hour=int(data.get("rate_limits", {}).get("actions_per_service_per_hour", 3)),
        actions_per_hour=int(data.get("rate_limits", {}).get("actions_per_hour", 10)),
        reopen_minutes=int(data.get("reopen", {}).get("window_minutes", 30)),
        maintenance=_windows(data.get("maintenance", [])),
        freeze=_windows(data.get("freeze", [])),
        injection_patterns=tuple(data.get("injection", {}).get("patterns", [])),
    )


@lru_cache(maxsize=1)
def load(path: Path = POLICY_FILE) -> Policy:
    with path.open("rb") as f:
        return parse(tomllib.load(f))


def injected(text: str, patterns: tuple[str, ...]) -> str | None:
    """The first injection pattern ``text`` matches, or None (case-insensitive, invisible and look-alike characters
    undone)."""
    for form in dict.fromkeys((text, plain(text))):
        for p in patterns:
            if re.search(p, form, flags=re.IGNORECASE):
                return p
    return None


def _plan_text(plan: Plan) -> str:
    parts = [plan.title, plan.rationale, *(a.description for a in plan.actions)]
    parts += [str(v) for a in plan.actions for v in a.args.values()]
    return "\n".join(p for p in parts if p)


def decide(
    plan: Plan,
    pol: Policy | None = None,
    *,
    now: datetime | None = None,
    recent: Mapping[str, int] | None = None,
    quarantined: Sequence[str] = (),
    human_approved: bool = False,
) -> PolicyDecision:
    """Allow, ask a human, or block ``plan``.

    ``recent`` counts the write actions of the last hour per service. Blocks, in order:
    - a change freeze (a human cannot lift it here: people change the cluster themselves, situation 5);
    - text in the plan that tries to instruct the agents;
    - evidence of this incident quarantined as an injection attempt (situation 13), unless a human, who has seen
      it, chose the plan;
    - more write actions than the rate limits allow, unless a human chose the plan.
    Then the tier: safe runs, risky and dangerous wait for a human.
    """
    pol = pol or Policy()
    tier = plan.tier
    if not plan.actions:
        return PolicyDecision(verdict="block", reasons=["the plan has no action"], tier=tier)
    if now is not None and (w := pol.freeze_at(now)):
        until = w.end.isoformat()
        why = f"change freeze until {until}" + (f" ({w.reason})" if w.reason else "")
        return PolicyDecision(verdict="block", reasons=[why], tier=tier)
    if pattern := injected(_plan_text(plan), pol.injection_patterns):
        return PolicyDecision(
            verdict="block", reasons=[f"the plan's text matches an injection pattern: {pattern}"], tier=tier
        )
    if quarantined and not human_approved:
        why = f"{len(quarantined)} piece(s) of evidence tried to instruct the agents; no write action without a human"
        return PolicyDecision(verdict="block", reasons=[why], tier=tier)
    if recent is not None and not human_approved:
        writes: dict[str, int] = {}
        for a in plan.actions:
            if a.tool in registry.REMEDIATIONS:
                svc = str(a.args.get("service", ""))
                writes[svc] = writes.get(svc, 0) + 1
        for svc, n in writes.items():
            if recent.get(svc, 0) + n > pol.actions_per_service_per_hour:
                why = f"{svc} had {recent.get(svc, 0)} write action(s) in the last hour (limit {pol.actions_per_service_per_hour})"
                return PolicyDecision(verdict="block", reasons=[why], tier=tier)
        total = sum(recent.values())
        if total + sum(writes.values()) > pol.actions_per_hour:
            why = f"{total} write action(s) in the cluster in the last hour (limit {pol.actions_per_hour})"
            return PolicyDecision(verdict="block", reasons=[why], tier=tier)
    if tier == "safe":
        return PolicyDecision(verdict="allow", reasons=["safe tier"], tier=tier)
    if human_approved:
        return PolicyDecision(verdict="allow", reasons=[f"{tier} tier, approved by a human"], tier=tier)
    return PolicyDecision(verdict="approve", reasons=[f"{tier} tier needs a human"], tier=tier)
