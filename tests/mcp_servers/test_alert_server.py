import json

import pytest

from mcp_servers import alert_server as alerts


@pytest.fixture(autouse=True)
def empty_logs(monkeypatch):
    monkeypatch.setattr(alerts, "_notification_log", [])
    monkeypatch.setattr(alerts, "_tickets", [])


def test_slack_channel_follows_severity() -> None:
    out = json.loads(alerts.send_notification("slack", "cpu high", severity="critical"))
    assert [r["target"] for r in out["recipients"]] == ["#ops-critical"]
    assert out["escalation_active"] is True


def test_pagerduty_only_pages_for_high_and_critical() -> None:
    low = json.loads(alerts.send_notification("pagerduty", "fyi", severity="low"))
    high = json.loads(alerts.send_notification("pagerduty", "down", severity="high"))
    assert low["delivered_to"] == 0
    assert [r["type"] for r in high["recipients"]] == ["pagerduty"]


def test_all_channels_fan_out_and_are_logged() -> None:
    out = json.loads(alerts.send_notification("all", "x" * 150, severity="critical", service="user-service"))
    assert [r["type"] for r in out["recipients"]] == ["slack", "email", "pagerduty"]
    assert out["message_preview"] == "x" * 100 + "..."
    assert len(alerts._notification_log) == 1
    assert json.loads(alerts.notification_history())[0]["service"] == "user-service"


@pytest.mark.parametrize(
    ("channel", "severity", "field"), [("fax", "low", "valid_channels"), ("slack", "urgent", "valid_severities")]
)
def test_send_notification_validates_input(channel, severity, field) -> None:
    out = json.loads(alerts.send_notification(channel, "m", severity=severity))
    assert "error" in out
    assert field in out
    assert alerts._notification_log == []


def test_notification_log_is_capped() -> None:
    for i in range(505):
        alerts.send_notification("slack", f"n{i}")
    assert len(alerts._notification_log) == 500
    assert alerts._notification_log[0]["message"] == "n5"


@pytest.mark.parametrize(("priority", "sla", "channel"), [("P1", 15, "#ops-critical"), ("P4", 1440, "#ops-incidents")])
def test_ticket_sla_and_channel_follow_priority(priority, sla, channel) -> None:
    out = json.loads(alerts.create_incident_ticket("t", "d", priority=priority))
    assert out["ticket"]["sla_response_minutes"] == sla
    assert out["notifications_sent"]["channel"] == channel
    assert out["ticket"]["id"].startswith("INC-")


def test_ticket_defaults_to_primary_on_call() -> None:
    out = json.loads(alerts.create_incident_ticket("t", "d"))
    assert out["ticket"]["assigned_to"] == alerts._on_call_rotation["current"]["primary"]["name"]
    assert json.loads(alerts.ticket_list())[0]["title"] == "t"


def test_ticket_rejects_unknown_priority() -> None:
    assert "error" in json.loads(alerts.create_incident_ticket("t", "d", priority="P0"))
    assert alerts._tickets == []


def test_ticket_list_is_capped() -> None:
    for i in range(502):
        alerts.create_incident_ticket(f"t{i}", "d")
    assert len(alerts._tickets) == 500


def test_on_call_counts_open_tickets_and_notifications() -> None:
    alerts.create_incident_ticket("t", "d")
    alerts.send_notification("slack", "m")
    out = json.loads(alerts.get_on_call_engineer())
    assert (out["total_open_tickets"], out["recent_notifications"]) == (1, 1)
    assert len(out["escalation_chain"]) == 4
