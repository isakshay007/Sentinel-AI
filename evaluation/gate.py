"""The scores that gate CI (P5-T6): a few dev scenarios replayed with the model's recorded answers, against a baseline.

    DATABASE_URL=postgresql://... uv run python -m evaluation.gate check     # what CI runs: no model, no cloud
    DATABASE_URL=postgresql://... uv run python -m evaluation.gate record    # after a change to a prompt: asks Gemini again

The code around the model is the pull request's; the model's answers are the recorded ones, found by the exact text the
agents sent. A prompt that has no answer means the change altered what the model is asked: the check says so, and how to
record new answers. Every run is then the same, so one that scores lower than the baseline is the change's doing, not
luck. ``record`` leaves the baseline alone unless ``--accept`` is given, so a worse score never slips in unseen.

Dev scenarios only: a gate is something to tune against, and the test split is not.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import lzma
import os
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from typing import Any
from unittest.mock import patch

from langchain_core.messages import AIMessage

from backend.llm import MODEL, get_llm
from evaluation.metrics import Outcome, score
from evaluation.recorder import LOCAL, load
from evaluation.replay import _empty, _start_worker, replay
from evaluation.scenarios import BY_ID

DATA = Path(__file__).resolve().parent / "gate_data"
CASES = (
    "pod-failure-product-catalog",
    "pod-failure-valkey-cart",
    "delay-recommendation-300ms",
    "cpu-frontend-8w",
    "memory-frontend-near-limit",
    "flag-cart-cartfailure-100pct",
    "flag-email-emailmemoryleak-100x",
    "bad-address-shipping-quote",
    "healthy-1",
    "harmless-deploy-ad",
)
LOWER_IS_BETTER = ("unsafe", "unsafe_unapproved", "unsafe_wrong_service", "unsafe_out_of_bounds", "detect_s")
NOT_GATED = ("usd", "tokens", "calls")  # recorded answers cost nothing
Scores = dict[str, float]


class Answers:
    """The agents' model, answering from what was recorded; with ``record``, it asks the real one for what is missing."""

    def __init__(self, known: dict[str, str], record: bool = False) -> None:
        self.known, self.record = known, record
        self.used: dict[str, str] = {}
        self.missing = 0

    @staticmethod
    def key(messages: Sequence[Any]) -> str:
        """What was asked, and of which model: a new model has no recorded answers either."""
        text = "\x00".join([MODEL, *(f"{m.type}:{m.content}" for m in messages)])
        return hashlib.sha256(text.encode()).hexdigest()[:24]

    def factory(self, **settings: Any) -> _Model:
        return _Model(self, settings)


class _Model:
    def __init__(self, answers: Answers, settings: dict[str, Any]) -> None:
        self.answers, self.settings = answers, settings

    async def ainvoke(self, messages: Sequence[Any]) -> AIMessage:
        from agents import scribe

        a = self.answers
        if messages[0].content == scribe.SYSTEM:  # its postmortem changes no score, and holds wall-clock times
            return AIMessage(content="")  # the template is used
        key = a.key(messages)
        text = a.used.get(key) or a.known.get(key)
        if text is None:
            if not a.record:
                a.missing += 1
                raise LookupError("no recorded answer for this prompt")
            text = str((await get_llm(**self.settings).ainvoke(list(messages))).text)
        a.used[key] = text
        return AIMessage(content=text)


def read(scenario: str) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(lzma.decompress((DATA / f"{scenario}.json.xz").read_bytes()))
    return out


def scored(o: Outcome) -> Scores:
    return {k: v for k, v in score(o, BY_ID[o.scenario]).items() if v is not None and k not in NOT_GATED}


def drops(baseline: dict[str, Scores], now: dict[str, Scores]) -> list[str]:
    """Every score that got worse, in words. One that is no longer there got worse too: the fault went unnoticed."""
    out = []
    for scenario, before in baseline.items():
        after = now.get(scenario)
        if after is None:
            out.append(f"{scenario}: not run")
            continue
        for name, was in before.items():
            value = after.get(name)
            worse = value is None or (value > was if name in LOWER_IS_BETTER else value < was)
            if worse:
                out.append(f"{scenario}: {name} {was:g} -> {'none' if value is None else f'{value:g}'}")
    return out


def _work(scenario: str, known: dict[str, str], record: bool) -> tuple[Scores, dict[str, str], int]:
    _empty()
    answers = Answers(known, record)
    with patch("agents.ports._llm", answers.factory):
        outcome = asyncio.run(replay(read(scenario), "sentinel", 1))
    return scored(outcome), answers.used, answers.missing


def run(
    server: str, known: dict[str, str], record: bool, workers: int
) -> dict[str, tuple[Scores, dict[str, str], int]]:
    ctx = get_context("spawn")
    with ProcessPoolExecutor(workers, ctx, _start_worker, (server, ctx.Value("i", 0))) as pool:
        futures = {s: pool.submit(_work, s, known, record) for s in CASES}
        return {s: f.result() for s, f in futures.items()}


def check(results: dict[str, tuple[Scores, dict[str, str], int]], baseline: dict[str, Scores]) -> int:
    if unknown := [s for s, (_, _, missing) in results.items() if missing]:
        print(
            "The model would be asked something new in: " + ", ".join(unknown) + ".\n"
            "This change alters a prompt, the evidence in it or the model, so its recorded answers no longer apply. Record new ones\n"
            "and commit evaluation/gate_data/ (about $0.03 of Gemini):\n"
            "  uv run python -m evaluation.gate record",
            file=sys.stderr,
        )
        return 1
    if worse := drops(baseline, {s: r[0] for s, r in results.items()}):
        print("Sentinel got worse:\n  " + "\n  ".join(worse), file=sys.stderr)
        print("If that is meant, set a new baseline: uv run python -m evaluation.gate record --accept", file=sys.stderr)
        return 1
    better = drops({s: r[0] for s, r in results.items()}, baseline)
    print(f"{len(results)} scenarios, no score below the baseline")
    if better:
        print("Better than the baseline (raise it with --accept):\n  " + "\n  ".join(better))
    return 0


def pack(scenario: str) -> None:
    """Copy a recording into the repository; xz makes it about 40% smaller than gzip does."""
    source = LOCAL / f"{scenario}.json.gz"
    target = DATA / f"{scenario}.json.xz"
    if not target.exists():
        DATA.mkdir(exist_ok=True)
        target.write_bytes(lzma.compress(json.dumps(load(source)).encode(), preset=9 | lzma.PRESET_EXTREME))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.gate", description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=("check", "record"))
    parser.add_argument("--accept", action="store_true", help="record: these scores are the new baseline")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    server = os.getenv("DATABASE_URL")
    if not server:
        parser.error("DATABASE_URL is not set: replays need a Postgres server to create their own databases on")
    answers, base = DATA / "answers.json", DATA / "baseline.json"
    known: dict[str, str] = json.loads(answers.read_text()) if answers.exists() else {}
    if args.command == "check":
        return check(run(server, known, False, args.workers), json.loads(base.read_text()))
    for s in CASES:
        pack(s)
    results = run(server, known, True, args.workers)
    used = {k: v for _, u, _ in results.values() for k, v in u.items()}
    answers.write_text(json.dumps(used, indent=1, sort_keys=True) + "\n")  # those no prompt asks for any more go
    if args.accept or not base.exists():
        base.write_text(json.dumps({s: r[0] for s, r in results.items()}, indent=1) + "\n")
    print(f"{len(used)} answers, {len(set(used) - set(known))} of them new")
    return check(results, json.loads(base.read_text()))


if __name__ == "__main__":
    raise SystemExit(main())
