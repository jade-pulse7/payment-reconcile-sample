import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from recon.engine import (AuditLog, Obligation, load_events, load_obligations, reconcile,
                          to_units, from_units, event_key)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")


def fresh():
    return {"seen_events": {}, "obligations": {}}


def obl(id_, asset="usdc", due="100.00"):
    return [Obligation(id=id_, customer="c", asset=asset, denominations=6, due_units=to_units(due, 6))]


def ev(tx, li=0, ref="INV-1", amount="100.00", status="CONFIRMED", asset="usdc"):
    return {"chain": "base", "tx_hash": tx, "log_index": li, "asset": asset,
            "obligation_ref": ref, "amount": amount, "decimals": 6, "status": status}


class UnitTests(unittest.TestCase):
    # 1
    def test_amount_units_roundtrip(self):
        self.assertEqual(to_units("125.50", 6), 125_500_000)
        self.assertEqual(from_units(125_500_000, 6), "125.500000")
        self.assertEqual(to_units("0.000001", 6), 1)

    # 2
    def test_float_and_precision_rejected(self):
        with self.assertRaises(ValueError):
            to_units(1.5, 6)
        with self.assertRaises(ValueError):
            to_units("1.0000001", 6)

    # 3
    def test_event_key_includes_log_index(self):
        self.assertNotEqual(event_key(ev("0xAB", 0)), event_key(ev("0xAB", 1)))
        self.assertEqual(event_key(ev("0xAB", 0)), event_key(ev("0xab", 0)))

    # 4
    def test_success_two_partials_is_paid(self):
        rep = reconcile(obl("INV-1"), [ev("0x1", amount="60.00"), ev("0x2", amount="40.00")], fresh())
        row = rep["obligations"][0]
        self.assertEqual(row["state"], "PAID")
        self.assertEqual(row["confirmed"], "100.000000")
        self.assertEqual(row["payment_count"], 2)

    # 5
    def test_pending_only_is_pending(self):
        rep = reconcile(obl("INV-1"), [ev("0x1", status="PENDING")], fresh())
        self.assertEqual(rep["obligations"][0]["state"], "PENDING")

    # 6
    def test_failed_does_not_pay_partial_counts(self):
        rep = reconcile(obl("INV-1"), [ev("0x1", status="FAILED"), ev("0x2", amount="30.00")], fresh())
        row = rep["obligations"][0]
        self.assertEqual(row["state"], "PARTIAL")
        self.assertEqual(row["failed"], "100.000000")

    # 7
    def test_duplicate_event_counted_once(self):
        rep = reconcile(obl("INV-1", due="10.00"), [ev("0x1", amount="10.00"), ev("0x1", amount="10.00")], fresh())
        self.assertEqual(rep["obligations"][0]["confirmed"], "10.000000")
        self.assertEqual(rep["duplicates_ignored"], 1)

    # 8
    def test_replay_same_file_never_double_counts(self):
        state = fresh()
        evs = [ev("0x1", amount="50.00"), ev("0x2", amount="50.00")]
        r1 = reconcile(obl("INV-1"), evs, state)
        r2 = reconcile(obl("INV-1"), evs, state)
        self.assertEqual(r1["obligations"][0]["confirmed"], r2["obligations"][0]["confirmed"])
        self.assertEqual(r2["duplicates_ignored"], 2)
        self.assertEqual(r2["obligations"][0]["state"], "PAID")

    # 9
    def test_overpay_flagged(self):
        rep = reconcile(obl("INV-1", due="10.00"), [ev("0x1", amount="12.00")], fresh())
        self.assertIn("OVERPAY", rep["obligations"][0]["exceptions"])
        self.assertEqual(rep["exceptions"]["overpaid"], ["INV-1"])

    # 10
    def test_unmatched_event_queued(self):
        rep = reconcile(obl("INV-1"), [ev("0x1", ref="INV-404", amount="5.00")], fresh())
        self.assertEqual(len(rep["exceptions"]["unmatched_events"]), 1)
        self.assertEqual(rep["obligations"][0]["state"], "OPEN")

    # 11
    def test_asset_mismatch_queued_not_counted(self):
        rep = reconcile(obl("INV-1", asset="usdt"), [ev("0x1", asset="usdc")], fresh())
        row = rep["obligations"][0]
        self.assertEqual(row["state"], "OPEN")
        self.assertIn("ASSET_MISMATCH", row["exceptions"])
        self.assertEqual(len(rep["exceptions"]["asset_mismatches"]), 1)

    # 12
    def test_same_tx_different_log_index_both_count(self):
        rep = reconcile(obl("INV-1", due="50.00"),
                        [ev("0x9", 0, amount="25.00"), ev("0x9", 1, amount="25.00")], fresh())
        self.assertEqual(rep["obligations"][0]["state"], "PAID")

    # 13
    def test_audit_chain_valid_and_tamper_detected(self):
        with tempfile.TemporaryDirectory() as d:
            audit = AuditLog(os.path.join(d, "audit.jsonl"))
            reconcile(obl("INV-1"), [ev("0x1", amount="10.00")], fresh(), audit)
            reconcile(obl("INV-1"), [ev("0x1", amount="10.00")], fresh(), audit)
            p = audit.path
            self.assertTrue(AuditLog.verify(p))
            lines = open(p).read().splitlines()
            rec = json.loads(lines[0]); rec["payload"]["units"] = 1
            lines[0] = json.dumps(rec, sort_keys=True)
            open(p, "w").write("\n".join(lines) + "\n")
            self.assertFalse(AuditLog.verify(p))

    # 14
    def test_sample_dataset_end_to_end(self):
        obligations = load_obligations(os.path.join(DATA, "obligations.csv"))
        events = load_events(os.path.join(DATA, "events.jsonl"))
        with tempfile.TemporaryDirectory() as d:
            state = fresh()
            audit = AuditLog(os.path.join(d, "audit.jsonl"))
            rep = reconcile(obligations, events, state, audit)
            by = {r["id"]: r for r in rep["obligations"]}
            self.assertEqual(by["INV-1001"]["state"], "PAID")
            self.assertEqual(by["INV-1002"]["state"], "PENDING")
            self.assertEqual(by["INV-1003"]["state"], "PARTIAL")
            self.assertEqual(by["INV-1004"]["state"], "OPEN")
            self.assertIn("ASSET_MISMATCH", by["INV-1004"]["exceptions"])
            self.assertEqual(by["INV-1005"]["state"], "PAID")
            self.assertEqual(rep["duplicates_ignored"], 1)
            self.assertIn("OVERPAY", by["INV-1006"]["exceptions"])
            self.assertIn("BAD_AMOUNT", by["INV-1006"]["exceptions"])
            self.assertEqual(by["INV-1007"]["state"], "PAID")
            self.assertEqual(by["INV-1008"]["confirmed"], "150.000000")
            self.assertEqual(by["INV-1008"]["pending"], "50.000000")
            self.assertEqual(by["INV-1008"]["failed"], "40.000000")
            self.assertEqual(by["INV-1008"]["state"], "PARTIAL")
            self.assertEqual(len(rep["exceptions"]["unmatched_events"]), 2)
            self.assertTrue(AuditLog.verify(audit.path))
            # replay: nothing changes
            rep2 = reconcile(obligations, events, state, audit)
            self.assertEqual(rep2["duplicates_ignored"], len(events))
            self.assertEqual({r["id"]: r["state"] for r in rep2["obligations"]},
                             {r["id"]: r["state"] for r in rep["obligations"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
