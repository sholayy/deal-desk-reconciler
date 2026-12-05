"""
End-to-end test of the persistence layer (db/ingest.py) against PostgreSQL.

It runs the real CSV exports through the whole DB-backed path — load, join,
evaluate, classify, persist, rebuild — and asserts that a run actually fills
the evidence tables and produces incidents. This is the test that proves the
batch engine and the evidence/lifecycle layers are now connected, not just
individually built.
"""
from __future__ import annotations

from sqlalchemy import func, select

import rules
from db.ingest import run_and_persist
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


def test_run_and_persist_fills_evidence_and_incidents(db_session):
    summary = run_and_persist(db_session, tenant_id=TENANT)

    # The run exists and completed (the guarded write only passes when every
    # expected evaluation was recorded).
    run = db_session.execute(
        select(reconciliation_runs).where(reconciliation_runs.c.tenant_id == TENANT)
    ).mappings().one()
    assert run["status"] == "completed"

    # Every expected (opportunity, concept) got exactly one evaluation.
    assert _count(session=db_session, table=concept_evaluations) == run["expected_evaluation_count"]

    # Observations, decisions, and incidents all landed.
    assert _count(session=db_session, table=observations) > 0
    assert _count(session=db_session, table=classification_decisions) > 0
    assert _count(session=db_session, table=incidents) > 0
    assert summary["incident_keys"] > 0

    # Spot-check a known discrepancy from the demo data: OPP-010's contract
    # value disagrees (SF 480k vs NS 500k), so its incident must exist.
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


def test_run_and_persist_is_rerunnable(db_session):
    """A second run writes a second reconciliation_run and the projection
    rebuilds without duplicating incidents (idempotent rebuild)."""
    run_and_persist(db_session, tenant_id=TENANT)
    first_incidents = _count(session=db_session, table=incidents)
    run_and_persist(db_session, tenant_id=TENANT)

    runs = _count(session=db_session, table=reconciliation_runs)
    assert runs == 2
    # Same evidence each run, so the rebuilt projection holds the same incidents.
    assert _count(session=db_session, table=incidents) == first_incidents
