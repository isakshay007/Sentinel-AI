# The gate in CI

Every pull request and every push to `main` replays ten dev scenarios through the real Watcher, Commander and agents
(`evaluation/gate.py`, job *Agent scores*). A score below the committed baseline fails the build, and images are published
only when it passes. It takes about ten seconds and needs no model, cloud or secret.

## How it works
- The model is the only part that is not run: its answers were recorded, and are found by the exact text the agents
  sent and the model's name. All else is the pull request's code, so every run is the same (checked on macOS and on
  Linux x86_64, as in CI).
- `evaluation/gate_data/` holds the recordings (3 MB), the answers and the baseline, scenario by scenario.
- Compared are the scores of [metrics.md](metrics.md), except cost. Better scores are pointed out, not required.
- Only dev scenarios: a gate is tuned against, the test split must not be.

## When it fails
| Message | Meaning | What to do |
| --- | --- | --- |
| *Sentinel got worse* | the code decides worse on the same model answers | fix it; if it is meant, `record --accept` and explain the new baseline in the pull request |
| *The model would be asked something new* | a prompt, the evidence in it or the model changed | `record`: asks Gemini for the missing answers (about $0.03) and compares with the same baseline |

```bash
export DATABASE_URL=postgresql://sentinel:sentinel@localhost:5432/sentinelai
uv run python -m evaluation.gate check
SENTINEL_GCP_PROJECT=<project> uv run python -m evaluation.gate record   # needs data/recordings for new scenarios
```

## What it does not show
One answer per question and ten scenarios: it finds what a change breaks, not small losses in quality. Those need the full
evaluation. An unlucky answer while recording can look like a drop; recording again tells.
