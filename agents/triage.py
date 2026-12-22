"""Triage: is the signal real, which service to fix first, how bad is it.

P3-T1 baseline: every signal is real and its own root. P3-T3 adds grouping on the dependency graph, severity,
blast radius, noise and maintenance.
"""

from __future__ import annotations

from agents.ports import Ports
from agents.schemas import Signal, TriageResult


async def triage(signal: Signal, ports: Ports) -> TriageResult:
    return TriageResult(
        real=True,
        reason="baseline: every signal is investigated",
        severity=signal.severity,
        root_service=signal.service,
        affected=[signal.service],
    )
