"""
Pure, deterministic incident lifecycle projection (ADR 0006, Increment 2b).

This module turns the evidence a reconciliation run leaves behind into
incident episodes. It is a projection, not a second source of truth: the
same evidence and the same policy always produce the same episodes and the
same identifiers. There is no I/O here. The database read that assembles
the inputs, and the write that persists the result, live in the caller;
keeping this layer pure is what makes the lifecycle logic testable without
a database and replayable without surprises.

The caller gives us, per incident_key, a time-ordered stream of three
things:

  - Sightings: what each completed run saw for this incident's concept.
      DETECTION   a MISMATCH or ONE_SIDE decision (held sightings included)
      CLEAN       a qualifying MATCH or BOTH_PRESENT
      NO_EVIDENCE a completed run that produced no usable evidence
                  (NOT_EVALUATED, INSUFFICIENT_EVIDENCE, or out of scope)
  - Resolution events: an operator's claim that the incident was fixed.
  - Verification events: an independent confirmation of a resolution.

The rules (ADR 0006 "Incident lifecycle"):

  - A detection opens an episode, or continues the open one.
  - A resolution annotates the open episode but never closes it. A later
    detection while that episode is still open contradicts the claim.
  - The first qualifying clean closes the episode and starts monitoring.
  - Consecutive cleans are counted; a no-evidence run pauses the count
    (default) rather than resetting it, and never closes anything.
  - At the threshold, the correction is sustained only if a valid
    resolution claim exists. Without one, the clean streak is recorded but
    no sustained correction is attributed.
  - A detection after closure opens the next episode (recurrence). A
    reappearance during monitoring stops monitoring without sustaining.
  - A verification attaches to the episode whose resolution it references.
    It records confirmation; it does not override later contradictions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid5

from rules import (
    INCIDENT_NAMESPACE,
    canonical_incident_key,
    projection_incident_id,
)


# Sighting kinds.
DETECTION = "detection"
CLEAN = "clean"
NO_EVIDENCE = "no_evidence"
_SIGHTING_KINDS = frozenset({DETECTION, CLEAN, NO_EVIDENCE})

# Episode states.
STATE_OPEN = "open"            # detected, no qualifying clean yet
STATE_CORRECTED = "corrected"  # closed by an observed correction, monitoring
STATE_SUSTAINED = "sustained"  # threshold cleans reached with a valid claim

# Monitoring policy for a no-evidence run.
PAUSE = "pause"
RESET = "reset"


@dataclass(frozen=True)
class Policy:
    version: int
    sustained_clean_threshold: int
    monitoring_no_evidence: str  # PAUSE or RESET

    @classmethod
    def from_contract(cls, contract: dict) -> "Policy":
        p = contract["incident_lifecycle"]
        return cls(
            version=int(p["version"]),
            sustained_clean_threshold=int(p["sustained_clean_threshold"]),
            monitoring_no_evidence=str(p["monitoring_no_evidence"]),
        )


@dataclass(frozen=True)
class Sighting:
    """One completed run's evidence for an incident's concept."""
    order_key: tuple          # canonical run order (input_cutoff, started_at, run_id)
    at: datetime              # the run's input_cutoff, recorded on the row
    kind: str
    decision_id: UUID | None = None   # required for DETECTION
    bucket: str | None = None
    action: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _SIGHTING_KINDS:
            raise ValueError(f"Unknown sighting kind {self.kind!r}.")
        if self.kind == DETECTION and self.decision_id is None:
            raise ValueError("A DETECTION sighting requires a decision_id.")


@dataclass(frozen=True)
class Resolution:
    id: UUID
    actor: str
    at: datetime


@dataclass(frozen=True)
class Verification:
    id: UUID
    resolution_id: UUID
    actor: str
    at: datetime


@dataclass
class Occurrence:
    id: UUID
    decision_id: UUID
    detected_at: datetime
    bucket: str | None
    action: str | None


@dataclass
class Episode:
    id: UUID
    tenant_id: str
    incident_key: str
    episode_number: int
    lifecycle_policy_version: int
    state: str
    opened_at: datetime
    last_detected_at: datetime
    first_clean_at: datetime | None = None
    correction_sustained_at: datetime | None = None
    clean_count: int = 0
    resolution_id: UUID | None = None
    verification_id: UUID | None = None
    claim_contradicted: bool = False
    occurrences: list[Occurrence] = field(default_factory=list)


def project_incident(
    tenant_id: str,
    incident_key: str,
    sightings,
    resolutions=(),
    verifications=(),
    *,
    policy: Policy,
) -> list[Episode]:
    """Project one incident_key's evidence into its episodes, in order."""
    events = _ordered_events(sightings, resolutions, verifications)
    episodes: list[Episode] = []
    current: Episode | None = None
    episode_number = 0

    for _, _, payload in events:
        if isinstance(payload, Sighting):
            current, episode_number = _apply_sighting(
                tenant_id, incident_key, payload, episodes, current,
                episode_number, policy,
            )
        elif isinstance(payload, Resolution):
            _apply_resolution(payload, episodes, current, policy)
        else:  # Verification
            _apply_verification(payload, episodes)

    return episodes


def project_incidents(tenant_id, grouped, *, policy) -> list[Episode]:
    """Project many incident_keys. `grouped` maps incident_key -> dict with
    'sightings', optional 'resolutions', optional 'verifications'. Keys are
    processed in sorted order so the output is deterministic."""
    out: list[Episode] = []
    for incident_key in sorted(grouped):
        g = grouped[incident_key]
        out.extend(
            project_incident(
                tenant_id, incident_key, g["sightings"],
                g.get("resolutions", ()), g.get("verifications", ()),
                policy=policy,
            )
        )
    return out


# -------------------------------------------------------------------
# internals
# -------------------------------------------------------------------

def _ordered_events(sightings, resolutions, verifications):
    """Merge the three streams into one deterministic chronological order.

    Primary key is the event timestamp. At an identical timestamp, evidence
    is processed before resolutions before verifications, and within a kind
    by the run order (sightings) or the event id (resolutions,
    verifications), so the order is total and reproducible.
    """
    events = []
    for s in sightings:
        events.append(((s.at, 0, s.order_key), 0, s))
    for r in resolutions:
        events.append(((r.at, 1, (str(r.id),)), 1, r))
    for v in verifications:
        events.append(((v.at, 2, (str(v.id),)), 2, v))
    events.sort(key=lambda e: e[0])
    return events


def _occurrence(tenant_id: str, s: Sighting) -> Occurrence:
    return Occurrence(
        id=uuid5(INCIDENT_NAMESPACE, f"{tenant_id}|occurrence|{s.decision_id}"),
        decision_id=s.decision_id,
        detected_at=s.at,
        bucket=s.bucket,
        action=s.action,
    )


def _apply_sighting(tenant_id, incident_key, s, episodes, current, n, policy):
    if s.kind == DETECTION:
        if current is not None and current.state == STATE_OPEN:
            # Same episode continues.
            current.last_detected_at = s.at
            current.occurrences.append(_occurrence(tenant_id, s))
            # A detection while a claimed episode is still open contradicts
            # the claim: the operator said fixed, but it is still mismatching.
            if current.resolution_id is not None:
                current.claim_contradicted = True
        else:
            # Initial detection, or recurrence after a closed/sustained one.
            n += 1
            current = Episode(
                id=projection_incident_id(tenant_id, incident_key, n),
                tenant_id=tenant_id,
                incident_key=incident_key,
                episode_number=n,
                lifecycle_policy_version=policy.version,
                state=STATE_OPEN,
                opened_at=s.at,
                last_detected_at=s.at,
            )
            current.occurrences.append(_occurrence(tenant_id, s))
            episodes.append(current)
        return current, n

    if s.kind == CLEAN:
        if current is None:
            return current, n  # a clean with no incident to close
        if current.state == STATE_OPEN:
            current.state = STATE_CORRECTED
            current.first_clean_at = s.at
            current.clean_count = 1
            _maybe_sustain(current, s.at, policy)
        elif current.state == STATE_CORRECTED:
            current.clean_count += 1
            _maybe_sustain(current, s.at, policy)
        else:  # STATE_SUSTAINED
            current.clean_count += 1
        return current, n

    # NO_EVIDENCE: never closes; pauses the count by default, resets under
    # the reset policy while monitoring.
    if (
        policy.monitoring_no_evidence == RESET
        and current is not None
        and current.state == STATE_CORRECTED
    ):
        current.clean_count = 0
    return current, n


def _maybe_sustain(ep: Episode, at: datetime, policy: Policy) -> None:
    if (
        ep.state != STATE_SUSTAINED
        and ep.clean_count >= policy.sustained_clean_threshold
        and ep.resolution_id is not None
    ):
        ep.state = STATE_SUSTAINED
        ep.correction_sustained_at = at


def _apply_resolution(r, episodes, current, policy):
    # A resolution annotates the active episode (the open one, else the most
    # recent). It never closes. If it completes the "threshold cleans plus a
    # claim" condition on an already-corrected episode, that episode sustains
    # at the claim's time.
    target = current if current is not None else (episodes[-1] if episodes else None)
    if target is None:
        return
    target.resolution_id = r.id
    _maybe_sustain(target, r.at, policy)


def _apply_verification(v, episodes):
    for ep in episodes:
        if ep.resolution_id == v.resolution_id:
            ep.verification_id = v.id
            return


def incident_keys_for_evaluation(opportunity_id, concept, *, contract_gap_concepts):
    """The incident_key(s) a non-detection evaluation pertains to.

    A detection uses the key its decision already stores. A clean or
    no-evidence evaluation has only (opportunity, concept), so we rebuild
    the same canonical key the classifier would have assigned. A
    BOTH_PRESENT on record presence clears both missing-record directions,
    so it maps to two keys.
    """
    if concept == "record_presence":
        return [
            canonical_incident_key({
                "opportunity_id": opportunity_id,
                "bucket": "missing_record",
                "missing_from": missing_from,
            })
            for missing_from in ("salesforce", "netsuite")
        ]
    bucket = "contract_gap" if concept in contract_gap_concepts else "owned_field"
    return [
        canonical_incident_key({
            "opportunity_id": opportunity_id,
            "concept": concept,
            "bucket": bucket,
        })
    ]
