# ADR-0008: Rollback pull requests are the record; the Kubernetes API applies the change

Date: 2026-12-22 · Status: accepted · Amends: PLAN.md P3-T8 ("rollback PRs applied by Argo CD")

## Context
The plan said a rollback would be a pull request that Argo CD applies. Argo CD runs on the cluster, but it
deploys Sentinel's own chart (`deploy/argocd/sentinel.yaml`); the OpenTelemetry Demo, the system Sentinel fixes,
is installed with Helm by `infra/env/up.sh`, and the fault catalog's bad deploys (`faults/`, mechanism
`rollout`) change its Deployments directly. A rollback still needs a durable, reviewable record beyond
Sentinel's own audit log.

## Options
1. **Put the demo under Argo CD and roll back by merging.** True GitOps: git is the source of truth. The demo
   needs an Argo application; self-heal would undo the injected bad deploys before Sentinel saw them (or, without
   self-heal, git and the cluster disagree anyway); the action finishes only when a merge and a sync do.
2. **PR as the record, Kubernetes API as the actuator.** Sentinel opens a PR describing the rollback (images now
   and after, reason, incident), then rolls back with `rollback_workload` once a human approved the plan.
3. **No PR.** The audit log and the incident timeline only.

## Decision
Option 2. `mcp_servers/gitops_server.py` exposes `open_rollback_pr` (dangerous, like the rollback it records).
Plans that roll back carry it as the first action; the Executor dry-runs both, then opens the PR and rolls back.
Without `GITHUB_TOKEN` and `SENTINEL_GITOPS_REPO` the record is returned and logged, and no PR is opened.

## Why
- The approval already happened in Sentinel; requiring a second approval (the PR merge) before acting would make
  a dangerous fix take as long as a human review, which is what the approval gate exists to shorten.
- The PR keeps what a reviewer needs (what changed, why, which incident) in the place changes are reviewed.
- The fault scenarios keep working: a bad deploy is a change outside git, as it often is in real incidents.
- No new Argo application; GitHub REST through the `httpx` already in use.

## Consequences
- Git is not the source of truth for the demo: a later `helm upgrade` would undo a rollback until the values in
  the PR are merged into the chart's values. The PR says so.
- Moving to Argo CD later means only the actuator changes: the PR becomes the action and `rollback_workload` goes.
