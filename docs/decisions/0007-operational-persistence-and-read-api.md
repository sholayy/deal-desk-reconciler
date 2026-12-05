# ADR 0007: Operational persistence, run idempotency, and the read API

**Status:** Accepted
**Decision owner:** Revenue Systems Engineering
**Scope:** Increment 3. Wiring a reconciliation run to the evidence layer (2a) and the incident projection (2b), and exposing both over HTTP.
**Amends:** ADR 0006 point 6 (transaction boundary), for Increment 3.

## Context

ADR 0006 built the evidence layer and the incident lifecycle projection, and both are tested. But nothing drove them: a real run of the engine wrote files and never touched PostgreSQL, so the database was empty in practice. Increment 3 connects the pieces (a run now persists evidence and rebuilds the projection) and makes the result queryable over an API.

Three decisions needed settling: the transaction boundary for a persisted run, the logical identity of a run (so a retry is not a new observation), and the resource identity the API exposes.

## Decision

### 1. Single-transaction atomic persistence

A persisted run writes the run, manifest, expected grid, observations, evaluations, and decisions, marks the run completed, and rebuilds the projection, all within one database transaction. The persistence functions flush but do not commit; the caller owns the boundary and commits once on success, rolling back on any failure. The API dependency and the batch entry point both commit only after the whole operation succeeds.

This amends ADR 0006 point 6, which specified two transactions (A durably recording a started run, B recording the rest). For Increment 3 we favor all-or-nothing over a durable started run. A partially persisted run has no operational value here, and single-transaction semantics remove the partial-state failure mode entirely rather than managing it.

Trade-off: a failed attempt leaves no durable audit row. That is acceptable for this scope. API errors and structured logs explain what failed, and a separate execution-attempt log can be added later if operations require it. The projection already ignores any run not marked completed, so even without atomicity an incomplete run could never close an incident; atomicity makes that stronger by leaving nothing behind.

### 2. Logical run idempotency

A completed run's identity is `(tenant_id, input_cutoff, salesforce_input_sha256, netsuite_input_sha256, ruleset_version)`. Re-running the identical inputs under the same rules at the same cutoff is a retry and returns the existing run instead of writing duplicate evidence. A new cutoff is a new observation in time, and a changed ruleset is a new evaluation of the same data; both produce a fresh run.

Enforced two ways: an application pre-check for the common path, and a PostgreSQL partial unique index on completed runs (migration 0004) as the concurrency-safe backstop. Under a race, the second writer fails at completion and its transaction rolls back whole, so no duplicate can exist.

Hashes are taken over the raw export bytes. For the fixed demonstration fixtures the bytes are the canonical input. A system ingesting from live sources would canonicalize first (stable column and row ordering) so that cosmetic formatting changes do not read as new data. That canonicalization is out of scope here and noted as a limitation.

### 3. Read API over the projection

Three endpoints:

- `POST /runs` triggers a reconciliation over the bundled demonstration dataset through the reusable persistence service. It accepts no input paths, so it cannot be aimed at arbitrary files. It is atomic and idempotent, and reports whether it created a new run or returned an existing one.
- `GET /incidents` lists incident episodes with deterministic ordering and offset pagination, filterable by `incident_key` and lifecycle `state`.
- `GET /incidents/{episode_id}` returns one episode and its full evidence trail: detections, the operator's resolution claim, and the independent verification.

The resource identity is the episode UUID, not the `incident_key`. The two differ: `incident_key` names a recurring business discrepancy, while an episode is one occurrence of it with its own lifecycle. Keying on the UUID gives a clean, stable resource; the `incident_key` is returned in every response for grouping. Reads return the persisted projection and never re-run classification, so two callers see the same answer.

The endpoint layer is thin: it calls the reusable service and the read functions and maps errors. The reconciliation and persistence logic is not duplicated in the API, so Stage 3 and any future ingestion adapter call the same service.

Authentication is out of scope for this local demonstration and documented as such. A public deployment would place the write endpoint behind authentication and authorization.

## Consequences

- A run now populates the database and the projection, so the system is instrumented end to end: source data, reconciliation, evidence, incident history, queryable operational state.
- The dashboard (Stage 3) becomes a client of the API rather than a reader of a flat file.
- Failed runs leave no trace by design; operational visibility into failures comes from errors and logs, not durable rows.
- The idempotency index is a hard guarantee, not advice: a duplicate completed run cannot exist for one identity.

## Alternatives considered

- **Two-transaction persistence with a durable started run (ADR 0006).** Rejected for Increment 3 in favor of atomicity. Revisit if an audit trail of failed attempts becomes an operational requirement.
- **`incident_key` as the URL resource.** Rejected. It is a pipe-delimited composite, awkward in a URL, and names the recurring issue rather than the episode a caller fetches.
- **Application-only idempotency.** Rejected. It is not safe under concurrent requests; the database must enforce the invariant.
- **Canonical input hashing now.** Deferred. No payoff for fixed fixtures, and it adds a failure surface.
