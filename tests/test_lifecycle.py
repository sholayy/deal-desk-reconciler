"""
Pure-logic tests for the incident lifecycle projector (ADR 0006, 2b).

These need no database. They build the sighting / resolution / verification
streams by hand and assert the projected episodes, covering the eight ADR
acceptance cases plus determinism. The database-backed end-to-end test (one
that writes real evidence, projects it, and persists the result) is a
separate file.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import lifecycle as lc
from lifecycle import (
    CLEAN,
    DETECTION,
    NO_EVIDENCE,
    STATE_CORRECTED,
    STATE_OPEN,
    STATE_SUSTAINED,
    Policy,
    Resolution,
    Sighting,
    Verification,
)


TENANT = "acme"
KEY = "OPP-1|field_discrepancy|contract_value"
POLICY = Policy(version=1, sustained_clean_threshold=3, monitoring_no_evidence="pause")
RESET_POLICY = Policy(version=1, sustained_clean_threshold=3, monitoring_no_evidence="reset")

_BASE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _day(n: int) -> datetime:
    return _BASE + timedelta(days=n)


def detect(n, *, bucket="shared_field", action="auto_correct"):
    did = uuid.uuid4()
    return Sighting(
        order_key=(_day(n), _day(n), str(did)), at=_day(n),
        kind=DETECTION, decision_id=did, bucket=bucket, action=action,
    )


def clean(n):
    return Sighting(order_key=(_day(n), _day(n), f"c{n}"), at=_day(n), kind=CLEAN)


def noev(n):
    return Sighting(order_key=(_day(n), _day(n), f"n{n}"), at=_day(n), kind=NO_EVIDENCE)


def resolution(n, actor="alice"):
    return Resolution(id=uuid.uuid4(), actor=actor, at=_day(n))


def verification(n, resolution_id, actor="bob"):
    return Verification(id=uuid.uuid4(), resolution_id=resolution_id, actor=actor, at=_day(n))


def project(sightings, resolutions=(), verifications=(), policy=POLICY):
    return lc.project_incident(
        TENANT, KEY, sightings, resolutions, verifications, policy=policy,
    )


def test_detected_claimed_clean_sustained():
    r = resolution(2)
    episodes = project([detect(1), clean(3), clean(4), clean(5)], [r])
    assert len(episodes) == 1
    ep = episodes[0]
    assert ep.state == STATE_SUSTAINED
    assert ep.resolution_id == r.id
    assert ep.first_clean_at == _day(3)
    assert ep.correction_sustained_at == _day(5)
    assert ep.clean_count == 3


def test_claim_contradicted_when_still_detected():
    r = resolution(2)
    episodes = project([detect(1), detect(3)], [r])
    assert len(episodes) == 1
    ep = episodes[0]
    assert ep.state == STATE_OPEN
    assert ep.claim_contradicted is True
    assert len(ep.occurrences) == 2


def test_recurrence_opens_a_new_episode():
    episodes = project([detect(1), clean(2), detect(3)])
    assert len(episodes) == 2
    first, second = episodes
    assert first.state == STATE_CORRECTED  # closed but never sustained
    assert first.first_clean_at == _day(2)
    assert second.state == STATE_OPEN
    assert second.episode_number == 2
    assert first.id != second.id


def test_held_and_actionable_stay_one_episode():
    episodes = project([
        detect(1, bucket="below_threshold", action="hold"),
        detect(2, bucket="shared_field", action="auto_correct"),
    ])
    assert len(episodes) == 1
    assert len(episodes[0].occurrences) == 2
    assert episodes[0].state == STATE_OPEN


def test_identity_preserved_across_detections():
    # Two detections under the same incident_key (e.g. after a ruleset
    # change that keeps the same identity) stay one episode.
    episodes = project([detect(1), detect(2)])
    assert len(episodes) == 1
    assert episodes[0].episode_number == 1


def test_no_evidence_never_closes():
    episodes = project([detect(1), noev(2), noev(3)])
    assert len(episodes) == 1
    assert episodes[0].state == STATE_OPEN
    assert episodes[0].first_clean_at is None


def test_no_evidence_pauses_the_clean_count():
    r = resolution(2)
    # clean, no-evidence, clean, clean -> pause keeps the streak, reaches 3.
    episodes = project([detect(1), clean(3), noev(4), clean(5), clean(6)], [r])
    ep = episodes[0]
    assert ep.clean_count == 3
    assert ep.state == STATE_SUSTAINED


def test_no_evidence_resets_the_count_under_reset_policy():
    r = resolution(2)
    episodes = project(
        [detect(1), clean(3), noev(4), clean(5), clean(6)], [r], policy=RESET_POLICY,
    )
    ep = episodes[0]
    assert ep.clean_count == 2  # reset wiped the first clean
    assert ep.state == STATE_CORRECTED
    assert ep.correction_sustained_at is None


def test_sustained_requires_a_resolution_claim():
    episodes = project([detect(1), clean(2), clean(3), clean(4)])  # no claim
    ep = episodes[0]
    assert ep.clean_count == 3
    assert ep.state == STATE_CORRECTED
    assert ep.correction_sustained_at is None


def test_verification_attaches_to_its_resolution():
    r = resolution(2)
    v = verification(6, r.id)
    episodes = project([detect(1), clean(3), clean(4), clean(5)], [r], [v])
    ep = episodes[0]
    assert ep.resolution_id == r.id
    assert ep.verification_id == v.id


def test_rebuild_is_deterministic():
    r = resolution(2)
    sightings = [detect(1), clean(3), clean(4), clean(5), detect(7)]

    def fingerprint(eps):
        return [
            (
                e.id, e.episode_number, e.state, e.clean_count,
                e.opened_at, e.first_clean_at, e.correction_sustained_at,
                e.resolution_id, tuple(o.id for o in e.occurrences),
            )
            for e in eps
        ]

    first = project(sightings, [r])
    second = project(sightings, [r])
    assert fingerprint(first) == fingerprint(second)
    assert len(first) == 2  # sustained episode, then a recurrence
