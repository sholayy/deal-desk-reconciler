"""
SQLAlchemy Core table definitions for Phase 2 Increment 1.

Design notes the reviewer's ADR review and correction patch required:

- Every tenant-scoped table carries `tenant_id`. The reviewer rejected a
  single-tenant schema even for a demo: once persistence lands, going back
  and sharding across a tenant key is expensive and error-prone.
- Source event uniqueness is enforced by the database via
  `UNIQUE (tenant_id, source, source_event_id)`.
- `reconciliation_runs` carries a secondary `UNIQUE (tenant_id, id)`
  constraint so cross-table composite FKs can reference it. This is the
  substrate that allows `observations` to enforce same-tenant linkage at
  the DB level (correction patch issue 3).
- `observations.reconciliation_run_id` participates in a composite
  foreign key `(tenant_id, reconciliation_run_id)` -> reconciliation_runs
  `(tenant_id, id)`. The result: an observation for Tenant A cannot
  reference a run belonging to Tenant B. Merely sharing a column is not
  enforcement; the FK is.
- Every timestamp is `timestamptz`. Naive datetimes are rejected at the
  application write boundary in `db/writes.py`, since PostgreSQL does
  accept naive values and silently assigns them UTC. The column type is
  the storage choice; validation is the application's job.
- JSONB payloads. Event and snapshot shapes evolve; schema migrations for
  every new field would be unusable.
- `observations` additionally carries `source_record_id` and
  `source_version` per ADR 0004 so snapshots can be ordered by the source
  system's own versioning when multiple snapshots exist for the same
  opportunity.
"""

from __future__ import annotations

from sqlalchemy import (
    CHAR,
    Boolean,
    CheckConstraint,
    Column,
    Computed,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID


# Shared metadata for all tables in this module. Alembic reads this.
metadata = MetaData()


# -------------------------------------------------------------------
# reconciliation_runs — execution metadata
# -------------------------------------------------------------------

reconciliation_runs = Table(
    "reconciliation_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    Column(
        "status",
        String(16),
        nullable=False,
        comment="One of: started, completed, failed",
    ),
    Column(
        "input_cutoff",
        DateTime(timezone=True),
        nullable=False,
        comment="Business time the run evaluated against (simulated_now).",
    ),
    Column(
        "ruleset_version",
        String(64),
        nullable=False,
        comment="Version or hash of contract.yaml used for this run.",
    ),
    Column("notes", Text, nullable=True),
    # Phase 2 Increment 2a (ADR 0006): source input identity, expected
    # evaluation count, and lifecycle policy version. Hash columns are
    # nullable at the DB layer; the write helper enforces NOT NULL for
    # runs under the evidence regime.
    Column("salesforce_input_sha256", CHAR(64), nullable=True),
    Column("netsuite_input_sha256", CHAR(64), nullable=True),
    Column(
        "expected_evaluation_count",
        Integer,
        nullable=False,
        server_default="0",
    ),
    Column(
        "lifecycle_policy_version",
        Integer,
        nullable=False,
        server_default="1",
    ),
    CheckConstraint(
        "status IN ('started', 'completed', 'failed')",
        name="reconciliation_runs_status_check",
    ),
    CheckConstraint(
        "expected_evaluation_count >= 0",
        name="reconciliation_runs_expected_count_nonnegative",
    ),
    # Secondary unique constraint so composite FKs can reference
    # (tenant_id, id). Required by the observations.reconciliation_run_id
    # composite FK.
    UniqueConstraint(
        "tenant_id", "id",
        name="uq_reconciliation_runs_tenant_id",
    ),
    # Target for the composite FK from run_expected_evaluations that
    # enforces ruleset_version equality.
    UniqueConstraint(
        "tenant_id", "id", "ruleset_version",
        name="uq_reconciliation_runs_tenant_id_ruleset",
    ),
    # Target for the composite FK from classification_decisions that
    # enforces decided_at == input_cutoff and ruleset_version equality.
    UniqueConstraint(
        "tenant_id", "id", "input_cutoff", "ruleset_version",
        name="uq_reconciliation_runs_tenant_id_cutoff_ruleset",
    ),
    Index("ix_reconciliation_runs_tenant_started", "tenant_id", "started_at"),
)

# Idempotency (Increment 3): at most one COMPLETED run per logical identity —
# tenant, input cutoff, each source's content hash, and ruleset version. A
# retry of the same inputs under the same rules collapses to one run; a new
# cutoff or a changed ruleset is a new observation. Enforced in the database
# so it holds under concurrency, not just the app-level pre-check.
Index(
    "uq_completed_run_identity",
    reconciliation_runs.c.tenant_id,
    reconciliation_runs.c.input_cutoff,
    reconciliation_runs.c.salesforce_input_sha256,
    reconciliation_runs.c.netsuite_input_sha256,
    reconciliation_runs.c.ruleset_version,
    unique=True,
    postgresql_where=(reconciliation_runs.c.status == "completed"),
)


# -------------------------------------------------------------------
# source_events — durable, deduplicated external events
# -------------------------------------------------------------------

source_events = Table(
    "source_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column(
        "source",
        String(32),
        nullable=False,
        comment="salesforce, netsuite, manual, etc.",
    ),
    Column(
        "source_event_id",
        String(128),
        nullable=False,
        comment="The external event identifier provided by the source system.",
    ),
    Column("event_type", String(128), nullable=False),
    Column(
        "occurred_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Business time: when the event happened in the source system.",
    ),
    Column(
        "received_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Database receipt time. Insert time, not wall clock on retries.",
    ),
    Column("payload", JSONB, nullable=False),
    Column(
        "schema_version",
        String(32),
        nullable=False,
        comment="Semver of the event payload schema.",
    ),
    UniqueConstraint(
        "tenant_id", "source", "source_event_id",
        name="uq_source_events_tenant_source_event",
    ),
    Index(
        "ix_source_events_tenant_type_occurred",
        "tenant_id", "event_type", "occurred_at",
    ),
)


# -------------------------------------------------------------------
# observations — Salesforce and delivery snapshots at a point in time
# -------------------------------------------------------------------

observations = Table(
    "observations",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("source", String(32), nullable=False),
    Column("opportunity_id", String(64), nullable=False),
    Column(
        "observed_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Business time the record state reflects.",
    ),
    Column(
        "recorded_at",
        DateTime(timezone=True),
        nullable=False,
        comment="Database insert time.",
    ),
    Column("snapshot", JSONB, nullable=False),
    Column(
        "source_record_id",
        String(128),
        nullable=True,
        comment="Native identifier of the record on the source system.",
    ),
    Column(
        "source_version",
        String(64),
        nullable=True,
        comment="Source-system version/etag for snapshot ordering.",
    ),
    # Nullable: an observation may stand outside a formal reconciliation
    # run (webhook-driven event intake in a later increment).
    Column("reconciliation_run_id", UUID(as_uuid=True), nullable=True),
    # Phase 2 Increment 2a (ADR 0006): source snapshot hash. Nullable at
    # the DB layer; write helper enforces NOT NULL for observations with
    # a reconciliation_run_id and verifies the hash matches the run's
    # recorded value for that source.
    Column("source_snapshot_sha256", CHAR(64), nullable=True),
    # Composite FK enforces same-tenant linkage at the DB layer.
    # `tenant_id` here must match `tenant_id` on the referenced run.
    # PostgreSQL 16 column-specific SET NULL keeps the non-nullable tenant_id
    # intact when a run is deleted; only reconciliation_run_id is unlinked.
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id"],
        ["reconciliation_runs.tenant_id", "reconciliation_runs.id"],
        ondelete="SET NULL (reconciliation_run_id)",
        name="fk_observations_run_same_tenant",
    ),
    # Target for the composite observation FKs on concept_evaluations.
    # Trivially unique because id alone is PK; declared so Postgres will
    # accept the five-column composite FK on the evaluations side.
    UniqueConstraint(
        "id", "tenant_id", "reconciliation_run_id", "opportunity_id", "source",
        name="uq_observations_run_opp_source",
    ),
    Index(
        "ix_observations_tenant_opp_observed",
        "tenant_id", "opportunity_id", "observed_at",
    ),
    Index(
        "ix_observations_run",
        "reconciliation_run_id",
    ),
)


# -------------------------------------------------------------------
# Phase 2 Increment 2a: ADR 0006 evidence layer tables
# -------------------------------------------------------------------

# ruleset_concepts — the authoritative concept set per ruleset version.
# Seeded by migration 0002 from a hardcoded list. The CI test for the
# ruleset-to-contract agreement reads this at pytest time.
ruleset_concepts = Table(
    "ruleset_concepts",
    metadata,
    Column("ruleset_version", String(64), nullable=False),
    Column("concept", String(64), nullable=False),
    PrimaryKeyConstraint(
        "ruleset_version", "concept",
        name="pk_ruleset_concepts",
    ),
)


# run_input_manifest — the scope of a run. Written in Transaction A
# before any concept is evaluated. One row per in-scope opportunity_id.
run_input_manifest = Table(
    "run_input_manifest",
    metadata,
    Column("tenant_id", String(64), nullable=False),
    Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
    Column("opportunity_id", String(64), nullable=False),
    Column("present_in_salesforce", Boolean, nullable=False),
    Column("present_in_netsuite", Boolean, nullable=False),
    PrimaryKeyConstraint(
        "tenant_id", "reconciliation_run_id", "opportunity_id",
        name="pk_run_input_manifest",
    ),
    CheckConstraint(
        "present_in_salesforce OR present_in_netsuite",
        name="ck_run_input_manifest_one_side_present",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id"],
        ["reconciliation_runs.tenant_id", "reconciliation_runs.id"],
        name="fk_run_input_manifest_run",
    ),
    Index(
        "ix_run_input_manifest_run",
        "tenant_id", "reconciliation_run_id",
    ),
)


# run_expected_evaluations — the Cartesian product of manifest and
# ruleset_concepts for the run's ruleset_version. concept_evaluations
# FKs into this table, so an evaluation for an unexpected (opportunity,
# concept) is a DB-level IntegrityError. Carries ruleset_version as an
# explicit column (revision-5 PostgreSQL fix) with composite FKs that
# match that column on both the run and the ruleset_concepts side.
run_expected_evaluations = Table(
    "run_expected_evaluations",
    metadata,
    Column("tenant_id", String(64), nullable=False),
    Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
    Column("opportunity_id", String(64), nullable=False),
    Column("concept", String(64), nullable=False),
    Column("ruleset_version", String(64), nullable=False),
    PrimaryKeyConstraint(
        "tenant_id", "reconciliation_run_id", "opportunity_id", "concept",
        name="pk_run_expected_evaluations",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id", "opportunity_id"],
        [
            "run_input_manifest.tenant_id",
            "run_input_manifest.reconciliation_run_id",
            "run_input_manifest.opportunity_id",
        ],
        name="fk_run_expected_eval_manifest",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id", "ruleset_version"],
        [
            "reconciliation_runs.tenant_id",
            "reconciliation_runs.id",
            "reconciliation_runs.ruleset_version",
        ],
        name="fk_run_expected_eval_run_ruleset",
    ),
    ForeignKeyConstraint(
        ["ruleset_version", "concept"],
        ["ruleset_concepts.ruleset_version", "ruleset_concepts.concept"],
        name="fk_run_expected_eval_ruleset_concept",
    ),
    Index(
        "ix_run_expected_evaluations_run",
        "tenant_id", "reconciliation_run_id",
    ),
)


# concept_evaluations — the complete evaluation matrix for a run.
# The two source discriminator columns are GENERATED ALWAYS AS (...)
# STORED so the composite observation FKs have a real column to match
# on. Under MATCH SIMPLE, when an observation_id is NULL the FK is not
# checked, which is the Postgres-idiomatic "optional reference with
# identity enforcement when present" the reviewer asked for.
concept_evaluations = Table(
    "concept_evaluations",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
    Column("opportunity_id", String(64), nullable=False),
    Column("concept", String(64), nullable=False),
    Column("outcome", String(32), nullable=False),
    Column("sf_observation_id", UUID(as_uuid=True), nullable=True),
    Column("ns_observation_id", UUID(as_uuid=True), nullable=True),
    Column(
        "sf_observation_source",
        String(32),
        Computed("'salesforce'", persisted=True),
    ),
    Column(
        "ns_observation_source",
        String(32),
        Computed("'netsuite'", persisted=True),
    ),
    Column("detail", JSONB, nullable=False, server_default="{}"),
    Column("evaluated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "outcome IN ("
        "'MATCH', 'MISMATCH', 'INSUFFICIENT_EVIDENCE', "
        "'NOT_EVALUATED', 'BOTH_PRESENT', 'ONE_SIDE'"
        ")",
        name="ck_concept_evaluations_outcome",
    ),
    UniqueConstraint(
        "tenant_id", "reconciliation_run_id", "opportunity_id", "concept",
        name="uq_concept_evaluations_scope",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id", "opportunity_id", "concept"],
        [
            "run_expected_evaluations.tenant_id",
            "run_expected_evaluations.reconciliation_run_id",
            "run_expected_evaluations.opportunity_id",
            "run_expected_evaluations.concept",
        ],
        name="fk_concept_evaluations_expected",
    ),
    ForeignKeyConstraint(
        [
            "sf_observation_id",
            "tenant_id",
            "reconciliation_run_id",
            "opportunity_id",
            "sf_observation_source",
        ],
        [
            "observations.id",
            "observations.tenant_id",
            "observations.reconciliation_run_id",
            "observations.opportunity_id",
            "observations.source",
        ],
        name="fk_concept_evaluations_sf_observation",
    ),
    ForeignKeyConstraint(
        [
            "ns_observation_id",
            "tenant_id",
            "reconciliation_run_id",
            "opportunity_id",
            "ns_observation_source",
        ],
        [
            "observations.id",
            "observations.tenant_id",
            "observations.reconciliation_run_id",
            "observations.opportunity_id",
            "observations.source",
        ],
        name="fk_concept_evaluations_ns_observation",
    ),
    Index(
        "ix_concept_evaluations_opp_concept",
        "tenant_id", "opportunity_id", "concept", "evaluated_at",
    ),
)


# classification_decisions — the classified interpretation of a MISMATCH
# or ONE_SIDE evaluation. FKs to the evaluation that backs it, and to
# the run via a composite FK that enforces decided_at == input_cutoff
# and ruleset_version equality.
classification_decisions = Table(
    "classification_decisions",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
    Column("opportunity_id", String(64), nullable=False),
    Column("concept", String(64), nullable=True),
    Column("evaluation_id", UUID(as_uuid=True), nullable=False),
    Column("decided_at", DateTime(timezone=True), nullable=False),
    Column("ruleset_version", String(64), nullable=False),
    Column("incident_key", String(256), nullable=False),
    Column("missing_from", String(32), nullable=True),
    Column("bucket", String(32), nullable=False),
    Column("action", String(32), nullable=False),
    Column("rule_applied", String(32), nullable=True),
    Column("root_cause", String(64), nullable=True),
    Column("values", JSONB, nullable=False, server_default="{}"),
    Column("reason", Text, nullable=True),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "bucket IN ("
        "'owned_field', 'shared_field', 'contract_gap', "
        "'missing_record', 'below_threshold'"
        ")",
        name="ck_classification_decisions_bucket",
    ),
    CheckConstraint(
        "action IN ('auto_correct', 'flag', 'hold')",
        name="ck_classification_decisions_action",
    ),
    CheckConstraint(
        "missing_from IS NULL OR missing_from IN "
        "('salesforce', 'netsuite')",
        name="ck_classification_decisions_missing_from",
    ),
    UniqueConstraint(
        "tenant_id", "reconciliation_run_id", "incident_key",
        name="uq_classification_decisions_run_incident",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "reconciliation_run_id", "decided_at", "ruleset_version"],
        [
            "reconciliation_runs.tenant_id",
            "reconciliation_runs.id",
            "reconciliation_runs.input_cutoff",
            "reconciliation_runs.ruleset_version",
        ],
        name="fk_classification_decisions_run_time_ruleset",
    ),
    ForeignKeyConstraint(
        ["evaluation_id"],
        ["concept_evaluations.id"],
        name="fk_classification_decisions_evaluation",
    ),
    Index(
        "ix_classification_decisions_incident",
        "tenant_id", "incident_key", "decided_at",
    ),
)


# -------------------------------------------------------------------
# Phase 2 Increment 2b (ADR 0006): incident lifecycle
# -------------------------------------------------------------------

# resolution_events — an operator's claim that an incident was resolved.
# A durable input event, not derived. The UNIQUE (id, tenant_id, actor)
# is the target a verification references to prove the claimant's identity.
resolution_events = Table(
    "resolution_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("incident_key", String(256), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("resolved_at", DateTime(timezone=True), nullable=False),
    Column("note", Text, nullable=True),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint(
        "id", "tenant_id", "actor",
        name="uq_resolution_events_id_tenant_actor",
    ),
    Index(
        "ix_resolution_events_incident",
        "tenant_id", "incident_key", "resolved_at",
    ),
)


# verification_events — an independent confirmation of a resolution, by a
# DIFFERENT actor. The composite FK proves the carried resolution_actor
# matches the referenced resolution; the CHECK rejects a verifier equal to
# the claimant, so a claimant cannot verify their own resolution.
verification_events = Table(
    "verification_events",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("resolution_event_id", UUID(as_uuid=True), nullable=False),
    Column("resolution_actor", String(128), nullable=False),
    Column("actor", String(128), nullable=False),
    Column("verified_at", DateTime(timezone=True), nullable=False),
    Column("note", Text, nullable=True),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "actor <> resolution_actor",
        name="ck_verification_events_distinct_actor",
    ),
    ForeignKeyConstraint(
        ["resolution_event_id", "tenant_id", "resolution_actor"],
        [
            "resolution_events.id",
            "resolution_events.tenant_id",
            "resolution_events.actor",
        ],
        name="fk_verification_events_resolution",
    ),
    Index(
        "ix_verification_events_resolution",
        "tenant_id", "resolution_event_id",
    ),
)


# incidents — one row per episode. A rebuildable projection: the id is a
# UUIDv5 over (tenant, incident_key, episode_number) so the same evidence
# and policy reproduce the same identifiers. Not authoritative evidence.
incidents = Table(
    "incidents",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("incident_key", String(256), nullable=False),
    Column("episode_number", Integer, nullable=False),
    Column("lifecycle_policy_version", Integer, nullable=False),
    Column("state", String(32), nullable=False),
    Column("opened_at", DateTime(timezone=True), nullable=False),
    Column("last_detected_at", DateTime(timezone=True), nullable=False),
    Column("first_clean_at", DateTime(timezone=True), nullable=True),
    Column("correction_sustained_at", DateTime(timezone=True), nullable=True),
    Column("clean_count", Integer, nullable=False, server_default="0"),
    Column("resolution_event_id", UUID(as_uuid=True), nullable=True),
    Column(
        "claim_contradicted", Boolean, nullable=False, server_default="false",
    ),
    Column("verification_event_id", UUID(as_uuid=True), nullable=True),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("episode_number >= 1", name="ck_incidents_episode_number"),
    CheckConstraint("clean_count >= 0", name="ck_incidents_clean_count_nonneg"),
    CheckConstraint(
        "state IN ('open', 'corrected', 'sustained')",
        name="ck_incidents_state",
    ),
    UniqueConstraint(
        "tenant_id", "incident_key", "episode_number",
        name="uq_incidents_episode",
    ),
    ForeignKeyConstraint(
        ["resolution_event_id"], ["resolution_events.id"],
        name="fk_incidents_resolution",
    ),
    ForeignKeyConstraint(
        ["verification_event_id"], ["verification_events.id"],
        name="fk_incidents_verification",
    ),
    Index(
        "ix_incidents_key",
        "tenant_id", "incident_key", "episode_number",
    ),
)


# incident_occurrences — one sighting per classification decision. The
# UNIQUE on decision_id makes "occurrences linked uniquely to decisions"
# a database rule, so a decision cannot be double-counted across episodes.
incident_occurrences = Table(
    "incident_occurrences",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("tenant_id", String(64), nullable=False),
    Column("incident_id", UUID(as_uuid=True), nullable=False),
    Column("decision_id", UUID(as_uuid=True), nullable=False),
    Column("detected_at", DateTime(timezone=True), nullable=False),
    Column("bucket", String(32), nullable=False),
    Column("action", String(32), nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("decision_id", name="uq_incident_occurrences_decision"),
    ForeignKeyConstraint(
        ["incident_id"], ["incidents.id"],
        name="fk_incident_occurrences_incident",
    ),
    ForeignKeyConstraint(
        ["decision_id"], ["classification_decisions.id"],
        name="fk_incident_occurrences_decision",
    ),
    Index(
        "ix_incident_occurrences_incident",
        "tenant_id", "incident_id", "detected_at",
    ),
)
