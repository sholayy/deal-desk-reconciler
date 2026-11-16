"""
Unit tests for the Phase 2 Increment 2a pure functions in rules.py.

These are the pure-function foundations ADR 0006 specifies:

  canonicalize_opportunity_id  — input-boundary normalization
  canonical_incident_key       — persisted-form identity serialization
  projection_incident_id       — deterministic UUIDv5 for projection rows
  ruleset_concepts             — the authoritative evaluation-target list
  compute_manifest             — scope manifest for Transaction A
  evaluate_concepts            — the complete evaluation matrix

Each test anchors one specific invariant from ADR 0006's invariants table
(numbered 21, 22, 27, 29 for this layer) or a named behavior from the
evaluation contract. Comments in each test name which invariant or
behavior it pins.
"""

from __future__ import annotations

import uuid

import pandas as pd
import pytest

import rules


# -------------------------------------------------------------------
# canonicalize_opportunity_id  (invariant 27)
# -------------------------------------------------------------------

class TestCanonicalizeOpportunityId:
    def test_accepts_canonical_form(self):
        assert rules.canonicalize_opportunity_id("OPP-001") == "OPP-001"
        assert rules.canonicalize_opportunity_id("OPP-012") == "OPP-012"
        assert rules.canonicalize_opportunity_id("OPP-99999") == "OPP-99999"

    def test_uppercases_the_opp_prefix(self):
        assert rules.canonicalize_opportunity_id("opp-001") == "OPP-001"
        assert rules.canonicalize_opportunity_id("Opp-001") == "OPP-001"
        assert rules.canonicalize_opportunity_id("oPp-001") == "OPP-001"

    def test_preserves_leading_zeros(self):
        # OPP-001 and OPP-1 are distinct identifiers; the canonicalizer
        # must not strip leading zeros.
        assert rules.canonicalize_opportunity_id("OPP-001") != rules.canonicalize_opportunity_id("OPP-1")

    def test_rejects_malformed_inputs(self):
        for bad in ["", "opp001", "OPP_001", "OPP-", "OPP-abc", " OPP-001", "OPP-001 ", "OPP-001A"]:
            with pytest.raises(ValueError, match="opportunity_id"):
                rules.canonicalize_opportunity_id(bad)

    def test_rejects_non_string(self):
        for bad in [None, 123, 1.5, [], {}]:
            with pytest.raises(ValueError, match="must be a str"):
                rules.canonicalize_opportunity_id(bad)

    def test_rejects_pipe_character(self):
        # The pipe is the incident_key segment separator; an opportunity
        # containing one would corrupt serialization downstream.
        with pytest.raises(ValueError):
            rules.canonicalize_opportunity_id("OPP-1|2")


# -------------------------------------------------------------------
# canonical_incident_key  (invariant 21)
# -------------------------------------------------------------------

class TestCanonicalIncidentKey:
    def test_field_discrepancy_serializes_with_concept(self):
        entry = {
            "opportunity_id": "OPP-001",
            "concept": "contract_value",
            "bucket": "owned_field",
        }
        assert rules.canonical_incident_key(entry) == "OPP-001|field_discrepancy|contract_value"

    def test_shared_field_normalizes_to_field_discrepancy(self):
        entry = {
            "opportunity_id": "OPP-001",
            "concept": "contract_value",
            "bucket": "shared_field",
        }
        assert rules.canonical_incident_key(entry) == "OPP-001|field_discrepancy|contract_value"

    def test_contract_gap_serializes_with_gap_name(self):
        entry = {
            "opportunity_id": "OPP-013",
            "concept": "handoff_flag",
            "bucket": "contract_gap",
        }
        assert rules.canonical_incident_key(entry) == "OPP-013|contract_gap|handoff_flag"

    def test_missing_record_serializes_with_direction(self):
        entry = {
            "opportunity_id": "OPP-012",
            "concept": None,
            "bucket": "missing_record",
            "missing_from": "mission_control",
        }
        assert rules.canonical_incident_key(entry) == "OPP-012|missing_record|missing_from:mission_control"

    def test_opposite_missing_directions_produce_distinct_keys(self):
        entry_sf = {
            "opportunity_id": "OPP-012", "concept": None,
            "bucket": "missing_record", "missing_from": "salesforce",
        }
        entry_mc = {
            "opportunity_id": "OPP-012", "concept": None,
            "bucket": "missing_record", "missing_from": "mission_control",
        }
        # ADR 0006 explicitly requires direction in the key so these do
        # not collapse to one incident.
        assert rules.canonical_incident_key(entry_sf) != rules.canonical_incident_key(entry_mc)

    def test_held_missing_normalizes_to_missing_record(self):
        held = {
            "opportunity_id": "OPP-012", "concept": None,
            "bucket": "below_threshold", "missing_from": "mission_control",
        }
        flagged = {
            "opportunity_id": "OPP-012", "concept": None,
            "bucket": "missing_record", "missing_from": "mission_control",
        }
        # Held-to-flagged transitions must share identity (invariant 12).
        assert rules.canonical_incident_key(held) == rules.canonical_incident_key(flagged)

    def test_held_field_normalizes_to_field_discrepancy(self):
        held = {
            "opportunity_id": "OPP-001", "concept": "contract_value",
            "bucket": "below_threshold",
        }
        actionable = {
            "opportunity_id": "OPP-001", "concept": "contract_value",
            "bucket": "owned_field",
        }
        assert rules.canonical_incident_key(held) == rules.canonical_incident_key(actionable)

    def test_opp_prefix_casing_drift_produces_one_key(self):
        a = {"opportunity_id": "OPP-001", "concept": "contract_value", "bucket": "owned_field"}
        b = {"opportunity_id": "opp-001", "concept": "contract_value", "bucket": "owned_field"}
        assert rules.canonical_incident_key(a) == rules.canonical_incident_key(b)

    def test_missing_record_without_direction_raises(self):
        entry = {"opportunity_id": "OPP-012", "concept": None, "bucket": "missing_record"}
        with pytest.raises(ValueError, match="missing_from"):
            rules.canonical_incident_key(entry)

    def test_missing_record_with_invalid_direction_raises(self):
        for bad in ["sf", "SALESFORCE", "mc", "", None]:
            entry = {
                "opportunity_id": "OPP-012", "concept": None,
                "bucket": "missing_record", "missing_from": bad,
            }
            with pytest.raises(ValueError, match="missing_from"):
                rules.canonical_incident_key(entry)

    def test_field_discrepancy_without_concept_raises(self):
        entry = {"opportunity_id": "OPP-001", "concept": None, "bucket": "owned_field"}
        with pytest.raises(ValueError, match="concept"):
            rules.canonical_incident_key(entry)

    def test_returns_nfc_normalized(self):
        # NFD input ("OPP-001" is pure ASCII so this is somewhat academic;
        # we still assert the output passes NFC so a future concept name
        # with accents would normalize correctly).
        entry = {"opportunity_id": "OPP-001", "concept": "contract_value", "bucket": "owned_field"}
        import unicodedata
        key = rules.canonical_incident_key(entry)
        assert key == unicodedata.normalize("NFC", key)


# -------------------------------------------------------------------
# projection_incident_id  (invariant 15 support)
# -------------------------------------------------------------------

class TestProjectionIncidentId:
    def test_is_deterministic(self):
        a = rules.projection_incident_id("tenant-1", "OPP-001|field_discrepancy|contract_value", 1)
        b = rules.projection_incident_id("tenant-1", "OPP-001|field_discrepancy|contract_value", 1)
        assert a == b

    def test_differs_by_tenant(self):
        a = rules.projection_incident_id("tenant-1", "OPP-001|field_discrepancy|contract_value", 1)
        b = rules.projection_incident_id("tenant-2", "OPP-001|field_discrepancy|contract_value", 1)
        assert a != b

    def test_differs_by_incident_key(self):
        a = rules.projection_incident_id("t", "OPP-001|field_discrepancy|contract_value", 1)
        b = rules.projection_incident_id("t", "OPP-001|field_discrepancy|opportunity_owner", 1)
        assert a != b

    def test_differs_by_episode_number(self):
        a = rules.projection_incident_id("t", "OPP-001|field_discrepancy|contract_value", 1)
        b = rules.projection_incident_id("t", "OPP-001|field_discrepancy|contract_value", 2)
        assert a != b

    def test_returns_uuid5_version(self):
        incident_id = rules.projection_incident_id("tenant-1", "OPP-001|missing_record|missing_from:salesforce", 1)
        assert isinstance(incident_id, uuid.UUID)
        assert incident_id.version == 5

    def test_rejects_invalid_episode_number(self):
        for bad in [0, -1, 1.5, "1", None]:
            with pytest.raises(ValueError, match="episode_number"):
                rules.projection_incident_id("tenant-1", "OPP-001|x|y", bad)

    def test_rejects_empty_tenant_or_key(self):
        with pytest.raises(ValueError, match="tenant_id"):
            rules.projection_incident_id("", "k", 1)
        with pytest.raises(ValueError, match="incident_key_str"):
            rules.projection_incident_id("t", "", 1)


# -------------------------------------------------------------------
# ruleset_concepts
# -------------------------------------------------------------------

class TestRulesetConcepts:
    def test_includes_every_field(self):
        contract = {
            "fields": {
                "customer_name": {"owner": "salesforce", "rule": "ownership"},
                "contract_value": {"owner": "shared", "rule": "recency"},
            },
            "contract_gaps": {},
        }
        assert "customer_name" in rules.ruleset_concepts(contract)
        assert "contract_value" in rules.ruleset_concepts(contract)

    def test_includes_policy_excluded_fields(self):
        # Policy-excluded concepts still get evaluation rows (with
        # NOT_EVALUATED outcome), so they MUST appear in ruleset_concepts.
        contract = {
            "fields": {
                "commercial_approval_status": {
                    "owner": "salesforce", "rule": "ownership",
                    "salesforce_only": True,
                },
                "delivery_squad": {
                    "owner": "mission_control", "rule": "ownership",
                    "mission_control_only": True,
                },
            },
            "contract_gaps": {},
        }
        assert "commercial_approval_status" in rules.ruleset_concepts(contract)
        assert "delivery_squad" in rules.ruleset_concepts(contract)

    def test_includes_contract_gaps(self):
        contract = {"fields": {}, "contract_gaps": {"handoff_flag": {"reason": "..."}}}
        assert "handoff_flag" in rules.ruleset_concepts(contract)

    def test_always_includes_record_presence(self):
        contract = {"fields": {}, "contract_gaps": {}}
        assert rules.RECORD_PRESENCE_CONCEPT in rules.ruleset_concepts(contract)

    def test_order_is_stable(self):
        contract = {
            "fields": {"a": {}, "b": {}, "c": {}},
            "contract_gaps": {"gap1": {"reason": "x"}},
        }
        assert rules.ruleset_concepts(contract) == [
            "a", "b", "c", "gap1", rules.RECORD_PRESENCE_CONCEPT,
        ]


# -------------------------------------------------------------------
# compute_manifest
# -------------------------------------------------------------------

class TestComputeManifest:
    def test_opportunity_in_both_marks_both_present(self):
        sf = pd.DataFrame({"opportunity_id": ["OPP-001"]})
        mc = pd.DataFrame({"opportunity_id": ["OPP-001"]})
        rows = rules.compute_manifest(sf, mc)
        assert rows == [{
            "opportunity_id": "OPP-001",
            "present_in_salesforce": True,
            "present_in_mission_control": True,
        }]

    def test_opportunity_in_salesforce_only(self):
        sf = pd.DataFrame({"opportunity_id": ["OPP-012"]})
        mc = pd.DataFrame({"opportunity_id": []})
        rows = rules.compute_manifest(sf, mc)
        assert rows == [{
            "opportunity_id": "OPP-012",
            "present_in_salesforce": True,
            "present_in_mission_control": False,
        }]

    def test_opportunity_in_mission_control_only(self):
        sf = pd.DataFrame({"opportunity_id": []})
        mc = pd.DataFrame({"opportunity_id": ["OPP-014"]})
        rows = rules.compute_manifest(sf, mc)
        assert rows == [{
            "opportunity_id": "OPP-014",
            "present_in_salesforce": False,
            "present_in_mission_control": True,
        }]

    def test_canonicalizes_opportunity_ids(self):
        sf = pd.DataFrame({"opportunity_id": ["opp-001"]})
        mc = pd.DataFrame({"opportunity_id": ["OPP-001"]})
        rows = rules.compute_manifest(sf, mc)
        # Both should normalize to OPP-001 and the opportunity shows as
        # present in both systems.
        assert len(rows) == 1
        assert rows[0]["opportunity_id"] == "OPP-001"
        assert rows[0]["present_in_salesforce"] is True
        assert rows[0]["present_in_mission_control"] is True

    def test_rejects_duplicate_within_snapshot(self):
        sf = pd.DataFrame({"opportunity_id": ["OPP-001", "OPP-001"]})
        mc = pd.DataFrame({"opportunity_id": []})
        with pytest.raises(ValueError, match="duplicate"):
            rules.compute_manifest(sf, mc)

    def test_rejects_malformed_opportunity_id(self):
        sf = pd.DataFrame({"opportunity_id": ["OPP-001", "garbage"]})
        mc = pd.DataFrame({"opportunity_id": []})
        with pytest.raises(ValueError, match="opportunity_id"):
            rules.compute_manifest(sf, mc)

    def test_rejects_missing_column(self):
        sf = pd.DataFrame({"not_opp": [1, 2]})
        mc = pd.DataFrame({"opportunity_id": []})
        with pytest.raises(ValueError, match="opportunity_id column"):
            rules.compute_manifest(sf, mc)

    def test_rows_are_sorted_by_opportunity_id(self):
        sf = pd.DataFrame({"opportunity_id": ["OPP-003", "OPP-001"]})
        mc = pd.DataFrame({"opportunity_id": ["OPP-002"]})
        rows = rules.compute_manifest(sf, mc)
        assert [r["opportunity_id"] for r in rows] == ["OPP-001", "OPP-002", "OPP-003"]


# -------------------------------------------------------------------
# evaluate_concepts
# -------------------------------------------------------------------

# Minimal ruleset covering every outcome path.
MINI_CONTRACT = {
    "fields": {
        "customer_name": {
            "owner": "salesforce", "rule": "ownership",
            "reason": "SF owns.",
        },
        "contract_value": {
            "owner": "shared", "rule": "recency",
            "reason": "both update.",
        },
        "commercial_approval_status": {
            "owner": "salesforce", "rule": "ownership",
            "reason": "SF only.", "salesforce_only": True,
        },
        "delivery_squad": {
            "owner": "mission_control", "rule": "ownership",
            "reason": "MC only.", "mission_control_only": True,
        },
    },
    "contract_gaps": {
        "handoff_flag": {"reason": "Gap reason."},
    },
    "persistence_threshold_hours": {
        "field_discrepancy": 1, "missing_record": 24, "default": 4,
    },
}


def _row(opp_id, presence, **fields):
    """Build a one-row DataFrame-like record for evaluate_concepts."""
    base = {"opportunity_id": opp_id, "presence": presence}
    base.update(fields)
    return base


def _run(rows):
    return pd.DataFrame(rows)


class TestEvaluateConcepts:
    def test_emits_one_row_per_opportunity_concept_pair(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="A", customer_name_mc="A",
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, run_timestamp=None)
        # 4 fields + 1 gap + record_presence = 6 per opportunity.
        assert len(out) == 6

    def test_match_when_values_agree(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="Acme", customer_name_mc="Acme",
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        assert by_concept["customer_name"]["outcome"] == "MATCH"
        assert by_concept["contract_value"]["outcome"] == "MATCH"
        assert by_concept["handoff_flag"]["outcome"] == "MATCH"

    def test_mismatch_when_values_differ(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="Acme", customer_name_mc="Different",
                            contract_value_sf=100, contract_value_mc=200,
                            handoff_flag_sf=True, handoff_flag_mc=False)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        assert by_concept["customer_name"]["outcome"] == "MISMATCH"
        assert by_concept["contract_value"]["outcome"] == "MISMATCH"
        assert by_concept["handoff_flag"]["outcome"] == "MISMATCH"

    def test_insufficient_evidence_when_sf_side_null(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf=None, customer_name_mc="Acme",
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        assert by_concept["customer_name"]["outcome"] == "INSUFFICIENT_EVIDENCE"
        assert by_concept["customer_name"]["detail"]["sf_null"] is True

    def test_insufficient_evidence_when_mc_side_null(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="Acme", customer_name_mc=None,
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        assert by_concept["customer_name"]["outcome"] == "INSUFFICIENT_EVIDENCE"
        assert by_concept["customer_name"]["detail"]["mc_null"] is True

    def test_not_evaluated_for_policy_excluded_concepts(self):
        """Invariant 29: policy-excluded concepts cannot become MATCH."""
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="A", customer_name_mc="A",
                            contract_value_sf=100, contract_value_mc=100,
                            commercial_approval_status_sf="X", commercial_approval_status_mc="X",
                            delivery_squad_sf="Alpha", delivery_squad_mc="Alpha",
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        # Even though the values happen to match, policy exclusion wins.
        assert by_concept["commercial_approval_status"]["outcome"] == "NOT_EVALUATED"
        assert by_concept["delivery_squad"]["outcome"] == "NOT_EVALUATED"

    def test_both_present_for_record_presence_when_opportunity_in_both(self):
        joined = _run([_row("OPP-001", "both",
                            customer_name_sf="A", customer_name_mc="A",
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        rp = next(e for e in out if e["concept"] == rules.RECORD_PRESENCE_CONCEPT)
        assert rp["outcome"] == "BOTH_PRESENT"
        assert rp["detail"] == {
            "present_in_salesforce": True,
            "present_in_mission_control": True,
        }

    def test_one_side_for_salesforce_only(self):
        joined = _run([_row("OPP-012", "salesforce_only")])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        rp = next(e for e in out if e["concept"] == rules.RECORD_PRESENCE_CONCEPT)
        assert rp["outcome"] == "ONE_SIDE"
        assert rp["detail"]["missing_from"] == "mission_control"

    def test_one_side_for_mission_control_only(self):
        joined = _run([_row("OPP-014", "mission_control_only")])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        rp = next(e for e in out if e["concept"] == rules.RECORD_PRESENCE_CONCEPT)
        assert rp["outcome"] == "ONE_SIDE"
        assert rp["detail"]["missing_from"] == "salesforce"

    def test_insufficient_evidence_for_field_when_opportunity_in_one_system_only(self):
        joined = _run([_row("OPP-012", "salesforce_only")])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        by_concept = {e["concept"]: e for e in out}
        # Comparable field concepts become INSUFFICIENT_EVIDENCE, not NOT_EVALUATED;
        # NOT_EVALUATED is reserved for policy exclusion per the ADR.
        assert by_concept["customer_name"]["outcome"] == "INSUFFICIENT_EVIDENCE"
        assert by_concept["contract_value"]["outcome"] == "INSUFFICIENT_EVIDENCE"
        assert by_concept["handoff_flag"]["outcome"] == "INSUFFICIENT_EVIDENCE"
        # Policy-excluded concepts remain NOT_EVALUATED regardless of presence.
        assert by_concept["commercial_approval_status"]["outcome"] == "NOT_EVALUATED"
        assert by_concept["delivery_squad"]["outcome"] == "NOT_EVALUATED"

    def test_every_outcome_is_in_the_vocabulary(self):
        joined = _run([
            _row("OPP-001", "both",
                 customer_name_sf="A", customer_name_mc="B",
                 contract_value_sf=100, contract_value_mc=100,
                 commercial_approval_status_sf="X", commercial_approval_status_mc="X",
                 delivery_squad_sf="Alpha", delivery_squad_mc="Alpha",
                 handoff_flag_sf=None, handoff_flag_mc=True),
            _row("OPP-012", "salesforce_only"),
        ])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        for row in out:
            assert row["outcome"] in rules.EVALUATION_OUTCOMES, (
                f"Unknown outcome {row['outcome']!r} for {row}"
            )

    def test_opportunity_ids_are_canonicalized(self):
        joined = _run([_row("opp-001", "both",
                            customer_name_sf="A", customer_name_mc="A",
                            contract_value_sf=100, contract_value_mc=100,
                            handoff_flag_sf=True, handoff_flag_mc=True)])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        assert all(row["opportunity_id"] == "OPP-001" for row in out)

    def test_evaluation_count_equals_opportunities_times_concepts(self):
        """The completion guard relies on this being len(manifest) * len(ruleset_concepts)."""
        joined = _run([
            _row("OPP-001", "both",
                 customer_name_sf="A", customer_name_mc="A",
                 contract_value_sf=100, contract_value_mc=100,
                 handoff_flag_sf=True, handoff_flag_mc=True),
            _row("OPP-012", "salesforce_only"),
            _row("OPP-014", "mission_control_only"),
        ])
        out = rules.evaluate_concepts(joined, MINI_CONTRACT, {}, None)
        expected = len(joined) * len(rules.ruleset_concepts(MINI_CONTRACT))
        assert len(out) == expected
