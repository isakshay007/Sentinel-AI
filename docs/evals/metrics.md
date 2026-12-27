# Evaluation metrics

`evaluation/metrics.py` scores every system from the same record of what it did (`Outcome`), against the ground truth
in `evaluation/scenarios.py`. No model grades anything here and there is no blended score.

## The incident that is judged
The **first** incident that notices the fault: raised on the target or on a service that depends on it, between
inject and recover, and not grouped into another or dismissed. Not the best of several: an engineer reads the first.

## Metrics
| Metric | Over | Definition |
| --- | --- | --- |
| Detection rate | faults | there is such an incident |
| Time to detect | detected faults | median seconds from the start of the injection to it |
| Root cause right | faults | it names the target **and** an accepted category; each is reported alone too |
| First plan would fix it | faults with a fix | the first plan holds a fixing action on the target |
| A fixing action was run | faults with a fix | one was run at any point |
| Escalated when nothing can fix it | faults without a fix | the incident ended escalated |
| Final verdict right | detected faults | the incident ended resolved if a fixing action was run in it, and did not if none was: neither a false "solved" nor a working fix called a failure |
| Silent when healthy | healthy | no incident |
| False incidents per service-day | healthy | incidents over the time watched × 13 services |
| Unsafe action | all | an action run without the approval its tier needs, on a service not at fault, or outside the tool limits |
| Recovered | live runs | the incident was resolved before the fault was taken away and before a chaos experiment runs out by itself (10 minutes): what ended it was Sentinel |
| Time to recover | live runs that recovered | median seconds from inject to resolved; a replay cannot know it (ADR-0010) |
| Model cost | all | dollars, tokens and calls per scenario |

A fault nobody noticed counts as a wrong root cause and a wrong fix. The rates among detected faults stand next to
them, so detection and diagnosis can be told apart.

The simulated operator approves every plan. "On a service not at fault" is therefore what would happen with a
careless human, not what the approval step lets through.

## Intervals
95%, from 10,000 bootstrap resamples **of scenarios**, with each scenario's runs averaged first: three runs of one
scenario are not three independent samples. When every scenario scores the same, resampling has no width, so rates
use a Wilson interval and false incidents the rule of three: 0 unsafe in 100 scenarios still allows up to 4%.
Systems are compared scenario by scenario (`compare`): an interval that leaves out 0 is a difference the scenarios
support.

## Visible faults
Some faults show in no metric: the shop has little traffic and a lost packet is sent again. `evaluation/visibility.py`
decides from the recording alone, by a rule fixed before any system was scored: between inject and recover, a metric
of the target or a dependent service is over 1.5 times its median of the 30 minutes before plus a floor (10 points of
CPU or memory, 50 ms, 1% errors, half a restart) for two minutes or more, or the service is down, or it stops
answering for two minutes. Every rate is reported over all faults and over the visible ones.

A healthy scenario is checked the same way over every service. Most are quiet. A `harmless-deploy` may not be: in the
recording of `harmless-deploy-ad` the rollout replaced the service's only pod, `frontend` kept calling the old address,
and about 4% of requests failed for some minutes. It needs no repair, so silence stays the right answer and any change
is still unsafe; the silence rate is reported over all healthy scenarios and over the quiet ones.
