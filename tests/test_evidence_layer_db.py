"""
Adversarial PostgreSQL tests for the Phase 2 Increment 2a evidence layer
(ADR 0006). These exercise the evidence-backed write helpers and the
database constraints together, against a real PostgreSQL. The pure
functions are covered by test_evidence_layer.py; this file is the
sign-off gate ADR 0006 named: proof that the schema and the write
boundary actually reject what they claim to reject.

Each test maps to one line of that gate: unexpected and duplicate
evaluations, wrong source/tenant/run references, incomplete completion,
nullable observation references, invalid or excluded outcomes, ineligible
decisions, ruleset and cutoff mismatches, a changed-input retry, and a
rolled-back Transaction B that leaves the run 'started'.

Every test uses the db_session fixture, which wraps the test in one
transaction and rolls it back on teardown, so no test pollutes the next.
Where a test must read state after a deliberate failure, it uses a
SAVEPOINT (begin_nested) so only the failing step is undone.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, insert, inspect, select
from sqlalchemy.exc import IntegrityError

from db.models import (
    classification_decisions,
    concept_evaluations,
    reconciliation_runs,
)
from db.writes import (
    EvidenceIntegrityError,
    insert_classification_decision,
    insert_concept_evaluation,
    insert_run_observation,
    insert_run_with_manifest_and_expected,
    lock_run_for_update,
    mark_run_completed,
)


TENANT = "evidence-tenant"
CUTOFF = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)
RULESET = "v1"
SF_BYTES = b"salesforce-export-v1"
MC_BYTES = b"mission-control-export-v1"

# The ten field concepts plus the record-presence pseudo-concept, matching
# the v1 ruleset seeded by migration 0002.
FIELD_CONCEPTS = [
    "customer_name", "commercial_approval_status", "opportunity_owner",
    "stage", "delivery_squad", "kickoff_date", "project_status",
    "program_lead", "contract_value", "handoff_flag",
]
ALL_CONCEPTS = FIELD_CONCEPTS + ["record_presence"]


# -------------------------------------------------------------------
# Builders — keep each test about the one thing it is testing
# -------------------------------------------------------------------

def _start_run(
    session, *, opps=("OPP-1",), concepts=ALL_CONCEPTS,
    present_sf=True, present_mc=True, sf_bytes=SF_BYTES, mc_bytes=MC_BYTES,
):
    """Transaction A: a started run with its manifest and expected grid."""
    manifest = [
        {
            "opportunity_id": o,
            "present_in_salesforce": present_sf,
            "present_in_mission_control": present_mc,
        }
        for o in opps
    ]
    run_id = insert_run_with_manifest_and_expected(
        session, tenant_id=TENANT, started_at=NOW, input_cutoff=CUTOFF,
        ruleset_version=RULESET, salesforce_input_bytes=sf_bytes,
        mission_control_input_bytes=mc_bytes, manifest_rows=manifest,
        concepts=list(concepts),
    )
    session.flush()
    return run_id


def _obs(session, run_id, source, opp="OPP-1"):
    """One hash-verified observation for a source."""
    raw = SF_BYTES if source == "salesforce" else MC_BYTES
    oid = insert_run_observation(
        session, tenant_id=TENANT, reconciliation_run_id=run_id, source=source,
        opportunity_id=opp, observed_at=NOW, snapshot={"src": source},
        source_input_bytes=raw,
    )
    session.flush()
    return oid


def _field_eval(session, run_id, concept, outcome, sf, mc, opp="OPP-1"):
    eid = insert_concept_evaluation(
        session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id=opp, concept=concept, outcome=outcome, evaluated_at=NOW,
        sf_observation_id=sf, mc_observation_id=mc,
    )
    session.flush()
    return eid


# -------------------------------------------------------------------
# Migration shape
# -------------------------------------------------------------------

def test_migration_created_evidence_schema(test_engine):
    """0002 brings up the five evidence tables the write path depends on."""
    tables = set(inspect(test_engine).get_table_names())
    assert {
        "ruleset_concepts", "run_input_manifest", "run_expected_evaluations",
        "concept_evaluations", "classification_decisions",
    }.issubset(tables)


# -------------------------------------------------------------------
# Happy path: a complete, evidence-backed run
# -------------------------------------------------------------------

def test_full_evidence_run_completes(db_session):
    """
    The positive control. One opportunity present in both systems, every
    concept evaluated once, a decision for the single mismatch, and a
    guarded completion that passes because actual equals expected.
    """
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")

    for concept in FIELD_CONCEPTS:
        outcome = "MISMATCH" if concept == "contract_value" else "MATCH"
        _field_eval(db_session, run_id, concept, outcome, sf, mc)
    insert_concept_evaluation(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", concept="record_presence",
        outcome="BOTH_PRESENT", evaluated_at=NOW,
    )
    db_session.flush()

    mismatch_id = db_session.execute(
        select(concept_evaluations.c.id).where(
            concept_evaluations.c.reconciliation_run_id == run_id,
            concept_evaluations.c.concept == "contract_value",
        )
    ).scalar_one()
    insert_classification_decision(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", evaluation_id=mismatch_id,
        incident_key="OPP-1|field_discrepancy|contract_value",
        bucket="shared_field", action="auto_correct", concept="contract_value",
        rule_applied="recency", root_cause="sync_lag_or_process_gap",
    )
    db_session.flush()

    mark_run_completed(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        completed_at=NOW,
    )
    db_session.flush()

    status = db_session.execute(
        select(reconciliation_runs.c.status).where(
            reconciliation_runs.c.id == run_id
        )
    ).scalar_one()
    assert status == "completed"


# -------------------------------------------------------------------
# Transaction A: manifest and expected grid
# -------------------------------------------------------------------

def test_manifest_duplicate_opportunity_rejected(db_session):
    with pytest.raises(EvidenceIntegrityError, match="Duplicate opportunity"):
        insert_run_with_manifest_and_expected(
            db_session, tenant_id=TENANT, started_at=NOW, input_cutoff=CUTOFF,
            ruleset_version=RULESET, salesforce_input_bytes=SF_BYTES,
            mission_control_input_bytes=MC_BYTES,
            manifest_rows=[
                {"opportunity_id": "OPP-1", "present_in_salesforce": True,
                 "present_in_mission_control": False},
                {"opportunity_id": "OPP-1", "present_in_salesforce": False,
                 "present_in_mission_control": True},
            ],
            concepts=["customer_name"],
        )


def test_manifest_present_in_neither_rejected(db_session):
    with pytest.raises(EvidenceIntegrityError, match="neither source"):
        insert_run_with_manifest_and_expected(
            db_session, tenant_id=TENANT, started_at=NOW, input_cutoff=CUTOFF,
            ruleset_version=RULESET, salesforce_input_bytes=SF_BYTES,
            mission_control_input_bytes=MC_BYTES,
            manifest_rows=[
                {"opportunity_id": "OPP-9", "present_in_salesforce": False,
                 "present_in_mission_control": False},
            ],
            concepts=["customer_name"],
        )


def test_expected_count_is_manifest_times_concepts(db_session):
    run_id = _start_run(db_session, opps=("OPP-1", "OPP-2"))  # 2 opps x 11
    count = db_session.execute(
        select(reconciliation_runs.c.expected_evaluation_count).where(
            reconciliation_runs.c.id == run_id
        )
    ).scalar_one()
    assert count == 2 * len(ALL_CONCEPTS)


def test_unseeded_concept_rejected_by_db(db_session):
    """
    An expected row for a concept the ruleset does not contain violates the
    FK into ruleset_concepts. Schema and SOP cannot drift apart silently.
    """
    with pytest.raises(IntegrityError):
        _start_run(db_session, concepts=["customer_name", "not_a_real_concept"])


# -------------------------------------------------------------------
# Transaction B: observations and input-hash binding
# -------------------------------------------------------------------

def test_observation_hash_mismatch_rejected(db_session):
    """A changed input between Transaction A and B is caught by the hash."""
    run_id = _start_run(db_session)
    with pytest.raises(EvidenceIntegrityError, match="does not match"):
        insert_run_observation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            source="salesforce", opportunity_id="OPP-1", observed_at=NOW,
            snapshot={}, source_input_bytes=b"a-different-salesforce-export",
        )


def test_observation_unknown_source_rejected(db_session):
    run_id = _start_run(db_session)
    with pytest.raises(EvidenceIntegrityError, match="source must be"):
        insert_run_observation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            source="manual", opportunity_id="OPP-1", observed_at=NOW,
            snapshot={}, source_input_bytes=SF_BYTES,
        )


def test_observation_for_source_without_run_hash_rejected(db_session):
    """A run that ingested no Mission Control bytes cannot bind an MC observation."""
    run_id = _start_run(db_session, mc_bytes=None)
    with pytest.raises(EvidenceIntegrityError, match="recorded no mission_control"):
        insert_run_observation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            source="mission_control", opportunity_id="OPP-1", observed_at=NOW,
            snapshot={}, source_input_bytes=MC_BYTES,
        )


# -------------------------------------------------------------------
# Concept evaluations: detect
# -------------------------------------------------------------------

def test_unexpected_evaluation_rejected_by_db(db_session):
    """An evaluation for an opportunity outside the manifest has no expected row."""
    run_id = _start_run(db_session)
    with pytest.raises(IntegrityError):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-NOT-IN-MANIFEST", concept="customer_name",
            outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
        )


def test_duplicate_evaluation_rejected_by_db(db_session):
    run_id = _start_run(db_session)
    insert_concept_evaluation(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", concept="customer_name",
        outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
    )
    db_session.flush()
    with pytest.raises(IntegrityError):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="customer_name",
            outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
        )


def test_match_requires_both_observations(db_session):
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    with pytest.raises(EvidenceIntegrityError, match="requires both"):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="customer_name", outcome="MATCH",
            evaluated_at=NOW, sf_observation_id=sf,  # mc missing
        )


def test_presence_outcome_on_field_concept_rejected(db_session):
    run_id = _start_run(db_session)
    with pytest.raises(EvidenceIntegrityError, match="not valid for concept"):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="customer_name",
            outcome="BOTH_PRESENT", evaluated_at=NOW,
        )


def test_field_outcome_on_record_presence_rejected(db_session):
    run_id = _start_run(db_session)
    with pytest.raises(EvidenceIntegrityError, match="not valid for concept"):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="record_presence", outcome="MATCH",
            evaluated_at=NOW,
        )


def test_presence_outcome_contradicting_manifest_rejected(db_session):
    """Manifest says both present, so ONE_SIDE is a lie the helper refuses."""
    run_id = _start_run(db_session, present_sf=True, present_mc=True)
    with pytest.raises(EvidenceIntegrityError, match="contradicts the manifest"):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="record_presence",
            outcome="ONE_SIDE", evaluated_at=NOW,
        )


def test_evaluation_wrong_source_reference_rejected_by_db(db_session):
    """
    The generated source discriminator forces sf_observation_id to point at
    a salesforce observation. Swapping the two ids fails the composite FK.
    """
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    with pytest.raises(IntegrityError):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", concept="customer_name", outcome="MATCH",
            evaluated_at=NOW, sf_observation_id=mc, mc_observation_id=sf,
        )


def test_evaluation_cross_run_observation_rejected_by_db(db_session):
    """An evaluation in run B cannot cite an observation that belongs to run A."""
    run_a = _start_run(db_session)
    sf_a = _obs(db_session, run_a, "salesforce")
    run_b = _start_run(db_session)
    mc_b = _obs(db_session, run_b, "mission_control")
    with pytest.raises(IntegrityError):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_b,
            opportunity_id="OPP-1", concept="customer_name", outcome="MATCH",
            evaluated_at=NOW, sf_observation_id=sf_a, mc_observation_id=mc_b,
        )


def test_insufficient_evidence_allows_null_observations(db_session):
    """INSUFFICIENT_EVIDENCE is the honest outcome when a side has no value."""
    run_id = _start_run(db_session)
    eid = insert_concept_evaluation(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", concept="program_lead",
        outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
        detail={"reason": "program_lead blank in Mission Control"},
    )
    db_session.flush()
    row = db_session.execute(
        select(concept_evaluations).where(concept_evaluations.c.id == eid)
    ).mappings().one()
    assert row["sf_observation_id"] is None
    assert row["mc_observation_id"] is None


# -------------------------------------------------------------------
# Classification decisions: establish cause, propose only
# -------------------------------------------------------------------

def test_decision_on_ineligible_outcome_rejected(db_session):
    """A MATCH is agreement, not a disagreement, so it earns no decision."""
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    match_id = _field_eval(db_session, run_id, "customer_name", "MATCH", sf, mc)
    with pytest.raises(EvidenceIntegrityError, match="not eligible"):
        insert_classification_decision(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", evaluation_id=match_id, incident_key="K1",
            bucket="owned_field", action="auto_correct", concept="customer_name",
        )


def test_decision_bad_bucket_rejected(db_session):
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    mis = _field_eval(db_session, run_id, "contract_value", "MISMATCH", sf, mc)
    with pytest.raises(EvidenceIntegrityError, match="Unknown bucket"):
        insert_classification_decision(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", evaluation_id=mis, incident_key="K1",
            bucket="made_up_bucket", action="flag",
        )


def test_decision_scope_mismatch_rejected(db_session):
    """A decision must cite an evaluation from its own opportunity."""
    run_id = _start_run(db_session, opps=("OPP-1", "OPP-2"))
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    mis = _field_eval(db_session, run_id, "contract_value", "MISMATCH", sf, mc)  # OPP-1
    with pytest.raises(EvidenceIntegrityError, match="does not match"):
        insert_classification_decision(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-2", evaluation_id=mis, incident_key="K1",
            bucket="shared_field", action="auto_correct",
        )


def test_duplicate_incident_key_rejected_by_db(db_session):
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    e1 = _field_eval(db_session, run_id, "contract_value", "MISMATCH", sf, mc)
    e2 = _field_eval(db_session, run_id, "stage", "MISMATCH", sf, mc)
    insert_classification_decision(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", evaluation_id=e1, incident_key="SAME-KEY",
        bucket="shared_field", action="auto_correct",
    )
    db_session.flush()
    with pytest.raises(IntegrityError):
        insert_classification_decision(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-1", evaluation_id=e2, incident_key="SAME-KEY",
            bucket="owned_field", action="flag",
        )


def test_decision_wrong_cutoff_rejected_by_db(db_session):
    """
    The composite FK pins a decision's decided_at to the run's input_cutoff.
    A raw insert that bypasses the helper and uses a different cutoff fails.
    """
    run_id = _start_run(db_session)
    sf = _obs(db_session, run_id, "salesforce")
    mc = _obs(db_session, run_id, "mission_control")
    mis = _field_eval(db_session, run_id, "contract_value", "MISMATCH", sf, mc)
    with pytest.raises(IntegrityError):
        db_session.execute(
            insert(classification_decisions).values(
                id=uuid.uuid4(), tenant_id=TENANT, reconciliation_run_id=run_id,
                opportunity_id="OPP-1", concept="contract_value",
                evaluation_id=mis,
                decided_at=datetime(2025, 1, 1, tzinfo=timezone.utc),  # != cutoff
                ruleset_version=RULESET, incident_key="K-CUTOFF",
                bucket="shared_field", action="auto_correct", recorded_at=NOW,
            )
        )
        db_session.flush()


# -------------------------------------------------------------------
# Guarded completion
# -------------------------------------------------------------------

def test_mark_run_completed_blocks_incomplete(db_session):
    """Fewer evaluations than expected keeps the run 'started'."""
    run_id = _start_run(db_session)  # expects 11
    insert_concept_evaluation(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", concept="customer_name",
        outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
    )
    db_session.flush()
    with pytest.raises(EvidenceIntegrityError, match="incomplete run"):
        mark_run_completed(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            completed_at=NOW,
        )
    status = db_session.execute(
        select(reconciliation_runs.c.status).where(
            reconciliation_runs.c.id == run_id
        )
    ).scalar_one()
    assert status == "started"


def test_mark_run_completed_rejects_double_complete(db_session):
    """A one-opportunity, one-concept run completes once, then refuses again."""
    run_id = _start_run(db_session, concepts=["record_presence"])  # expects 1
    insert_concept_evaluation(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
        opportunity_id="OPP-1", concept="record_presence",
        outcome="BOTH_PRESENT", evaluated_at=NOW,
    )
    db_session.flush()
    mark_run_completed(
        db_session, tenant_id=TENANT, reconciliation_run_id=run_id, completed_at=NOW,
    )
    db_session.flush()
    with pytest.raises(EvidenceIntegrityError, match="not 'started'"):
        mark_run_completed(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            completed_at=NOW,
        )


def test_lock_run_for_update_missing_run_rejected(db_session):
    with pytest.raises(EvidenceIntegrityError, match="not found"):
        lock_run_for_update(
            db_session, tenant_id=TENANT, reconciliation_run_id=uuid.uuid4(),
        )


# -------------------------------------------------------------------
# Rollback integrity
# -------------------------------------------------------------------

def test_failed_transaction_b_leaves_run_started(db_session):
    """
    Transaction A commits a 'started' run. A failure in Transaction B rolls
    back only B, so the run stays 'started' and no evidence persists. A
    SAVEPOINT stands in for B's transaction boundary.
    """
    run_id = _start_run(db_session)
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        insert_concept_evaluation(
            db_session, tenant_id=TENANT, reconciliation_run_id=run_id,
            opportunity_id="OPP-NOT-IN-MANIFEST", concept="customer_name",
            outcome="INSUFFICIENT_EVIDENCE", evaluated_at=NOW,
        )
    savepoint.rollback()

    status = db_session.execute(
        select(reconciliation_runs.c.status).where(
            reconciliation_runs.c.id == run_id
        )
    ).scalar_one()
    assert status == "started"
    evaluations = db_session.execute(
        select(func.count()).select_from(concept_evaluations).where(
            concept_evaluations.c.reconciliation_run_id == run_id
        )
    ).scalar_one()
    assert evaluations == 0
