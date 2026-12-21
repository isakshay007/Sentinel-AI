"""Cloud Run function: unlink billing from the project when the budget cut-off is reached.

Triggered by the budget's Pub/Sub topic (about every 30 minutes, and at each threshold). Unlinking stops
every paid service on the project, so the $50 education credit can never turn into a card charge.
Re-enable with `gcloud billing projects link` (see `infra/README.md`).
"""

from __future__ import annotations

import json
import os
from typing import Any

import functions_framework
from cloudevents.http import CloudEvent
from google.cloud import billing_v1
from guard import decide, parse_message

PROJECT_ID = os.environ["PROJECT_ID"]
BUDGET_NAME = os.environ["BUDGET_NAME"]
CUT_OFF_USD = float(os.environ["CUT_OFF_USD"])


def log(severity: str, message: str) -> None:
    """One JSON line on stdout; Cloud Logging turns it into an entry with this severity."""
    print(json.dumps({"severity": severity, "message": message, "component": "budget_guard"}), flush=True)


@functions_framework.cloud_event
def on_budget(event: CloudEvent) -> None:
    data: dict[str, Any] = event.data
    message = parse_message(data["message"]["data"])
    decision = decide(message, budget_name=BUDGET_NAME, cut_off_usd=CUT_OFF_USD)
    log("INFO", f"budget notification: {decision.reason}")
    if not decision.cut_off:
        return

    client = billing_v1.CloudBillingClient()
    name = f"projects/{PROJECT_ID}"
    if not client.get_project_billing_info(name=name).billing_enabled:
        log("INFO", f"billing already disabled on {PROJECT_ID}")
        return
    client.update_project_billing_info(
        name=name, project_billing_info=billing_v1.ProjectBillingInfo(billing_account_name="")
    )
    log("WARNING", f"billing DISABLED on {PROJECT_ID}: {decision.reason}")
