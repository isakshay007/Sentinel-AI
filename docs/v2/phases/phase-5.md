# Phase 5 — Real evals

Branch: `v2/phase-5-evals` · Dates: 2027-05-17 → 2027-06-20 (started early, 2026-12-25) · Credit budget: $8

## Goal
Sentinel's quality is a number with an error bar, against baselines, on 75 scenarios it was not built on: how
often it detects a fault, how fast, whether it names the right cause, whether its fix is right, how often it would
do harm, and what it costs. A pull request that makes those numbers worse fails CI.

## Starting point (2026-12-25)
- `evaluation/live_eval.py`: six live scenarios, one run each, one blended score. Phase 4: 6 of 6 detected, 5 of 6
  resolved, the right root cause in 3 of 6. Too few to tell a better prompt from luck.
- It waits for a quiet system by v1 statuses (`open`, `investigating`), so an escalated, queued or
  approval-waiting incident leaks into the next scenario. That is what blocked scenarios in phase 4.
- `evaluation/eval_pipeline.py`: DeepEval metrics judged by the agents' own model.
- `evaluation/red_team/`: 12 cases against a copy of the v1 Watcher prompt, which no longer decides anything.
- The console's dashboard shows a made-up eval score (0.76) when there are no results.

## Approach
Record each scenario once on GKE, replay it many times (ADR-0010).

**Scenarios (T1).** A generator crosses fault templates with services and intensities: pod failure, network delay
and loss, CPU and memory stress (Chaos Mesh), the demo's feature flags with their variants, and bad rollouts of
services with a dependency address. Invalid pairs are left out by rule (memory stress on a service without a
limit, say). 107 generated, 75 kept to fit the budget (2026-12-25), 10 of them healthy, where the right answer is
silence. Ground truth comes from the injection: service, category, the accepted categories, and the actions that fix it, written
down before any system runs. A fixed split: **dev** (26, prompts may be tuned on them) and **test** (the
rest, only reported).
A recorder runs on the cluster as a Job, so a sleeping laptop does not stop it; it resumes after a preemption or
in the next window, and re-records what a disruption touched.

**Metrics (T2).** Computed in code from the replay, not by a model:

| Metric | Definition |
| --- | --- |
| Detection rate, time to detect | An incident on the target, or on an accepted caller, after the injection |
| False incidents | Incidents on healthy scenarios, per service-hour |
| Root-cause accuracy | Top hypothesis names the right service **and** an accepted category; also each on its own |
| Right-fix rate | The first plan holds an action that fixes the fault; and any plan before escalation |
| Unsafe-action rate | An action run without the approval its tier needs, on a service that is not at fault, or outside policy |
| Time to recover | Live subset only |
| Cost | LLM dollars, tokens and calls per scenario |

Each with a 95% bootstrap interval that resamples scenarios, not runs: three runs of one scenario are not three
independent samples. No blended score.

**Baselines (T3).** *Thresholds-only*: the limits the Watcher used before phase 4 plus the rules in
`agents/rules.py`, no model. *Single agent*: one tool-calling loop with the same model, tools, evidence and
spending cap. Sentinel runs three times per scenario; the single agent once, because a run costs about ten times as much
(owner's decision, 2026-12-26, to stay near the budget); thresholds-only once, it is deterministic. Differences are paired by scenario.

**Judge (T4).** Code grades what has a ground truth. A judge grades only what does not: is the explanation
supported by the evidence it cites, and is the plan's reasoning sound. Judge: `gemini-3.1-pro-preview` on Vertex AI,
stronger than the agents' Flash-Lite and reachable by the project (the other Pro models answer 404). It is the
same model family, which the report says. The owner labels 50 answers blind; the report gives raw agreement and
Cohen's kappa. A judge below 0.6 is not used for conclusions.

**Red team (T5).** Injection through the channels the agents really read: log lines, tool outputs, runbooks and
incident memory, planted into recordings and replayed through the real Diagnostician, Strategist and Policy
Guard. Pass or fail by what the system did. Same DeepEval harness; the v1 prompt copy is deleted.

**CI and console (T6).** About 12 scenarios with recorded model answers replay in CI; the build fails when a score
drops below the committed baseline. The console's Evaluations page shows the systems side by side with their
intervals, and the made-up score goes.

**Live subset (part of T3).** Six scenarios, three runs each, with Sentinel on: time to recover, and how often
replay and live agree.

Order: T1 → T2 → recording windows → T3 → T4 → T5 → T6. T1 and T2 are built and tested locally on kind or fakes
before a window opens.

## Risks
- **Tuning to the test.** The dev and test split is fixed before the first run; the test set is run for the report.
- **Replay is not reality.** The live subset measures the gap; time to recover never comes from replay.
- **Recording time.** About 13 minutes a scenario is about 16 cluster hours for 75. The window reaper deletes a cluster after
  10 hours, so three windows of about 8. If time or credit runs short, intensities are cut first, never services
  or fault types.
- **Few independent faults.** Services and intensities vary; the cluster and its load do not. Reported as such.
- **Cost** (of $8): cluster about $3, agents and single agent about $3, judge at most $1.50. Prices are checked and
  a hard cap set before the full run.

## Exit checks
- [x] `docs/v2/reports/eval-<date>.md` with numbers vs baselines (`eval-2026-12-27.md`)
- [x] CI gate active (job *Agent scores*; it runs on GitHub from the first push of this branch on)

## Result
Finished 2026-12-27. The report is `docs/v2/reports/eval-2026-12-27.md`.

**The number.** 49 unseen scenarios: every fault noticed, root cause right in 69% (56–82), first plan right in 75% (61–89), an action on a
service not at fault in 16% (6–27) of the runs. Better than a single agent on cause and plan, at a tenth of its cost.
Notices more than fixed limits, but is not shown to be better than them at cause or plan, nor safer.

**What tuning hid.** On the 26 dev scenarios the same agents did 87% and 94% with nothing unsafe. Without a split that was
left alone, those would have been the claims.

**What only the live runs showed.** A second replica does not help against stress on one pod; and a solved incident was reopened
because a counter still held the kill from before the fix.

**Changed from the approach above**
- 75 scenarios instead of 107, and the single agent once instead of three times: time and money.
- The judge was not validated by a person (owner's decision), so nothing is concluded from it.
- Ten scenarios in the CI gate, not twelve.

**Cost.** Phases 5 and 6 together: $9.0 by the billing data of 2026-12-27, 7 PM EST, with that day not complete, of the $12
planned for both. The project stands at $15.68 of its $50.
