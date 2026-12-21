import base64
import json

import pytest

from infra.budget_guard.guard import decide, parse_message

BUDGET = "sentinel-ai-v2 credit"


def message(cost: object = 10.0, *, name: str = BUDGET, currency: str = "USD") -> dict[str, object]:
    return {
        "budgetDisplayName": name,
        "costAmount": cost,
        "costIntervalStart": "2027-01-01T08:00:00Z",
        "budgetAmount": 50.0,
        "budgetAmountType": "SPECIFIED_AMOUNT",
        "currencyCode": currency,
    }


@pytest.mark.parametrize(("cost", "cut_off"), [(0.0, False), (44.99, False), (45.0, True), (51.3, True)])
def test_cuts_off_at_the_threshold(cost: float, cut_off: bool) -> None:
    assert decide(message(cost), budget_name=BUDGET, cut_off_usd=45).cut_off is cut_off


def test_ignores_other_budgets() -> None:
    decision = decide(message(99, name="someone else's budget"), budget_name=BUDGET, cut_off_usd=45)
    assert not decision.cut_off
    assert "ignored" in decision.reason


def test_ignores_other_currencies() -> None:
    assert not decide(message(99, currency="EUR"), budget_name=BUDGET, cut_off_usd=45).cut_off


@pytest.mark.parametrize("cost", [None, "lots", {}])
def test_bad_cost_does_not_cut_off(cost: object) -> None:
    assert not decide(message(cost), budget_name=BUDGET, cut_off_usd=45).cut_off


def test_missing_cost_does_not_cut_off() -> None:
    body = message()
    del body["costAmount"]
    assert not decide(body, budget_name=BUDGET, cut_off_usd=45).cut_off


def test_parse_message_round_trip() -> None:
    body = message(12.5)
    encoded = base64.b64encode(json.dumps(body).encode()).decode()
    assert parse_message(encoded) == body


def test_parse_message_rejects_non_objects() -> None:
    with pytest.raises(ValueError):
        parse_message(base64.b64encode(b"[1, 2]").decode())
