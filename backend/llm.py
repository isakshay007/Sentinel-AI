"""The agents' LLM: Gemini on Vertex AI, billed to the Google Cloud project like the rest of Sentinel.

Gemini Flash-Lite answers first; Gemini Flash takes over when it fails (ADR-0007). Credentials are the same as
for telemetry: Workload Identity on GKE, Application Default Credentials or the gcloud login locally. No API key
to store.

Each call's model, tokens and cost are added to the running pipeline's usage (``track()``) and to the day's
total. ``get_llm`` refuses with ``BudgetExceeded`` once either is over budget; the agents then use their rules.
"""

from __future__ import annotations

import logging
import os
import threading
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import LLMResult
from langchain_core.runnables import Runnable
from opentelemetry.trace import Span

from backend import slo, telemetry, tracing

logger = logging.getLogger(__name__)

MODEL = os.getenv("SENTINEL_LLM_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = os.getenv("SENTINEL_LLM_FALLBACK", "gemini-3.5-flash")  # empty: no fallback
LOCATION = os.getenv("SENTINEL_LLM_LOCATION", "global")  # Gemini 3.x is served from the global endpoint
TIMEOUT_S = 60.0
RETRIES = 1  # per model; then the fallback
BUDGET_PER_INCIDENT_USD = float(os.getenv("SENTINEL_LLM_BUDGET_INCIDENT_USD", "0.05"))
BUDGET_PER_DAY_USD = float(os.getenv("SENTINEL_LLM_BUDGET_DAY_USD", "1.00"))

# Embeddings for incident memory (agents/memory.py): 768 dimensions, enough for short incident texts and a quarter
# of the model's default size in pgvector.
EMBED_MODEL = os.getenv("SENTINEL_EMBED_MODEL", "gemini-embedding-001")
EMBED_LOCATION = os.getenv("SENTINEL_EMBED_LOCATION", "us-central1")
EMBED_DIM = 768

# USD per million tokens (input, output including thinking), Vertex AI standard pricing as of 2026-12-21.
# A model missing here is still called; its cost is recorded as unknown and does not count against budgets.
PRICES_PER_M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.5-flash": (1.50, 9.00),
    "gemini-3.1-pro-preview": (2.00, 12.00),  # the evaluation's judge, prompts up to 200K tokens (2026-12-26)
}

# Gemini 3.x uses fixed sampling, so `temperature` is ignored; the agents still pass one for other models.
warnings.filterwarnings("ignore", message=r".*uses fixed sampling defaults.*")


class BudgetExceeded(RuntimeError):
    """The incident or the day has spent its LLM budget."""


@dataclass
class Usage:
    """What one pipeline's LLM calls used. ``cost_usd`` is None once a call had no known price."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0
    models: dict[str, int] = field(default_factory=dict)
    before_usd: float = 0.0  # what the same incident had already spent when this run began

    def add(self, model: str, input_tokens: int, output_tokens: int, cost: float | None) -> None:
        self.calls += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.models[model] = self.models.get(model, 0) + 1
        self.cost_usd = None if cost is None or self.cost_usd is None else self.cost_usd + cost

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": None if self.cost_usd is None else round(self.cost_usd, 6),
            "models": dict(self.models),
        }


_current: ContextVar[Usage | None] = ContextVar("sentinel_llm_usage", default=None)
_day_lock = threading.Lock()
_day_spend: dict[str, float] = {}


def today() -> str:
    return datetime.now(UTC).date().isoformat()


def remember_day(usd: float) -> None:
    """The day's spend as stored (llm_days): after a restart, or when another instance spends too."""
    with _day_lock:
        day = today()
        _day_spend[day] = max(_day_spend.get(day, 0.0), usd)


def spent_today() -> float:
    with _day_lock:
        return _day_spend.get(today(), 0.0)


@contextmanager
def track(before_usd: float = 0.0) -> Iterator[Usage]:
    """Collect the usage of every LLM call made inside the block, including in the tasks it awaits. ``before_usd``: what
    the incident spent in earlier runs; it counts against its budget."""
    usage = Usage(before_usd=before_usd)
    token = _current.set(usage)
    try:
        yield usage
    finally:
        _current.reset(token)


def price(model: str, input_tokens: int, output_tokens: int) -> float | None:
    rates = PRICES_PER_M.get(model)
    if rates is None:
        return None
    return (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000


def _check_budget() -> None:
    usage = _current.get()
    if usage is not None and usage.cost_usd is not None:
        spent = usage.before_usd + usage.cost_usd
        if spent >= BUDGET_PER_INCIDENT_USD:
            raise BudgetExceeded(f"incident LLM budget spent: ${spent:.4f} of ${BUDGET_PER_INCIDENT_USD:.2f}")
    spent = spent_today()
    if spent >= BUDGET_PER_DAY_USD:
        raise BudgetExceeded(f"daily LLM budget spent: ${spent:.4f} of ${BUDGET_PER_DAY_USD:.2f}")


def _record(model: str, input_tokens: int, output_tokens: int) -> None:
    cost = price(model, input_tokens, output_tokens)
    usage = _current.get()
    if usage is not None:
        usage.add(model, input_tokens, output_tokens, cost)
    if cost is None:
        logger.warning("No price for %s; its cost is not counted against the budget", model)
        return
    with _day_lock:
        day = today()
        _day_spend[day] = _day_spend.get(day, 0.0) + cost


class _UsageHandler(BaseCallbackHandler):
    """Records each response's tokens and cost. Inline, so it sees the caller's ``track()``."""

    run_inline = True

    def __init__(self, model: str) -> None:
        self.model = model
        self.spans: dict[Any, Span] = {}  # by LangChain's run id

    def on_chat_model_start(self, serialized: Any, messages: Any, *, run_id: Any, **kwargs: Any) -> None:
        self.spans[run_id] = tracing.model_call("chat", self.model)

    def on_llm_end(self, response: LLMResult, *, run_id: Any = None, **kwargs: Any) -> None:
        slo.model_called(True)
        used = [0, 0]
        for gens in response.generations:
            for gen in gens:
                meta = getattr(getattr(gen, "message", None), "usage_metadata", None) or {}
                tokens = int(meta.get("input_tokens", 0)), int(meta.get("output_tokens", 0))
                _record(self.model, *tokens)
                used = [used[0] + tokens[0], used[1] + tokens[1]]
        if span := self.spans.pop(run_id, None):
            cost = price(self.model, *used)
            span.set_attributes({"gen_ai.usage.input_tokens": used[0], "gen_ai.usage.output_tokens": used[1]})
            if cost is not None:
                span.set_attribute("sentinel.cost_usd", cost)
            span.end()
        if self.model != MODEL:
            logger.info("LLM answered by the fallback model %s", self.model)

    def on_llm_error(self, error: BaseException, *, run_id: Any = None, **kwargs: Any) -> None:
        slo.model_called(False)
        if span := self.spans.pop(run_id, None):
            tracing.failed(span, error)
            span.end()
        logger.warning("LLM call to %s failed: %s", self.model, str(error)[:200])


def _gemini(model: str, temperature: float, json_only: bool = False) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=model,
        temperature=temperature,
        vertexai=True,
        project=telemetry.PROJECT,
        location=LOCATION,
        credentials=telemetry.credentials(),
        timeout=TIMEOUT_S,
        max_retries=RETRIES,
        callbacks=[_UsageHandler(model)],
        response_mime_type="application/json" if json_only else None,
    )


def get_llm(temperature: float = 0.1, model: str | None = None, json_only: bool = False) -> Runnable[Any, BaseMessage]:
    """The agents' chat model: ``MODEL`` with ``FALLBACK_MODEL`` behind it, or only ``model`` when given.
    ``json_only``: the reply is valid JSON (a log line quoted inside a string used to break it now and then)."""
    if not telemetry.PROJECT:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set: the agents call Gemini on Vertex AI in that project")
    _check_budget()
    primary = _gemini(model or MODEL, temperature, json_only)
    if model or not FALLBACK_MODEL or FALLBACK_MODEL == MODEL:
        return primary
    return primary.with_fallbacks([_gemini(FALLBACK_MODEL, temperature, json_only)])


def quick_prompt(prompt: str, system: str | None = None, model: str | None = None) -> str:
    llm = get_llm(model=model)
    messages: list[BaseMessage] = []
    if system:
        messages.append(SystemMessage(content=system))
    messages.append(HumanMessage(content=prompt))
    return llm.invoke(messages).text


async def embed(texts: list[str], query: bool = False) -> list[list[float]]:
    """Embeddings of ``texts`` from Vertex AI (``EMBED_MODEL``), ``EMBED_DIM`` long. ``query`` marks a search
    text rather than a stored document. Counted against the daily budget check like a chat call."""
    if not telemetry.PROJECT:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set: embeddings come from Vertex AI in that project")
    _check_budget()
    from langchain_google_genai import GoogleGenerativeAIEmbeddings

    model = GoogleGenerativeAIEmbeddings(
        model=EMBED_MODEL,
        vertexai=True,
        project=telemetry.PROJECT,
        location=EMBED_LOCATION,
        credentials=telemetry.credentials(),
        output_dimensionality=EMBED_DIM,
    )
    task = "RETRIEVAL_QUERY" if query else "RETRIEVAL_DOCUMENT"
    span = tracing.model_call("embeddings", EMBED_MODEL)
    try:
        vectors = await model.aembed_documents(texts, task_type=task, output_dimensionality=EMBED_DIM)
        slo.model_called(True)
        return vectors
    except Exception as exc:
        slo.model_called(False)
        tracing.failed(span, exc)
        raise
    finally:
        span.end()
