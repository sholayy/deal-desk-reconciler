"""
Rebuild the incident lifecycle projection from durable evidence.

This is the database-facing half of Increment 2b. It reads completed-run
evidence (classification decisions and concept evaluations) plus the
operator's resolution and verification events, hands them to the pure
projector in lifecycle.py, and writes the resulting episodes and
occurrences.

A rebuild is idempotent: it deletes the tenant's projection and re-derives
it. Because episode and occurrence identifiers are deterministic UUIDv5s,
the same evidence and policy reproduce byte-identical rows every time, so
the projection can be dropped and rebuilt whenever without drift. It is a
view over evidence, never authoritative on its own.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

import lifecycle as lc
from db.models import (
    classification_decisions,
    concept_evaluations,
    incident_occurrences,
    incidents,
    reconciliation_runs,
    resolution_events,
    verification_events,
)

_DETECTION_OUTCOMES = frozenset({"MISMATCH", "ONE_SIDE"})
_CLEAN_OUTCOMES = frozenset({"MATCH", "BOTH_PRESENT"})
_NO_EVIDENCE_OUTCOMES = frozenset({"INSUFFICIENT_EVIDENCE", "NOT_EVALUATED"})


def rebuild_incidents(
    session: Session,
    *,
    tenant_id: str,
    contract: dict,
    now: datetime,
    policy: lc.Policy | None = None,
) -> dict:
    """Rebuild the tenant's incident projection from completed-run evidence.

    `contract` supplies the lifecycle policy (unless `policy` is given) and
    the contract-gap concept names. `now` stamps recorded_at on the written
    rows. Returns a summary count.
    """
    if policy is None:
        policy = lc.Policy.from_contract(contract)
    contract_gap_concepts = frozenset(contract.get("contract_gaps", {}).keys())

    run_order = _completed_run_order(session, tenant_id)
    grouped = _assemble(session, tenant_id, run_order, contract_gap_concepts)
    episodes = lc.project_incidents(tenant_id, grouped, policy=policy)
    _persist(session, tenant_id, episodes, now)

    return {
        "incident_keys": len(grouped),
        "episodes": len(episodes),
        "occurrences": sum(len(e.occurrences) for e in episodes),
    }


def _completed_run_order(session, tenant_id):
    """Map each completed run to its canonical order key (ADR 0006)."""
    rows = session.execute(
        select(
            reconciliation_runs.c.id,
            reconciliation_runs.c.input_cutoff,
            reconciliation_runs.c.started_at,
        ).where(
            reconciliation_runs.c.tenant_id == tenant_id,
            reconciliation_runs.c.status == "completed",
        )
    ).all()
    return {r.id: (r.input_cutoff, r.started_at, str(r.id)) for r in rows}


def _assemble(session, tenant_id, run_order, contract_gap_concepts):
    """Build {incident_key: {sightings, resolutions, verifications}}."""
    grouped: dict[str, dict] = {}

    def group(key):
        return grouped.setdefault(
            key, {"sightings": [], "resolutions": [], "verifications": []}
        )

    # Detections: one per classification decision on a completed run.
    for d in session.execute(
        select(
            classification_decisions.c.id,
            classification_decisions.c.incident_key,
            classification_decisions.c.bucket,
            classification_decisions.c.action,
            classification_decisions.c.decided_at,
            classification_decisions.c.reconciliation_run_id,
        ).where(classification_decisions.c.tenant_id == tenant_id)
    ).all():
        if d.reconciliation_run_id not in run_order:
            continue
        group(d.incident_key)["sightings"].append(
            lc.Sighting(
                order_key=run_order[d.reconciliation_run_id],
                at=d.decided_at,
                kind=lc.DETECTION,
                decision_id=d.id,
                bucket=d.bucket,
                action=d.action,
            )
        )

    # Cleans and no-evidence: the remaining evaluations on completed runs.
    for e in session.execute(
        select(
            concept_evaluations.c.opportunity_id,
            concept_evaluations.c.concept,
            concept_evaluations.c.outcome,
            concept_evaluations.c.reconciliation_run_id,
        ).where(concept_evaluations.c.tenant_id == tenant_id)
    ).all():
        if e.reconciliation_run_id not in run_order:
            continue
        if e.outcome in _DETECTION_OUTCOMES:
            continue  # projected through its decision
        if e.outcome in _CLEAN_OUTCOMES:
            kind = lc.CLEAN
        elif e.outcome in _NO_EVIDENCE_OUTCOMES:
            kind = lc.NO_EVIDENCE
        else:
            continue
        at = run_order[e.reconciliation_run_id][0]
        for key in lc.incident_keys_for_evaluation(
            e.opportunity_id, e.concept,
            contract_gap_concepts=contract_gap_concepts,
        ):
            group(key)["sightings"].append(
                lc.Sighting(
                    order_key=run_order[e.reconciliation_run_id],
                    at=at,
                    kind=kind,
                )
            )

    # Resolution events, kept only for incidents the evidence produced.
    resolution_key: dict = {}
    for r in session.execute(
        select(
            resolution_events.c.id,
            resolution_events.c.incident_key,
            resolution_events.c.actor,
            resolution_events.c.resolved_at,
        ).where(resolution_events.c.tenant_id == tenant_id)
    ).all():
        if r.incident_key in grouped:
            grouped[r.incident_key]["resolutions"].append(
                lc.Resolution(id=r.id, actor=r.actor, at=r.resolved_at)
            )
            resolution_key[r.id] = r.incident_key

    # Verification events attach to the group of the resolution they cite.
    for v in session.execute(
        select(
            verification_events.c.id,
            verification_events.c.resolution_event_id,
            verification_events.c.actor,
            verification_events.c.verified_at,
        ).where(verification_events.c.tenant_id == tenant_id)
    ).all():
        key = resolution_key.get(v.resolution_event_id)
        if key is not None:
            grouped[key]["verifications"].append(
                lc.Verification(
                    id=v.id,
                    resolution_id=v.resolution_event_id,
                    actor=v.actor,
                    at=v.verified_at,
                )
            )

    return grouped


def _persist(session, tenant_id, episodes, now):
    """Idempotent write: drop the tenant's projection, re-insert it."""
    session.execute(
        delete(incident_occurrences).where(
            incident_occurrences.c.tenant_id == tenant_id
        )
    )
    session.execute(
        delete(incidents).where(incidents.c.tenant_id == tenant_id)
    )

    for ep in episodes:
        session.execute(
            insert(incidents).values(
                id=ep.id,
                tenant_id=ep.tenant_id,
                incident_key=ep.incident_key,
                episode_number=ep.episode_number,
                lifecycle_policy_version=ep.lifecycle_policy_version,
                state=ep.state,
                opened_at=ep.opened_at,
                last_detected_at=ep.last_detected_at,
                first_clean_at=ep.first_clean_at,
                correction_sustained_at=ep.correction_sustained_at,
                clean_count=ep.clean_count,
                resolution_event_id=ep.resolution_id,
                claim_contradicted=ep.claim_contradicted,
                verification_event_id=ep.verification_id,
                recorded_at=now,
            )
        )
        if ep.occurrences:
            session.execute(
                insert(incident_occurrences),
                [
                    {
                        "id": o.id,
                        "tenant_id": tenant_id,
                        "incident_id": ep.id,
                        "decision_id": o.decision_id,
                        "detected_at": o.detected_at,
                        "bucket": o.bucket,
                        "action": o.action,
                        "recorded_at": now,
                    }
                    for o in ep.occurrences
                ],
            )
