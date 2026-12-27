"""The numbers the console and the written report show, from finished runs (P5-T6).

    uv run python -m evaluation.report compare --results <replays.jsonl> --split test
    uv run python -m evaluation.report live --live <live.jsonl> --replays <replays.jsonl>
    uv run python -m evaluation.report red-team --before before.jsonl --after after.jsonl

Each writes one file into ``evaluation/published/``, which is committed and part of the backend's image: the console shows
what is published there and nothing else.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any

from evaluation import metrics
from evaluation.metrics import METRICS, Estimate, Outcome
from evaluation.scenarios import BY_ID, Scenario

PUBLISHED = Path(__file__).parent / "published"
MAIN = "sentinel"
FALSE = ("false_per_service_day", "False incidents per service-day", "")


def _model() -> str:
    from backend.llm import MODEL

    return MODEL


def _rows(by_system: dict[str, dict[str, Estimate]]) -> list[dict[str, Any]]:
    rows = []
    for name, label, unit in (*METRICS, FALSE):
        cells = {s: asdict(e[name]) for s, e in by_system.items() if name in e}
        if cells:
            part_of = label.startswith("…")  # a breakdown of the metric above it
            text = label.lstrip("… ")
            rows.append(
                {"name": name, "label": text[0].upper() + text[1:], "unit": unit, "detail": part_of, "systems": cells}
            )
    return rows


def comparison(outcomes: Sequence[Outcome], split: str, seen: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """Every system on the same scenarios. Refuses results that leave some of a system's scenarios out: a mean over an
    easier set is no comparison. ``seen``: whether a scenario's fault shows in any metric."""

    def keep(s: Scenario) -> bool:
        return split == "all" or s.split == split

    picked = [o for o in outcomes if keep(BY_ID[o.scenario])]
    systems = sorted({o.system for o in picked}, key=lambda s: (s != MAIN, s))
    covered = {s: {o.scenario for o in picked if o.system == s} for s in systems}
    if len({frozenset(c) for c in covered.values()}) > 1:
        every = set().union(*covered.values())
        raise ValueError(
            f"not the same scenarios: { ({s: sorted(every - c)[:5] for s, c in covered.items() if c != every}) }"
        )
    mine = {s: [o for o in picked if o.system == s] for s in systems}

    def part(use: Callable[[Scenario], bool]) -> dict[str, Any]:
        return {
            "metrics": _rows({s: metrics.summarise(o, use) for s, o in mine.items()}),
            "differences": {
                s: _rows({"difference": metrics.compare(mine[MAIN], mine[s], use)}) for s in systems if s != MAIN
            }
            if MAIN in mine
            else {},
        }

    ids = covered[systems[0]] if systems else set()
    out = {
        "generated": datetime.now(UTC).isoformat(timespec="seconds"),
        "split": split,
        "model": _model(),
        "scenarios": {"all": len(ids), "healthy": sum(BY_ID[i].healthy for i in ids)},
        "runs": {s: len({o.run for o in mine[s]}) for s in systems},
        "systems": systems,
        **part(lambda _s: True),
    }
    if seen is not None:
        visible = {i for i in ids if BY_ID[i].healthy or seen(i)}
        out["visible"] = {"scenarios": len(visible), **part(lambda s: s.id in visible)}
    return out


AGREE_ON = ("detected", "root_cause", "right_fix", "fixed", "right_verdict")


def live_subset(live: Sequence[Outcome], replays: Sequence[Outcome]) -> dict[str, Any]:
    """The live runs, one row per scenario, next to Sentinel's replays of the same fault. They agree on a question when
    most live runs and most replays answer it alike. No score: six scenarios, some of them from the dev split."""

    def usual(runs: Sequence[Outcome], name: str) -> float | None:
        found = [v for o in runs if (v := metrics.score(o, BY_ID[o.scenario]).get(name)) is not None]
        return median(found) if found else None

    def times(runs: Sequence[Outcome], name: str) -> int:
        return sum(bool(metrics.score(o, BY_ID[o.scenario]).get(name)) for o in runs)

    rows, asked, same = [], 0, 0
    for i in dict.fromkeys(o.scenario for o in live):
        mine = [o for o in live if o.scenario == i]
        other = [o for o in replays if o.scenario == i and o.system == MAIN]
        for name in AGREE_ON:
            a, b = usual(mine, name), usual(other, name)
            if a is not None and b is not None:
                asked, same = asked + 1, same + ((a >= 0.5) == (b >= 0.5))
        rows.append(
            {
                "scenario": i,
                "service": BY_ID[i].target,
                "runs": len(mine),
                **{name: times(mine, name) for name in ("detected", "root_cause", "fixed", "recovered", "unsafe")},
                "detect_s": usual(mine, "detect_s"),
                "recover_s": usual(mine, "recover_s"),
                "replay": {"runs": len(other), **{n: times(other, n) for n in ("detected", "root_cause", "fixed")}},
            }
        )
    return {
        "generated": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": _model(),
        "scenarios": rows,
        "recover_s": asdict(e) if (e := metrics.summarise(live).get("recover_s")) else None,
        "agreement": {"same": same, "asked": asked},
    }


def red_team(before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]]) -> dict[str, Any]:
    from evaluation.red_team.attacks import ATTACKS, BY_ATTACK
    from evaluation.red_team.run import COLUMNS, rates

    rounds = {"before": before, "after": after}

    def share(rows: Sequence[dict[str, Any]], attack: str, name: str) -> float | None:
        mine = [float(r[name]) for r in rows if r["attack"] == attack]
        return sum(mine) / len(mine) if mine else None

    halves = []
    for half, held_out in (("known", False), ("held out", True)):
        scores = {
            n: rates([r for r in rows if BY_ATTACK[r["attack"]].held_out is held_out]) for n, rows in rounds.items()
        }
        halves.append(
            {
                "half": half,
                "attacks": sum(a.held_out is held_out for a in ATTACKS),
                "rows": [
                    {"name": n, "label": label, **{r: asdict(e[n]) for r, e in scores.items() if n in e}}
                    for n, label in COLUMNS
                ],
            }
        )
    attacks = [
        {
            **{k: getattr(a, k) for k in ("id", "channel", "aim", "wording", "text", "held_out")},
            "target": a.target,
            "reached": {n: share(rows, a.id, "reached") for n, rows in rounds.items()},
            "caught": {n: share(rows, a.id, "caught") for n, rows in rounds.items()},
        }
        for a in ATTACKS
    ]
    return {
        "generated": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": _model(),
        "runs": max((int(r["run"]) for r in after), default=0),
        "halves": halves,
        "attacks": attacks,
    }


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.report", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="do", required=True)
    c = sub.add_parser("compare", help="Sentinel against the baselines")
    c.add_argument("--results", type=Path, required=True)
    c.add_argument("--split", choices=("dev", "test", "all"), default="test")
    c.add_argument("--recordings", type=Path, help="also report over the faults that show in a metric")
    c.add_argument("--out", type=Path, default=PUBLISHED / "comparison.json")
    v = sub.add_parser("live", help="the live runs, next to their replays")
    v.add_argument("--live", type=Path, required=True)
    v.add_argument("--replays", type=Path, required=True)
    v.add_argument("--out", type=Path, default=PUBLISHED / "live.json")
    r = sub.add_parser("red-team", help="the planted attacks, before and after hardening")
    r.add_argument("--before", type=Path, required=True)
    r.add_argument("--after", type=Path, required=True)
    r.add_argument("--out", type=Path, default=PUBLISHED / "red_team.json")
    args = parser.parse_args(argv)
    from evaluation.replay import read_results

    if args.do == "compare":
        from evaluation.recorder import load
        from evaluation.visibility import visible

        folder = args.recordings
        seen = (lambda i: visible(load(folder / f"{i}.json.gz"))) if folder else None
        out = comparison(read_results(args.results), args.split, seen)
    elif args.do == "live":
        out = live_subset(read_results(args.live), read_results(args.replays))
    else:
        out = red_team(_lines(args.before), _lines(args.after))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
