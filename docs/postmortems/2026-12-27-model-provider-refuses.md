# The model provider refuses every call (game day, G1)

2026-12-27, 7:59 PM EST, GKE, caused on purpose (`scripts/game_day.py g1`): the backend's right to call Vertex AI was taken away.

**In short.** Sentinel went on without the model. The rules named the right cause of a CPU fault, the first fix did not help, was
undone, and the second one worked. What it learned was stored in a way that no search would have found later: fixed.

## What was expected
The incident is diagnosed by the rules and fixed after an approval, no later than with the model. The postmortem comes from
its template. Nothing pages.

## What happened
Seconds are counted from the fault, CPU stress on `frontend`.

| After | |
| --- | --- |
| 72 s | incident opened; the detector is Sentinel's own model and needs no provider |
| 247 s | after two minutes of watching: `cpu_overload`, by the rules, at 70% |
| 249 s | a second replica; it takes half of the requests, the first stays at its CPU limit |
| 508 s | not better: undone |
| 517 s | restart; the new pod is idle from its start, while the fault is still on |
| 708 s | verified well, incident closed, postmortem from the template |

| Expected | Outcome |
| --- | --- |
| Diagnosed by the rules, fixed after approval | yes |
| No later than with the model | yes: 708 s, against 749 to 774 s in the three live runs with it |
| Postmortem from the template | yes |
| Nothing pages | yes |

It took 104 s until the withdrawn right had an effect, and 81 s until the returned one had.

## What was found
1. **Memories without a vector.** Embeddings come from the same provider. The outcome and the postmortem were stored without
   one, and nothing ever added it, so later incidents would not have found them. Now the next memory that gets a vector
   completes up to 20 without (`agents/memory.py`).
2. **Nobody was told.** The diagnosis carries a note that it was made by rules, but no alert said that the model had been
   refusing for ten minutes. The rules do well on this fault; on others they are weaker. Now every call is counted, and an
   alert fires on three or more refused and none answered within ten minutes.

## To do
- [x] Complete memories without a vector
- [x] An alert when the model refuses every call for ten minutes (not yet seen firing)
