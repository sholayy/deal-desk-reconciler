"""
Drift guards: the v1 ruleset must mean the same thing in three places.

The SOP (contract.yaml, read through rules.ruleset_concepts), the migration
that seeds the ruleset_concepts table (RULESET_V1_CONCEPTS in migration
0002), and the rows actually seeded in the database must all agree. If they
drift, a run's expected-evaluation grid stops matching the policy it claims
to enforce, and the completion guard counts against the wrong target.

Migration 0002's own comment promises this check. These tests are that
promise, made real.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml
from sqlalchemy import select

import rules
from db.models import reconciliation_runs, ruleset_concepts


_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONTRACT = _REPO_ROOT / "contract.yaml"
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0002_classification_evidence.py"


def _contract_concepts():
    contract = yaml.safe_load(_CONTRACT.read_text())
    return rules.ruleset_concepts(contract)


def _load_migration():
    """Load migration 0002 by path. Its filename starts with a digit, so it
    cannot be a normal import; only its module-level constants are read."""
    spec = importlib.util.spec_from_file_location("_migration_0002", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_constant_matches_contract():
    """The hardcoded seed list equals what the SOP produces, in order."""
    migration = _load_migration()
    assert migration.RULESET_V1_CONCEPTS == tuple(_contract_concepts())


def test_migration_version_is_v1():
    migration = _load_migration()
    assert migration.RULESET_V1_VERSION == "v1"


def test_seeded_rows_match_contract(db_session):
    """The rows actually seeded in the database equal the SOP's concept set."""
    seeded = db_session.execute(
        select(ruleset_concepts.c.concept).where(
            ruleset_concepts.c.ruleset_version == "v1"
        )
    ).scalars().all()
    assert set(seeded) == set(_contract_concepts())


def test_lifecycle_policy_version_matches_run_default():
    """The SOP's lifecycle version equals the run column's default, so bumping
    one without the other fails loudly (ADR 0006: runs record their version)."""
    policy = yaml.safe_load(_CONTRACT.read_text())["incident_lifecycle"]
    run_default = int(
        str(reconciliation_runs.c.lifecycle_policy_version.server_default.arg)
    )
    assert policy["version"] == run_default
    assert isinstance(policy["sustained_clean_threshold"], int)
    assert policy["sustained_clean_threshold"] >= 1
    assert policy["monitoring_no_evidence"] in {"pause", "reset"}
