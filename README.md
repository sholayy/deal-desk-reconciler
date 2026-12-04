# Revenue Systems Reconciler

Salesforce (commercial) and NetSuite (delivery) hold the same deals and never sync. They drift, and nobody notices until delivery works the wrong contract value or a VP's report is wrong. This engine compares the two, classifies every disagreement by a documented SOP, proposes a fix or routes it to a named owner, and tags each one with a root cause so the weekly rollup points at the fix that retires the most incidents.

It proposes corrections. It never writes to a live system. The metric that matters is how few preventable discrepancies the business keeps creating, not how many the engine catches.

[→ Live dashboard](https://raw.githack.com/sholayy/revenue-systems-reconciler/main/output/dashboard.html) · one run against the mock data in `/data/`.

![System flow map](docs/flowmap.png)

Blue is built and automated. Amber is built but routed to a person. Grey dashed is not yet wired into the flow above. Inputs are CSV snapshots, not live APIs.

## How it works

Reconciliation is one stage of a five-stage loop: prevent, detect, resolve, eliminate the cause, verify. The engine owns detect, proposes for resolve, and tags a root cause so eliminate has a target. A quiet week is a signal, not proof a fix held.

Every disagreement lands in one bucket with one action:

| Bucket | When | Action |
| --- | --- | --- |
| `owned_field` | SOP names one system as owner | propose the owner's value |
| `shared_field` | shared field, one side fresher | propose the newer value |
| `contract_gap` | SOP has not decided who owns it | flag for policy review |
| `missing_record` | present in one system only | flag; the engine never auto-creates |
| `below_threshold` | change too recent to trust | hold, recheck next run |

Each discrepancy also carries a root cause: `policy_ambiguity`, `workflow_gap`, `ownership_or_sync_gap`, `sync_lag_or_process_gap`, or `pending_stabilization`.

Three outputs for three readers: Slack for the daily nudge, a weekly rollup of incidents by root cause, and an always-on dashboard for audit. Resolutions still happen in Salesforce. The tools point at the work; they do not replace it.

## Evidence layer

A clean run is positive proof that the two systems agree, not the absence of a flag. The engine records every expected comparison as `MATCH`, `MISMATCH`, `INSUFFICIENT_EVIDENCE`, or `NOT_EVALUATED`, plus `BOTH_PRESENT` or `ONE_SIDE` for record presence. A run hashes its inputs and writes the full set of expected comparisons before it evaluates anything, then it completes only when every one has a result.

Four operations stay separate on purpose: detect a discrepancy, establish its cause, authorize a correction, and verify it held. Authorizing a write to a live system is a human decision, so it has no code path. A mismatch proves the records differ, not which one is right.

The schema, migration, write path, and the incident-lifecycle projection on top (operator claim, independent verification, sustained correction) are built and tested. The projection is a rebuildable, deterministic view over the evidence; wiring it into the operational flow and the dashboard is the next increment. See `docs/decisions/0006-incident-lifecycle-and-classification-decisions.md`.

## Built vs designed

Built: the SOP classifier and chronology rules (`rules.py`), the batch runner (`reconcile.py`), handoff eligibility (`handoff/`), a FastAPI service (`api/`), a seeded synthetic data generator, the PostgreSQL event store and evidence layer (Alembic migrations 0001 and 0002), the incident-lifecycle projection (migration 0003, `lifecycle.py`, `db/projection.py`), and the dashboard and weekly rollup. 182 tests, the database ones against PostgreSQL 16.

Designed, not built: a write-back layer with `proposed → applied → failed` tracking, and an orchestration layer for live webhooks.

Not in scope: real Salesforce or NetSuite integration, API authentication, and role-based control over who edits the SOP.

## Known limits

- No write-back. The engine proposes; a human or a future write-back layer acts.
- Recency is a weak signal for financial fields. A newer record timestamp does not prove the value itself changed. The real fix is an authoritative contract version with effective dates, which makes reconciliation a safety net rather than the decider.
- Single-tenant demo. The schema carries `tenant_id` and enforces tenant isolation at the database; the demo data uses one tenant.
- Simulated clock. `contract.yaml` pins `simulated_now` so runs and tests are reproducible.
- No API auth. Local development only.

## Design notes

- The SOP lives in two files: `contracts.md` for people, `contract.yaml` for the code. Non-engineers change policy without touching Python.
- `rules.py` does no I/O, so the API, the batch runner, and the tests all apply the same SOP without pulling in CSV or HTML code.
- Persistence thresholds are per bucket (1h for fields, 24h for missing records). A field edit should propagate in minutes, but opening a delivery project after approval can take a day.
