#!/usr/bin/env python3
"""CLI: python reconcile.py --obligations data/obligations.csv --events data/events.jsonl --state state/state.json --out out/"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from recon.engine import AuditLog, load_events, load_obligations, load_state, reconcile, save_state


def main(argv=None):
    ap = argparse.ArgumentParser(description="Reconcile synthetic stablecoin payments against expected obligations.")
    ap.add_argument("--obligations", required=True)
    ap.add_argument("--events", required=True)
    ap.add_argument("--state", default="state/state.json")
    ap.add_argument("--out", default="out")
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    obligations = load_obligations(args.obligations)
    events = load_events(args.events)
    state = load_state(args.state)
    audit = AuditLog(os.path.join(args.out, "audit.jsonl"))
    report = reconcile(obligations, events, state, audit)
    save_state(args.state, state)

    with open(os.path.join(args.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    counts = {}
    for row in report["obligations"]:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    print(json.dumps({
        "obligations": len(report["obligations"]),
        "states": counts,
        "duplicates_ignored": report["duplicates_ignored"],
        "unmatched_events": len(report["exceptions"]["unmatched_events"]),
        "audit_chain_valid": AuditLog.verify(os.path.join(args.out, "audit.jsonl")),
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
