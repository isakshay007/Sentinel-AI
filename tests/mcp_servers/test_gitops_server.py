"""GitOps MCP server: the rollback pull request, through a fake GitHub API."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from mcp_servers import gitops_server as gs


class FakeGitHub:
    def __init__(self, push: bool = True, fail: str = "") -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.push, self.fail = push, fail

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        self.requests.append((request.method, path, body))
        if self.fail and self.fail in path:
            return httpx.Response(422, json={"message": "Validation Failed"})
        if request.method == "GET" and path == "/repos/acme/deploy":
            return httpx.Response(200, json={"default_branch": "main", "permissions": {"push": self.push}})
        if path.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "abc123"}})
        if path.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "GET" and "/contents/" in path:
            return httpx.Response(404, json={})
        if request.method == "PUT" and "/contents/" in path:
            return httpx.Response(201, json={"content": {}})
        if path.endswith("/pulls"):
            return httpx.Response(201, json={"html_url": "https://github.com/acme/deploy/pull/7", "number": 7})
        return httpx.Response(404, json={})


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("SENTINEL_GITOPS_REPO", "acme/deploy")
    real = httpx.Client

    def client(**kw: Any) -> httpx.Client:
        return real(transport=httpx.MockTransport(fake), **kw)

    monkeypatch.setattr(gs.httpx, "Client", client)
    return fake


def call(**kwargs: Any) -> dict[str, Any]:
    return dict(json.loads(gs.open_rollback_pr(**kwargs)))


def test_without_a_token_the_rollback_is_recorded_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    out = call(service="cart", reason="bad deploy", incident_id="i-1", from_images=["cart:v2"], to_images=["cart:v1"])
    assert out["status"] == "recorded" and out["pr_url"] is None
    assert out["record"]["from_images"] == ["cart:v2"] and out["record"]["incident_id"] == "i-1"
    assert call(service="cart", dry_run=True) == {
        "tool": "open_rollback_pr",
        "service": "cart",
        "status": "dry_run_ok",
        "mode": "record-only",
    }


def test_opens_a_branch_a_record_and_a_pull_request(github: FakeGitHub) -> None:
    out = call(service="cart", reason="bad deploy", incident_id="i-1", from_images=["cart:v2"], to_images=["cart:v1"])
    assert out["status"] == "success"
    assert out["pr_url"] == "https://github.com/acme/deploy/pull/7"
    methods = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in github.requests]
    assert methods == [
        ("GET", "deploy"),
        ("GET", "main"),
        ("POST", "refs"),
        ("GET", "cart.json"),
        ("PUT", "cart.json"),
        ("POST", "pulls"),
    ]
    put = github.requests[4][2]
    assert put["branch"].startswith("sentinel/rollback-cart-")
    assert json.loads(base64.b64decode(put["content"]))["to_images"] == ["cart:v1"]
    pr = github.requests[5][2]
    assert pr["base"] == "main" and "cart:v2" in pr["body"] and "i-1" in pr["body"]


def test_dry_run_checks_access_without_writing(github: FakeGitHub) -> None:
    assert call(service="cart", dry_run=True)["status"] == "dry_run_ok"
    assert [m for m, _, _ in github.requests] == ["GET"]
    github.push = False
    assert "cannot push" in call(service="cart", dry_run=True)["error"]


def test_a_github_error_is_reported_not_raised(github: FakeGitHub) -> None:
    github.fail = "/pulls"
    out = call(service="cart", reason="x")
    assert out["status"] == "failed" and "422" in out["error"]


def test_bad_service_names_never_reach_github(github: FakeGitHub) -> None:
    assert call(service="cart; rm -rf /")["status"] == "failed"
    assert github.requests == []
