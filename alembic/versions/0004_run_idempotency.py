"""Increment 3: idempotency index on completed-run identity.

A completed reconciliation run is uniquely identified by its tenant, input
cutoff, the content hash of each source export, and the ruleset version. This
partial unique index enforces at most one COMPLETED run per identity, so a
retry of the same inputs under the same rules cannot create duplicate business
history, even under concurrent requests. Runs still 'started' or 'failed' are
excluded, so an in-flight or abandoned attempt never blocks the real one, and a
new cutoff or a changed ruleset is a genuinely new observation.

Revision ID: 0004
Revises: 0003
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX = "uq_completed_run_identity"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        "reconciliation_runs",
        [
            "tenant_id",
            "input_cutoff",
            "salesforce_input_sha256",
            "netsuite_input_sha256",
            "ruleset_version",
        ],
        unique=True,
        postgresql_where=sa.text("status = 'completed'"),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="reconciliation_runs")
