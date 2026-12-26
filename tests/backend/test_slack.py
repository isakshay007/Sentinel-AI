"""Slack approval buttons: signed requests only, then the same decision path as the console."""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlencode

import pytest

from backend import slack
from backend.database import SessionLocal
from backend.models import Approval
from tests.backend.test_approval_api import FakeCommander, approval, incident

SECRET = "test-signing-secret"


@pytest.fixture
def graph(client, monkeypatch: pytest.MonkeyPatch) -> FakeCommander:
    from agents import commander as commander_mod

    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    fake = FakeCommander()
    commander_mod.install(fake)  # type: ignore[arg-type]
    return fake


def click(action_id: str, value: str, user: str = "akshay") -> dict[str, Any]:
    return {
        "type": "block_actions",
        "user": {"id": "U1", "username": user},
        "actions": [{"action_id": action_id, "value": value}],
    }


def post(client, payload: dict[str, Any], secret: str = SECRET, ts: int | None = None):
    body = urlencode({"payload": json.dumps(payload)}).encode()
    stamp = str(ts if ts is not None else int(time.time()))
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": stamp,
        "X-Slack-Signature": slack.signature(secret, stamp, body),
    }
    return client.post("/api/slack/interactions", content=body, headers=headers)


def test_signature_matches_slacks_documented_example() -> None:
    # https://api.slack.com/authentication/verifying-requests-from-slack
    body = (
        b"token=xyzz0WbapA4vBCDEFasx0q6G&team_id=T1DC2JH3J&team_domain=testteamnow&channel_id=G8PSS9T3V&"
        b"channel_name=foobar&user_id=U2CERLKJA&user_name=roadrunner&command=%2Fwebhook-collect&text=&"
        b"response_url=https%3A%2F%2Fhooks.slack.com%2Fcommands%2FT1DC2JH3J%2F397700885554%2F96rGlfmibIGlgcZRskXaIFfN&"
        b"trigger_id=398738663015.47445629121.803a0bc887a14d10d2c447fce8b6703c"
    )
    sig = "v0=a2114d57b48eac39b9ad189dd8316235a7b4a8d21a10bd27519666489c69b503"
    assert slack.verified("8f742231b10e8888abcd99yyyzzz85a5", "1531420618", sig, body, now=1531420618)
    assert not slack.verified("8f742231b10e8888abcd99yyyzzz85a5", "1531420618", sig, body, now=1531420618 + 301)


def test_an_approve_click_resumes_the_incident(client, graph) -> None:
    iid = incident()
    a = approval(iid)
    r = post(client, click("approve", a.id))
    assert r.status_code == 200 and r.json()["text"].startswith("Approved by akshay")
    assert graph.nudged == 1
    with SessionLocal() as s:
        row = s.get(Approval, a.id)
        assert row and (row.status, row.decided_by, row.reason) == ("approved", "slack:akshay", "approved in Slack")


def test_a_reject_click_rejects(client, graph) -> None:
    iid = incident()
    a = approval(iid)
    assert post(client, click("reject", a.id)).status_code == 200
    assert graph.nudged == 1
    with SessionLocal() as s:
        assert (row := s.get(Approval, a.id)) and row.status == "rejected"


def test_a_second_click_is_told_it_was_already_decided(client, graph) -> None:
    a = approval(incident())
    post(client, click("approve", a.id))
    r = post(client, click("reject", a.id, user="someone"))
    assert r.status_code == 200 and r.json()["text"].startswith("Already decided")
    assert graph.nudged == 1


@pytest.mark.parametrize(
    ("secret", "age"),
    [("wrong-secret", 0), (SECRET, 600)],
    ids=["forged", "replayed"],
)
def test_unsigned_forged_or_old_requests_are_refused(client, graph, secret: str, age: int) -> None:
    a = approval(incident())
    r = post(client, click("approve", a.id), secret=secret, ts=int(time.time()) - age)
    assert r.status_code == 401
    assert graph.nudged == 0


def test_without_a_signing_secret_slack_is_off(client, graph, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    assert post(client, click("approve", "x")).status_code == 503


def test_other_interactions_are_refused(client, graph) -> None:
    assert post(client, {"type": "view_submission"}).status_code == 400
    assert post(client, click("delete_everything", "x")).status_code == 400
