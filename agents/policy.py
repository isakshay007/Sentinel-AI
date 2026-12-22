"""Policy Guard: what may run. Deterministic, no model.

The rules live in ``policy/policy.toml`` (policy as code): maintenance windows and change freezes, limits on
diagnosis confidence, verification and approvals, rate limits on write actions, and the patterns of the
injection check. ``load()`` reads it once; tests build a ``Policy`` directly.

P3-T3: the maintenance calendar (Triage). P3-T7 adds the Guard's own checks.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from agents.schemas import Plan, PolicyDecision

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
    verify_window_seconds: int = 120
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
        verify_window_seconds=int(data.get("verify", {}).get("window_seconds", 120)),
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
    """The first injection pattern ``text`` matches, or None (case-insensitive)."""
    for p in patterns:
        if re.search(p, text, flags=re.IGNORECASE):
            return p
    return None


def decide(plan: Plan, *, human_approved: bool = False) -> PolicyDecision:
    if not plan.actions:
        return PolicyDecision(verdict="block", reasons=["the plan has no action"], tier=plan.tier)
    if plan.tier == "safe":
        return PolicyDecision(verdict="allow", reasons=["safe tier"], tier=plan.tier)
    if human_approved:
        return PolicyDecision(verdict="allow", reasons=[f"{plan.tier} tier, approved by a human"], tier=plan.tier)
    return PolicyDecision(verdict="approve", reasons=[f"{plan.tier} tier needs a human"], tier=plan.tier)
