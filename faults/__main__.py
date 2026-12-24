"""Fault runner CLI.

uv run python -m faults list
uv run python -m faults inject <fault-id> --context <kube-context>
uv run python -m faults recover <fault-id> --context <kube-context>
uv run python -m faults recover-all --context <kube-context>
uv run python -m faults active --context <kube-context>
uv run python -m faults sync          # upload the local fault journal to BigQuery
uv run python -m faults disruption --start <iso> --end <iso> --note "spot node preempted"

Every inject and recover is recorded in the fault journal (faults/journal.py).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from faults import catalog, journal
from faults.runner import Kubectl, active, inject, recover


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m faults", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show the catalog")
    sub.add_parser("sync", help="upload the local fault journal to BigQuery")
    for name in ("inject", "recover"):
        p = sub.add_parser(name)
        p.add_argument("fault", choices=sorted(catalog.BY_ID))
        p.add_argument("--context", required=True)
    for name in ("recover-all", "active"):
        sub.add_parser(name).add_argument("--context", required=True)
    d = sub.add_parser("disruption", help="record a disruption nobody injected (e.g. a Spot node preempted)")
    d.add_argument("--start", required=True, type=datetime.fromisoformat, help="ISO time with a zone")
    d.add_argument("--end", required=True, type=datetime.fromisoformat, help="ISO time with a zone")
    d.add_argument("--note", required=True)
    args = parser.parse_args(argv)

    if args.command == "list":
        for f in catalog.FAULTS:
            v1 = f" (v1 {f.v1})" if f.v1 else ""
            print(f"{f.id:30} {f.mechanism:8} {f.target:16} {','.join(f.slos):7} {f.description}{v1}")
        return 0
    if args.command == "disruption":
        if args.start.tzinfo is None or args.end.tzinfo is None or args.end <= args.start:
            parser.error("--start and --end need a time zone, and --end must be after --start")
        journal.record_now("disruption_start", source="cli", note=args.note, ts=args.start)
        journal.record_now("disruption_end", source="cli", note=args.note, ts=args.end)
        print(f"recorded disruption {args.start.isoformat()} .. {args.end.isoformat()}")
        return 0
    if args.command == "sync":
        print(f"uploaded {asyncio.run(journal.sync())} journal records")
        return 0

    kubectl = Kubectl(args.context)
    if args.command == "inject":
        inject(catalog.get(args.fault), kubectl)
        journal.record_now("inject", catalog.get(args.fault), source="cli")
        print(f"injected {args.fault}")
    elif args.command == "recover":
        recover(catalog.get(args.fault), kubectl)
        journal.record_now("recover", catalog.get(args.fault), source="cli")
        print(f"recovered {args.fault}")
    elif args.command == "recover-all":
        for f in catalog.FAULTS:
            recover(f, kubectl)
            journal.record_now("recover", f, source="cli")
        print("recovered all faults")
    else:
        print("\n".join(active(kubectl)) or "no active faults")
    return 0


if __name__ == "__main__":
    sys.exit(main())
