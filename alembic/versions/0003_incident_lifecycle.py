"""Phase 2 Increment 2b: incident lifecycle projection.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-04

ADR 0006 (accepted) specifies the incident lifecycle built on the 2a
evidence substrate. This migration lands its schema: the two input event
tables an operator records, and the two projection tables the
deterministic projector rebuilds.

Input events (durable, authoritative):

  resolution_events (new, PK id)
    An operator's claim that an incident was resolved. Keyed by
    (tenant_id, incident_key); not an FK to the projection, which is
    derived. UNIQUE (id, tenant_id, actor) is the target that lets a
    verification prove it references a real resolution by the right
    claimant.

  verification_events (new, PK id)
    An independent confirmation of a resolution, by a DIFFERENT actor.
    The claimant's actor is carried on the row (resolution_actor); a
    composite FK proves it matches the referenced resolution, and a CHECK
    rejects a verifier equal to the claimant. ADR 0006's "independent
    verification cannot be attached by the original claimant" is
    therefore a database constraint, not a convention.

Projection (rebuildable, not authoritative evidence):

  incidents (new, PK id)
    One row per episode. Its id is a UUIDv5 over tenant, incident_key and
    episode_number, so a rebuild from the same evidence reproduces the
    same identifiers. UNIQUE (tenant_id, incident_key, episode_number).
    Carries opened / first_clean / sustained times, the consecutive clean
    count, the lifecycle policy version used, state, and nullable
    references to the resolution and verification that annotate it.

  incident_occurrences (new, PK id)
    One sighting per classification decision. UNIQUE (decision_id) makes
    "occurrences linked uniquely to decisions" a database rule, so a
    decision cannot be double-counted across episodes.

Downgrade reverses every creation in dependency-safe order. Round-tripped
in the migration-test database.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ---------------------------------------------------------------
    # resolution_events — an operator's claim that an incident was fixed
    # ---------------------------------------------------------------
    op.create_table(
        "resolution_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("incident_key", sa.String(256), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "id", "tenant_id", "actor",
            name="uq_resolution_events_id_tenant_actor",
        ),
    )
    op.create_index(
        "ix_resolution_events_incident",
        "resolution_events",
        ["tenant_id", "incident_key", "resolved_at"],
    )

    # ---------------------------------------------------------------
    # verification_events — independent confirmation, by a different actor
    # ---------------------------------------------------------------
    op.create_table(
        "verification_events",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("resolution_event_id", UUID(as_uuid=True), nullable=False),
        sa.Column("resolution_actor", sa.String(128), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "actor <> resolution_actor",
            name="ck_verification_events_distinct_actor",
        ),
        sa.ForeignKeyConstraint(
            ["resolution_event_id", "tenant_id", "resolution_actor"],
            [
                "resolution_events.id",
                "resolution_events.tenant_id",
                "resolution_events.actor",
            ],
            name="fk_verification_events_resolution",
        ),
    )
    op.create_index(
        "ix_verification_events_resolution",
        "verification_events",
        ["tenant_id", "resolution_event_id"],
    )

    # ---------------------------------------------------------------
    # incidents — one row per episode (rebuildable projection)
    # ---------------------------------------------------------------
    op.create_table(
        "incidents",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("incident_key", sa.String(256), nullable=False),
        sa.Column("episode_number", sa.Integer(), nullable=False),
        sa.Column("lifecycle_policy_version", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_clean_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "correction_sustained_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.Column("clean_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("resolution_event_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "claim_contradicted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("verification_event_id", UUID(as_uuid=True), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "episode_number >= 1", name="ck_incidents_episode_number",
        ),
        sa.CheckConstraint(
            "clean_count >= 0", name="ck_incidents_clean_count_nonneg",
        ),
        sa.CheckConstraint(
            "state IN ('open', 'corrected', 'sustained')",
            name="ck_incidents_state",
        ),
        sa.UniqueConstraint(
            "tenant_id", "incident_key", "episode_number",
            name="uq_incidents_episode",
        ),
        sa.ForeignKeyConstraint(
            ["resolution_event_id"],
            ["resolution_events.id"],
            name="fk_incidents_resolution",
        ),
        sa.ForeignKeyConstraint(
            ["verification_event_id"],
            ["verification_events.id"],
            name="fk_incidents_verification",
        ),
    )
    op.create_index(
        "ix_incidents_key",
        "incidents",
        ["tenant_id", "incident_key", "episode_number"],
    )

    # ---------------------------------------------------------------
    # incident_occurrences — one sighting per classification decision
    # ---------------------------------------------------------------
    op.create_table(
        "incident_occurrences",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("incident_id", UUID(as_uuid=True), nullable=False),
        sa.Column("decision_id", UUID(as_uuid=True), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("bucket", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "decision_id", name="uq_incident_occurrences_decision",
        ),
        sa.ForeignKeyConstraint(
            ["incident_id"], ["incidents.id"],
            name="fk_incident_occurrences_incident",
        ),
        sa.ForeignKeyConstraint(
            ["decision_id"], ["classification_decisions.id"],
            name="fk_incident_occurrences_decision",
        ),
    )
    op.create_index(
        "ix_incident_occurrences_incident",
        "incident_occurrences",
        ["tenant_id", "incident_id", "detected_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_incident_occurrences_incident",
        table_name="incident_occurrences",
    )
    op.drop_table("incident_occurrences")

    op.drop_index("ix_incidents_key", table_name="incidents")
    op.drop_table("incidents")

    op.drop_index(
        "ix_verification_events_resolution",
        table_name="verification_events",
    )
    op.drop_table("verification_events")

    op.drop_index(
        "ix_resolution_events_incident",
        table_name="resolution_events",
    )
    op.drop_table("resolution_events")
