# Minimal stablecoin payment reconciliation (synthetic data only)

Reconciles **expected obligations** against a **payment event feed** and writes an audited
report. No keys, no RPC, no mainnet transfers: the event file is a JSONL feed in the shape
of a chain event stream. Pure Python 3.10+ standard library, no dependencies.

## Run

```bash
python3 reconcile.py --obligations data/obligations.csv \
                     --events data/events.jsonl \
                     --state state/state.json --out out
python3 -m unittest discover -s tests -v      # 14 tests
```

Outputs: `out/report.json` (per-obligation state + exceptions) and `out/audit.jsonl`
(append-only, SHA-256 hash-chained). `state/state.json` holds the seen-event set so a
second run with the same input never double-counts.

## Inputs

`data/obligations.csv` — `id, customer, asset, amount_due, decimals, due_date`

`data/events.jsonl` — one JSON object per line:

```json
{"chain":"base","tx_hash":"0xaaa1","log_index":0,"asset":"usdc",
 "obligation_ref":"INV-1001","amount":"100.00","decimals":6,
 "status":"CONFIRMED","ts":"2026-12-25T09:00:00Z"}
```

`status` is `CONFIRMED`, `PENDING` or `FAILED`.

## Rules the engine enforces

| Rule | How |
|---|---|
| No float money | `Decimal` parse, integer base units; `float` input and over-precise amounts raise |
| Idempotent replay | event identity = `(chain, tx_hash, log_index, asset)`; append-only seen-set |
| Partial payments | `OPEN -> PARTIAL -> PAID`, `PENDING` and `FAILED` tracked separately |
| Over-payment | `OVERPAY` exception, excess is visible in `confirmed` vs `due` |
| Unknown reference | queued in `exceptions.unmatched_events`, never silently dropped |
| Wrong asset | `ASSET_MISMATCH` on the obligation, amount not counted |
| Audit trail | one hash-chained JSONL record per decision; `AuditLog.verify()` detects edits |

## Sample run (data in this repo)

8 obligations -> 4 PAID, 1 PENDING, 2 PARTIAL, 1 OPEN; 1 duplicate event ignored;
2 unmatched events; over-paid `INV-1006`; second identical run reports 18 duplicates
ignored and the same states (nothing double-counted).

## Limits (deliberate)

- No reorg handling: an event is final once it appears as `CONFIRMED` in the feed.
- One asset per obligation; cross-asset (FX) matching is out of scope.
- `state/state.json` is a single-writer file, not a queue.
- This is a reconciliation engine, not a ledger: it never moves funds.
