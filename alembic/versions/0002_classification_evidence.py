"""Phase 2 Increment 2a: classification evidence tables.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-15

ADR 0006 (accepted) specifies the evidence substrate that the lifecycle
projection (Increment 2b) and the dashboard (Increment 3b) consume. This
migration lands the schema for it. No scenario or rule is being changed;
the Phase 1 classifier output is unchanged.

What this adds:

  reconciliation_runs (existing table)
    - UNIQUE (tenant_id, id, ruleset_version): target for the composite
      FK from run_expected_evaluations.
    - UNIQUE (tenant_id, id, input_cutoff, ruleset_version): target for
      the composite FK from classification_decisions that enforces
      decided_at == input_cutoff and ruleset_version equality.
    - salesforce_input_sha256 / mission_control_input_sha256 (nullable
      at the DB layer; write helper enforces NOT NULL for new runs).
      Each is the SHA-256 of the raw input bytes the batch runner read
      before any parsing. Both must be computed inside the write helper
      from supplied bytes, never trusted as a caller parameter.
    - expected_evaluation_count (NOT NULL, default 0, CHECK >= 0):
      convenience column so the completion guard reads a scalar instead
      of running COUNT(*) on run_expected_evaluations. The write helper
      sets it at Transaction A commit; a CI test additionally asserts
      it equals the actual row count.
    - lifecycle_policy_version (NOT NULL, default 1): carried for
      forward compatibility with Increment 2b's lifecycle projector.

  observations (existing table)
    - source_snapshot_sha256 (nullable; write helper enforces NOT NULL
      for observations attached to a reconciliation_run_id and verifies
      the hash matches the run's recorded value).
    - UNIQUE (id, tenant_id, reconciliation_run_id, opportunity_id,
      source): target for the composite observation FKs on
      concept_evaluations. Trivially unique because id alone is PK;
      declared so Postgres will accept the FK.

  ruleset_concepts (new, PK (ruleset_version, concept))
    Seeded here for ruleset_version 'v1' from a HARDCODED list, not from
    live contract.yaml. This keeps the DB's expected-set stable across
    future contract.yaml edits. A CI test asserts the seed equals
    rules.ruleset_concepts(contract) for v1 so drift fails loudly.

  run_input_manifest (new, PK (tenant_id, run_id, opportunity_id))
    The scope manifest for a reconciliation run. Written in Transaction A
    before any concept is evaluated. Enforces "at least one side present"
    by CHECK. Opportunities absent from the manifest produce no evidence.

  run_expected_evaluations (new, PK (tenant_id, run_id, opportunity_id,
                                      concept))
    Every (opportunity, concept) the run was expected to evaluate.
    Cartesian product of manifest x ruleset_concepts for the run's
    ruleset_version. concept_evaluations FKs into this table, so an
    evaluation for an unexpected concept is a DB-level IntegrityError.
    Carries ruleset_version as an explicit column (per revision-5 fix)
    with composite FKs that match that column on both referenced tables.

  concept_evaluations (new, PK id)
    One row per expected (opportunity, concept) at run completion.
    Outcome is one of MATCH / MISMATCH / INSUFFICIENT_EVIDENCE /
    NOT_EVALUATED / BOTH_PRESENT / ONE_SIDE (enforced by CHECK).
    sf_observation_id and mc_observation_id are nullable; their
    composite FKs match via generated-stored source discriminator
    columns ('salesforce' and 'mission_control'). Under MATCH SIMPLE,
    when the observation id is NULL the FK is not checked, which is the
    Postgres-idiomatic way to model "optional reference with identity
    enforcement when present" that the reviewer asked for.

  classification_decisions (new, PK id)
    The classified interpretation of a MISMATCH or ONE_SIDE evaluation.
    FKs to the backing evaluation by id. Composite FK on
    (tenant_id, reconciliation_run_id, decided_at, ruleset_version)
    against the matching UNIQUE on reconciliation_runs, so decided_at
    equals input_cutoff and ruleset_version agrees are both DB-enforced.
    bucket and action use CHECK with the vocabulary the Phase 1
    classifier already emits.

What this migration does NOT do:

  Create incidents, incident_occurrences, or resolution_events. Those
  are Increment 2b, migration 0003.

Downgrade: reverses every creation in dependency-safe order. Round-tripped
in the migration-test database by tests/test_migrations.py.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID


# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# The hardcoded concept list for ruleset_version 'v1'. Edit this list
# only in the same commit that bumps the ruleset version. A CI test
# asserts this equals rules.ruleset_concepts(contract) for the current
# contract.yaml so YAML and migration cannot silently drift apart.
RULESET_V1_CONCEPTS = (
    # Fields (contract.yaml 'fields' section, in declaration order).
    "customer_name",
    "commercial_approval_status",
    "opportunity_owner",
    "stage",
    "delivery_squad",
    "kickoff_date",
    "project_status",
    "program_lead",
    "contract_value",
    # Contract gaps.
    "handoff_flag",
    # The record-presence pseudo-concept (ADR 0006).
    "record_presence",
)
RULESET_V1_VERSION = "v1"


def upgrade() -> None:
    # ---------------------------------------------------------------
    # reconciliation_runs: new UNIQUE keys and new columns
    # ---------------------------------------------------------------
    op.create_unique_constraint(
        "uq_reconciliation_runs_tenant_id_ruleset",
        "reconciliation_runs",
        ["tenant_id", "id", "ruleset_version"],
    )
    op.create_unique_constraint(
        "uq_reconciliation_runs_tenant_id_cutoff_ruleset",
        "reconciliation_runs",
        ["tenant_id", "id", "input_cutoff", "ruleset_version"],
    )

    op.add_column(
        "reconciliation_runs",
        sa.Column("salesforce_input_sha256", sa.CHAR(64), nullable=True),
    )
    op.add_column(
        "reconciliation_runs",
        sa.Column("mission_control_input_sha256", sa.CHAR(64), nullable=True),
    )
    op.add_column(
        "reconciliation_runs",
        sa.Column(
            "expected_evaluation_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.create_check_constraint(
        "reconciliation_runs_expected_count_nonnegative",
        "reconciliation_runs",
        "expected_evaluation_count >= 0",
    )
    op.add_column(
        "reconciliation_runs",
        sa.Column(
            "lifecycle_policy_version",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )

    # ---------------------------------------------------------------
    # observations: source_snapshot_sha256 and the composite UNIQUE
    # that will serve as the FK target for concept_evaluations
    # ---------------------------------------------------------------
    op.add_column(
        "observations",
        sa.Column("source_snapshot_sha256", sa.CHAR(64), nullable=True),
    )
    op.create_unique_constraint(
        "uq_observations_run_opp_source",
        "observations",
        ["id", "tenant_id", "reconciliation_run_id", "opportunity_id", "source"],
    )

    # ---------------------------------------------------------------
    # ruleset_concepts (new table, seeded in this migration)
    # ---------------------------------------------------------------
    ruleset_concepts = op.create_table(
        "ruleset_concepts",
        sa.Column("ruleset_version", sa.String(64), nullable=False),
        sa.Column("concept", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint(
            "ruleset_version", "concept",
            name="pk_ruleset_concepts",
        ),
    )
    op.bulk_insert(
        ruleset_concepts,
        [
            {"ruleset_version": RULESET_V1_VERSION, "concept": c}
            for c in RULESET_V1_CONCEPTS
        ],
    )

    # ---------------------------------------------------------------
    # run_input_manifest (new table)
    # ---------------------------------------------------------------
    op.create_table(
        "run_input_manifest",
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
        sa.Column("opportunity_id", sa.String(64), nullable=False),
        sa.Column("present_in_salesforce", sa.Boolean(), nullable=False),
        sa.Column("present_in_mission_control", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id", "reconciliation_run_id", "opportunity_id",
            name="pk_run_input_manifest",
        ),
        sa.CheckConstraint(
            "present_in_salesforce OR present_in_mission_control",
            name="ck_run_input_manifest_one_side_present",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconciliation_run_id"],
            ["reconciliation_runs.tenant_id", "reconciliation_runs.id"],
            name="fk_run_input_manifest_run",
        ),
    )
    op.create_index(
        "ix_run_input_manifest_run",
        "run_input_manifest",
        ["tenant_id", "reconciliation_run_id"],
    )

    # ---------------------------------------------------------------
    # run_expected_evaluations (new table)
    # ---------------------------------------------------------------
    op.create_table(
        "run_expected_evaluations",
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
        sa.Column("opportunity_id", sa.String(64), nullable=False),
        sa.Column("concept", sa.String(64), nullable=False),
        sa.Column("ruleset_version", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id", "reconciliation_run_id", "opportunity_id", "concept",
            name="pk_run_expected_evaluations",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconciliation_run_id", "opportunity_id"],
            [
                "run_input_manifest.tenant_id",
                "run_input_manifest.reconciliation_run_id",
                "run_input_manifest.opportunity_id",
            ],
            name="fk_run_expected_eval_manifest",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconciliation_run_id", "ruleset_version"],
            [
                "reconciliation_runs.tenant_id",
                "reconciliation_runs.id",
                "reconciliation_runs.ruleset_version",
            ],
            name="fk_run_expected_eval_run_ruleset",
        ),
        sa.ForeignKeyConstraint(
            ["ruleset_version", "concept"],
            ["ruleset_concepts.ruleset_version", "ruleset_concepts.concept"],
            name="fk_run_expected_eval_ruleset_concept",
        ),
    )
    op.create_index(
        "ix_run_expected_evaluations_run",
        "run_expected_evaluations",
        ["tenant_id", "reconciliation_run_id"],
    )

    # ---------------------------------------------------------------
    # concept_evaluations (new table)
    #
    # The two source discriminator columns are GENERATED ALWAYS AS (...)
    # STORED so the composite observation FKs have a real column to
    # match on. Under MATCH SIMPLE, when the corresponding
    # {sf,mc}_observation_id is NULL the FK is not checked; this is how
    # "optional reference with identity enforcement when present" is
    # modeled in Postgres.
    # ---------------------------------------------------------------
    op.create_table(
        "concept_evaluations",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
        sa.Column("opportunity_id", sa.String(64), nullable=False),
        sa.Column("concept", sa.String(64), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("sf_observation_id", UUID(as_uuid=True), nullable=True),
        sa.Column("mc_observation_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "sf_observation_source",
            sa.String(32),
            sa.Computed("'salesforce'", persisted=True),
        ),
        sa.Column(
            "mc_observation_source",
            sa.String(32),
            sa.Computed("'mission_control'", persisted=True),
        ),
        sa.Column("detail", JSONB, nullable=False, server_default="{}"),
        sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ("
            "'MATCH', 'MISMATCH', 'INSUFFICIENT_EVIDENCE', "
            "'NOT_EVALUATED', 'BOTH_PRESENT', 'ONE_SIDE'"
            ")",
            name="ck_concept_evaluations_outcome",
        ),
        sa.UniqueConstraint(
            "tenant_id", "reconciliation_run_id", "opportunity_id", "concept",
            name="uq_concept_evaluations_scope",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconciliation_run_id", "opportunity_id", "concept"],
            [
                "run_expected_evaluations.tenant_id",
                "run_expected_evaluations.reconciliation_run_id",
                "run_expected_evaluations.opportunity_id",
                "run_expected_evaluations.concept",
            ],
            name="fk_concept_evaluations_expected",
        ),
        sa.ForeignKeyConstraint(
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
        sa.ForeignKeyConstraint(
            [
                "mc_observation_id",
                "tenant_id",
                "reconciliation_run_id",
                "opportunity_id",
                "mc_observation_source",
            ],
            [
                "observations.id",
                "observations.tenant_id",
                "observations.reconciliation_run_id",
                "observations.opportunity_id",
                "observations.source",
            ],
            name="fk_concept_evaluations_mc_observation",
        ),
    )
    op.create_index(
        "ix_concept_evaluations_opp_concept",
        "concept_evaluations",
        ["tenant_id", "opportunity_id", "concept", "evaluated_at"],
    )

    # ---------------------------------------------------------------
    # classification_decisions (new table)
    # ---------------------------------------------------------------
    op.create_table(
        "classification_decisions",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("reconciliation_run_id", UUID(as_uuid=True), nullable=False),
        sa.Column("opportunity_id", sa.String(64), nullable=False),
        sa.Column("concept", sa.String(64), nullable=True),
        sa.Column("evaluation_id", UUID(as_uuid=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ruleset_version", sa.String(64), nullable=False),
        sa.Column("incident_key", sa.String(256), nullable=False),
        sa.Column("missing_from", sa.String(32), nullable=True),
        sa.Column("bucket", sa.String(32), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("rule_applied", sa.String(32), nullable=True),
        sa.Column("root_cause", sa.String(64), nullable=True),
        sa.Column("values", JSONB, nullable=False, server_default="{}"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "bucket IN ("
            "'owned_field', 'shared_field', 'contract_gap', "
            "'missing_record', 'below_threshold'"
            ")",
            name="ck_classification_decisions_bucket",
        ),
        sa.CheckConstraint(
            "action IN ('auto_correct', 'flag', 'hold')",
            name="ck_classification_decisions_action",
        ),
        sa.CheckConstraint(
            "missing_from IS NULL OR missing_from IN "
            "('salesforce', 'mission_control')",
            name="ck_classification_decisions_missing_from",
        ),
        sa.UniqueConstraint(
            "tenant_id", "reconciliation_run_id", "incident_key",
            name="uq_classification_decisions_run_incident",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconciliation_run_id", "decided_at", "ruleset_version"],
            [
                "reconciliation_runs.tenant_id",
                "reconciliation_runs.id",
                "reconciliation_runs.input_cutoff",
                "reconciliation_runs.ruleset_version",
            ],
            name="fk_classification_decisions_run_time_ruleset",
        ),
        sa.ForeignKeyConstraint(
            ["evaluation_id"],
            ["concept_evaluations.id"],
            name="fk_classification_decisions_evaluation",
        ),
    )
    op.create_index(
        "ix_classification_decisions_incident",
        "classification_decisions",
        ["tenant_id", "incident_key", "decided_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_classification_decisions_incident",
        table_name="classification_decisions",
    )
    op.drop_table("classification_decisions")

    op.drop_index(
        "ix_concept_evaluations_opp_concept",
        table_name="concept_evaluations",
    )
    op.drop_table("concept_evaluations")

    op.drop_index(
        "ix_run_expected_evaluations_run",
        table_name="run_expected_evaluations",
    )
    op.drop_table("run_expected_evaluations")

    op.drop_index("ix_run_input_manifest_run", table_name="run_input_manifest")
    op.drop_table("run_input_manifest")

    op.drop_table("ruleset_concepts")

    op.drop_constraint(
        "uq_observations_run_opp_source",
        "observations",
        type_="unique",
    )
    op.drop_column("observations", "source_snapshot_sha256")

    op.drop_column("reconciliation_runs", "lifecycle_policy_version")
    op.drop_constraint(
        "reconciliation_runs_expected_count_nonnegative",
        "reconciliation_runs",
        type_="check",
    )
    op.drop_column("reconciliation_runs", "expected_evaluation_count")
    op.drop_column("reconciliation_runs", "mission_control_input_sha256")
    op.drop_column("reconciliation_runs", "salesforce_input_sha256")

    op.drop_constraint(
        "uq_reconciliation_runs_tenant_id_cutoff_ruleset",
        "reconciliation_runs",
        type_="unique",
    )
    op.drop_constraint(
        "uq_reconciliation_runs_tenant_id_ruleset",
        "reconciliation_runs",
        type_="unique",
    )
