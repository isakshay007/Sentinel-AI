"""What stops a release: a wrong instance, errors, slowness, a Watcher that is blind."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from backend import canary_check as C


def own(version: str = "v2", http: tuple[int, int] = (200, 0), polls: tuple[int, int] = (3, 0)) -> dict[str, Any]:
    counts = {"sentinel_http_requests": http, "sentinel_polls": polls}
    return {"version": version, "counts": {k: {"good": g, "bad": b} for k, (g, b) in counts.items()}}


@pytest.mark.parametrize(
    ("answer", "seconds", "failed", "says"),
    [
        (own(), [0.1] * 20, 0, None),
        (own(polls=(4, 1)), [0.1] * 20, 0, None),  # one failed read is no blindness
        (own(version="v1"), [0.1], 0, "v1 answered"),
        (own(http=(98, 2)), [0.1] * 20, 0, "2 of 100"),  # its users saw them, this check did not
        (own(), [0.1] * 19, 1, "1 of 20"),
        (own(), [0.1] * 10 + [3.0] * 10, 0, "slow"),
        (own(polls=(0, 3)), [0.1] * 20, 0, "blind"),
        (own(polls=(0, 0)), [0.1] * 20, 0, "not polled"),
    ],
)
def test_the_verdict(answer: dict[str, Any], seconds: list[float], failed: int, says: str | None) -> None:
    against = C.judge(answer, "v2", seconds, failed)
    assert (against == []) if says is None else (len(against) == 1 and says in against[0])


def test_it_reads_what_the_console_reads_and_then_asks_the_release() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/approvals":
            return httpx.Response(500)
        return httpx.Response(200, json=own() if request.url.path == "/api/slo" else {})

    client = httpx.Client(base_url="http://canary", transport=httpx.MockTransport(answer))
    [reason] = C.run(client, "v2", 4, sleep=lambda _s: None)
    assert reason.startswith("2 of 10") and seen[-1] == "/api/slo" and set(C.PATHS) <= set(seen)


def test_the_paths_exist_in_the_api(db: None) -> None:
    from fastapi.testclient import TestClient

    from backend.main import app

    client = TestClient(app)
    for path in (*C.PATHS, "/api/slo"):
        assert client.get(path).status_code == 200, path
