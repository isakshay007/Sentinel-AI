"""The agents' LLM factory: Gemini Flash-Lite with Flash behind it, usage per pipeline, budgets."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from backend import llm, slo, telemetry


class FakeGemini(BaseChatModel):
    """Answers with its own model name, or fails like an overloaded endpoint."""

    name_: str
    fail: bool = False

    @property
    def _llm_type(self) -> str:
        return "fake-gemini"

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        if self.fail:
            raise RuntimeError("503 model overloaded")
        usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.name_, usage_metadata=usage))])


@pytest.fixture(autouse=True)
def project(monkeypatch):
    monkeypatch.setattr(telemetry, "PROJECT", "p")
    monkeypatch.setattr(llm, "_day_spend", {})


@pytest.fixture
def fakes(monkeypatch):
    """Replace the Gemini client; ``fakes(primary_fails=True)`` makes the primary model fail."""

    def install(primary_fails: bool = False) -> None:
        def gemini(model: str, temperature: float, json_only: bool = False) -> BaseChatModel:
            fail = primary_fails and model == llm.MODEL
            return FakeGemini(name_=model, fail=fail, callbacks=[llm._UsageHandler(model)])

        monkeypatch.setattr(llm, "_gemini", gemini)

    return install


def ask(model: Any) -> str:
    return model.invoke([HumanMessage(content="why is checkout slow?")]).text


def test_the_primary_model_answers_and_its_cost_is_recorded(fakes) -> None:
    fakes()
    with llm.track() as usage:
        assert ask(llm.get_llm()) == "gemini-3.5-flash-lite"
    assert usage.as_dict() == {
        "calls": 1,
        "input_tokens": 1000,
        "output_tokens": 100,
        "cost_usd": 0.00055,  # 1000 x $0.30 + 100 x $2.50 per million
        "models": {"gemini-3.5-flash-lite": 1},
    }
    assert llm.spent_today() == pytest.approx(0.00055)


def test_the_fallback_answers_when_the_primary_fails(fakes) -> None:
    fakes(primary_fails=True)
    with llm.track() as usage:
        assert ask(llm.get_llm()) == "gemini-3.5-flash"
    assert usage.models == {"gemini-3.5-flash": 1}
    assert usage.cost_usd == pytest.approx(0.0024)  # 1000 x $1.50 + 100 x $9.00 per million


def test_every_call_counts_as_answered_or_refused(fakes) -> None:
    """What the alert "Sentinel works without its model" reads; the rules hide a refusing provider otherwise."""
    before = slo.tally()["sentinel_model_calls"]
    fakes(primary_fails=True)
    ask(llm.get_llm())
    after = slo.tally()["sentinel_model_calls"]
    assert (after["good"] - before["good"], after["bad"] - before["bad"]) == (1, 1)


@pytest.mark.anyio
async def test_usage_follows_async_calls_into_their_own_pipeline(fakes) -> None:
    fakes()
    with llm.track() as first:
        await llm.get_llm().ainvoke([HumanMessage(content="a")])
    with llm.track() as second:
        await llm.get_llm().ainvoke([HumanMessage(content="b")])
        await llm.get_llm().ainvoke([HumanMessage(content="c")])
    assert (first.calls, second.calls) == (1, 2)


def test_a_named_model_has_no_fallback(fakes) -> None:
    fakes(primary_fails=True)
    with pytest.raises(RuntimeError, match="overloaded"):
        ask(llm.get_llm(model=llm.MODEL))


def test_an_unpriced_model_makes_the_cost_unknown_not_zero(fakes) -> None:
    fakes()
    with llm.track() as usage:
        ask(llm.get_llm(model="gemini-9-experimental"))
    assert usage.cost_usd is None and usage.calls == 1
    assert llm.spent_today() == 0.0


def test_an_incident_over_budget_gets_no_more_calls(fakes, monkeypatch) -> None:
    fakes()
    monkeypatch.setattr(llm, "BUDGET_PER_INCIDENT_USD", 0.001)
    with llm.track():
        ask(llm.get_llm())  # $0.00055
        ask(llm.get_llm())  # $0.0011: now over
        with pytest.raises(llm.BudgetExceeded, match="incident"):
            llm.get_llm()
    ask(llm.get_llm())  # the next incident starts fresh


def test_the_day_over_budget_gets_no_more_calls(fakes, monkeypatch) -> None:
    fakes()
    monkeypatch.setattr(llm, "BUDGET_PER_DAY_USD", 0.0005)
    ask(llm.get_llm())
    with pytest.raises(llm.BudgetExceeded, match="daily"):
        llm.get_llm()


def test_get_llm_builds_gemini_on_vertex_with_flash_behind_it(monkeypatch) -> None:
    from google.auth.credentials import AnonymousCredentials

    monkeypatch.setattr(telemetry, "credentials", AnonymousCredentials)
    chain = llm.get_llm(temperature=0.2)
    primary, fallback = chain.runnable, chain.fallbacks[0]  # type: ignore[attr-defined]
    assert (primary.model, fallback.model) == ("gemini-3.5-flash-lite", "gemini-3.5-flash")
    assert primary.vertexai is True and primary.project == "p" and primary.temperature == 0.2
    assert primary.max_retries == llm.RETRIES
    assert primary.response_mime_type is None
    strict = llm.get_llm(json_only=True)
    models = (strict.runnable, strict.fallbacks[0])  # type: ignore[attr-defined]
    assert {m.response_mime_type for m in models} == {"application/json"}


def test_get_llm_needs_the_project(monkeypatch) -> None:
    monkeypatch.setattr(telemetry, "PROJECT", "")
    with pytest.raises(RuntimeError, match="SENTINEL_GCP_PROJECT"):
        llm.get_llm()


@pytest.mark.anyio
async def test_a_model_call_is_a_span_with_its_tokens_and_cost(fakes) -> None:
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from backend import tracing

    fakes(primary_fails=True)
    exporter = InMemorySpanExporter()
    tracing.start(exporter)
    try:
        await llm.get_llm().ainvoke([HumanMessage(content="what is wrong with cart?")])
    finally:
        tracing.stop()
    broken, answered = exporter.get_finished_spans()
    assert broken.name == f"chat {llm.MODEL}" and not broken.status.is_ok
    seen = dict(answered.attributes or {})
    assert seen["gen_ai.request.model"] == llm.FALLBACK_MODEL and seen["gen_ai.usage.input_tokens"] > 0
    assert seen["sentinel.cost_usd"] == pytest.approx(
        llm.price(llm.FALLBACK_MODEL, seen["gen_ai.usage.input_tokens"], seen["gen_ai.usage.output_tokens"])
    )
    assert "wrong with cart" not in answered.to_json()
