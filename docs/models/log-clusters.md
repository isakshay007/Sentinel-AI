# Log template clusters

k-means (k = 12, chosen by silhouette) over TF-IDF of 345 Drain3 templates of the
demo's logs (286,457 lines). Version 20261224-0219.

## Intended use
The console's Models page: which kinds of log line each service writes and how often, so a person can see what
changed during an incident. Not used by any agent's decision.

## Clusters
| | |
|---|---|
| server, service, down, array | 122 templates, 110,503 lines |
| request, user_context, gold, token | 8 templates, 67,105 lines |
| process, node, nodejs, bin | 13 templates, 30,166 lines |
| info, recommendation, num, has | 21 templates, 17,750 lines |
| num, utc, log, dec | 64 templates, 14,722 lines |
| ms, num, in, served | 11 templates, 12,303 lines |
| js, src, app, at | 13 templates, 6,848 lines |
| listrecommendations, receive, ids, product | 11 templates, 5,572 lines |
| to, failed, error, num | 37 templates, 905 lines |
| valkeycartstore, cartstore, cart, src | 7 templates, 93 lines |
| on, ip, listening, num | 25 templates, 85 lines |
| java, base, source, at | 13 templates, 47 lines |

## Silhouette by k
| | |
|---|---|
| 3 | 0.0433 |
| 4 | 0.0419 |
| 5 | 0.0431 |
| 6 | 0.0521 |
| 7 | 0.0491 |
| 8 | 0.0543 |
| 9 | 0.0629 |
| 10 | 0.0593 |
| 11 | 0.06 |
| 12 | 0.0684 |

## Limits
- Templates come from a few hours of the demo; a new release brings new templates that fall into the nearest
  cluster until the next training run.
