"""ORM models.

Typed with ``Mapped[...]``. ``nullable`` is spelled out on every column so the schema is exactly what the
Alembic migrations created: a column with an application default is typed as non-optional (the app always
sets it) but stays nullable in the database.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from backend.database import Base


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str | None] = mapped_column(String, nullable=True)  # low, medium, high, critical
    # The states of docs/v2/ARCHITECTURE.md; backend/incident_service.py holds the transitions
    status: Mapped[str] = mapped_column(String, nullable=True, default="detected", index=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=True, default=dict)


class AgentDecision(Base):
    __tablename__ = "agent_decisions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    agent_name: Mapped[str] = mapped_column(String, nullable=False)
    decision_type: Mapped[str | None] = mapped_column(String, nullable=True)  # detect, diagnose, plan, execute
    reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    tool_calls: Mapped[list[Any]] = mapped_column(JSON, nullable=True, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)


class EvalResult(Base):
    __tablename__ = "eval_results"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    model_name: Mapped[str | None] = mapped_column(String, nullable=True)
    metric_name: Mapped[str | None] = mapped_column(String, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    test_case_id: Mapped[str | None] = mapped_column(String, nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)


class Approval(Base):
    """Persisted approval requests. Source of truth for approval history (#5, #11)."""

    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    incident_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    agent_name: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    tool: Mapped[str] = mapped_column(String, nullable=False)
    tool_args: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    risk_level: Mapped[str] = mapped_column(String, nullable=True, default="risky")
    service: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=True, default="pending")  # pending, approved, rejected
    requested_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class IncidentEvent(Base):
    """Single event store for lifecycle transitions (#9, #19)."""

    __tablename__ = "incident_events"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String, nullable=False)  # status_transition, approval, tool_call
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    incident_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)  # link for trace view
    agent_name: Mapped[str | None] = mapped_column(String, nullable=True)
    action: Mapped[str | None] = mapped_column(String, nullable=True)
    mcp_server: Mapped[str | None] = mapped_column(String, nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String, nullable=True)
    input_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    output_data: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=True, default=_now)


class ServiceLock(Base):
    """One incident at a time may act on a service (ARCHITECTURE.md, situation 9). A row is the lock."""

    __tablename__ = "service_locks"
    service: Mapped[str] = mapped_column(String, primary_key=True)
    incident_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    acquired_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)


class ExecutedAction(Base):
    """Every write action, under an idempotency key, recorded before it runs: a resumed incident never runs an
    action whose key is here again (situation 15)."""

    __tablename__ = "executed_actions"
    key: Mapped[str] = mapped_column(String, primary_key=True)
    incident_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tool: Mapped[str] = mapped_column(String, nullable=False)
    args: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String, nullable=False, default="started")  # started, done, failed
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=True, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class LlmDay(Base):
    """What the agents' model cost on one day (UTC): the daily budget outlives a restart (P6-T3)."""

    __tablename__ = "llm_days"
    day: Mapped[str] = mapped_column(String, primary_key=True)
    usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Vector(UserDefinedType[list[float]]):
    """pgvector's ``vector(n)``. Values are written and read as text (``[0.1,0.2,...]``) by agents/memory.py,
    which casts in SQL, so no pgvector client library is needed."""

    cache_ok = True

    def __init__(self, dim: int) -> None:
        self.dim = dim

    def get_col_spec(self, **kw: Any) -> str:
        return f"vector({self.dim})"


class Memory(Base):
    """What Sentinel remembers: postmortems and outcomes of past incidents, searched by meaning (P3-T4)."""

    __tablename__ = "memories"
    __table_args__ = (
        Index(
            "ix_memories_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )
    id: Mapped[str] = mapped_column(String, primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String, nullable=False, index=True)  # postmortem, outcome
    service: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(768), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_now)
