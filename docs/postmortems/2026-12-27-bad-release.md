# A bad release of Sentinel (game day, G3)

2026-12-27, 7:53 PM EST, GKE, caused on purpose (`scripts/game_day.py g3`). Timeline: `data/game_day/g3.jsonl` (not in git).

**In short.** A release that starts and passes its readiness probe, but cannot read telemetry, was turned down by the canary
check after 3 minutes without anybody doing anything. The old release kept acting and repaired an outage of `payment` in the
meantime.

## What was expected
The old release keeps acting. The check turns the new one down after about three minutes. An incident during the trial is
handled as usual.

## What happened
| After | |
| --- | --- |
| 0 s | the release goes out, with the wrong project id |
| 1 s | `payment` goes down |
| 36 s | the old release opens the incident; its diagnosis and plan are there 17 s later |
| 53 s | the plan is approved, the restart runs |
| 109 s | the check on the new release starts |
| 183 s | turned down: "its Watcher is blind: only 0 of 5 polls could read telemetry" |
| 252 s | `payment` is verified well again, by the same pod as before |

As expected in every point. None of the script's requests to the API, one every two seconds, failed.

## What it means
- Readiness is not fitness: Kubernetes alone would have replaced the good release with a blind one.
- The new instance never had the Watcher's lease, so its blindness cost nothing.

## Not shown
Argo CD's part. The release went out with Helm, since Argo CD deploys only what is on `main`. With Argo CD the application
shows *Degraded* until the commit is reverted.

## To do
- [ ] Repeat with a commit on `main`, once this branch is merged (P6-T4's last check)
