"""One trace per incident (P6-T1): every agent step, model call and tool call as an OpenTelemetry span.

The trace id is the incident's id, both are 128 bits. So nothing has to be stored or handed over: a step that runs after
a restart, or hours later after an approval, lands in the same trace. Each run of an incident (the first, and one more
per reopening) has a root span whose id follows from the incident and the run; steps name it as their parent long before
it is sent, which happens when the run ends.

Names follow the OpenTelemetry GenAI conventions (``gen_ai.*``); Sentinel's own attributes start with ``sentinel.``. No
span holds a prompt, an answer, a log line or a tool's output: they carry the watched system's data.

Off unless ``SENTINEL_OTLP_ENDPOINT`` is set (on GKE: https://telemetry.googleapis.com). Spans are sent in the
background; an endpoint that does not answer costs traces, never an incident.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.trace import NonRecordingSpan, Span, SpanContext, SpanKind, Status, StatusCode, TraceFlags

logger = logging.getLogger(__name__)

ENDPOINT = os.getenv("SENTINEL_OTLP_ENDPOINT", "").rstrip("/")
SERVICE = "sentinel"
VERSION = os.getenv("SENTINEL_VERSION", "dev")

_provider: TracerProvider | None = None
_root: ContextVar[tuple[int, int] | None] = ContextVar("sentinel_root_ids", default=None)  # (trace, span)


class _Ids(RandomIdGenerator):
    """Random ids, but for a root span: its children already named it."""

    def generate_trace_id(self) -> int:
        root = _root.get()
        return root[0] if root else super().generate_trace_id()

    def generate_span_id(self) -> int:
        root = _root.get()
        return root[1] if root else super().generate_span_id()

    def is_trace_id_random(self) -> bool:
        return _root.get() is None  # a UUID has fixed bits


def session() -> Any:
    """Requests to Google with the pod's own identity."""
    from google.auth.transport.requests import AuthorizedSession

    from backend import telemetry

    return AuthorizedSession(telemetry.credentials())  # refreshes its token by itself


def resource() -> Resource:
    from backend import telemetry

    # Managed Prometheus refuses a metric without a location and an instance
    return Resource.create(
        {
            "service.name": SERVICE,
            "service.namespace": "sentinel",
            "service.version": VERSION,
            "service.instance.id": os.getenv("HOSTNAME", "local"),
            "gcp.project_id": telemetry.PROJECT,
            "location": os.getenv("SENTINEL_LOCATION", "us-central1"),
            "cluster": os.getenv("SENTINEL_CLUSTER", "local"),
            "namespace": "sentinel",
        }
    )


def start(exporter: SpanExporter | None = None) -> bool:
    """Begin tracing if there is somewhere to send it; whether it is on."""
    global _provider
    if exporter is None:
        if not ENDPOINT:
            return False
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(endpoint=f"{ENDPOINT}/v1/traces", session=session(), timeout=10)
    _provider = TracerProvider(resource=resource(), id_generator=_Ids())
    _provider.add_span_processor(BatchSpanProcessor(exporter))
    return True


def stop() -> None:
    """Send what is left."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
    _provider = None


def enabled() -> bool:
    return _provider is not None


def _tracer() -> trace.Tracer:
    return _provider.get_tracer("sentinel") if _provider else trace.NoOpTracer()


# --- an incident's trace -----------------------------------------------------------------------------------


def trace_id(incident_id: str) -> str:
    """The trace of this incident, as Cloud Trace shows it."""
    return uuid.UUID(incident_id).hex


def _root_id(incident_id: str, run: int) -> int:
    digest = hashlib.sha256(f"{incident_id}:{run}".encode()).digest()
    return int.from_bytes(digest[:8], "big") or 1


def _below_root(incident_id: str, run: int) -> Context:
    parent = SpanContext(
        trace_id=uuid.UUID(incident_id).int,
        span_id=_root_id(incident_id, run),
        is_remote=True,
        trace_flags=TraceFlags(TraceFlags.SAMPLED),
    )
    return trace.set_span_in_context(NonRecordingSpan(parent))


@contextmanager
def step(incident_id: str, run: int, name: str, agent: str) -> Iterator[Span]:
    """One step of the incident. A pause for a person or a lock leaves the step the way LangGraph does, by an exception
    of its own: that is no error."""
    from langgraph.errors import GraphBubbleUp

    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": agent,
        "gen_ai.conversation.id": incident_id,
        "sentinel.incident.id": incident_id,
        "sentinel.step": name,
        "sentinel.run": run,
    }
    with _tracer().start_as_current_span(
        f"invoke_agent {agent}",
        context=_below_root(incident_id, run),
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except GraphBubbleUp:
            span.set_attribute("sentinel.waiting", True)
            raise
        except Exception as exc:
            failed(span, exc)
            raise


def end_run(incident_id: str, run: int, began: float, outcome: dict[str, Any]) -> None:
    """The root span of a run that is over, from ``began`` (Unix seconds) to now."""
    if _provider is None:
        return
    token = _root.set((uuid.UUID(incident_id).int, _root_id(incident_id, run)))
    try:
        span = _tracer().start_span(
            f"incident {outcome.get('service', '')}".strip(),
            context=Context(),  # no parent, whatever runs around this
            start_time=int(began * 1e9),
            attributes={
                "sentinel.incident.id": incident_id,
                "gen_ai.conversation.id": incident_id,
                "sentinel.run": run,
                **{f"sentinel.{k}": v for k, v in outcome.items() if v is not None},
            },
        )
    finally:
        _root.reset(token)
    span.end(int(time.time() * 1e9))


# --- calls inside a step -----------------------------------------------------------------------------------


def failed(span: Span, why: BaseException | str) -> None:
    """Mark the span as an error: the kind, and for our own messages the text. An exception's text may quote data."""
    if isinstance(why, BaseException):
        span.set_attribute("error.type", type(why).__name__)
        span.set_status(Status(StatusCode.ERROR, type(why).__name__))
    else:
        span.set_attribute("error.type", why[:80])
        span.set_status(Status(StatusCode.ERROR, why[:80]))


@contextmanager
def tool(name: str, server: str, service: str | None, dry_run: bool) -> Iterator[Span]:
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.tool.type": "extension",
        "sentinel.tool.server": server,
        "sentinel.tool.dry_run": dry_run,
    }
    if service:
        attributes["sentinel.service"] = service
    with _tracer().start_as_current_span(
        f"execute_tool {name}", kind=SpanKind.CLIENT, attributes=attributes, record_exception=False
    ) as span:
        yield span


def model_call(operation: str, model: str) -> Span:
    """A span for a call to the model below the current step; the caller ends it."""
    return _tracer().start_span(
        f"{operation} {model}",
        kind=SpanKind.CLIENT,
        attributes={
            "gen_ai.operation.name": operation,
            "gen_ai.provider.name": "gcp.vertex_ai",
            "gen_ai.request.model": model,
        },
    )
