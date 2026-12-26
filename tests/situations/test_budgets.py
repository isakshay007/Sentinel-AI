"""The model's budgets outlive what used to reset them: a restart, an approval, a reopening (P6-T3)."""

from __future__ import annotations

from typing import Any

import pytest

from backend import llm
from backend.database import SessionLocal
from backend.models import LlmDay
from tests.situations.helpers import incident, signal
from tests.situations.ports import FakeModel, FakeTools, fake_ports

pytestmark = pytest.mark.anyio
ANSWER = {"hypotheses": [{"cause": "busy", "category": "cpu_overload", "confidence": 0.9}]}


class Paid(FakeModel):
    """Each call costs $0.004; refuses like the real factory when a budget is spent."""

    async def ainvoke(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        llm._check_budget()
        llm._record("gemini-3.5-flash-lite", 0, 1600)
        return await super().ainvoke(messages, *args, **kwargs)


@pytest.fixture(autouse=True)
def _new_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm, "_day_spend", {})


async def test_the_day_is_remembered_after_a_restart(open_commander: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async with open_commander(fake_ports(FakeTools(), Paid([ANSWER]))) as c:
        await c.start(signal("cart", cpu_percent=97.0))
    spent = llm.spent_today()
    assert spent > 0
    with SessionLocal() as db:
        day = db.get(LlmDay, llm.today())
        assert day is not None and day.usd == pytest.approx(spent) and day.calls == 2

    monkeypatch.setattr(llm, "_day_spend", {})  # a new process knows nothing
    monkeypatch.setattr(llm, "BUDGET_PER_DAY_USD", spent)
    model = Paid([ANSWER])
    async with open_commander(fake_ports(FakeTools(), model)) as c:
        iid = await c.start(signal("email", cpu_percent=97.0))
    assert model.prompts == []  # the day is over budget: rules only
    assert incident(iid).status == "awaiting_approval"


async def test_an_approval_does_not_renew_the_incidents_budget(open_commander: Any, monkeypatch: Any) -> None:
    model = Paid([ANSWER])
    async with open_commander(fake_ports(FakeTools(), model)) as c:
        iid = await c.start(signal("cart", cpu_percent=97.0))
        asked = len(model.prompts)
        monkeypatch.setattr(llm, "BUDGET_PER_INCIDENT_USD", 0.004 * asked)
        await c.resume(iid, {"approved": True, "by": "akshay"})  # the postmortem would ask the model once more
    assert incident(iid).status == "resolved" and len(model.prompts) == asked
