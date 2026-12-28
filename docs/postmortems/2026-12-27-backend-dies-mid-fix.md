# The backend dies in the middle of a fix (game day, G2)

2026-12-27, 8:26 PM EST, GKE, caused on purpose (`scripts/game_day.py g2`), second attempt.

**In short.** The backend's only pod was deleted without grace one second after an approved rollback had begun. The next pod
answered after 6.5 seconds, took the incident over and finished it. The rollback ran once.

## What was expected
The next pod takes the lease within a minute and finishes the incident; no action runs twice; the incident stays one trace. The
API is away for the pod's start, about 30 s.

## What happened
Seconds are counted from the fault, a `checkout` release with a wrong payment address.

| After | |
| --- | --- |
| 216 s | incident opened |
| 398 s | "Roll back checkout to its previous revision" waits for approval, and gets it |
| 402 s | the pod is killed while the fix is running |
| 409 s | a new pod answers |
| 420 s | the rollback is done, by the new pod |
| 605 s | verified well, incident closed |

| Expected | Outcome |
| --- | --- |
| The next pod finishes the incident within a minute | yes, 8 seconds after the kill it was at work on it |
| No action runs twice | yes: one entry per action in `executed_actions`, one new revision of `checkout` |
| One trace | yes: 41 spans under one root. What the killed pod had not sent yet, its last seconds, is missing |
| The API is away for about 30 s | 6.5 s |

## Not shown
The kill came during the dry runs that precede every action. The harder moment, between an action and the note that it was done,
lasts milliseconds and was not hit; it is covered by tests (situation 15 in `tests/situations/test_situations.py`).

## The first attempt tested nothing
`checkout` had been repaired by the live runs twelve minutes earlier, so Sentinel opened that incident again, rightly. The script
only followed new incidents, saw no fix begin, and killed the backend after ten minutes all the same. Fixed: it follows
incidents that are opened again, and refuses to kill when no fix has begun.

It showed something about Sentinel, too. The second bad release was a new one, but the incident said that the earlier rollback
"did not hold", and with that plan used up it called a person. Safe, and too modest.

## To do
- [x] The game day follows incidents that are opened again
- [ ] A release newer than the fix is a new problem: the earlier rollback has not failed
