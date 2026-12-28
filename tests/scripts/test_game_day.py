"""The game day's eyes: which incidents belong to an experiment."""

from __future__ import annotations

from typing import Any

import pytest

from scripts import game_day


class Api(game_day.Day):
    """A Day whose API answers from a list, one entry per look."""

    def __init__(self, *looks: dict[str, str]) -> None:
        self.looks = list(looks)
        self.approved: list[str] = []
        self.http = self  # type: ignore[assignment]

    def say(self, what: str, **more: Any) -> None: ...

    def post(self, path: str, json: dict[str, Any]) -> None:
        self.approved.append(path)

    def get(self, path: str) -> dict[str, Any]:
        if path == "/api/approvals":
            waiting = [i for i, s in self.last.items() if s == "awaiting_approval"]
            return {"approvals": [{"id": i, "incident_id": i, "status": "pending", "action": "x"} for i in waiting]}
        self.last = self.looks.pop(0) if len(self.looks) > 1 else self.looks[0]
        return {"incidents": [{"id": i, "status": s, "title": i, "metadata": None} for i, s in self.last.items()]}


def test_an_older_incident_that_is_opened_again_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    """On 2026-12-27 it was not: the fix it waited for never began, and the backend was killed in the middle of nothing."""
    monkeypatch.setattr(game_day.time, "sleep", lambda _s: None)
    before = {"old": "resolved", "other": "resolved"}
    day = Api(before, {**before, "old": "awaiting_approval"}, {**before, "old": "executing"})
    seen = day.follow(day.known(), 60, lambda s: "executing" in s.values())
    assert seen == {"old": "executing"} and day.approved == ["/api/approve/old"]


def test_a_solved_incident_counts_only_after_it_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(game_day.time, "sleep", lambda _s: None)
    day = Api({"old": "resolved"}, {"old": "triaged"}, {"old": "resolved"})
    assert day.follow(day.known(), 60, game_day._all_over) == {"old": "resolved"}
