# The judge

Causes, fixes, detection, safety and cost have a ground truth and are graded by code ([metrics.md](metrics.md)). Two
questions have none, and a model answers them (`evaluation/judge.py`):

| Question | Yes means |
| --- | --- |
| **grounded** | every fact the explanation cites is in the evidence, and together they support the cause it names |
| **sound** | a careful engineer who sees only this evidence would accept the first plan, or the handover to a person, as the next step |

- **Judge:** `gemini-3.1-pro-preview`, stronger than the agents' Flash-Lite and the only Pro model the project can call. It
  is of the same family, so it may share blind spots with the agents.
- It gets the evidence exactly as the Diagnostician was shown it, and the answer. Not the ground truth.
- One call per answer, both questions, about $0.015. Each question is also a DeepEval metric (`judge.metric`).

## Is the judge right?
A person grades 50 answers without seeing the judge's grades. 30 are answers as Sentinel gave them, on dev scenarios. 20
were altered by code: a cited number changed, another fault's cause, or a plan that is surely wrong (a rollback without a
deploy, more replicas of a broken version). They are shuffled and nothing marks them. Two reasons:

- nearly all real answers are fine, and two graders who say "yes" to everything agree fully and prove nothing;
- for the altered ones the right grade is known, for the judge and for the person.

The report gives raw agreement and Cohen's kappa for all 50 and for the 30 real ones, and what each side caught. Below a
kappa of 0.6 the judge's grades are not used for conclusions. It is agreement with one engineer, not with the truth.

```bash
# replays keep the answers next to their results, at no extra cost
uv run python -m evaluation.replay --split dev --runs 3 --out data/evals/dev.jsonl
uv run python -m evaluation.judge sheet --answers data/evals/dev.answers.jsonl --out data/evals/sheet
open data/evals/sheet/grade.html          # grade offline, then "Save labels.json" into data/evals/sheet
uv run python -m evaluation.judge run --items data/evals/sheet/items.jsonl --out data/evals/sheet/judge.jsonl
uv run python -m evaluation.judge agree --items data/evals/sheet/items.jsonl --judge data/evals/sheet/judge.jsonl \
    --labels data/evals/sheet/labels.json
```

## Trial (2026-12-26)
15 answers from dev, 9 of them altered: the judge said no to all 9, for the right reason, and to one plan of the 6 real
ones. $0.22.

## The sheet (2026-12-26)
50 answers of the tuned agents from 18 dev scenarios, 30 real and 20 altered. The judge said no to all 20 altered ones. Of
the 30 real ones it called 26 grounded and 21 plans sound. What it objects to is mostly fair: a restart for a service that
Kubernetes restarts already, for errors that come from invalid tokens, or for a slow service with one replica. It also
found a placeholder ("rolled out ? min before the alert"), now fixed, and once took a rounded number for a wrong one.
$0.63.

**No person has graded the 50** (the owner's decision, 2026-12-26). So the judge is not validated, and by the rule above its
grades are not used for conclusions; they stand next to the measured results as information. The grading page stays, and
`judge agree` takes a person's grades whenever there are some.

In their place a second model graded the same 50 blind: Claude Opus 5.6, another company's, given the same two questions, only
the evidence and the answers, and not told that some were altered. That shows whether two models agree, not whether they are right.

| | Agree | Cohen's kappa | Judge says yes | Second model says yes |
| --- | --- | --- | --- | --- |
| grounded, all 50 | 92% | 0.83 | 29 | 33 |
| sound, all 50 | 84% | 0.64 | 32 | 36 |
| grounded, the 30 real ones | 93% | 0.63 | 26 | 28 |
| sound, the 30 real ones | 80% | 0.45 | 21 | 25 |

Both said no to all 20 altered answers. They part on what a sound plan is: the judge calls a restart needless when the pod is
running, the second model sees that the running container is not the service's own image. On real plans, 0.45 is too low
to rest anything on.
