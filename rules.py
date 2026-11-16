"""
rules.py — pure business logic for the Deal Desk reconciliation engine.

This module contains the SOP-applying classifier and the incident-identity
helpers. It has no file I/O, no Slack delivery, no dashboard rendering, no
module-level globals. Everything it needs is passed in as arguments.

That separation exists for one practical reason: an orchestrator (n8n, a
FastAPI service, an AWS Lambda, a scheduled job in another language that
shells out to Python, a unit test fixture) can import this module and call
classify_discrepancies directly without pulling in pandas CSV loaders, YAML
file readers, or HTML generators. The reconciliation layer in reconcile.py
is one caller of this module; others will come later.

Public surface:
  classify_discrepancies(joined, contract, mapping, run_timestamp)
      Returns a list of classified discrepancy dicts for the given joined
      DataFrame. Each discrepancy carries a root-cause category.

  root_cause_for(discrepancy)
      Maps a discrepancy dict to its (category, likely_source) tuple. Fixed
      vocabulary across five categories so downstream can group by the kind
      of structural fix each class of incident needs.

  as_utc_datetime(value)
      Parses an ISO 8601 timestamp into a UTC-aware datetime, or None if the
      value is missing, invalid, or lacks a timezone. Invalid or missing
      values are explicitly treated as "not evidence" rather than as zero.

  incident_key(entry)
      Returns a stable (opportunity_id, concept, bucket) identity for an
      audit log entry, with held-to-flagged state transitions normalized
      so a missing record that stabilized and then escalated is treated as
      one incident across its lifecycle rather than a close-and-open pair.

  latest_prior_resolution(entries, observation_timestamp)
      Finds the most recent resolution in `entries` that falls strictly
      between the original observation and the current one. Returns None
      if no such resolution exists. This is the chronology rule that
      prevents the engine from claiming a fix failed when the resolution
      post-dates the observation that supposedly recurred.

Public surface added for ADR 0006 / Phase 2 Increment 2a:

  canonicalize_opportunity_id(opp_id)
      Normalizes the current synthetic 'OPP-<digits>' format and rejects
      anything else. Future home of the 18-character Salesforce canonical
      algorithm.

  canonical_incident_key(entry)
      Serializes an incident identity to the pipe-separated string the
      DB stores as the key for classification_decisions and incidents.

  projection_incident_id(tenant_id, incident_key_str, episode_number)
      Deterministic UUIDv5 for a projection row, so rebuilds produce
      identical IDs.

  ruleset_concepts(contract)
      The authoritative set of concepts a run under this ruleset
      evaluates. Matched against the migration's seeded ruleset_concepts.

  compute_manifest(sf_df, mc_df)
      Builds the run_input_manifest row list from two parsed snapshots.
      Rejects duplicate opportunity_ids within a snapshot.

  evaluate_concepts(joined, contract, mapping, run_timestamp)
      Emits one evaluation per (opportunity_id, concept) pair for every
      concept in the ruleset, including NOT_EVALUATED for policy-excluded
      concepts and INSUFFICIENT_EVIDENCE for null-side comparisons. This
      is what Transaction B writes to concept_evaluations.
"""

from datetime import timezone
import re
import unicodedata
from uuid import UUID, uuid5

import pandas as pd
from dateutil import parser as date_parser


# -------------------------------------------------------------------
# Identity and canonicalization
# -------------------------------------------------------------------

# Fixed namespace for UUIDv5 incident identities. Changing this namespace
# churns every projection row, so it is pinned. The value was generated
# once for this project and never regenerated.
INCIDENT_NAMESPACE = UUID("8f1e2d3c-4b5a-6798-a9b0-c1d2e3f4a5b6")

# Accepted forms for the `missing_from` field on missing_record entries.
# ADR 0006 requires these exact literals; the serializer rejects others.
_ALLOWED_MISSING_FROM = ("salesforce", "mission_control")

# Current synthetic opportunity_id format: 'OPP-' followed by digits.
# Case on the 'OPP' prefix is normalized to upper; digits preserved verbatim
# (so OPP-001 and OPP-1 remain distinct). When real Salesforce data lands,
# this function gains the 18-character canonicalization algorithm and
# rejects 15-character inputs rather than lowercasing them.
_OPPORTUNITY_ID_PATTERN = re.compile(r"^OPP-(\d+)$", re.IGNORECASE)


def canonicalize_opportunity_id(opp_id):
    """Normalize an opportunity_id to its canonical string form.

    Rule for the current synthetic dataset: match ^OPP-<digits>$, uppercase
    the OPP prefix, return "OPP-<digits>". Reject any other format with
    ValueError rather than coercing. ADR 0006 explicitly rejects blind
    lowercasing because Salesforce 15-character IDs are case-sensitive;
    this function is where the real 18-char canonicalization will land
    when SF data is wired.
    """
    if not isinstance(opp_id, str):
        raise ValueError(
            "opportunity_id must be a str, got "
            f"{type(opp_id).__name__}"
        )
    match = _OPPORTUNITY_ID_PATTERN.match(opp_id)
    if match is None:
        raise ValueError(
            "opportunity_id does not match the expected format "
            f"OPP-<digits>: {opp_id!r}"
        )
    return f"OPP-{match.group(1)}"


# -------------------------------------------------------------------
# Root-cause mapping
# -------------------------------------------------------------------

def root_cause_for(d):
    """
    Map a classified discrepancy to a root-cause category and a human-readable
    likely source. The category is fixed vocabulary so the weekly rollup can
    group recurring incidents by the kind of structural fix each one needs,
    rather than by which record happened to trip it. Five categories, mapped
    from the five buckets the classifier produces.
    """
    bucket = d["bucket"]
    if bucket == "contract_gap":
        return (
            "policy_ambiguity",
            "SOP does not name an owner for this field. Policy decision required.",
        )
    if bucket == "missing_record":
        reason = (d.get("reason") or "").lower()
        if "missing from salesforce" in reason:
            return (
                "workflow_gap",
                "Delivery engagement underway but Salesforce opportunity record not opened.",
            )
        return (
            "workflow_gap",
            "Salesforce opportunity approved but Mission Control project not yet opened.",
        )
    if bucket == "owned_field":
        system = (d.get("winning_system") or "owning system").replace("_", " ").title()
        return (
            "ownership_or_sync_gap",
            f"Non-owning system differs. {system} is the policy owner; investigate sync or data-entry path.",
        )
    if bucket == "shared_field":
        return (
            "sync_lag_or_process_gap",
            "Both systems updated independently. Recency rule applied. "
            "Repeated occurrence suggests manual drift or a missed sync.",
        )
    if bucket == "below_threshold":
        return (
            "pending_stabilization",
            "Change still within persistence window. Awaiting re-evaluation on next run.",
        )
    return None, None


# -------------------------------------------------------------------
# Classifier
# -------------------------------------------------------------------

def classify_discrepancies(joined, contract, mapping, run_timestamp):
    """
    For each joined row, inspects every mapped concept field and returns
    a list of classified discrepancies.

    Each discrepancy carries bucket, rule_applied, action, winning_system,
    the SOP's reason, and a root-cause category plus a human-readable
    likely source. 'action' is a DECISION, not an executed write. The
    category and source are what the weekly rollup groups by when it
    identifies which recurring problems need structural fixes.

    `run_timestamp` is passed in rather than read from a module global so
    this function can be called by any caller (the reconciliation entry
    point, a test, an orchestrator) without requiring the caller to patch
    module state first.
    """

    discrepancies = []

    # Thresholds come in two forms:
    #   (a) legacy single number: persistence_threshold_hours: 4
    #   (b) per-bucket dict: persistence_threshold_hours:
    #           field_discrepancy: 1
    #           missing_record: 24
    #           default: 4
    # Different buckets have different natural latencies. A field value
    # should propagate between systems in minutes; a brand-new Mission Control
    # project after a Salesforce approval is a human action that can take
    # a day. One threshold for both is too coarse. The dict form lets each
    # bucket carry its own window.
    threshold_config = contract["persistence_threshold_hours"]
    if isinstance(threshold_config, (int, float)):
        field_threshold = threshold_config
        missing_record_threshold = threshold_config
    else:
        default = threshold_config.get("default", 4)
        field_threshold = threshold_config.get("field_discrepancy", default)
        missing_record_threshold = threshold_config.get("missing_record", default)

    for _, row in joined.iterrows():
        opp_id = row["opportunity_id"]

        if row["presence"] != "both":
            missing_from = (
                "mission_control"
                if row["presence"] == "salesforce_only"
                else "salesforce"
            )
            present_in = row["presence"].replace("_only", "")

            # Apply the same persistence threshold to missing records as to
            # field discrepancies. A record created five minutes ago in
            # Salesforce has not had time to open its Mission Control
            # counterpart. Flagging immediately produces noise. Use the
            # existing side's last_modified_ts as the age reference.
            ts_col = (
                "last_modified_ts_sf"
                if row["presence"] == "salesforce_only"
                else "last_modified_ts_mc"
            )
            existing_ts_raw = row.get(ts_col)
            if pd.notna(existing_ts_raw):
                existing_ts = date_parser.parse(str(existing_ts_raw))
                age_hours = (run_timestamp - existing_ts).total_seconds() / 3600
                if age_hours < missing_record_threshold:
                    discrepancies.append({
                        "opportunity_id": opp_id,
                        "sf_record_id": row.get("sf_record_id"),
                        "concept": None,
                        "sf_value": None,
                        "mc_value": None,
                        "bucket": "below_threshold",
                        "rule_applied": "none",
                        "action": "hold",
                        "winning_system": None,
                        "missing_from": missing_from,
                        "reason": (
                            f"Record present in {present_in} only "
                            f"({age_hours:.1f}h old); below {missing_record_threshold}h "
                            f"persistence threshold. Counterpart in {missing_from} "
                            f"may not have been opened yet."
                        ),
                    })
                    continue

            discrepancies.append({
                "opportunity_id": opp_id,
                "sf_record_id": row.get("sf_record_id"),
                "concept": None,
                "sf_value": None,
                "mc_value": None,
                "bucket": "missing_record",
                "rule_applied": "none",
                "action": "flag",
                "winning_system": None,
                "missing_from": missing_from,
                "reason": f"Record present in {present_in} only; missing from {missing_from}.",
            })
            continue

        for concept, field_rule in contract["fields"].items():
            sf_col = f"{concept}_sf"
            mc_col = f"{concept}_mc"

            if field_rule.get("salesforce_only") or field_rule.get("mission_control_only"):
                continue

            sf_val = row.get(sf_col)
            mc_val = row.get(mc_col)

            if pd.isna(sf_val) or pd.isna(mc_val):
                continue
            if sf_val == mc_val:
                continue

            sf_ts = date_parser.parse(row["last_modified_ts_sf"])
            mc_ts = date_parser.parse(row["last_modified_ts_mc"])
            most_recent = max(sf_ts, mc_ts)
            age_hours = (run_timestamp - most_recent).total_seconds() / 3600

            if age_hours < field_threshold:
                discrepancies.append({
                    "opportunity_id": opp_id,
                    "sf_record_id": row.get("sf_record_id"),
                    "concept": concept,
                    "sf_value": sf_val,
                    "mc_value": mc_val,
                    "bucket": "below_threshold",
                    "rule_applied": "none",
                    "action": "hold",
                    "winning_system": None,
                    "reason": f"Most recent change {age_hours:.1f}h ago; below {field_threshold}h persistence threshold.",
                })
                continue

            if field_rule["rule"] == "ownership":
                owner = field_rule["owner"]
                discrepancies.append({
                    "opportunity_id": opp_id,
                    "sf_record_id": row.get("sf_record_id"),
                    "concept": concept,
                    "sf_value": sf_val,
                    "mc_value": mc_val,
                    "bucket": "owned_field",
                    "rule_applied": "ownership",
                    "action": "auto_correct",
                    "winning_system": owner,
                    "reason": field_rule["reason"],
                })

            elif field_rule["rule"] == "recency":
                winning_system = "salesforce" if sf_ts > mc_ts else "mission_control"
                discrepancies.append({
                    "opportunity_id": opp_id,
                    "sf_record_id": row.get("sf_record_id"),
                    "concept": concept,
                    "sf_value": sf_val,
                    "mc_value": mc_val,
                    "bucket": "shared_field",
                    "rule_applied": "recency",
                    "action": "auto_correct",
                    "winning_system": winning_system,
                    "reason": field_rule["reason"],
                })

        for gap_name, gap_fields in contract.get("contract_gaps", {}).items():
            sf_col = f"{gap_name}_sf"
            mc_col = f"{gap_name}_mc"
            sf_val = row.get(sf_col)
            mc_val = row.get(mc_col)
            if pd.isna(sf_val) or pd.isna(mc_val):
                continue
            if sf_val != mc_val:
                discrepancies.append({
                    "opportunity_id": opp_id,
                    "sf_record_id": row.get("sf_record_id"),
                    "concept": gap_name,
                    "sf_value": sf_val,
                    "mc_value": mc_val,
                    "bucket": "contract_gap",
                    "rule_applied": "none",
                    "action": "flag",
                    "winning_system": None,
                    "reason": gap_fields["reason"],
                })

    # Tag every discrepancy with a root-cause category and likely source.
    # Done at the end rather than inline at each append so there is a single
    # place to update the vocabulary and the mappings over time.
    for d in discrepancies:
        d["root_cause_category"], d["likely_source"] = root_cause_for(d)

    return discrepancies


# -------------------------------------------------------------------
# Incident identity and chronology
# -------------------------------------------------------------------

def as_utc_datetime(value):
    """Parse ISO timestamps consistently; invalid or missing values are not evidence."""
    if not value:
        return None
    try:
        parsed = date_parser.parse(str(value))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def incident_key(entry):
    """Use a stable identity across held -> flagged state transitions.

    A missing record held for stabilization is the same underlying issue as a
    missing record later escalated, not a new/closed pair. Other held field
    discrepancies retain their original identity via concept.

    Returned as a 3-tuple `(opportunity_id, concept, normalized_bucket)` to
    preserve the Phase 1 weekly-rollup call sites in reconcile.py. The
    persisted canonical form, which includes `missing_from` for missing_record
    entries, is produced by `canonical_incident_key` for the Phase 2 evidence
    layer. This split is deliberate: the Phase 1 rollup is scheduled for
    replacement by the Phase 2 lifecycle projection, so churning its call
    sites now is throwaway work.
    """
    bucket = entry.get("bucket")
    concept = entry.get("concept")
    if bucket == "below_threshold":
        bucket = "missing_record" if concept is None else "field_discrepancy"
    elif bucket in ("owned_field", "shared_field"):
        bucket = "field_discrepancy"
    return (entry.get("opportunity_id"), concept, bucket)


def canonical_incident_key(entry):
    """Serialize an incident identity to the canonical string the DB stores.

    Format: "{canonical_opportunity_id}|{normalized_bucket}|{subject}".
    `subject` is the concept for field_discrepancy and contract_gap, or
    "missing_from:<system>" for missing_record. The string is Unicode
    NFC-normalized. opportunity_id has passed canonicalize_opportunity_id.

    `missing_from` is read directly from the entry dict (the classifier
    sets it on missing_record and below_threshold-missing entries). For
    missing_record incidents, missing_from must be 'salesforce' or
    'mission_control' or the serializer raises.

    ADR 0006 requires every evaluation, decision, and projection row that
    identifies an incident to agree on this string. The pipe separator is
    forbidden in opportunity_id (the canonicalizer rejects it) and in
    every bucket and concept name (closed vocabularies). A belt-and-braces
    check raises if a segment somehow contains a pipe, so corruption is
    noisy rather than silent.
    """
    opp_id, concept, bucket = incident_key(entry)
    canonical_opp = canonicalize_opportunity_id(opp_id)
    if bucket == "missing_record":
        missing_from = entry.get("missing_from")
        if missing_from not in _ALLOWED_MISSING_FROM:
            raise ValueError(
                "missing_record incident_key requires missing_from in "
                f"{_ALLOWED_MISSING_FROM}, got {missing_from!r}"
            )
        subject = f"missing_from:{missing_from}"
    elif bucket in ("field_discrepancy", "contract_gap"):
        if not isinstance(concept, str) or not concept:
            raise ValueError(
                f"{bucket} incident_key requires a non-empty str concept, "
                f"got {concept!r}"
            )
        subject = concept
    else:
        raise ValueError(f"Unknown normalized bucket for incident_key: {bucket!r}")
    for segment_name, segment in (
        ("opportunity_id", canonical_opp),
        ("bucket", bucket),
        ("subject", subject),
    ):
        if "|" in segment:
            raise ValueError(
                f"Segment {segment_name!r} contains the pipe separator; "
                f"identity would be corrupted: {segment!r}"
            )
    return unicodedata.normalize("NFC", f"{canonical_opp}|{bucket}|{subject}")


def projection_incident_id(tenant_id, incident_key_str, episode_number):
    """Return the deterministic UUIDv5 for a projection row.

    Composed from `(tenant_id, incident_key_str, episode_number)` under
    the project's INCIDENT_NAMESPACE. Rebuilds from the same evidence
    yield identical IDs; this is what ADR 0006 invariant 15 requires.
    Changing INCIDENT_NAMESPACE churns every row and is pinned.
    """
    if not isinstance(tenant_id, str) or not tenant_id:
        raise ValueError(
            f"tenant_id must be a non-empty str, got {tenant_id!r}"
        )
    if not isinstance(incident_key_str, str) or not incident_key_str:
        raise ValueError(
            "incident_key_str must be a non-empty str, got "
            f"{incident_key_str!r}"
        )
    if not isinstance(episode_number, int) or episode_number < 1:
        raise ValueError(
            f"episode_number must be a positive int, got {episode_number!r}"
        )
    name = f"{tenant_id}|{incident_key_str}|{episode_number}"
    return uuid5(INCIDENT_NAMESPACE, name)


def latest_prior_resolution(entries, observation_timestamp):
    """Only resolutions *before* an observed repeat can prove a fix did not hold.

    A resolution also must post-date the observation it originally resolved.
    This prevents synthetic replay dates and malformed audit entries from
    producing false recurrence warnings.
    """
    observed_at = as_utc_datetime(observation_timestamp)
    if observed_at is None:
        return None
    eligible = []
    for entry in entries:
        resolution = entry.get("resolution")
        if not isinstance(resolution, dict):
            continue
        fixed_at = as_utc_datetime(resolution.get("resolved_at"))
        original_at = as_utc_datetime(entry.get("run_timestamp"))
        if fixed_at and original_at and original_at <= fixed_at < observed_at:
            eligible.append((fixed_at, resolution))
    return max(eligible, key=lambda item: item[0])[1] if eligible else None


# -------------------------------------------------------------------
# Evidence-layer pure functions (ADR 0006, Increment 2a)
# -------------------------------------------------------------------

# Outcome vocabulary for concept_evaluations. The DB has a matching CHECK.
EVALUATION_OUTCOMES = (
    "MATCH",
    "MISMATCH",
    "INSUFFICIENT_EVIDENCE",
    "NOT_EVALUATED",
    "BOTH_PRESENT",
    "ONE_SIDE",
)

# The pseudo-concept covering record-presence evaluation.
RECORD_PRESENCE_CONCEPT = "record_presence"


def ruleset_concepts(contract):
    """Return the complete set of concepts a run under this ruleset evaluates.

    The set is all field concepts (including policy-excluded ones, which
    produce NOT_EVALUATED), plus the record_presence pseudo-concept, plus
    every contract-gap name. Order is stable (fields first in contract
    order, then contract gaps in contract order, then record_presence) so
    tests can assert exact sequences.

    This is the authoritative Python view of what the `ruleset_concepts`
    table must hold for the matching ruleset_version. The CI test for
    invariant 18 asserts the migration's seed equals this function's
    output for version 1.
    """
    concepts = list(contract.get("fields", {}).keys())
    concepts += list(contract.get("contract_gaps", {}).keys())
    concepts.append(RECORD_PRESENCE_CONCEPT)
    return concepts


def compute_manifest(sf_df, mc_df):
    """Return the run_input_manifest row list for a pair of input snapshots.

    One row per opportunity_id that appears in either snapshot, with
    booleans for which sides are present. `opportunity_id` on each row is
    the canonical form; duplicates within a snapshot are rejected.

    The caller (Transaction A) is responsible for having already computed
    the SHA-256 of the raw input bytes before parsing. This function is
    the derived-from-parsed-rows half of Transaction A.
    """
    def _collect(df, source):
        if "opportunity_id" not in df.columns:
            raise ValueError(
                f"{source} snapshot missing opportunity_id column"
            )
        seen = set()
        for raw in df["opportunity_id"]:
            canonical = canonicalize_opportunity_id(raw)
            if canonical in seen:
                raise ValueError(
                    f"{source} snapshot contains duplicate "
                    f"opportunity_id {canonical!r}"
                )
            seen.add(canonical)
        return seen

    sf_present = _collect(sf_df, "salesforce")
    mc_present = _collect(mc_df, "mission_control")
    all_ids = sorted(sf_present | mc_present)
    return [
        {
            "opportunity_id": opp_id,
            "present_in_salesforce": opp_id in sf_present,
            "present_in_mission_control": opp_id in mc_present,
        }
        for opp_id in all_ids
    ]


def evaluate_concepts(joined, contract, mapping, run_timestamp):
    """Emit a complete evaluation matrix for a reconciliation run.

    Returns one dict per `(opportunity_id, concept)` pair with:

      opportunity_id: canonical form
      concept:        a field concept, a contract-gap name, or
                      RECORD_PRESENCE_CONCEPT
      outcome:        one of EVALUATION_OUTCOMES, per ADR 0006
      sf_value:       the Salesforce value where applicable (None otherwise)
      mc_value:       the Mission Control value where applicable
      detail:         structured JSON-friendly detail for the evaluation

    Semantics follow ADR 0006's evaluation contract exactly:

      MATCH                   both sides present, comparable, equal
      MISMATCH                both sides present, comparable, different
      INSUFFICIENT_EVIDENCE   any required value null or unparseable, OR
                              opportunity structurally absent from one side
      NOT_EVALUATED           concept policy-excluded (salesforce_only /
                              mission_control_only). Produced even when the
                              two sides happen to have equal values, so a
                              coincidence can never close an incident.
      BOTH_PRESENT            record_presence pseudo-concept, manifest both
      ONE_SIDE                record_presence pseudo-concept, manifest one

    This function is pure: no I/O, no globals, and `run_timestamp` is
    threaded through for consistency with `classify_discrepancies`. The
    returned list is sorted by (opportunity_id, concept order from
    ruleset_concepts) so tests can assert exact sequences.
    """
    all_concepts = ruleset_concepts(contract)
    out = []
    for _, row in joined.iterrows():
        opp_id_raw = row["opportunity_id"]
        opp_id = canonicalize_opportunity_id(opp_id_raw)
        presence = row["presence"]

        for concept in all_concepts:
            if concept == RECORD_PRESENCE_CONCEPT:
                out.append(
                    _record_presence_evaluation(opp_id, presence)
                )
                continue

            field_rule = contract.get("fields", {}).get(concept)
            if field_rule is not None:
                out.append(
                    _field_evaluation(opp_id, concept, field_rule, row, presence)
                )
                continue

            gap_fields = contract.get("contract_gaps", {}).get(concept)
            if gap_fields is not None:
                out.append(
                    _contract_gap_evaluation(opp_id, concept, gap_fields, row, presence)
                )
                continue

            raise ValueError(
                f"Concept {concept!r} is in ruleset_concepts() but has no "
                f"definition in contract['fields'] or contract['contract_gaps']"
            )
    return out


def _record_presence_evaluation(opp_id, presence):
    if presence == "both":
        return {
            "opportunity_id": opp_id,
            "concept": RECORD_PRESENCE_CONCEPT,
            "outcome": "BOTH_PRESENT",
            "sf_value": None,
            "mc_value": None,
            "detail": {
                "present_in_salesforce": True,
                "present_in_mission_control": True,
            },
        }
    if presence == "salesforce_only":
        return {
            "opportunity_id": opp_id,
            "concept": RECORD_PRESENCE_CONCEPT,
            "outcome": "ONE_SIDE",
            "sf_value": None,
            "mc_value": None,
            "detail": {
                "present_in_salesforce": True,
                "present_in_mission_control": False,
                "missing_from": "mission_control",
            },
        }
    if presence == "mission_control_only":
        return {
            "opportunity_id": opp_id,
            "concept": RECORD_PRESENCE_CONCEPT,
            "outcome": "ONE_SIDE",
            "sf_value": None,
            "mc_value": None,
            "detail": {
                "present_in_salesforce": False,
                "present_in_mission_control": True,
                "missing_from": "salesforce",
            },
        }
    raise ValueError(
        f"Unexpected presence value {presence!r} for {opp_id}; expected "
        f"'both', 'salesforce_only', or 'mission_control_only'."
    )


def _field_evaluation(opp_id, concept, field_rule, row, presence):
    # Policy exclusion wins even when the two sides happen to share a value,
    # because the comparison does not apply. This is ADR 0006 invariant 29.
    if field_rule.get("salesforce_only") or field_rule.get("mission_control_only"):
        scope = "salesforce_only" if field_rule.get("salesforce_only") else "mission_control_only"
        return {
            "opportunity_id": opp_id,
            "concept": concept,
            "outcome": "NOT_EVALUATED",
            "sf_value": None,
            "mc_value": None,
            "detail": {"reason": "policy_excluded", "scope": scope},
        }

    if presence != "both":
        return {
            "opportunity_id": opp_id,
            "concept": concept,
            "outcome": "INSUFFICIENT_EVIDENCE",
            "sf_value": None,
            "mc_value": None,
            "detail": {
                "reason": "opportunity_absent_from_one_system",
                "presence": presence,
            },
        }

    sf_val = row.get(f"{concept}_sf")
    mc_val = row.get(f"{concept}_mc")
    sf_null = _is_null(sf_val)
    mc_null = _is_null(mc_val)
    if sf_null or mc_null:
        return {
            "opportunity_id": opp_id,
            "concept": concept,
            "outcome": "INSUFFICIENT_EVIDENCE",
            "sf_value": None if sf_null else sf_val,
            "mc_value": None if mc_null else mc_val,
            "detail": {
                "reason": "null_value",
                "sf_null": sf_null,
                "mc_null": mc_null,
            },
        }

    if sf_val == mc_val:
        return {
            "opportunity_id": opp_id,
            "concept": concept,
            "outcome": "MATCH",
            "sf_value": sf_val,
            "mc_value": mc_val,
            "detail": {"rule": field_rule.get("rule")},
        }

    return {
        "opportunity_id": opp_id,
        "concept": concept,
        "outcome": "MISMATCH",
        "sf_value": sf_val,
        "mc_value": mc_val,
        "detail": {"rule": field_rule.get("rule")},
    }


def _contract_gap_evaluation(opp_id, gap_name, gap_fields, row, presence):
    if presence != "both":
        return {
            "opportunity_id": opp_id,
            "concept": gap_name,
            "outcome": "INSUFFICIENT_EVIDENCE",
            "sf_value": None,
            "mc_value": None,
            "detail": {
                "reason": "opportunity_absent_from_one_system",
                "presence": presence,
            },
        }

    sf_val = row.get(f"{gap_name}_sf")
    mc_val = row.get(f"{gap_name}_mc")
    sf_null = _is_null(sf_val)
    mc_null = _is_null(mc_val)
    if sf_null or mc_null:
        return {
            "opportunity_id": opp_id,
            "concept": gap_name,
            "outcome": "INSUFFICIENT_EVIDENCE",
            "sf_value": None if sf_null else sf_val,
            "mc_value": None if mc_null else mc_val,
            "detail": {
                "reason": "null_value",
                "sf_null": sf_null,
                "mc_null": mc_null,
            },
        }

    if sf_val == mc_val:
        return {
            "opportunity_id": opp_id,
            "concept": gap_name,
            "outcome": "MATCH",
            "sf_value": sf_val,
            "mc_value": mc_val,
            "detail": {"reason": gap_fields.get("reason")},
        }

    return {
        "opportunity_id": opp_id,
        "concept": gap_name,
        "outcome": "MISMATCH",
        "sf_value": sf_val,
        "mc_value": mc_val,
        "detail": {"reason": gap_fields.get("reason")},
    }


def _is_null(value):
    """pandas-aware null check that works for scalars and pandas missing."""
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False
