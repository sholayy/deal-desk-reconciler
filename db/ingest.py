"""
Persist a reconciliation run as durable evidence, then rebuild the incident
projection.

This is the layer that was missing: the batch engine (reconcile.py) computes
discrepancies and writes files, and the evidence/lifecycle code (db/writes.py,
db/projection.py) was built and tested, but nothing connected them. A real run
never touched Postgres. This module is that connection.

It keeps the compute/IO split the project already uses. The pure functions in
rules.py do the thinking (evaluate_concepts, classify_discrepancies); this
module only writes what they return, in the transaction order ADR 0006 and the
schema require:

    A. run + manifest + expected grid          (fixes the run's scope)
    B. observations                            (the source snapshots)
    C. concept evaluations                     (one outcome per field)
    D. classification decisions                (one per disagreement)
    E. mark the run completed                  (guarded: actual == expected)

Then the caller rebuilds the projection so incidents reflect the new run.
"""
from __future__ import annotations

import hashlib
import math
import uuid
from datetime import datetime, timezone

import pandas as pd
from sqlalchemy import select

import rules
from db.models import reconciliation_runs
from db.projection import rebuild_incidents
from db.writes import (
    insert_classification_decision,
    insert_concept_evaluation,
    insert_run_observation,
    insert_run_with_manifest_and_expected,
    mark_run_completed,
)

DEFAULT_TENANT = "demo"
_RECORD_PRESENCE = rules.RECORD_PRESENCE_CONCEPT


def _json_safe(value):
    """Coerce a cell value to something JSON (and Postgres JSONB) can store."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "isoformat"):  # datetimes / pandas Timestamps
        return value.isoformat()
    if isinstance(value, (str, int, bool)):
        return value
    return str(value)


def _snapshot(row: pd.Series, suffix: str) -> dict:
    """Rebuild one source's record for an opportunity from the joined row.

    The joined frame carries each field twice, as `<concept>_sf` and
    `<concept>_ns`. We lift the columns for one side back into a plain record
    (dropping the suffix) so the stored observation shows what that system
    actually held, not the merged view.
    """
    out = {}
    for col, val in row.items():
        if col.endswith(suffix):
            safe = _json_safe(val)
            if safe is not None:
                out[col[: -len(suffix)]] = safe
    return out


def persist_run(
    session,
    *,
    joined: pd.DataFrame,
    contract: dict,
    run_timestamp: datetime,
    salesforce_bytes: bytes,
    netsuite_bytes: bytes,
    tenant_id: str = DEFAULT_TENANT,
    ruleset_version: str = "v1",
    started_at: datetime | None = None,
    now: datetime | None = None,
) -> tuple[uuid.UUID, bool]:
    """Write one reconciliation run as evidence and return (run_id, created).

    `created` is False when an identical completed run already existed and was
    returned instead of writing a duplicate (a retry), True for a fresh run.

    `joined` is the outer-joined frame reconcile.join_records produces.
    `run_timestamp` is the engine's view of "now" (the input cutoff), passed
    in rather than read from the wall clock, keeping the chronology discipline
    the rest of the engine uses.
    """
    started_at = started_at or run_timestamp
    now = now or datetime.now(timezone.utc)

    # Idempotency: a completed run's identity is its tenant, input cutoff, the
    # content hash of each source export, and the ruleset version. Re-running
    # identical inputs under the same rules is a retry, so return the existing
    # run instead of writing duplicate evidence. A new cutoff or a changed
    # ruleset falls through to a fresh run (a genuinely new observation). The
    # partial unique index from migration 0004 is the concurrency-safe backstop:
    # a racing second run fails at completion and rolls back whole.
    sf_hash = hashlib.sha256(salesforce_bytes).hexdigest()
    ns_hash = (
        hashlib.sha256(netsuite_bytes).hexdigest()
        if netsuite_bytes is not None
        else None
    )
    existing = session.execute(
        select(reconciliation_runs.c.id).where(
            reconciliation_runs.c.tenant_id == tenant_id,
            reconciliation_runs.c.status == "completed",
            reconciliation_runs.c.input_cutoff == run_timestamp,
            reconciliation_runs.c.ruleset_version == ruleset_version,
            reconciliation_runs.c.salesforce_input_sha256 == sf_hash,
            reconciliation_runs.c.netsuite_input_sha256 == ns_hash,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing, False

    # The pure engine does the thinking; we only persist what it returns.
    evaluations = rules.evaluate_concepts(joined, contract, {}, run_timestamp)
    discrepancies = rules.classify_discrepancies(joined, contract, {}, run_timestamp)
    concepts = rules.ruleset_concepts(contract)

    # --- Transaction A: run + manifest + expected grid ------------------
    manifest_rows = []
    for _, row in joined.iterrows():
        opp = rules.canonicalize_opportunity_id(row["opportunity_id"])
        presence = row["presence"]
        manifest_rows.append({
            "opportunity_id": opp,
            "present_in_salesforce": presence in ("both", "salesforce_only"),
            "present_in_netsuite": presence in ("both", "netsuite_only"),
        })

    run_id = insert_run_with_manifest_and_expected(
        session,
        tenant_id=tenant_id,
        started_at=started_at,
        input_cutoff=run_timestamp,
        ruleset_version=ruleset_version,
        salesforce_input_bytes=salesforce_bytes,
        netsuite_input_bytes=netsuite_bytes,
        manifest_rows=manifest_rows,
        concepts=concepts,
    )
    session.flush()

    # --- Transaction B: one observation per source per opportunity ------
    # obs_ids[(source, opp)] -> observation id, so evaluations can cite them.
    obs_ids: dict[tuple[str, str], uuid.UUID] = {}
    for _, row in joined.iterrows():
        opp = rules.canonicalize_opportunity_id(row["opportunity_id"])
        presence = row["presence"]
        if presence in ("both", "salesforce_only"):
            obs_ids[("salesforce", opp)] = insert_run_observation(
                session, tenant_id=tenant_id, reconciliation_run_id=run_id,
                source="salesforce", opportunity_id=opp, observed_at=run_timestamp,
                snapshot=_snapshot(row, "_sf"), source_input_bytes=salesforce_bytes,
            )
        if presence in ("both", "netsuite_only"):
            obs_ids[("netsuite", opp)] = insert_run_observation(
                session, tenant_id=tenant_id, reconciliation_run_id=run_id,
                source="netsuite", opportunity_id=opp, observed_at=run_timestamp,
                snapshot=_snapshot(row, "_ns"), source_input_bytes=netsuite_bytes,
            )
    session.flush()

    # --- Transaction C: one evaluation per (opportunity, concept) -------
    # eval_ids[(opp, concept)] -> evaluation id, so decisions can cite them.
    eval_ids: dict[tuple[str, str], uuid.UUID] = {}
    for ev in evaluations:
        opp = ev["opportunity_id"]
        concept = ev["concept"]
        outcome = ev["outcome"]
        sf_obs = ns_obs = None
        # MATCH/MISMATCH are the only outcomes that must cite both sides.
        if outcome in ("MATCH", "MISMATCH"):
            sf_obs = obs_ids.get(("salesforce", opp))
            ns_obs = obs_ids.get(("netsuite", opp))
        eval_ids[(opp, concept)] = insert_concept_evaluation(
            session, tenant_id=tenant_id, reconciliation_run_id=run_id,
            opportunity_id=opp, concept=concept, outcome=outcome,
            evaluated_at=run_timestamp, sf_observation_id=sf_obs,
            ns_observation_id=ns_obs, detail=ev.get("detail"),
        )
    session.flush()

    # --- Transaction D: one decision per discrepancy --------------------
    for d in discrepancies:
        opp = rules.canonicalize_opportunity_id(d["opportunity_id"])
        # A field/gap decision backs onto that field's evaluation; a missing
        # record or a held missing record backs onto record presence.
        backing_concept = d["concept"] if d["concept"] is not None else _RECORD_PRESENCE
        evaluation_id = eval_ids[(opp, backing_concept)]
        insert_classification_decision(
            session, tenant_id=tenant_id, reconciliation_run_id=run_id,
            opportunity_id=opp, evaluation_id=evaluation_id,
            incident_key=rules.canonical_incident_key(d),
            bucket=d["bucket"], action=d["action"], concept=d["concept"],
            missing_from=d.get("missing_from"), rule_applied=d.get("rule_applied"),
            root_cause=d.get("root_cause_category"),
            values={
                "sf_value": _json_safe(d.get("sf_value")),
                "ns_value": _json_safe(d.get("ns_value")),
                "winning_system": d.get("winning_system"),
            },
            reason=d.get("reason"), recorded_at=now,
        )
    session.flush()

    # --- Transaction E: guarded completion (actual == expected) ---------
    mark_run_completed(
        session, tenant_id=tenant_id, reconciliation_run_id=run_id,
        completed_at=run_timestamp,
    )
    session.flush()
    return run_id, True


def run_and_persist(session, *, tenant_id: str = DEFAULT_TENANT, now: datetime | None = None) -> dict:
    """Load the CSV exports, persist a run, and rebuild the projection.

    This is the whole batch path, DB-backed: it reuses reconcile.py's loader,
    joiner, and run-timestamp logic so a persisted run sees exactly what the
    file-based run sees. Returns a small summary.
    """
    import reconcile

    data = reconcile.load_data()
    contract = data["contract"]
    reconcile._set_run_timestamp(contract)  # sets reconcile.RUN_TIMESTAMP
    run_timestamp = reconcile.RUN_TIMESTAMP

    joined = reconcile.join_records(data["sf_df"], data["ns_df"], "opportunity_id")
    salesforce_bytes = reconcile.SALESFORCE_CSV.read_bytes()
    netsuite_bytes = reconcile.NETSUITE_CSV.read_bytes()

    run_id, created = persist_run(
        session, joined=joined, contract=contract, run_timestamp=run_timestamp,
        salesforce_bytes=salesforce_bytes, netsuite_bytes=netsuite_bytes,
        tenant_id=tenant_id, now=now,
    )
    summary = rebuild_incidents(
        session, tenant_id=tenant_id, contract=contract,
        now=now or datetime.now(timezone.utc),
    )
    return {
        "run_id": str(run_id),
        "created": created,
        "status": "completed",
        "input_cutoff": run_timestamp,
        **summary,
    }
