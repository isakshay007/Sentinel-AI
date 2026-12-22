"""
SentinelAI — GitOps MCP server.

Every rollback Sentinel makes is recorded as a pull request in the deployment repository (ADR-0008): a branch
that writes ``deploy/rollbacks/<service>.json`` (service, the images it leaves and goes back to, the reason, the
incident) and a PR against the default branch, so the change is reviewed and kept in git like any other. The
rollback itself is applied by the Kubernetes MCP server after a human approved it: the demo is installed with
Helm, not reconciled by Argo CD, so merging the PR records the decision rather than triggering it.

With ``GITHUB_TOKEN`` and ``SENTINEL_GITOPS_REPO`` (owner/name) set, the PR is opened through the GitHub REST API.
Without them the record is returned and logged only (``status: recorded``); the rollback still needs approval.

Tools and risk tiers:
  open_rollback_pr    dangerous: goes with rollback_workload (needs approval)

Run:
  python -m mcp_servers.gitops_server
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from datetime import UTC, datetime
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

from backend.telemetry import check_service

logger = logging.getLogger(__name__)

mcp = FastMCP("SentinelAI-GitOps")

API = "https://api.github.com"
TIMEOUT = 15.0


def _repo() -> str | None:
    repo = os.getenv("SENTINEL_GITOPS_REPO", "").strip()
    return repo if re.fullmatch(r"[\w.-]+/[\w.-]+", repo) else None


def _client() -> httpx.Client | None:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token or not _repo():
        return None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sentinel-gitops",
    }
    return httpx.Client(base_url=API, headers=headers, timeout=TIMEOUT)


def _out(**fields: Any) -> str:
    return json.dumps({"tool": "open_rollback_pr", **fields}, indent=2, default=str)


def _record(
    service: str, reason: str, incident_id: str, from_images: list[str], to_images: list[str]
) -> dict[str, Any]:
    return {
        "service": service,
        "from_images": from_images,
        "to_images": to_images,
        "reason": reason,
        "incident_id": incident_id,
        "requested_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "applied_by": "Sentinel (rollback_workload, after approval)",
    }


def _body(record: dict[str, Any]) -> str:
    images = f"`{', '.join(record['from_images']) or '?'}` → `{', '.join(record['to_images']) or 'previous revision'}`"
    return (
        f"Sentinel rolls back **{record['service']}**: {images}.\n\n"
        f"**Why:** {record['reason'] or 'see the incident'}\n\n"
        f"**Incident:** {record['incident_id'] or 'n/a'}\n\n"
        "A human approved this rollback in Sentinel; it is applied through the Kubernetes API. "
        "This PR is the record: merge it to keep the change, or close it with a note if the rollback is reverted."
    )


def _open_pr(http: httpx.Client, record: dict[str, Any]) -> dict[str, Any]:
    repo = _repo()
    service = record["service"]
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    branch = f"sentinel/rollback-{service}-{stamp}"
    path = f"deploy/rollbacks/{service}.json"

    def ok(r: httpx.Response) -> dict[str, Any]:
        r.raise_for_status()
        return dict(r.json())

    base = ok(http.get(f"/repos/{repo}"))["default_branch"]
    sha = ok(http.get(f"/repos/{repo}/git/ref/heads/{base}"))["object"]["sha"]
    ok(http.post(f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha}))
    existing = http.get(f"/repos/{repo}/contents/{path}", params={"ref": branch})
    content = base64.b64encode((json.dumps(record, indent=2) + "\n").encode()).decode()
    put: dict[str, Any] = {"message": f"Roll back {service}", "content": content, "branch": branch}
    if existing.status_code == 200:
        put["sha"] = existing.json()["sha"]
    ok(http.put(f"/repos/{repo}/contents/{path}", json=put))
    pr = ok(
        http.post(
            f"/repos/{repo}/pulls",
            json={"title": f"Roll back {service}", "head": branch, "base": base, "body": _body(record)},
        )
    )
    return {"pr_url": pr.get("html_url"), "pr_number": pr.get("number"), "branch": branch}


@mcp.tool()
def open_rollback_pr(
    service: str,
    reason: str = "",
    incident_id: str = "",
    from_images: list[str] | None = None,
    to_images: list[str] | None = None,
    dry_run: bool = False,
) -> str:
    """
    Record a rollback of the service as a pull request in the deployment repository: what runs now, what it goes
    back to, why. Call it right before rollback_workload. Without a GitHub token the record is only logged.

    Risk level: DANGEROUS (goes with a rollback; needs human approval).
    """
    try:
        check_service(service)
    except ValueError as e:
        return _out(service=service, status="failed", error=str(e))
    record = _record(service, reason, incident_id, list(from_images or []), list(to_images or []))
    http = _client()
    if dry_run:
        if http is None:
            return _out(service=service, status="dry_run_ok", mode="record-only")
        try:
            with http:
                r = http.get(f"/repos/{_repo()}")
                r.raise_for_status()
                if not (r.json().get("permissions") or {}).get("push", True):
                    return _out(service=service, status="failed", error="the token cannot push to the repository")
        except httpx.HTTPError as e:
            return _out(service=service, status="failed", error=f"GitHub: {e}")
        return _out(service=service, status="dry_run_ok", mode="pull-request")
    if http is None:
        logger.info("[GITOPS_MCP] rollback of %s recorded (no GitHub token): %s", service, record)
        return _out(service=service, status="recorded", record=record, pr_url=None)
    try:
        with http:
            pr = _open_pr(http, record)
    except httpx.HTTPError as e:
        logger.warning("[GITOPS_MCP] PR for %s failed: %s", service, e)
        return _out(service=service, status="failed", error=f"GitHub: {e}", record=record)
    logger.info("[GITOPS_MCP] rollback PR for %s: %s", service, pr["pr_url"])
    return _out(service=service, status="success", record=record, **pr)


if __name__ == "__main__":
    mcp.run()
