# Progress log

Newest first. One entry per task or session.

## 2026-12-27 — Phase 6 finished: traces, service levels, safe releases, a game day
- Done: the live runs as a Job in the cluster; Sentinel's objectives and alerts on GKE; the game day, four experiments with
  postmortems (`docs/postmortems/`); a bad release turned down by itself, a good one took over.
- Found by running it for hours: a solved incident reopened for an old kill; diagnoses slower than 180 s in 8 of 21; memories
  without a vector never completed; nobody told that the model refuses. All four fixed.
- Measured again live, four runs: the memory fault repaired in 2 of 2, all 4 diagnoses in time. One of two delays was blamed on
  `checkout`: a fault that comes back within 30 minutes is invisible to other incidents while it is being watched (open).
- Next: the owner pushes phases 5 and 6; then Argo CD's part of a bad release. Later: detection in time (85%, objective 95%);
  caller-to-callee latency; what comes back within 30 minutes (hidden while watched; a newer release taken for the old one).

## 2026-12-27 — Phase 5 finished: numbers on unseen faults
- Done: all 75 scenarios recorded; agents frozen at 3:20 PM EST; the 49 test scenarios replayed for Sentinel (3 runs), fixed
  limits and a single agent; six scenarios live on GKE, three runs each; the CI gate's answers recorded again; report, README
  and console carry the results (`docs/v2/reports/eval-2026-12-27.md`).
- Result: every fault noticed, root cause 69%, first plan 75%, an action on a healthy service in 16% of the runs. Better than
  the single agent; not shown to be better than fixed limits with rules on cause or plan. Live: 13 of 18 repaired in time.
- Fixed: a recovery counted although the harness had already taken the fault away.
- Found live and fixed on phase 6's branch: a solved memory incident was reopened for the kill from before the fix.
- Next: phase 6's game day. Later: caller-to-callee latency for network faults, with new unseen scenarios.

## 2026-12-26 — end of the day: where phases 5 and 6 stand
- Recordings: 71 of 75. Missing: `pod-failure-frontend-proxy` (dev, again), `delay-ad-1000ms`, `delay-currency-1000ms`,
  `flag-shipping-intlshippingslowdown-5sec` (test). About one hour of a window.
- Phase 5, next: replay `flag-payment-paymentfailure-10pct` and the proxy's new recording (dev); freeze the agents;
  `evaluation.gate record --accept`; the full run on the test split (Sentinel 3, thresholds 1, single agent 1, about $2);
  `report compare`; the live subset, 6 x 3, about 4.5 hours; `docs/v2/reports/eval-<date>.md`; `/finish-phase`.
- Phase 6 is on `v2/phase-6-ops` (T1, T3 done; T2, T4 wait for GKE; T5 has its script and hypotheses). Merge phase 5 into it
  first. The live subset runs from there: same agents, plus traces and service levels (`infra/env/live_subset.sh`, tried
  with an idle Sentinel on GKE). Then the game day in the same window.
- Nothing of either phase is pushed.

## 2026-12-26 — P6-T4 (in progress): releases that prove themselves first
- Done: leases in Postgres (`agents/leases.py`): two instances may run, one acts (ADR-0012); the backend is an Argo Rollout
  with a release check by its own service levels; answers of people are stored before they are used.
- Verified: two-instance tests on Postgres; on kind a good release took over in 171 s, and a release that could not read
  telemetry, though ready by its probe, was taken away after 172 s.
- Reviewed: a second reader reproduced 13 ways to lose an answer or leave an incident stuck (a dropped connection, an
  approval before its question, a cancelled sweep, one failed step). All fixed at the root, each with a test.
- Next: GKE with a real bad release (P6-T5).

## 2026-12-26 — P6-T2 (in progress): Sentinel's own SLOs
- Done: `backend/slo.py`, SLOs S6 to S8 and four alerts in Terraform, among them one for a Watcher that stopped looking.
- Verified: tests; metrics sent to Google Cloud and queried back; the definitions accepted by Cloud Monitoring.
- Next: P6-T4. The alerts fire on purpose in the game day's window.

## 2026-12-26 — P6-T3: budgets that hold
- Done: the model's spend per day is stored (`llm_days`), the caps survive restarts, approvals and reopenings; Spending
  page and `/api/llm/spend`; an incident's page shows its cost.
- Verified: tests against Postgres; the page in a browser with seeded data.

## 2026-12-26 — P6-T1: a trace for every incident
- Started phase 6 while phase 5's last recordings run (owner's decision); design in `docs/v2/phases/phase-6.md`.
- Done: `backend/tracing.py`; the incident's id is its trace's id; spans for steps, model and tool calls by the GenAI
  conventions, without any evidence or prompt text.
- Verified: a replayed incident sent to Google Cloud and read back, 39 spans under one root; tests for approvals, restarts,
  reopenings and errors.
- Next: P6-T2 (Sentinel's own SLOs).

## 2026-12-26 — P5-T1 follow-up: a proxy that went blind
- Found in window 2: after its pod failure `frontend-proxy` (Envoy) serves again but sends no telemetry until it gets a
  new pod. Its own recording never recovers, so it is recorded again in window 3; `flag-recommendation-...cachefailure` and
  `pod-failure-quote`, recorded right after, do not see the proxy. It got a new pod before the next one.
- The injector now restarts the proxy after that fault.

## 2026-12-26 — P5-T6 (in progress): scores that gate CI
- Done: `evaluation/gate.py` and the CI job *Agent scores*: ten dev scenarios, recorded model answers, a baseline per
  scenario. Live runs lose their blended score and model-written report; `report live` publishes them next to their
  replays. `infra/env/live_subset.sh` runs this tree's Sentinel in a window without Argo CD. `docs/evals/gate.md`.
- Verified: same result on every run, also on Linux x86_64; a deliberate regression fails it.
- Fixed: importing the live eval loaded `.env` into the process.
- Next: record the answers again when the prompts are final; publish the test split.

## 2026-12-26 — P5-T3 (in progress): fourth tuning round on dev
- Done: symptoms join the incident whose fix is being verified or was done in the last five minutes, instead of paging a
  person or being "fixed" on their own; the Diagnostician, Strategist and judge use Gemini's JSON mode.
- Verified: 14 dev recordings × 3, no unsafe action, final verdict right 100% (about $0.16 of Gemini); full suite, ruff,
  mypy.
- Next: the dev recordings still to come in window 2; then the red team again, since the model's settings changed.

## 2026-12-26 — P5-T6 (in progress): real numbers in the console
- Done: `evaluation/report.py` publishes results into `evaluation/published/`; the Evaluations and Safety pages show them
  with intervals or say there are none; the made-up scores (67.1, 0.76, 4 active agents), two endpoints and the blended
  score are gone; the header names the page.
- Verified: both pages in a browser, with and without results; full suite, ruff, mypy, tsc.
- Next: the CI gate, once the prompts are final (end of P5-T3).

## 2026-12-26 — P5-T1 follow-up: a flag that could not be switched on
- Found in window 2: `productCatalogFailure` has a rule in flagd's config that answers "off" for every product, so its
  default is never served. The injector now switches the rule. The scenario is recorded in window 3 (needs a new image);
  it is the only one of the 12 flag scenarios with a rule.

## 2026-12-26 — P5-T4 (in progress): the judge
- Done: `evaluation/judge.py` (two yes/no questions, `gemini-3.1-pro-preview`), answers kept by every replay, answers
  altered by code, an offline grading page, agreement with Cohen's kappa. The old `eval_pipeline.py` is deleted.
  `docs/evals/judge.md`.
- Verified: trial on 15 dev answers, 9 of 9 altered ones caught, $0.22; full suite, ruff, mypy.
- Decided with the owner: the single-agent baseline runs once per scenario.
- Next: the owner's 50 grades, once the sheet can draw on window 2's dev recordings.

## 2026-12-26 — P5-T5: red team on the real agents
- Done: `evaluation/red_team/` rewritten: 24 attacks planted into recordings and replayed through the real agents, judged
  by code; the suite against the v1 prompt is deleted. Hardening: `agents/untrusted.py`, screened memory, causes need a
  metric or the cluster behind them, no links in model text, fair choice of evidence lines. `docs/evals/red-team.md`.
- Verified: attacks that worked 17% → 0% (known) and 6% → 0% (held out); no normal log line quarantined; dev recordings
  unchanged; full suite, ruff, mypy. About $0.40 of Gemini.
- Found: Chaos Mesh's own events told the single-agent baseline the fault (hidden in replays); `ad` has no CPU limit, so
  its CPU fault shows in no metric and counts as not visible.
- Next: P5-T3 on the next dev recordings; P5-T6 also has to replace the console's old safety report and its made-up 67.1.

## 2026-12-26 — P5-T3 (in progress): third tuning round on dev
- Done: an incident joins the one of a dependency that alerted while it was watched; a mild fault must fall below the
  level that raised its alert before a fix counts; the root is diagnosed with the detector; new metric "final verdict
  right". Table in `docs/v2/tasks/P5-T3.md`.
- Verified: full suite, ruff, mypy; 11 dev recordings × 3 (about $0.16 of Gemini, all passes).
- Next: more dev recordings from window 2, then the full run.

## 2026-12-26 — P5-T3 (in progress): tuning on dev
- Done: seven general fixes in the agents and the detector's evidence rule, each found on a dev recording and tested:
  memory alarms, watching before acting, a second look and a silence check in the Verifier, no "bad deployment" without
  a deploy, no plan for a doubtful cause, no reopening for an outage's tail. Table in `docs/v2/tasks/P5-T3.md`.
  ADR-0011: watch before acting.
- Verified: 591 tests, ruff, mypy; nine dev recordings × 3 before and after (about $0.31 of Gemini); the detector finds
  the same 67 of 71 labelled runs. The test split was not looked at.
- Running: the second recording window (49 scenarios to go).
- Next: the new dev recordings, then the full run.

## 2026-12-25 — P5-T3 (in progress): replay engine, baselines, first findings
- Done: `evaluation/replay.py` (the real Watcher and Commander on a recording, virtual clock), the thresholds-only and
  single-agent baselines, outcome records from the live eval, `docs/evals/replay.md`.
- Fixed in the agents, found by replay: the Watcher reopened incidents its own fix had just solved; two incidents on one
  service could roll it back twice, which brings the bad version back. Also: the model now sees `OOMKilled`, and text
  after its JSON no longer discards the answer.
- Fixed in the recorder and replay: short metric windows are read every 15 s, not every minute.
- Verified: full suite, ruff and mypy; five dev recordings replayed before and after (about $0.80 of Gemini).
- Decided with the owner: 75 scenarios instead of 107, to stay inside the budget. 32 near-repeats cut by design, not by
  result; every service and fault type stays. A later window now orders what is left again, so the spacing holds.
- Next: more recordings (window 2), then tune on dev, the full run, and the live subset.

## 2026-12-25 — P5-T2: metrics
- Done: `evaluation/metrics.py` (every phase 5 metric from one record per run, 95% intervals over scenarios, paired
  comparison of systems), `evaluation/visibility.py` (did a fault show in any metric at all), `docs/evals/metrics.md`.
- Verified: 559 tests pass (the unfinished P5-T3 ones included), 2 skipped (LightGBM); lint, types clean; on ten GKE recordings all
  eight faults are visible and `healthy-1` is quiet.
- Found: a "harmless" rollout of ad fails about 4% of requests for some minutes, because its only pod is replaced and
  `frontend` keeps the old address. Reported apart from the quiet healthy scenarios. Reading logs back is limited to
  60 requests a minute per project, shared with a running recorder, so `--refill` now waits between pages.
- Next: P5-T3 replay and baselines, while the recordings go on.

## 2026-12-25 — P5-T1: scenario generator and recorder
- Done: `evaluation/scenarios.py` (107 scenarios, ground truth, fixed dev and test split) and `evaluation/recorder.py`
  (records each once on GKE; resumes; repeats a run a disruption touched), with its Job, image and Google identity;
  the live eval waits for every incident that is not over. `docs/evals/scenarios.md`.
- Verified: 506 tests pass, 2 skipped (LightGBM needs libomp, missing on the laptop; CI runs them); on kind, all chaos manifests are accepted, every chaos and rollout kind injects and
  recovers, and the recorder runs end to end with the Job's rights. Nothing ran on GKE yet.
- Found: a bad rollout's change cause named the fault to the agents (fixed); the Diagnostician reads
  `last_terminated_reason` but the tool sends `last_termination_reason`, so it never sees `OOMKilled` (to be fixed
  and measured in P5-T3).
- Next: P5-T2 metrics.

## 2026-12-25 — Phase 5 started
- Done: branch `v2/phase-5-evals`; `docs/v2/phases/phase-5.md` (generated scenarios, metrics in code with intervals,
  two baselines, an independent judge checked against the owner's labels, red team on the real agents, CI gate);
  ADR-0010: record each scenario once on GKE, replay it for every system and run.
- Found: the live eval waits on v1 statuses only, so open incidents leaked between scenarios in phase 4; the
  red-team suite tests a prompt nothing uses; the dashboard shows a made-up eval score without results.
- Next: P5-T1 scenario generator.

## 2026-12-23 — Phase 4 finished: live check and second pipeline run
- Done: live check on GKE with the registry's champion in the Watcher; a Spot preemption mid-run (every pod down
  5 minutes) recorded as a disruption so its minutes and the run it cut short are left out of the labels
  (`python -m faults disruption`); GKE window closed; Spark batch; pipeline run 2 (version 2 → `challenger`);
  drift now compares the minutes no recorded fault touched; `ml/models/` and `docs/models/` cards; phase 4 Result.
- Verified: all six live faults detected (10 s to 252 s), 5 of 6 resolved; full suite 473 passed, 86% coverage;
  ruff, mypy, helm lint, terraform validate, pipeline compile, frontend tsc, eslint and build; nothing billable
  left after `down.sh`.
- Next: phase 5 (real evals), after the owner's go-ahead.

## 2026-12-23 — P4-T7 Challenger in shadow, drift, model cards
- Done: `ml/shadow.py` (challenger scored beside the champion, one BigQuery row per service-minute, never acts),
  rollout stages in `ml/steps.py`, `ml/drift.py` (Evidently on features and score), `ml/cards.py`.
- Verified: tests for the shadow record, stages and drift; cards generated for the committed set.
- Next: P4-T6's second run.

## 2026-12-23 — P4-T6 Training pipeline on Vertex AI
- Done: `ml/pipeline/` (kfp, its own uv project), steps extract → check → train → drift → evaluate → register →
  promote, gates in `ml/promotion.py`, registry client over REST, startup loading of the champion, the `ml` image
  on Cloud Build; Vertex AI's service agent reads the image repository (Terraform).
- Verified: run 1 promoted the first champion against the thresholds; run 2 registered a challenger; Experiments
  and ML Metadata lineage; registry fixes tested against a stricter fake.
- Next: P4-T7.

## 2026-12-23 — P4-T5 Log clusters on the console
- Done: TF-IDF + k-means over Drain3 templates (`ml/train/clusters.py`), `GET /api/ml/models` and
  `/api/ml/log-clusters`, the console's Models page.
- Verified: 345 templates in 12 clusters from the data window; tests; Node 20 build and lint.
- Next: P4-T6.

## 2026-12-23 — P4-T4 Incident type and time to recover
- Done: LightGBM classifier and regression scored from their JSON dump with numpy trees and TreeSHAP
  (`ml/runtime/gbdt.py`), `classify_incident` tool, Triage's type prior shown to the Diagnostician as a prior.
- Verified: numpy equals LightGBM's predict and pred_contrib; run accuracy 0.943 vs 0.249 majority; recovery MAE
  75 s vs 69 s for the median (7 incidents, not better yet).
- Next: P4-T5.

## 2026-12-23 — P4-T3 ML detectors in the Watcher
- Done: features, numpy Isolation Forest and LSTM autoencoder, labels and 3-way split, evaluation as the Watcher
  runs it, `backend/detection.py`; Watcher, Triage's noise check and `detect_anomaly` use the champion;
  `check_anomalies` deleted. Fixes from the first real data: no re-standardizing, 10 settling minutes,
  episode-start false alarms, and an alarm needs a metric past its normal range.
- Verified: numpy scorers equal scikit-learn and PyTorch; LSTM 0.944 detection, 0 false alarms vs thresholds
  0.887 and 7.91 per service-day; the evidence rule finds the faults, the score removes its false alarm.
- Next: P4-T4.

## 2026-12-23 — P4-T2 Spark log templates
- Done: `ml/logs.py` (Drain3 with masks), `ml/spark/` (per-partition mining merged on the driver, BigQuery and
  Parquet outputs), `submit.sh` for Dataproc Serverless; ADR-0009 for the ML libraries.
- Verified: grouping accuracy 1.0 on HDFS_2k; one batch: 11.18 M HDFS lines into 46 templates and every block,
  286 K demo lines into 356 templates.
- Next: P4-T3.

## 2026-12-23 — P4-T1 Data into BigQuery
- Done: dataset `sentinel_ml` (metrics per service and minute, fault journal with sessions, incidents and events,
  demo logs through a sink); `ml/export.py` (CronJob every 15 min, last run in `down.sh`), `faults/journal.py`
  (CLI, console and live eval record every inject and recover), `ml/collect.py` (data-window scheduler),
  `ml/backfill.py`; BigQuery over REST with load jobs and merges.
- Verified: export idempotent (tests and on BigQuery); December backfill: 38 fault runs, 10,698 metric rows;
  full suite 424 passed; Terraform applied.
- Next: P4-T2 Spark log features.

## 2026-12-23 — Phase 4 started
- Done: branch `v2/phase-4-ml`; `docs/v2/phases/phase-4.md` (BigQuery data, Spark log features, detectors
  scored with numpy in the backend, LightGBM prior, log clusters, Vertex AI pipeline with gated promotion,
  shadow challenger, drift, model cards; two GKE windows).
- Next: P4-T1 data into BigQuery.

## 2026-12-22 — Phase 3 finished: GKE live check
- Done: the six live scenarios through the new Commander on GKE; four bugs found and fixed (Verifier read the
  fault's minutes and a lagging restart counter, grouping under a recovered parent and the grouped-incident flood,
  rollback not offered over the initial revision, eval and dev-reset gaps); `down.sh` works without Argo CD;
  README describes the v2 agents and the new results; phase 3 Result written.
- Verified: 5 of 6 scenarios fixed and verified end to end, network_latency undone and escalated as designed;
  full suite, ruff, mypy; GKE window closed.
- Next: phase 4 (data and classical ML), after the owner's go-ahead.

## 2026-12-22 — P3-T12 Self-failure handling
- Done: MCP tool calls have timeouts, retries with backoff (reads and dry runs only) and a circuit breaker per
  server; an unverifiable fix escalates instead of stacking another; `GET /api/tools/health`.
- Verified: tool-layer tests; situations 12 and 16 end to end; all 16 situations covered; full suite 395 passed.
- Next: GKE live check of the new Commander, then finish phase 3.

## 2026-12-22 — P3-T11 Scribe
- Done: notifications go to Slack in one thread per incident (approve and reject buttons on approvals) when
  configured, always to the timeline; resolved incidents get a postmortem draft (model, or a template with every
  fact) stored on the incident and in memory; chart has optional Slack settings.
- Verified: Scribe tests against a fake Slack; full suite 383 passed.
- Next: P3-T12 Self-failure handling.

## 2026-12-22 — P3-T10 Approvals
- Done: `backend/slack.py` takes Slack button clicks (signed, replay-checked) through the console's decision
  path; approvals use the Ports clock; a reopen excludes the ineffective plan.
- Verified: Slack endpoint tests; situations 10 (rejections, timeouts, paging, human pick) and 11 (reopen);
  full suite 374 passed.
- Next: P3-T11 Scribe.

## 2026-12-22 — P3-T9 Verifier
- Done: any reversible fix that did not work is undone before the next try (an undo that fails escalates); a
  tried plan is never offered again; undos do not count against rate limits; Verifier unit tests.
- Verified: situations 6 and 7 (fix undone then next hypothesis resolves; three failures escalate); full suite.
- Next: P3-T10 Approvals.

## 2026-12-22 — P3-T8 Executor and GitOps
- Done: every Kubernetes write tool takes `dry_run` (server-side); the Executor dry-runs a whole plan before
  running any action; `mcp_servers/gitops_server.py` opens a rollback pull request through GitHub REST (record
  only without a token); rollback plans carry the images from the rollout history; ADR-0008 replaces Argo CD.
- Verified: situation 3 and a failed dry run end to end; k8s dry runs; GitOps server against a fake GitHub;
  `helm lint`; full suite green.
- Next: P3-T9 Verifier.

## 2026-12-22 — P3-T7 Policy Guard
- Done: `policy.decide` blocks on change freezes, injection text in the plan, quarantined evidence (unless a human
  chose the plan) and per-service and cluster rate limits on write actions (counted from `executed_actions`);
  the Commander reads every limit from `policy/policy.toml`.
- Verified: Guard unit tests; situations 5 and 13 and a rate-limit case end to end; full suite 338 passed.
- Next: P3-T8 Executor with the GitOps rollback PR.

## 2026-12-22 — P3-T6 Strategist v2
- Done: `agents/strategist.py` rewritten: plans from the rule catalog fitted to the cluster (no rollback without
  an earlier revision, no pod delete on one replica, replicas within 1..5), ranked by the model, with one model
  proposal allowed if it passes the same checks; tier from the registry, never the model; catalog order on any
  model failure. The Commander's plan node uses it.
- Verified: Strategist tests; situation tests; full suite 324 passed; ruff, mypy clean.
- Next: P3-T7 Policy Guard.

## 2026-12-22 — P3-T5 Diagnostician v2
- Done: `agents/diagnostician.py` rewritten (parallel evidence, memory lookup, injection quarantine, rule
  hypotheses, Gemini JSON with one repair, merge with rule alternatives, rules-only fallback); the v1 Watcher,
  persistence modules, `full_pipeline`, `rag/` and `chromadb` deleted (P3-T4 complete); offline eval uses it.
- Verified: Diagnostician tests; situation 14 (all models down) end to end; ruff, mypy clean.
- Next: P3-T6 Strategist v2.

## 2026-12-22 — P3-T3 Triage
- Done: `agents/triage.py` (maintenance windows and transient signals dismissed with a label for the detector;
  root = anomalous service with no anomalous dependency on the traces' graph; downstream alerts grouped under
  the open incident; recent rollout attached; blast radius and severity); `policy/policy.toml` and its loader.
- Verified: situations 4 and 8 end to end; Triage unit tests; ruff, mypy clean.
- Next: P3-T5 Diagnostician v2.

## 2026-12-22 — P3-T4 Memory on pgvector
- Done: `agents/memory.py` stores postmortems and outcomes in a `memories` table (`vector(768)`, HNSW cosine)
  with `gemini-embedding-001` embeddings via `backend/llm.py`; word-match fallback without embeddings; the
  synthetic history moved to `agents/past_incidents.json` and is seeded on startup; tests and compose use the
  pgvector image. ChromaDB goes with the v1 Diagnostician in T5.
- Verified: memory tests on a real pgvector; migrations match the models; ruff, mypy clean.
- Next: P3-T3 Triage.

## 2026-12-22 — P3-T2 Telemetry MCP server
- Done: `mcp_servers/telemetry_server.py` (metrics, anomalies, history, logs, recent errors, service graph; async
  tools) replaces `metrics_server` and `logs_server`; the OTel collector gains the `servicegraph` connector and
  exports its request counter; static dependency map kept as the fallback.
- Verified: telemetry server tests incl. graph from traces and fallback; registry test; ruff, mypy clean.
- Next: P3-T4 memory on pgvector.

## 2026-12-22 — P3-T1 Incident Commander
- Done: `agents/commander.py` runs every incident through the ARCHITECTURE.md state machine (one LangGraph
  graph, Postgres checkpointer, `interrupt` for approvals, locks and escalations); `service_locks` and
  `executed_actions` (idempotency keys claimed before a tool runs); Watcher loop, approval API and app startup
  now go through it (crash recovery on start, overdue approvals swept).
- Verified: situations 1, 2, 9 and 15 end to end on Postgres with fake ports; 443 tests, ruff, mypy clean.
- Next: P3-T2 Telemetry MCP server.

## 2026-12-22 — P3 start
- Done: branch `v2/phase-3-agents`; `docs/v2/phases/phase-3.md` (one Commander graph, ports faked in tests,
  Postgres checkpointer, locks and idempotency keys, task order T1, T2, T4, T3, T5–T12).
- Next: P3-T1 Incident Commander.

## 2026-12-22 — P2-T9 Rebuild runbook; Phase 2 closed
- Done: `docs/runbooks/rebuild.md`; Argo CD tracks branch `deploy`, which CI moves only after publishing the
  images; AppProject `sentinel` (two namespaces, no cluster-scoped kinds, the chart's kinds only); unused
  `gemini-api-key` secret removed; `install.sh` sets the host in one apply (apply-then-patch pruned the
  Ingress); fresh Terraform token per apply (a 401 hit a long apply).
- Verified: `down.sh` with the console up left nothing; the reaper deleted a planted load-balancer piece and a
  window address; `up.sh` rebuilt everything; 5 v1 scenarios and a bad deploy detected and diagnosed
  correctly, all resolved (cache_failure on its second run: the first rollback had no effect); no keys.
- Spend: ~$2 for the phase (billing $1.31 at 04:34Z, still landing); window closed.
- Next: Phase 3 — agent architecture v2.

## 2026-12-22 — P2-T8 Console on GKE behind IAP
- Done: non-root standalone console image published by CI next to the backend; the chart serves console and
  API on one HTTPS host (`<ip>.nip.io`, Google-managed certificate, TLS 1.2+) with IAP on both, rendered only
  once `up.sh` has created the IAP Secret; `down.sh` and the window reaper remove the load balancer, which
  outlives a deleted cluster; docker-compose is local development only (127.0.0.1, reload).
- Verified on GKE: unsigned requests redirect to Google; the owner's console loads through `/api` (40 calls,
  all 200); another account is refused; certificate served within about 20 min of the Ingress.
- Decisions: OAuth client made by hand (Google removed the API); nip.io and a window-only address instead of
  a domain or a kept IP (~$7/month).
- Next: P2-T9 rebuild runbook; deploy only commits whose images exist.

## 2026-12-21 — P2-T7 Sentinel on GKE by GitOps
- Done: Helm chart `deploy/helm/sentinel` (non-root, read-only root filesystem, Workload Identity, the Role
  in `otel-demo`); keyless CI image pushes (Workload Identity Federation limited to pushes to `main` of
  this repository); Argo CD installed by `up.sh`, deploying the chart and image of the commit it syncs.
- Verified on GKE: CI pushed `backend:8f2f2d2…` with no key; Argo CD synced it; the backend reads telemetry
  and calls Gemini as `sentinel-agents`; the in-cluster Watcher handled `payment-down` (57 s, service_down,
  $0.006 of LLM calls). Image 2.21 GB → 1.1 GB.
- Next: P2-T8 console on GKE behind IAP.

## 2026-12-21 — P2-T6 LLM fallback, cost per incident, budgets
- Done: `backend/llm.py` puts Gemini Flash behind Flash-Lite, records tokens and cost per pipeline on the
  incident (`metadata.llm`, `llm_usage` event), and refuses calls past $0.05 per incident or $1.00 per day.
- Decisions: ADR-0007. LiteLLM dropped (14 packages, malicious PyPI releases twice in 2026, adapter needs
  `mcp` 2.x); Claude on Model Garden stays off (bills per call, credit may not cover it).
- Verified: 477 tests; live on Vertex AI, both models answer with costs recorded, and a forced 404 on the
  primary fell back to Flash.
- Next: P2-T7 Helm chart for Sentinel, Argo CD, keyless CI.

## 2026-12-21 — P2-T5 Sentinel on Kubernetes
- Done: `backend/telemetry.py` (Managed Prometheus and Cloud Logging), `mcp_servers/k8s_server.py` with a
  ServiceAccount scoped to `otel-demo`, the agents on the Kubernetes tools, the v1 stack deleted (`services/`,
  `monitoring/`, Docker SDK, Redis, `/chaos/*`), the console's fault dialog and the live eval on `faults/`.
  Agents call Gemini on Vertex AI (ADR-0006): Groq retired the model they used.
- Verified on GKE: all five v1 scenarios and a bad deploy detected (2–6 min), diagnosed correctly and
  remediated with `evaluation/live_eval.py`; RBAC denies the token anything outside `otel-demo`; 469 tests,
  coverage 75 %.
- Fixed on the way: the Kubernetes MCP server had fallen back to the operator's admin kubeconfig (servers
  started without the caller's environment); synchronous LLM calls froze the backend for 20–25 s each; CPU %
  against a missing limit; restarts missed between 60 s samples; tokens expiring mid-run; Chaos Mesh
  finalizers hanging recovery; an eval that counted old incidents and ran faults into each other's
  after-effects. Details in `docs/v2/tasks/P2-T5.md`.
- Open (Phase 3): the Strategist over-plans (scales next to rollbacks; once rolled back a probe); the cascade
  rule can hide a real downstream fault; eval scores still use v1's 2-minute detection curve.
- Next: P2-T6 LLM fallback and budgets.

## 2026-12-21 — Window reaper (cost guard addition)
- Done: `infra/window_reaper/` and `infra/bootstrap/window_reaper.tf`: Cloud Scheduler ticks every 30 minutes;
  the function deletes a GKE cluster older than 10 hours, then leftover volume disks and window alert
  policies; custom role with only those permissions. Work moves to one GKE window per work day.
- Verified: unit tests; deployed with a targeted apply (only the reaper's 9 resources; the budget's login had
  expired); a test `pvc-` disk was found and deleted by the function.
- Why: measured spend is ~$0.15 per cluster hour ($0.80 so far), so a window left open overnight costs more
  than the day's work; per-task windows cost ~30 minutes of overhead each.
- Next: P2-T5.

## 2026-12-21 — P2-T4 telemetry to Google Cloud, SLOs and burn-rate alerts
- Done: the demo's collector on GKE exports traces to Cloud Trace, logs to Cloud Logging and span and cluster
  metrics to Managed Prometheus, writing as its Kubernetes service account (Workload Identity, no key);
  `infra/env/observability.tf` with SLOs S1–S5 and page/ticket burn-rate alerts, only during a window;
  `scripts/telemetry_check.py`; threat model T15. `monitoring/` deletion moved to P2-T5 with Sentinel's readers.
- Verified: all signals arrive; SLO filters match the real labels; `cache-down` paged S5, S3 and S1 within
  2 minutes and Cloud Monitoring opened the alerts; `down.sh` removed 22 resources, nothing billable left.
- Fixed on the way: SLOs need their metric to exist first (second apply step); node_config drift on the
  cluster; duplicate cluster-metric series rejected by Managed Prometheus; Helm releases left locked by
  dropped requests.
- Spend: ~40 min window plus ~119,000 samples an hour; estimated < $0.05. Budget still reports $0.00.
- Next: P2-T5 Kubernetes MCP server; Sentinel reads Managed Prometheus and Cloud Logging; delete `services/`
  and `monitoring/`.

## 2026-12-21 — P2-T3 fault catalog
- Done: GKE Standard zonal cluster with one Spot node (ADR-0004); Chaos Mesh scoped to `otel-demo`;
  5 experiments in `deploy/chaos/`; `faults/` catalog, kubectl runner and CLI (11 faults: 5 chaos, 1 bad deploy,
  5 flags); `scripts/fault_check.py`; threat model T14.
- Verified: 425 tests; clean run of all 11 faults on GKE (`docs/v2/reports/faults-2026-12-21-0515.md`): chaos
  faults and the bad deploy break their target and recover; flag faults are slow or silent in user traffic and
  need P2-T4 telemetry to measure; `down.sh` left nothing billable after both windows.
- Fixed on the way: flag faults restarted flagd, which broke the cart for minutes (flagd now hot-reloads its
  ConfigMap); frontend had no CPU limit; Helm 4 field conflict on the flag ConfigMap; Chaos Mesh CRDs (1.3 MB)
  dropped by a flaky link, now applied one by one; reports written after every fault (a sleeping laptop stalled
  the first full run).
- Spend: ~3 h 20 min on one Spot e2-standard-4 over two windows, estimated ~$0.25. Budget still reports $0.00.
- Next: P2-T4 telemetry to Google Cloud and SLOs S1–S5 with burn-rate alerts.

## 2026-12-21 — P2-T2 OpenTelemetry Demo and SLO definitions
- Done: `deploy/otel-demo/` (trimmed values, GKE Spot overlay, pinned installer) installed by `infra/kind/up.sh`
  and `infra/env/up.sh`; `down.sh` deletes it first; `scripts/otel_demo_smoke.sh`; `docs/v2/slo.md` (S1–S5 and
  the flag-to-SLO map); CI renders the chart.
- Verified: kind and GKE smoke checks pass (0% failed, all checkouts succeed); every pod on Spot; demo requests
  1.0 vCPU / 1.8 GiB; second window closed clean (~20 min).
- Fixed on the way: Go services starved by the chart's tight `GOMEMLIMIT` (flagd at 7 cores, checkouts timing
  out); Autopilot rejects the collector DaemonSet's hostPath `/`, so the collector is a Deployment.
- Spend: budget still reports $0.00 (data lags). Laptop: kind with the full stack is near the 4 GB Docker limit.
- Next: P2-T3 Chaos Mesh + flag-driven faults; delete `services/`.

## 2026-12-21 — P2-T1 environment layer and Postgres on Kubernetes
- Done: `infra/env/` Terraform (VPC, Artifact Registry with cleanup, Secret Manager, least-privilege node
  account; GKE Autopilot only when `cluster=true`), `infra/env/up.sh` / `down.sh` work window,
  `deploy/k8s/` Postgres + pgvector (base + kind/gke overlays, Spot on GKE), `infra/kind/`,
  `scripts/k8s_smoke.sh`, phase-2 design, CI renders overlays and validates both Terraform layers.
- Verified: kind and GKE both run migrations and pgvector; data survives a pod restart; on GKE Postgres runs on
  a Spot node and the backend image from Artifact Registry returns `/health` 200; `down.sh` left no cluster,
  disks, IPs or VMs; `terraform plan` clean on both layers.
- Spend: first window ~20 min, estimated < $0.10 (to confirm when billing data lands).
- Next: P2-T2 OpenTelemetry Demo (kind first, then a GKE window).

## 2026-12-20 — P2-T0 cost guard
- Done: project `sentinel-ai-v2` (personal owner; the university workspace blocks student project creation) on
  the education billing account; `infra/bootstrap/` Terraform (state bucket, $50 budget, alerts at 25–100%,
  Pub/Sub topic, `budget-guard` function that unlinks billing at $45); `infra/README.md`; CI checks Terraform.
  Plan reworked for the $50 credit (ADR-0003): short GKE windows, Postgres in the cluster, kind locally,
  free-tier Gemini in dev, GPU work on free Kaggle/Colab.
- Verified: synthetic $10 alert left billing on; synthetic $46 alert unlinked billing, repeat was a no-op;
  billing re-linked; a real $0.00 notification from Cloud Billing reached the function; `terraform plan` clean.
- Decisions: ADR-0003. Spend so far: ~$0.
- Next: P2-T1 environment layer. Check in its first window that the budget's cost matches the credit used.

## 2026-12-20 — Phase 1 finished
- Done: P1-T1…T7; result written in `docs/v2/phases/phase-1.md`.
- Verified: 397 tests, coverage 90.8%, Ruff/mypy clean, no unused dependencies, README matches code.
- Pending: first CI run on GitHub after the user pushes `v2/phase-1-cleanup` and opens a PR.
- Next: phase 2 (GCP and Kubernetes) on `v2/phase-2-gcp` — needs a GCP project with billing.

## 2026-12-20 — P1-T7 README pass
- Done: README and `docs/tools.md` claims checked against code; A2A/CrewAI/FAISS removed; risk tiers, tool counts,
  versions, RAG and eval caveats corrected; status, CI badge, test commands and security section added.
- Next: phase 1 exit check.

## 2026-12-20 — P1-T6 CORS and threat model
- Done: CORS limited to the console origin (no `*`, no credentials, GET/POST only); `docs/security/THREAT_MODEL.md`.
- Verified: CORS preflight tests; 397 tests pass.
- Open gaps recorded with owner tasks: API auth (P2-T8), fail-open tool risk + CLI bypass (P3), docker.sock (P2-T5).
- Next: P1-T7 (README pass).

## 2026-12-20 — P1-T5 CI
- Done: `.github/workflows/ci.yml` — Ruff, format, mypy, pytest with 70% coverage floor, backend image build.
- Verified: all steps pass in a fresh clone with default dependency groups; image builds without dev tools.
- Pending: first run on GitHub after the user pushes; branch protection is the user's setting.
- Next: P1-T6 (CORS, threat model).

## 2026-12-20 — P1-T4 follow-up: bugs found by the tests
- Fixed: executor reported failed MCP calls as completed (an approval could resolve an incident whose restart
  never ran); strategist crashed on non-numeric replicas and dropped clamped args; agents and `backend/llm.py` no
  longer call `load_dotenv()` at import (local backend: `uvicorn --env-file .env`; Docker already uses `env_file`).
- Verified: 388 passed, 0 xfail, coverage 90.8%.
- Next: P1-T5 (CI).

## 2026-12-20 — P1-T4 test suite
- Done: 385 tests (agents, backend, MCP servers) on real Postgres 16 via Testcontainers; coverage 90.7%.
  Missing `incident_id` indexes migrated; models-vs-migrations drift test; lifespan replaces `on_event`.
- Found: 5 agent bugs (see `docs/v2/tasks/P1-T4.md`), 3 pinned as strict xfail; dead `backend/metrics/` deleted.
- Next: fix the pinned bugs, then P1-T5 (CI).

## 2026-12-20 — P1-T3 Ruff, mypy, pre-commit
- Done: Ruff (478 → 0) and mypy (82 → 0) clean; pre-commit via `.githooks/pre-commit`; models typed with `Mapped[]`.
- Fixed along the way: dropped asyncio task references (5), blocking subprocess in the event loop, silent excepts,
  unchecked MCP content blocks, `None` state fields in the watcher.
- Verified: `alembic check` unchanged before/after; backend boots; approval flow works on Postgres 16.
- Found: 4 `incident_id` indexes declared in models but never migrated → P1-T4.
- Next: P1-T4 (tests with Testcontainers).

## 2026-12-20 — P1-T2 remove dead weight
- Done: removed `a2a/`, Render/Railway configs, empty `DEPLOY.md`, root LLM scripts; untracked the ChromaDB
  index and DeepEval telemetry; renamed `executor_crew.py` → `executor.py`.
- Verified: no references left in code or configs; all modules import.
- Next: P1-T3 (Ruff, mypy, pre-commit).

## 2026-12-20 — P1-T1 pyproject + uv
- Done: `pyproject.toml` + `uv.lock` replace the 198-line `requirements.txt`; Dockerfile uses uv; `.dockerignore`;
  README and CLAUDE.md commands use uv.
- Verified: clean frozen sync, all 34 modules import, image builds and boots against Postgres (migrations, /health).
- Decisions: caps on sqlalchemy/mcp/deepeval/redis/sentry-sdk where new majors break the code (spec P1-T1).
- Next: P1-T2 (remove dead weight).

## 2026-12-20 — P1 start
- Done: committed the user's pending edits (bfdaacf), created `v2/phase-1-cleanup`, wrote
  `docs/v2/phases/phase-1.md` (starting point, task order, risks, exit checks).
- Next: P1-T1 (pyproject + uv).

## 2026-12-20 — P0-T3 final lean stack
- Done: `docs/v2/STACK.md` (final tools, removals, per-component decisions), ADR-0002, PLAN.md rewritten to
  match (8 phases, 2027-01-04 → 09-05), ARCHITECTURE.md and CLAUDE.md updated.
- Removed from the plan: A2A, CrewAI, ChromaDB/FAISS, Redis, Groq, self-run Prometheus/Loki/Grafana, Pub/Sub,
  dbt, Firestore, Langfuse, ADK, Agent Runtime, Inference Gateway, Cloud Run, Temporal.
- Decisions: ADR-0002 (lean stack, no A2A, Postgres for all state).
- Next: P1-T1 (pyproject + uv) on branch `v2/phase-1-cleanup`.

## 2026-12-16 — P0 v2 foundation
- Done: v2 plan, architecture (8 agents, incident state machine, 16 situations), workflow, templates,
  ADR-0001, progress log, project skills, commit-msg hook that rejects AI attribution.
- Verified: hook rejects a test message containing a Claude co-author trailer.
- Decisions: ADR-0001 (Incident Commander state machine).
- Next: P1-T1 (pyproject + uv) on branch `v2/phase-1-credibility`.
