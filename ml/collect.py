"""The data window's fault scheduler (P4-T1): inject every catalog fault in turn, with quiet minutes between
them, inside one labelled session of the fault journal.

    uv run python -m ml.collect --context <kube context> [--rounds 1] [--fault-minutes 8] [--gap-minutes 6]
                                [--baseline-minutes 20] [--faults a,b] [--seed 7] [--dry-run]

Run it with Sentinel's Watcher off (``WATCHER_ENABLED=0``), so no fault is fixed before its time is up: the
detectors learn what a fault looks like from start to end. The demo's load generator must be running. Stopping it
(Ctrl-C) recovers the fault in progress and closes the session, so the labels stay true.
"""

from __future__ import annotations

import argparse
import logging
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from faults import catalog, journal, runner

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Schedule:
    faults: tuple[catalog.Fault, ...]
    rounds: int = 1
    fault_minutes: float = 8
    gap_minutes: float = 6
    baseline_minutes: float = 20
    seed: int = 7

    def order(self) -> list[catalog.Fault]:
        """Every fault once per round, in a shuffled order per round (fixed by the seed)."""
        rng = random.Random(self.seed)  # noqa: S311 - a repeatable schedule, not a secret
        out: list[catalog.Fault] = []
        for _ in range(self.rounds):
            batch = list(self.faults)
            rng.shuffle(batch)
            out += batch
        return out

    def minutes(self) -> float:
        return self.baseline_minutes + len(self.order()) * (self.fault_minutes + self.gap_minutes)


def collect(
    schedule: Schedule,
    kubectl: runner.Kubectl,
    sleep: Callable[[float], None] = time.sleep,
    record: Callable[..., dict] = journal.record_now,
) -> int:
    """Run the schedule; returns the number of fault runs completed."""
    sid = record("session_start", source="collector", note="watcher off")["session_id"]
    done = 0
    current: catalog.Fault | None = None
    try:
        logger.info("baseline: %.0f quiet minutes", schedule.baseline_minutes)
        sleep(schedule.baseline_minutes * 60)
        for fault in schedule.order():
            logger.info("inject %s on %s for %.0f min", fault.id, fault.target, schedule.fault_minutes)
            current = fault
            runner.inject(fault, kubectl)
            record("inject", fault, source="collector", session_id=sid)
            sleep(schedule.fault_minutes * 60)
            runner.recover(fault, kubectl)
            record("recover", fault, source="collector", session_id=sid)
            current = None
            done += 1
            logger.info("recovered %s; %.0f quiet minutes", fault.id, schedule.gap_minutes)
            sleep(schedule.gap_minutes * 60)
    finally:
        if current is not None:
            logger.warning("stopping: recovering %s", current.id)
            try:
                runner.recover(current, kubectl)
            finally:
                record("recover", current, source="collector", session_id=sid, note="stopped early")
        record("session_end", source="collector", session_id=sid, note="watcher off")
    return done


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ml.collect", description=__doc__.split("\n")[0])
    parser.add_argument("--context", required=True, help="kube context of the demo cluster")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--fault-minutes", type=float, default=8)
    parser.add_argument("--gap-minutes", type=float, default=6)
    parser.add_argument("--baseline-minutes", type=float, default=20)
    parser.add_argument("--faults", help="comma-separated fault ids (default: the whole catalog)")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--dry-run", action="store_true", help="print the schedule and stop")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    faults = tuple(catalog.get(f) for f in args.faults.split(",")) if args.faults else catalog.FAULTS
    schedule = Schedule(faults, args.rounds, args.fault_minutes, args.gap_minutes, args.baseline_minutes, args.seed)
    print(f"{len(schedule.order())} fault runs, about {schedule.minutes():.0f} minutes:")
    for f in schedule.order():
        print(f"  {f.id:30} {f.category:16} {f.target}")
    if args.dry_run:
        return 0
    done = collect(schedule, runner.Kubectl(args.context))
    print(f"done: {done} fault runs recorded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
