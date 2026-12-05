"""
Read side of the incident projection for the API.

These functions return what the projection already persisted. They never
re-run classification or re-derive an outcome: a read is a read. Keeping them
here, separate from the FastAPI handlers, keeps the API boundary thin and lets
the queries be tested without HTTP.

Identity: an incident episode is addressed by its UUID (`id`). The
`incident_key` groups every episode of the same recurring discrepancy and is
returned alongside, so a caller can list all episodes of one issue.
"""
from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from db.models import (
    incident_occurrences,
    incidents,
    resolution_events,
    verification_events,
)

# Deterministic list order: oldest-opened first, id as the tiebreaker so the
# ordering is total and stable across requests.
_ORDER = (incidents.c.opened_at.asc(), incidents.c.id.asc())


def _episode_summary(row) -> dict:
    return {
        "id": str(row.id),
        "incident_key": row.incident_key,
        "episode_number": row.episode_number,
        "state": row.state,
        "opened_at": row.opened_at,
        "last_detected_at": row.last_detected_at,
        "first_clean_at": row.first_clean_at,
        "correction_sustained_at": row.correction_sustained_at,
        "clean_count": row.clean_count,
        "claim_contradicted": row.claim_contradicted,
    }


def list_incidents(
    session: Session,
    *,
    tenant_id: str,
    incident_key: str | None = None,
    state: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Return a page of incident episodes plus the total matching count.

    `incident_key` filters to one recurring issue's episodes; `state` filters
    by lifecycle state (open / corrected / sustained). Ordering is
    deterministic so pagination is stable.
    """
    where = [incidents.c.tenant_id == tenant_id]
    if incident_key is not None:
        where.append(incidents.c.incident_key == incident_key)
    if state is not None:
        where.append(incidents.c.state == state)

    total = session.execute(
        select(func.count()).select_from(incidents).where(*where)
    ).scalar_one()

    rows = session.execute(
        select(incidents).where(*where).order_by(*_ORDER).limit(limit).offset(offset)
    ).all()

    return {
        "incidents": [_episode_summary(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def get_incident(session: Session, *, tenant_id: str, episode_id: uuid.UUID) -> dict | None:
    """Return one episode and its full evidence trail, or None if unknown.

    The trail is the chronology a reviewer needs to understand the incident:
    every detection (occurrence), the operator's resolution claim if one was
    recorded, and the independent verification if one exists.
    """
    row = session.execute(
        select(incidents).where(
            incidents.c.tenant_id == tenant_id, incidents.c.id == episode_id
        )
    ).one_or_none()
    if row is None:
        return None

    occ_rows = session.execute(
        select(incident_occurrences)
        .where(incident_occurrences.c.incident_id == episode_id)
        .order_by(incident_occurrences.c.detected_at.asc(), incident_occurrences.c.id.asc())
    ).all()
    occurrences = [
        {
            "id": str(o.id),
            "decision_id": str(o.decision_id) if o.decision_id else None,
            "detected_at": o.detected_at,
            "bucket": o.bucket,
            "action": o.action,
        }
        for o in occ_rows
    ]

    resolution = None
    if row.resolution_event_id is not None:
        r = session.execute(
            select(resolution_events).where(resolution_events.c.id == row.resolution_event_id)
        ).one_or_none()
        if r is not None:
            resolution = {
                "id": str(r.id),
                "actor": r.actor,
                "resolved_at": r.resolved_at,
                "contradicted": row.claim_contradicted,
            }

    verification = None
    if row.verification_event_id is not None:
        v = session.execute(
            select(verification_events).where(
                verification_events.c.id == row.verification_event_id
            )
        ).one_or_none()
        if v is not None:
            verification = {
                "id": str(v.id),
                "actor": v.actor,
                "verified_at": v.verified_at,
            }

    return {
        **_episode_summary(row),
        "occurrences": occurrences,
        "resolution": resolution,
        "verification": verification,
    }
