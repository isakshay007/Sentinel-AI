# Nobody is looking (game day, G4)

2026-12-27, 8:15 PM EST, GKE, caused on purpose (`scripts/game_day.py g4`): Sentinel's backend was scaled to zero for eight minutes.

**In short.** The alert "Sentinel is not looking" fired after 7 minutes 30 seconds. No service level noticed anything, which is
why that alert exists.

## What was expected
The alert "Sentinel is not looking" fires after about six minutes. No SLO notices.

## What happened
| Time (EST) | |
| --- | --- |
| 8:15:48 PM | scaled to zero |
| 8:23:18 PM | the alert opens in Cloud Monitoring |
| 8:23:48 PM | scaled to one |
| 8:23:57 PM | the API answers |

| Expected | Outcome |
| --- | --- |
| The alert fires after about six minutes | after seven and a half: five minutes without a poll, one of confirmation, and about a minute and a half until the last metrics had arrived and the rule was evaluated |
| No SLO notices | right: requests that are never answered are not counted as bad ones |

The alert went off once more on this day, at 4:06 PM, before Sentinel had sent its first metrics in this window.

## What it means
- An outage of the whole of Sentinel costs up to eight minutes before anybody knows, plus the time to act. For a shop that has
  its own alerts (S1 to S5) that is acceptable; for one that relies on Sentinel alone it is not.
- The availability of the API (S8) is measured by the API itself. It cannot see its own absence.

## To do
- [ ] An uptime check from outside, once Sentinel has a public address for longer than a window
