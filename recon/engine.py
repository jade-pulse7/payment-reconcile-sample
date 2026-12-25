"""Reconciliation engine: obligations in, synthetic payment events in, audited state out.

Design rules
- Money is never a float: every amount is parsed with Decimal and stored as integer base units.
- A payment event is identified by (chain, tx_hash, log_index, asset). The engine keeps an
  append-only set of seen event keys, so replaying the same file, in any order, never
  double-counts a payment.
- Per obligation state: OPEN -> PARTIAL -> PAID, with PENDING / FAILED tracked separately.
- Every step appends a record to a hash-chained audit log (JSONL).
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

STATES = ("OPEN", "PENDING", "PARTIAL", "PAID")
EVENT_STATUSES = ("CONFIRMED", "PENDING", "FAILED")


def to_units(value, decimals: int) -> int:
    """Parse a decimal string into integer base units. Rejects float-ish input."""
    if isinstance(value, float):
        raise ValueError("float amounts are not accepted; pass a string")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"bad amount: {value!r}") from exc
    scaled = d * (Decimal(10) ** int(decimals))
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount {value!r} needs more than {decimals} decimals")
    return int(scaled)


def from_units(units: int, decimals: int) -> str:
    d = Decimal(int(units)) / (Decimal(10) ** int(decimals))
    return f"{d:.{int(decimals)}f}"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def event_key(ev: dict) -> str:
    return "|".join([str(ev["chain"]), str(ev["tx_hash"]).lower(), str(ev["log_index"]), str(ev["asset"]).lower()])


@dataclass
class Obligation:
    id: str
    customer: str
    asset: str
    denominations: int
    due_units: int
    due_date: str = ""
    confirmed: int = 0
    pending: int = 0
    failed: int = 0
    payments: list = field(default_factory=list)
    exceptions: list = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.confirmed >= self.due_units:
            return "PAID"
        if self.confirmed > 0:
            return "PARTIAL"
        if self.pending > 0:
            return "PENDING"
        return "OPEN"


def load_obligations(path: str) -> list[Obligation]:
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out.append(
                Obligation(
                    id=row["id"].strip(),
                    customer=row.get("customer", "").strip(),
                    asset=row["asset"].strip().lower(),
                    denominations=int(row.get("decimals", 6)),
                    due_units=to_units(row["amount_due"], int(row.get("decimals", 6))),
                    due_date=(row.get("due_date") or "").strip(),
                )
            )
    return out


def load_events(path: str) -> list[dict]:
    events = []
    with open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{lineno}: not JSON") from exc
            for required in ("chain", "tx_hash", "log_index", "asset", "amount", "status"):
                if required not in ev:
                    raise ValueError(f"{path}:{lineno}: missing field {required}")
            if ev["status"] not in EVENT_STATUSES:
                raise ValueError(f"{path}:{lineno}: bad status {ev['status']}")
            events.append(ev)
    return events


class AuditLog:
    """Append-only JSONL with a SHA-256 hash chain."""

    def __init__(self, path: str):
        self.path = path
        self.seq = 0
        self.prev = "0" * 64
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        rec = json.loads(line)
                        self.seq = rec["seq"]
                        self.prev = rec["hash"]
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def add(self, kind: str, payload: dict) -> dict:
        rec = {"seq": self.seq + 1, "ts": now_utc(), "kind": kind, "payload": payload, "prev": self.prev}
        body = json.dumps({k: rec[k] for k in ("seq", "ts", "kind", "payload", "prev")}, sort_keys=True)
        rec["hash"] = hashlib.sha256(body.encode()).hexdigest()
        self.seq, self.prev = rec["seq"], rec["hash"]
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    @staticmethod
    def verify(path: str) -> bool:
        prev = "0" * 64
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                rec = json.loads(line)
                body = json.dumps({k: rec[k] for k in ("seq", "ts", "kind", "payload", "prev")}, sort_keys=True)
                if rec["prev"] != prev or rec["hash"] != hashlib.sha256(body.encode()).hexdigest():
                    return False
                prev = rec["hash"]
        return True


def load_state(path: str) -> dict:
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {"seen_events": {}, "obligations": {}}


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def reconcile(obligations: list[Obligation], events: list[dict], state: dict, audit: AuditLog | None = None) -> dict:
    """Apply events to obligations. Mutates state["seen_events"]; returns the report dict."""
    by_id = {o.id: o for o in obligations}
    seen = state.setdefault("seen_events", {})
    # Restore counters from a previous run so a fresh process continues where it stopped.
    prev_obs = state.get("obligations", {})
    for o in obligations:
        prev = prev_obs.get(o.id)
        if prev:
            o.confirmed = int(prev.get("confirmed", 0))
            o.pending = int(prev.get("pending", 0))
            o.failed = int(prev.get("failed", 0))
            o.exceptions = list(prev.get("exceptions", []))
    duplicates = 0
    unmatched = []
    mismatched = []

    for ev in events:
        key = event_key(ev)
        if key in seen:
            duplicates += 1
            if audit:
                audit.add("DUPLICATE_IGNORED", {"event": key})
            continue
        seen[key] = ev.get("obligation_ref", "")
        ref = (ev.get("obligation_ref") or "").strip()
        obl = by_id.get(ref)
        if obl is None:
            unmatched.append({"event": key, "amount": str(ev["amount"]), "asset": ev["asset"]})
            if audit:
                audit.add("UNMATCHED_EVENT", {"event": key, "ref": ref})
            continue
        ev_asset = str(ev["asset"]).lower()
        if ev_asset != obl.asset:
            mismatched.append({"event": key, "obligation": obl.id, "expected_asset": obl.asset, "got_asset": ev_asset})
            obl.exceptions.append("ASSET_MISMATCH")
            if audit:
                audit.add("ASSET_MISMATCH", {"event": key, "obligation": obl.id})
            continue
        try:
            units = to_units(ev["amount"], int(ev.get("decimals", obl.denominations)))
        except ValueError as exc:
            obl.exceptions.append("BAD_AMOUNT")
            if audit:
                audit.add("BAD_AMOUNT", {"event": key, "error": str(exc)})
            continue
        if ev["status"] == "CONFIRMED":
            obl.confirmed += units
            obl.payments.append({"event": key, "units": units})
        elif ev["status"] == "PENDING":
            obl.pending += units
        else:
            obl.failed += units
        if audit:
            audit.add("EVENT_APPLIED", {"event": key, "obligation": obl.id, "status": ev["status"], "units": units})

    for obl in obligations:
        if obl.confirmed > obl.due_units:
            obl.exceptions.append("OVERPAY")
        obl.exceptions = sorted(set(obl.exceptions))
        state.setdefault("obligations", {})[obl.id] = {
            "state": obl.state, "confirmed": obl.confirmed, "pending": obl.pending,
            "failed": obl.failed, "exceptions": obl.exceptions}

    return {
        "generated_at": now_utc(),
        "duplicates_ignored": duplicates,
        "obligations": [
            {
                "id": o.id,
                "customer": o.customer,
                "asset": o.asset,
                "due": from_units(o.due_units, o.denominations),
                "confirmed": from_units(o.confirmed, o.denominations),
                "pending": from_units(o.pending, o.denominations),
                "failed": from_units(o.failed, o.denominations),
                "state": o.state,
                "exceptions": o.exceptions,
                "payment_count": len(o.payments),
            }
            for o in obligations
        ],
        "exceptions": {
            "unmatched_events": unmatched,
            "asset_mismatches": mismatched,
            "overpaid": [o.id for o in obligations if "OVERPAY" in o.exceptions],
        },
        "totals": {
            "due": from_units(sum(o.due_units for o in obligations), 6),
            "confirmed": from_units(sum(o.confirmed for o in obligations), 6),
            "pending": from_units(sum(o.pending for o in obligations), 6),
        },
    }
