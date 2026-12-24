"""What the agents hand each other (docs/v2/ARCHITECTURE.md). Every agent step returns one of these models.

The Commander keeps them in its graph state as plain dicts (``model_dump(mode="json")``) so checkpoints stay
JSON; each node parses what it needs back with ``Model.model_validate``.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Severity = Literal["low", "medium", "high", "critical"]
Tier = Literal["safe", "risky", "dangerous"]


class Signal(BaseModel):
    """What the Watcher saw: the reason an incident exists."""

    service: str
    source: Literal["metrics", "liveness", "missing_telemetry", "manual"] = "metrics"
    severity: Severity = "high"
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)  # values at detection: the Verifier's "before"
    summary: str = ""
    related: list[str] = Field(default_factory=list)  # other services anomalous in the same poll


class TriageResult(BaseModel):
    real: bool = True
    reason: str = ""
    severity: Severity = "high"
    root_service: str  # the service to fix first (upstream cause of a cascade)
    affected: list[str] = Field(default_factory=list)  # services showing symptoms, root included
    blast_radius: list[str] = Field(default_factory=list)  # services that call the root, directly or not
    maintenance: bool = False
    recent_change: dict[str, Any] | None = None  # a rollout in the last minutes, if any
    parent_incident_id: str | None = None  # set when this alert joins an existing incident
    # The incident-type classifier's prior (P4-T4): probabilities, top category, SHAP explanation, recovery
    type_prior: dict[str, Any] | None = None


class Hypothesis(BaseModel):
    cause: str
    category: str  # memory_leak, cpu_overload, service_down, latency_spike, bad_deployment, dependency, unknown
    confidence: float = Field(ge=0, le=1)
    evidence: list[str] = Field(default_factory=list)
    ruled_out: list[str] = Field(default_factory=list)  # alternatives this evidence rules out, and why


class Diagnosis(BaseModel):
    hypotheses: list[Hypothesis] = Field(default_factory=list)  # ranked, most likely first
    summary: str = ""
    missing_data: bool = False  # the evidence needed to decide is not available
    degraded: bool = False  # produced by rules because no model answered
    quarantined: list[str] = Field(default_factory=list)  # evidence that tried to instruct the agents (not used)

    @property
    def top(self) -> Hypothesis | None:
        return self.hypotheses[0] if self.hypotheses else None


class Action(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    description: str = ""


class Check(BaseModel):
    """How the Verifier decides a plan worked: the signal back under its threshold for the window."""

    metric: str = "error_rate"
    max_value: float = 0.05
    window_seconds: int = 120


class Plan(BaseModel):
    title: str
    hypothesis: int = 0  # index into Diagnosis.hypotheses
    actions: list[Action]
    tier: Tier = "safe"  # computed from the tool registry, never taken from a model
    blast_radius: list[str] = Field(default_factory=list)
    rollback: Action | None = None  # how to undo it if the Verifier finds things worse
    verification: Check = Field(default_factory=Check)
    rationale: str = ""


class PolicyDecision(BaseModel):
    verdict: Literal["allow", "approve", "block", "queue"]
    reasons: list[str] = Field(default_factory=list)
    tier: Tier = "safe"


class ActionResult(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    ok: bool
    output: dict[str, Any] = Field(default_factory=dict)
    key: str  # idempotency key
    replayed: bool = False  # already done before a restart: not run again


class Verification(BaseModel):
    recovered: bool
    worse: bool = False
    unknown: bool = False  # no telemetry to judge by: neither recovered nor failed
    before: dict[str, Any] = Field(default_factory=dict)
    after: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
