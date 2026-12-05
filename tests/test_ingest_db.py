"""
End-to-end tests of the persistence layer (db/ingest.py) against PostgreSQL.

They run the project's 14-opportunity demonstration dataset through the whole
DB-backed path — load, join, evaluate, classify, persist, rebuild — and assert
the properties the design review asked for before Stage 2:

  * a run fills the evidence tables and produces incidents;
  * an identical re-run is idempotent (a retry, not a duplicate observation);
  * a new input cutoff is a genuinely new observation;
  * a failure during persistence or during the projection rebuild leaves no
    partially committed state (atomic execution).
"""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

import rules
import db.ingest as ingest
from db.ingest import persist_run, run_and_persist
from db.models import (
    classification_decisions,
    concept_evaluations,
    incidents,
    observations,
    reconciliation_runs,
)

TENANT = "demo"


def _count(session, table):
    return session.execute(
        select(func.count()).select_from(table).where(table.c.tenant_id == TENANT)
    ).scalar_one()


def _demo_inputs():
    """The bundled demonstration fixtures, loaded and joined exactly as the
    batch runner does. Returns (joined, contract, cutoff, sf_bytes, ns_bytes)."""
    import reconcile

    data = reconcile.load_data()
    contract = data["contract"]
    reconcile._set_run_timestamp(contract)
    joined = reconcile.join_records(data["sf_df"], data["ns_df"], "opportunity_id")
    return (
        joined, contract, reconcile.RUN_TIMESTAMP,
        reconcile.SALESFORCE_CSV.read_bytes(), reconcile.NETSUITE_CSV.read_bytes(),
    )


class _Boom(Exception):
    pass


def _boom(*args, **kwargs):
    raise _Boom("injected failure")


def test_run_and_persist_fills_evidence_and_incidents(db_session):
    summary = run_and_persist(db_session, tenant_id=TENANT)

    # The run exists and completed (the guarded write only passes when every
    # expected evaluation was recorded).
    run = db_session.execute(
        select(reconciliation_runs).where(reconciliation_runs.c.tenant_id == TENANT)
    ).mappings().one()
    assert run["status"] == "completed"

    # Every expected (opportunity, concept) got exactly one evaluation.
    assert _count(db_session, concept_evaluations) == run["expected_evaluation_count"]

    # Observations, decisions, and incidents all landed.
    assert _count(db_session, observations) > 0
    assert _count(db_session, classification_decisions) > 0
    assert _count(db_session, incidents) > 0
    assert summary["incident_keys"] > 0

    # Spot-check a known discrepancy from the demonstration dataset: OPP-010's
    # contract value disagrees (SF 480k vs NS 500k), so its incident must exist.
    opp10_key = rules.canonical_incident_key(
        {"opportunity_id": "OPP-010", "concept": "contract_value", "bucket": "shared_field"}
    )
    keys = {
        r["incident_key"]
        for r in db_session.execute(
            select(incidents.c.incident_key).where(incidents.c.tenant_id == TENANT)
        ).mappings().all()
    }
    assert opp10_key in keys


def test_identical_rerun_is_idempotent(db_session):
    """Same inputs, same cutoff, same ruleset is a retry: it returns the
    existing run rather than duplicating evidence."""
    run_and_persist(db_session, tenant_id=TENANT)
    first_incidents = _count(db_session, incidents)
    run_and_persist(db_session, tenant_id=TENANT)

    assert _count(db_session, reconciliation_runs) == 1  # retry collapsed
    assert _count(db_session, incidents) == first_incidents


def test_new_cutoff_is_a_new_observation(db_session):
    """Identical source data at a later cutoff is a new observation in time,
    so it is a distinct run, not a retry."""
    joined, contract, cutoff, sf, ns = _demo_inputs()
    persist_run(
        db_session, joined=joined, contract=contract, run_timestamp=cutoff,
        salesforce_bytes=sf, netsuite_bytes=ns, tenant_id=TENANT,
    )
    persist_run(
        db_session, joined=joined, contract=contract,
        run_timestamp=cutoff + timedelta(days=1),
        salesforce_bytes=sf, netsuite_bytes=ns, tenant_id=TENANT,
    )
    assert _count(db_session, reconciliation_runs) == 2


def test_failed_persistence_leaves_no_rows(db_session, monkeypatch):
    """A failure after observations and evaluations are written rolls the whole
    run back: no run, no observations, no evaluations."""
    joined, contract, cutoff, sf, ns = _demo_inputs()
    monkeypatch.setattr(ingest, "insert_classification_decision", _boom)

    with pytest.raises(_Boom):
        with db_session.begin_nested():  # savepoint; rolls back on the exception
            persist_run(
                db_session, joined=joined, contract=contract, run_timestamp=cutoff,
                salesforce_bytes=sf, netsuite_bytes=ns, tenant_id=TENANT,
            )

    assert _count(db_session, reconciliation_runs) == 0
    assert _count(db_session, observations) == 0
    assert _count(db_session, concept_evaluations) == 0


def test_failed_rebuild_leaves_no_rows(db_session, monkeypatch):
    """The projection rebuild shares the run's transaction, so a failure there
    rolls back the just-persisted run too."""
    monkeypatch.setattr(ingest, "rebuild_incidents", _boom)

    with pytest.raises(_Boom):
        with db_session.begin_nested():
            run_and_persist(db_session, tenant_id=TENANT)

    assert _count(db_session, reconciliation_runs) == 0
    assert _count(db_session, incidents) == 0
