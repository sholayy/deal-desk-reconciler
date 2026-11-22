"""
Validated write helpers for the Phase 2 Increment 1 and 2a tables.

The reviewer's correction patch required timezone-aware validation at the
application write boundary. PostgreSQL `timestamptz` does NOT reject naive
datetimes; it silently assumes UTC and stores a timezone-aware value. That
silent conversion masks bugs where the caller forgot to localize. The
helpers here reject naive datetimes before insert and raise `TypeError`
with a specific message naming the field.

These helpers also fill in defaults the schema does not enforce
(`received_at` and `recorded_at` default to `now()` in UTC if the caller
omits them).

Scope decision per the reviewer's additional finding: implementing these
helpers rather than narrowing the increment to schema + connections only.
Callers (Increment 2 projection builder, Increment 3 orchestrator) write
through these functions, not raw INSERT statements, so the validation
cannot be bypassed.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.orm import Session

from db.models import (
    classification_decisions,
    concept_evaluations,
    observations,
    reconciliation_runs,
    run_expected_evaluations,
    run_input_manifest,
    source_events,
)


class NaiveDatetimeError(TypeError):
    """Raised when a caller passes a naive datetime to a write helper."""


def _require_aware(name: str, value: datetime) -> datetime:
    if value.tzinfo is None:
        raise NaiveDatetimeError(
            f"Field '{name}' received a naive datetime. All timestamps "
            "entering the storage layer must be timezone-aware."
        )
    return value


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def insert_source_event(
    session: Session,
    *,
    tenant_id: str,
    source: str,
    source_event_id: str,
    event_type: str,
    occurred_at: datetime,
    payload: dict[str, Any],
    schema_version: str,
    received_at: datetime | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    Insert one source event. Raises `NaiveDatetimeError` if any datetime
    is naive. Returns the inserted event's id.
    """
    _require_aware("occurred_at", occurred_at)
    if received_at is None:
        received_at = _utc_now()
    else:
        _require_aware("received_at", received_at)
    event_id = id or uuid.uuid4()
    session.execute(
        insert(source_events).values(
            id=event_id,
            tenant_id=tenant_id,
            source=source,
            source_event_id=source_event_id,
            event_type=event_type,
            occurred_at=occurred_at,
            received_at=received_at,
            payload=payload,
            schema_version=schema_version,
        )
    )
    return event_id


def insert_reconciliation_run(
    session: Session,
    *,
    tenant_id: str,
    started_at: datetime,
    status: str,
    input_cutoff: datetime,
    ruleset_version: str,
    completed_at: datetime | None = None,
    notes: str | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    Insert one reconciliation run. Raises on naive datetimes or invalid
    status. Returns the inserted run's id.
    """
    _require_aware("started_at", started_at)
    _require_aware("input_cutoff", input_cutoff)
    if completed_at is not None:
        _require_aware("completed_at", completed_at)
    if status not in ("started", "completed", "failed"):
        raise ValueError(
            f"Invalid status '{status}'. Must be started|completed|failed."
        )
    run_id = id or uuid.uuid4()
    session.execute(
        insert(reconciliation_runs).values(
            id=run_id,
            tenant_id=tenant_id,
            started_at=started_at,
            completed_at=completed_at,
            status=status,
            input_cutoff=input_cutoff,
            ruleset_version=ruleset_version,
            notes=notes,
        )
    )
    return run_id


def insert_observation(
    session: Session,
    *,
    tenant_id: str,
    source: str,
    opportunity_id: str,
    observed_at: datetime,
    snapshot: dict[str, Any],
    recorded_at: datetime | None = None,
    reconciliation_run_id: uuid.UUID | None = None,
    source_record_id: str | None = None,
    source_version: str | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    Insert one observation. Raises on naive datetimes. Returns the
    inserted observation's id.
    """
    _require_aware("observed_at", observed_at)
    if recorded_at is None:
        recorded_at = _utc_now()
    else:
        _require_aware("recorded_at", recorded_at)
    obs_id = id or uuid.uuid4()
    session.execute(
        insert(observations).values(
            id=obs_id,
            tenant_id=tenant_id,
            source=source,
            opportunity_id=opportunity_id,
            observed_at=observed_at,
            recorded_at=recorded_at,
            snapshot=snapshot,
            source_record_id=source_record_id,
            source_version=source_version,
            reconciliation_run_id=reconciliation_run_id,
        )
    )
    return obs_id


# -------------------------------------------------------------------
# Phase 2 Increment 2a (ADR 0006) — evidence-backed write helpers
# -------------------------------------------------------------------
#
# These helpers persist the evidence layer. They keep the four operations
# of reconciliation separate, because conflating them is how silent
# "fixes" get written to systems of record:
#
#   1. DETECT     a discrepancy exists                 -> concept_evaluations
#   2. ESTABLISH  its cause / which side is
#                 authoritative                        -> classification_decisions
#   3. AUTHORIZE  a correction to a live system        -> deliberately NO code path
#   4. VERIFY     the correction resolved it           -> later clean evaluations
#
# A concept_evaluation records only that two records agree, differ, or
# could not be compared. It never decides which side is right. A
# classification_decision records a PROPOSED action and a root-cause
# hypothesis; it is never an applied write. Step 3 has no function here on
# purpose: a discrepancy proves the records differ, not which one should
# change, so authorizing a write to Salesforce or Mission Control stays a
# human (or a separate, auditable write-back layer's) decision.
#
# Vocabulary is defined locally rather than imported from rules.py. These
# sets mirror the CHECK constraints in db/models.py, which are the
# database's own contract for these columns. Keeping the persistence
# boundary independent of the pure evaluator means a change to the
# evaluator cannot silently widen what the storage layer will accept.

_FIELD_OUTCOMES = frozenset(
    {"MATCH", "MISMATCH", "INSUFFICIENT_EVIDENCE", "NOT_EVALUATED"}
)
_RECORD_PRESENCE_OUTCOMES = frozenset({"BOTH_PRESENT", "ONE_SIDE"})
_EVALUATION_OUTCOMES = _FIELD_OUTCOMES | _RECORD_PRESENCE_OUTCOMES
_RECORD_PRESENCE_CONCEPT = "record_presence"
_EVIDENCE_SOURCES = frozenset({"salesforce", "mission_control"})
_DECISION_BUCKETS = frozenset(
    {"owned_field", "shared_field", "contract_gap",
     "missing_record", "below_threshold"}
)
_DECISION_ACTIONS = frozenset({"auto_correct", "flag", "hold"})
# Only these two outcomes name a real disagreement, so only these may back
# a classification decision. MATCH / INSUFFICIENT_EVIDENCE / NOT_EVALUATED /
# BOTH_PRESENT describe agreement or non-comparison and get no decision.
_DECISION_ELIGIBLE_OUTCOMES = frozenset({"MISMATCH", "ONE_SIDE"})


class EvidenceIntegrityError(ValueError):
    """Raised when a write would violate an ADR 0006 evidence invariant
    that the database schema alone cannot express."""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fetch_run_scope(
    session: Session, tenant_id: str, reconciliation_run_id: uuid.UUID
):
    """Read the run fields the evidence helpers need, or raise if absent."""
    row = session.execute(
        select(
            reconciliation_runs.c.input_cutoff,
            reconciliation_runs.c.ruleset_version,
            reconciliation_runs.c.status,
            reconciliation_runs.c.salesforce_input_sha256,
            reconciliation_runs.c.mission_control_input_sha256,
            reconciliation_runs.c.expected_evaluation_count,
        ).where(
            reconciliation_runs.c.tenant_id == tenant_id,
            reconciliation_runs.c.id == reconciliation_run_id,
        )
    ).one_or_none()
    if row is None:
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} not found for tenant {tenant_id!r}."
        )
    return row


def insert_run_with_manifest_and_expected(
    session: Session,
    *,
    tenant_id: str,
    started_at: datetime,
    input_cutoff: datetime,
    ruleset_version: str,
    salesforce_input_bytes: bytes,
    mission_control_input_bytes: bytes | None,
    manifest_rows: list[dict[str, Any]],
    concepts: list[str],
    lifecycle_policy_version: int = 1,
    notes: str | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    Transaction A of an evidence-backed run (ADR 0006).

    Commits a `started` run together with the two artifacts that fix the
    run's scope *before* any comparison happens:

      * run_input_manifest       one row per in-scope opportunity, with
                                  which source(s) covered it.
      * run_expected_evaluations the Cartesian product of the manifest and
                                  `concepts`. Every expected (opportunity,
                                  concept) must later receive exactly one
                                  concept_evaluation; the FK makes an
                                  unexpected evaluation a database error,
                                  and the stored count makes an incomplete
                                  run impossible to mark completed.

    The run records SHA-256 of the exact input bytes so Transaction B can
    prove it rebuilt observations from the same snapshot.

    `manifest_rows` are dicts with keys `opportunity_id`,
    `present_in_salesforce`, `present_in_mission_control`. The caller (the
    batch adapter) is the only layer that knows a source export is complete
    for its scope; a later ONE_SIDE outcome rests on that completeness, so a
    manifest entry absent from a source is a positive claim that the source
    did not cover that opportunity, not merely that no row was seen.
    Duplicate opportunity_ids are rejected here: each export is expected to
    carry one current record per opportunity.

    Returns the run id.
    """
    _require_aware("started_at", started_at)
    _require_aware("input_cutoff", input_cutoff)

    if not manifest_rows:
        raise EvidenceIntegrityError(
            "manifest_rows is empty; a run must cover at least one opportunity."
        )
    if not concepts:
        raise EvidenceIntegrityError(
            "concepts is empty; a run must evaluate at least one concept."
        )
    if len(set(concepts)) != len(concepts):
        raise EvidenceIntegrityError("concepts contains duplicate entries.")

    seen: set[str] = set()
    normalized_manifest: list[dict[str, Any]] = []
    for entry in manifest_rows:
        opp = entry["opportunity_id"]
        if opp in seen:
            raise EvidenceIntegrityError(
                f"Duplicate opportunity_id {opp!r} in manifest; each source "
                "export must carry one current record per opportunity."
            )
        seen.add(opp)
        in_sf = bool(entry["present_in_salesforce"])
        in_mc = bool(entry["present_in_mission_control"])
        if not (in_sf or in_mc):
            raise EvidenceIntegrityError(
                f"Opportunity {opp!r} is present in neither source; it "
                "cannot be in the manifest."
            )
        normalized_manifest.append(
            {
                "opportunity_id": opp,
                "present_in_salesforce": in_sf,
                "present_in_mission_control": in_mc,
            }
        )

    sf_hash = _sha256_hex(salesforce_input_bytes)
    mc_hash = (
        _sha256_hex(mission_control_input_bytes)
        if mission_control_input_bytes is not None
        else None
    )
    expected_count = len(normalized_manifest) * len(concepts)

    run_id = id or uuid.uuid4()
    session.execute(
        insert(reconciliation_runs).values(
            id=run_id,
            tenant_id=tenant_id,
            started_at=started_at,
            completed_at=None,
            status="started",
            input_cutoff=input_cutoff,
            ruleset_version=ruleset_version,
            notes=notes,
            salesforce_input_sha256=sf_hash,
            mission_control_input_sha256=mc_hash,
            expected_evaluation_count=expected_count,
            lifecycle_policy_version=lifecycle_policy_version,
        )
    )
    session.execute(
        insert(run_input_manifest),
        [
            {
                "tenant_id": tenant_id,
                "reconciliation_run_id": run_id,
                "opportunity_id": m["opportunity_id"],
                "present_in_salesforce": m["present_in_salesforce"],
                "present_in_mission_control": m["present_in_mission_control"],
            }
            for m in normalized_manifest
        ],
    )
    session.execute(
        insert(run_expected_evaluations),
        [
            {
                "tenant_id": tenant_id,
                "reconciliation_run_id": run_id,
                "opportunity_id": m["opportunity_id"],
                "concept": concept,
                "ruleset_version": ruleset_version,
            }
            for m in normalized_manifest
            for concept in concepts
        ],
    )
    return run_id


def insert_run_observation(
    session: Session,
    *,
    tenant_id: str,
    reconciliation_run_id: uuid.UUID,
    source: str,
    opportunity_id: str,
    observed_at: datetime,
    snapshot: dict[str, Any],
    source_input_bytes: bytes,
    recorded_at: datetime | None = None,
    source_record_id: str | None = None,
    source_version: str | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    Transaction B: persist one source snapshot for an evidence-backed run.

    `source_input_bytes` is the full source export committed in Transaction
    A, not just this opportunity's slice. Its SHA-256 is recomputed and
    compared against the hash the run recorded for this source; a mismatch
    raises, which catches a changed input between the two transactions
    instead of silently producing evidence against different bytes. The
    verified hash is stored on the observation so every evaluation that
    cites it is bound to a specific input snapshot.
    """
    _require_aware("observed_at", observed_at)
    if recorded_at is None:
        recorded_at = _utc_now()
    else:
        _require_aware("recorded_at", recorded_at)
    if source not in _EVIDENCE_SOURCES:
        raise EvidenceIntegrityError(
            f"source must be one of {sorted(_EVIDENCE_SOURCES)}, got {source!r}."
        )

    scope = _fetch_run_scope(session, tenant_id, reconciliation_run_id)
    recorded_hash = (
        scope.salesforce_input_sha256
        if source == "salesforce"
        else scope.mission_control_input_sha256
    )
    if recorded_hash is None:
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} recorded no {source} input hash; "
            "cannot bind an observation to a source the run did not ingest."
        )
    snapshot_hash = _sha256_hex(source_input_bytes)
    if snapshot_hash != recorded_hash:
        raise EvidenceIntegrityError(
            f"{source} input bytes hash {snapshot_hash} does not match the "
            f"hash {recorded_hash} committed for this run in Transaction A."
        )

    obs_id = id or uuid.uuid4()
    session.execute(
        insert(observations).values(
            id=obs_id,
            tenant_id=tenant_id,
            source=source,
            opportunity_id=opportunity_id,
            observed_at=observed_at,
            recorded_at=recorded_at,
            snapshot=snapshot,
            source_record_id=source_record_id,
            source_version=source_version,
            reconciliation_run_id=reconciliation_run_id,
            source_snapshot_sha256=snapshot_hash,
        )
    )
    return obs_id


def insert_concept_evaluation(
    session: Session,
    *,
    tenant_id: str,
    reconciliation_run_id: uuid.UUID,
    opportunity_id: str,
    concept: str,
    outcome: str,
    evaluated_at: datetime,
    sf_observation_id: uuid.UUID | None = None,
    mc_observation_id: uuid.UUID | None = None,
    detail: dict[str, Any] | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    DETECT. Record one comparison outcome for one (opportunity, concept).

    The helper enforces the invariants the schema cannot, WITHOUT
    re-deriving the SOP comparison (that is the pure evaluator's job;
    duplicating it here would create two places for policy to drift):

      * outcome is in the ADR 0006 vocabulary;
      * record presence uses only BOTH_PRESENT / ONE_SIDE, and every other
        concept uses only the field outcomes;
      * a record-presence outcome agrees with the run manifest;
      * MATCH and MISMATCH cite both the Salesforce and the Mission Control
        observation, because neither can be asserted from one side.

    The database enforces the rest: the (tenant, run, opportunity, concept)
    FK into run_expected_evaluations rejects an unexpected evaluation, the
    UNIQUE on the same key rejects a duplicate, and the composite
    observation FKs reject a reference to the wrong source, opportunity,
    run, or tenant. Whether a MATCH is *truly* a match under the SOP's
    normalization is settled upstream in the evaluator and pinned by tests,
    not re-checked here.
    """
    _require_aware("evaluated_at", evaluated_at)
    if outcome not in _EVALUATION_OUTCOMES:
        raise EvidenceIntegrityError(f"Unknown outcome {outcome!r}.")

    is_presence_concept = concept == _RECORD_PRESENCE_CONCEPT
    is_presence_outcome = outcome in _RECORD_PRESENCE_OUTCOMES
    if is_presence_concept != is_presence_outcome:
        raise EvidenceIntegrityError(
            f"Outcome {outcome!r} is not valid for concept {concept!r}: "
            "record presence takes BOTH_PRESENT/ONE_SIDE and field concepts "
            "take MATCH/MISMATCH/INSUFFICIENT_EVIDENCE/NOT_EVALUATED."
        )

    if is_presence_outcome:
        manifest = session.execute(
            select(
                run_input_manifest.c.present_in_salesforce,
                run_input_manifest.c.present_in_mission_control,
            ).where(
                run_input_manifest.c.tenant_id == tenant_id,
                run_input_manifest.c.reconciliation_run_id
                == reconciliation_run_id,
                run_input_manifest.c.opportunity_id == opportunity_id,
            )
        ).one_or_none()
        if manifest is None:
            raise EvidenceIntegrityError(
                f"No manifest row for opportunity {opportunity_id!r}; cannot "
                "record a presence outcome outside the run's scope."
            )
        both = (
            manifest.present_in_salesforce
            and manifest.present_in_mission_control
        )
        expected = "BOTH_PRESENT" if both else "ONE_SIDE"
        if outcome != expected:
            raise EvidenceIntegrityError(
                f"Presence outcome {outcome!r} contradicts the manifest for "
                f"{opportunity_id!r} (manifest implies {expected})."
            )

    if outcome in ("MATCH", "MISMATCH") and (
        sf_observation_id is None or mc_observation_id is None
    ):
        raise EvidenceIntegrityError(
            f"{outcome} for {concept!r} requires both a Salesforce and a "
            "Mission Control observation; a one-sided comparison cannot "
            "produce MATCH or MISMATCH."
        )

    eval_id = id or uuid.uuid4()
    session.execute(
        insert(concept_evaluations).values(
            id=eval_id,
            tenant_id=tenant_id,
            reconciliation_run_id=reconciliation_run_id,
            opportunity_id=opportunity_id,
            concept=concept,
            outcome=outcome,
            sf_observation_id=sf_observation_id,
            mc_observation_id=mc_observation_id,
            detail=detail if detail is not None else {},
            evaluated_at=evaluated_at,
        )
    )
    return eval_id


def insert_classification_decision(
    session: Session,
    *,
    tenant_id: str,
    reconciliation_run_id: uuid.UUID,
    opportunity_id: str,
    evaluation_id: uuid.UUID,
    incident_key: str,
    bucket: str,
    action: str,
    concept: str | None = None,
    missing_from: str | None = None,
    rule_applied: str | None = None,
    root_cause: str | None = None,
    values: dict[str, Any] | None = None,
    reason: str | None = None,
    recorded_at: datetime | None = None,
    id: uuid.UUID | None = None,
) -> uuid.UUID:
    """
    ESTABLISH cause and propose an action — never apply one.

    A decision exists only for an evaluation that found a real
    disagreement: the helper reads the backing evaluation and refuses any
    outcome other than MISMATCH or ONE_SIDE. `action` (auto_correct / flag
    / hold) is a PROPOSAL recorded for a human or a later write-back layer;
    writing it to a live system is operation 3, which this codebase has no
    path for. `root_cause` is a hypothesis for the weekly rollup, not an
    established diagnosis.

    `decided_at` and `ruleset_version` are taken from the run so the
    composite FK (which pins a decision to the run's cutoff and ruleset) is
    satisfied by construction rather than by a caller remembering to match
    them.
    """
    if recorded_at is None:
        recorded_at = _utc_now()
    else:
        _require_aware("recorded_at", recorded_at)
    if bucket not in _DECISION_BUCKETS:
        raise EvidenceIntegrityError(f"Unknown bucket {bucket!r}.")
    if action not in _DECISION_ACTIONS:
        raise EvidenceIntegrityError(f"Unknown action {action!r}.")
    if missing_from is not None and missing_from not in _EVIDENCE_SOURCES:
        raise EvidenceIntegrityError(
            f"missing_from must be a source or None, got {missing_from!r}."
        )

    backing = session.execute(
        select(
            concept_evaluations.c.outcome,
            concept_evaluations.c.tenant_id,
            concept_evaluations.c.reconciliation_run_id,
            concept_evaluations.c.opportunity_id,
        ).where(concept_evaluations.c.id == evaluation_id)
    ).one_or_none()
    if backing is None:
        raise EvidenceIntegrityError(
            f"Backing evaluation {evaluation_id} not found."
        )
    if (
        backing.tenant_id != tenant_id
        or backing.reconciliation_run_id != reconciliation_run_id
        or backing.opportunity_id != opportunity_id
    ):
        raise EvidenceIntegrityError(
            "Decision scope does not match the evaluation it cites."
        )
    if backing.outcome not in _DECISION_ELIGIBLE_OUTCOMES:
        raise EvidenceIntegrityError(
            f"Evaluation outcome {backing.outcome!r} is not eligible for a "
            "decision; only MISMATCH and ONE_SIDE name a disagreement."
        )

    scope = _fetch_run_scope(session, tenant_id, reconciliation_run_id)
    decision_id = id or uuid.uuid4()
    session.execute(
        insert(classification_decisions).values(
            id=decision_id,
            tenant_id=tenant_id,
            reconciliation_run_id=reconciliation_run_id,
            opportunity_id=opportunity_id,
            concept=concept,
            evaluation_id=evaluation_id,
            decided_at=scope.input_cutoff,
            ruleset_version=scope.ruleset_version,
            incident_key=incident_key,
            missing_from=missing_from,
            bucket=bucket,
            action=action,
            rule_applied=rule_applied,
            root_cause=root_cause,
            values=values if values is not None else {},
            reason=reason,
            recorded_at=recorded_at,
        )
    )
    return decision_id


def lock_run_for_update(
    session: Session, *, tenant_id: str, reconciliation_run_id: uuid.UUID
) -> None:
    """
    Serialize writers for one run (ADR 0006). Transaction B takes this row
    lock before writing evidence so a retry or a concurrent submission of
    the same run cannot interleave and double-write. The lock is released
    with the transaction, on commit or rollback.
    """
    row = session.execute(
        select(reconciliation_runs.c.id)
        .where(
            reconciliation_runs.c.tenant_id == tenant_id,
            reconciliation_runs.c.id == reconciliation_run_id,
        )
        .with_for_update()
    ).one_or_none()
    if row is None:
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} not found for tenant {tenant_id!r}."
        )


def mark_run_completed(
    session: Session,
    *,
    tenant_id: str,
    reconciliation_run_id: uuid.UUID,
    completed_at: datetime,
) -> None:
    """
    Guarded completion. A run becomes `completed` only when the number of
    concept_evaluations written for it equals the expected_evaluation_count
    fixed in Transaction A. A short or over-count run stays `started` and
    this raises, so an interrupted Transaction B never presents as a clean,
    complete reconciliation. The final UPDATE is itself guarded on the
    still-`started` state, so a concurrent completer gets a zero-row update
    and raises rather than double-completing.
    """
    _require_aware("completed_at", completed_at)
    scope = _fetch_run_scope(session, tenant_id, reconciliation_run_id)
    if scope.status != "started":
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} is {scope.status!r}, not 'started'; "
            "refusing to complete it again."
        )
    actual = session.execute(
        select(func.count())
        .select_from(concept_evaluations)
        .where(
            concept_evaluations.c.tenant_id == tenant_id,
            concept_evaluations.c.reconciliation_run_id
            == reconciliation_run_id,
        )
    ).scalar_one()
    if actual != scope.expected_evaluation_count:
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} has {actual} evaluations but "
            f"expected {scope.expected_evaluation_count}; refusing to "
            "complete an incomplete run."
        )
    result = session.execute(
        update(reconciliation_runs)
        .where(
            reconciliation_runs.c.tenant_id == tenant_id,
            reconciliation_runs.c.id == reconciliation_run_id,
            reconciliation_runs.c.status == "started",
        )
        .values(status="completed", completed_at=completed_at)
    )
    if result.rowcount != 1:
        raise EvidenceIntegrityError(
            f"Run {reconciliation_run_id} was not in 'started' state at "
            "completion time; concurrent completion suspected."
        )
