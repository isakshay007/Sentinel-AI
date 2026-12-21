"""Decide whether a Cloud Billing budget notification should cut billing off.

Pure logic with no Google libraries, so it is unit-tested in `tests/infra/`. The Cloud Run function in
`main.py` decodes the Pub/Sub message, calls `decide`, and unlinks billing when told to (ADR-0003).

Budget notification format:
https://cloud.google.com/billing/docs/how-to/budgets-programmatic-notifications#notification_format
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Decision:
    cut_off: bool
    reason: str


def parse_message(data_b64: str) -> dict[str, Any]:
    """Decode the base64 JSON body of a budget notification."""
    payload = json.loads(base64.b64decode(data_b64))
    if not isinstance(payload, dict):
        raise ValueError("budget notification is not a JSON object")
    return payload


def decide(message: dict[str, Any], *, budget_name: str, cut_off_usd: float) -> Decision:
    """Cut off only for our budget, in USD, once spend reaches the cut-off amount."""
    name = message.get("budgetDisplayName")
    if name != budget_name:
        return Decision(False, f"ignored: budget {name!r} is not {budget_name!r}")

    currency = message.get("currencyCode")
    if currency != "USD":
        return Decision(False, f"ignored: currency {currency!r} is not USD")

    try:
        cost = float(message["costAmount"])
    except (KeyError, TypeError, ValueError):
        return Decision(False, "ignored: costAmount missing or not a number")

    if cost >= cut_off_usd:
        return Decision(True, f"cost ${cost:.2f} reached the ${cut_off_usd:.2f} cut-off")
    return Decision(False, f"cost ${cost:.2f} is below the ${cut_off_usd:.2f} cut-off")
