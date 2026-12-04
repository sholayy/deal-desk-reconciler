"""
End-to-end test of the incident lifecycle rebuild against PostgreSQL.

It writes real evidence with the Increment 2a helpers across several
completed runs, records resolution and verification events, rebuilds the
projection, and asserts the persisted incidents. The pure logic is covered
by test_lifecycle.py; this proves the database read, the evidence-to-key
mapping, and the idempotent write hang together.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from db.models import (
    incident_occurrences,
    incidents,
    resolution_events,
    verification_events,
)
from db.projection import rebuild_incidents
from db.writes import (
    insert_classification_decision,
    insert_concept_evaluation,
    insert_run_observation,
    insert_run_with_manifest_and_expected,
    mark_run_completed,
)
from rules import canonical_incident_key


TENANT = "acme"
OPP = "OPP-1"
SF = b"salesforce-export"
NS = b"mission-control-export"
RULESET = "v1"
FIELD_CONCEPTS = [
    "customer_name", "commercial_approval_status", "opportunity_owner",
    "stage", "delivery_squad", "kickoff_date", "project_status",
    "program_lead", "contract_value", "handoff_flag",
]
ALL_CONCEPTS = FIELD_CONCEPTS + ["record_presence"]
INCIDENT_KEY = canonical_incident_key(
    {"opportunity_id": OPP, "concept": "contract_value", "bucket": "shared_field"}
)
_BASE = datetime(2026, 11, 1, tzinfo=timezone.utc)
_CONTRACT = yaml.safe_load(
    (Path(__file__).resolve().parent.parent / "contract.yaml").read_text()
)


def _day(n):
    return _BASE + timedelta(days=n)


def _completed_run(session, *, cutoff, target_outcome):
    """One completed run: contract_value gets target_outcome, everything
    else matches. Returns the decision id (for a MISMATCH) or None."""
    run_id = insert_run_with_manifest_and_expected(
        session, tenant_id=TENANT, started_at=cutoff, input_cutoff=cutoff,
        ruleset_version=RULESET, salesforce_input_bytes=SF,
        netsuite_input_bytes=NS,
        manifest_rows=[{
            "opportunity_id": OPP,
            "present_in_salesforce": True,
            "present_in_netsuite": True,
        }],
        concepts=ALL_CONCEPTS,
    )
    session.flush()
    sf = insert_run_observation(
        session, tenant_id=TENANT, reconciliation_run_id=run_id,
        source="salesforce", opportunity_id=OPP, observed_at=cutoff,
        snapshot={}, source_input_bytes=SF,
    )
    ns = insert_run_observation(
        session, tenant_id=TENANT, reconciliation_run_id=run_id,
        source="netsuite", opportunity_id=OPP, observed_at=cutoff,
        snapshot={}, source_input_bytes=NS,
    )
    session.flush()

    decision_id = None
    for concept in ALL_CONCEPTS:
        if concept == "record_presence":
            insert_concept_evaluation(
                session, tenant_id=TENANT, reconciliation_run_id=run_id,
                opportunity_id=OPP, concept=concept, outcome="BOTH_PRESENT",
                evaluated_at=cutoff,
            )
        elif concept == "contract_value":
            if target_outcome in ("MATCH", "MISMATCH"):
                eid = insert_concept_evaluation(
                    session, tenant_id=TENANT, reconciliation_run_id=run_id,
                    opportunity_id=OPP, concept=concept, outcome=target_outcome,
                    evaluated_at=cutoff, sf_observation_id=sf, ns_observation_id=ns,
                )
            else:  # INSUFFICIENT_EVIDENCE / NOT_EVALUATED
                eid = insert_concept_evaluation(
                    session, tenant_id=TENANT, reconciliation_run_id=run_id,
                    opportunity_id=OPP, concept=concept, outcome=target_outcome,
                    evaluated_at=cutoff,
                )
            session.flush()
            if target_outcome == "MISMATCH":
                decision_id = insert_classification_decision(
                    session, tenant_id=TENANT, reconciliation_run_id=run_id,
                    opportunity_id=OPP, evaluation_id=eid,
                    incident_key=INCIDENT_KEY, bucket="shared_field",
                    action="auto_correct", concept="contract_value",
                )
        else:
            insert_concept_evaluation(
                session, tenant_id=TENANT, reconciliation_run_id=run_id,
                opportunity_id=OPP, concept=concept, outcome="MATCH",
                evaluated_at=cutoff, sf_observation_id=sf, ns_observation_id=ns,
            )
        session.flush()

    mark_run_completed(
        session, tenant_id=TENANT, reconciliation_run_id=run_id, completed_at=cutoff,
    )
    session.flush()
    return decision_id


def _incidents(session):
    return session.execute(
        select(incidents).where(incidents.c.tenant_id == TENANT)
    ).mappings().all()


def _rebuild(session, now):
    return rebuild_incidents(session, tenant_id=TENANT, contract=_CONTRACT, now=now)


def test_detection_then_clean_corrects(db_session):
    _completed_run(db_session, cutoff=_day(1), target_outcome="MISMATCH")
    _completed_run(db_session, cutoff=_day(2), target_outcome="MATCH")
    _rebuild(db_session, _day(3))

    rows = _incidents(db_session)
    assert len(rows) == 1
    inc = rows[0]
    assert inc["incident_key"] == INCIDENT_KEY
    assert inc["state"] == "corrected"
    assert inc["first_clean_at"] == _day(2)
    assert inc["clean_count"] == 1
    occ = db_session.execute(
        select(incident_occurrences).where(
            incident_occurrences.c.incident_id == inc["id"]
        )
    ).mappings().all()
    assert len(occ) == 1  # the one detection


def test_claim_plus_threshold_cleans_sustains(db_session):
    from db.models import resolution_events, verification_events
    import uuid

    _completed_run(db_session, cutoff=_day(1), target_outcome="MISMATCH")
    # operator claims a fix, then a colleague verifies it
    res_id = uuid.uuid4()
    db_session.execute(resolution_events.insert().values(
        id=res_id, tenant_id=TENANT, incident_key=INCIDENT_KEY, actor="alice",
        resolved_at=_day(2), recorded_at=_day(2),
    ))
    db_session.execute(verification_events.insert().values(
        id=uuid.uuid4(), tenant_id=TENANT, resolution_event_id=res_id,
        resolution_actor="alice", actor="bob", verified_at=_day(3),
        recorded_at=_day(3),
    ))
    for n in (4, 5, 6):
        _completed_run(db_session, cutoff=_day(n), target_outcome="MATCH")
    _rebuild(db_session, _day(7))

    inc = _incidents(db_session)[0]
    assert inc["state"] == "sustained"
    assert inc["clean_count"] == 3
    assert inc["correction_sustained_at"] == _day(6)
    assert inc["resolution_event_id"] == res_id
    assert inc["verification_event_id"] is not None


def test_no_evidence_run_does_not_close(db_session):
    _completed_run(db_session, cutoff=_day(1), target_outcome="MISMATCH")
    _completed_run(db_session, cutoff=_day(2), target_outcome="INSUFFICIENT_EVIDENCE")
    _rebuild(db_session, _day(3))

    inc = _incidents(db_session)[0]
    assert inc["state"] == "open"
    assert inc["first_clean_at"] is None


def test_rebuild_is_idempotent(db_session):
    _completed_run(db_session, cutoff=_day(1), target_outcome="MISMATCH")
    _completed_run(db_session, cutoff=_day(2), target_outcome="MATCH")
    _completed_run(db_session, cutoff=_day(3), target_outcome="MISMATCH")  # recurrence

    def snapshot():
        incs = [dict(r) for r in _incidents(db_session)]
        occs = [
            dict(r) for r in db_session.execute(
                select(incident_occurrences).where(
                    incident_occurrences.c.tenant_id == TENANT
                )
            ).mappings().all()
        ]
        key = lambda d: str(d["id"])
        return (sorted(incs, key=key), sorted(occs, key=key))

    _rebuild(db_session, _day(4))
    first = snapshot()
    _rebuild(db_session, _day(4))
    second = snapshot()
    assert first == second
    assert len(first[0]) == 2  # two episodes: corrected, then recurrence


def test_verification_cannot_be_attached_by_the_claimant(db_session):
    """ADR 0006: independent verification requires a different actor. The
    database refuses a verifier equal to the claimant."""
    import uuid

    res_id = uuid.uuid4()
    db_session.execute(resolution_events.insert().values(
        id=res_id, tenant_id=TENANT, incident_key=INCIDENT_KEY, actor="alice",
        resolved_at=_day(1), recorded_at=_day(1),
    ))
    db_session.flush()
    with pytest.raises(IntegrityError):
        db_session.execute(verification_events.insert().values(
            id=uuid.uuid4(), tenant_id=TENANT, resolution_event_id=res_id,
            resolution_actor="alice", actor="alice", verified_at=_day(2),
            recorded_at=_day(2),
        ))
        db_session.flush()
