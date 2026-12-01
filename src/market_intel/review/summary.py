"""Point-in-time weekly evaluation summaries for the frozen review ledgers."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from html import escape
from math import ceil, floor
import os
from shutil import rmtree
import sqlite3
from uuid import uuid4

from ..contracts import choice, fail, identifier
from ..contracts.abnormal_return import _decimal_text
from ..contracts.candidate_snapshot import canonical_json, payload_sha256
from ..llm.client import _strict_loads
from ..ops.backup import _linked
from ..pipeline.process.evidence import _MARKDOWN_ESCAPES, _safe_path
from ..report.templates import _redact
from .calculate import (
    EVALUATION_KINDS, RESULTS_LEDGER_FILENAME, _fixed_return, _read_results_inventory,
)
from .maturity import (
    CLOSE_CLOSE_FORMULA, EXCLUDED_REASON_CODES, UNAVAILABLE_REASON_CODES, _read_prediction_inventory,
    _validate_reasons,
    classify_prediction_maturity,
)
from .protocol import (
    CONFIDENCES, DIRECTIONS, DIRECTION_BASES, START_RULES, _BUCKETS, _START_FORMULAS, _bool,
    _bounded_text, _instrument_basis, _int, _object, _session_date, _sha256, _timezone, utc_instant,
)


WEEKLY_REVIEW_SUMMARY_SCHEMA = "weekly-review-summary/0.1"
WEEKLY_REVIEW_MANIFEST_SCHEMA = "weekly-review-manifest/0.1"
WEEKLY_REVIEW_VERIFICATION_SCHEMA = "weekly-review-verification/0.1"
WEEKLY_SUMMARY_VERSION = "rev03-weekly-summary/0.1"
WEEKLY_RENDERER_VERSION = "rev03-weekly-renderer/0.1"
REVISION_POLICIES = frozenset({"latest_as_of", "first_evaluation_only"})
EFFECTIVE_STATES = frozenset({"evaluated", "unavailable", "excluded", "pending"})
PENDING_SUMMARY_REASONS = frozenset({
    "window_calendar_incomplete", "close_exit_calendar_incomplete", "window_not_closed", "awaiting_evaluation",
})

_SAMPLE_COUNTS = set("""
    total_predictions directional_predictions neutral_or_mixed_predictions abstained_predictions
    matured_predictions unmatured_predictions complete_predictions unavailable_predictions
    excluded_predictions pending_predictions matured_pending_predictions
""".split())
_TOP_COUNTS = _SAMPLE_COUNTS | {
    "synthetic_predictions_count", "real_predictions_count", "independent_event_families",
    "revision_recalculations_applied_count",
}
_SUMMARY_FIELDS = _TOP_COUNTS | set("""
    schema_version summary_version week_monday week_sunday display_timezone as_of revision_policy
    read_only network_called model_called results_ledger_present independent_event_family_ids
    superseded_predictions_excluded_count superseded_prediction_ids post_as_of_predictions_excluded_count
    unsealed_predictions_excluded_count disclosures buckets trace_records summary_sha256
""".split())
_DISCLOSURE_FLAGS = {
    "descriptive_only": True, "proves_causality": False, "proves_research_validity": False,
    "confidence_is_calibrated_probability": False,
}
_DISCLOSURE_FIELDS = set(_DISCLOSURE_FLAGS) | {"non_claims"}
_REQUIRED_NON_CLAIMS = (
    "These descriptive statistics do not prove causality or research validity.",
    "judgment_confidence is an uncalibrated model self-assessment, not a win probability.",
)
_SYNTHETIC_NOTICE = "Synthetic samples (is_synthetic=true) do not represent real market evaluations."
_OVERLAP_NOTICE = "R07 counts each independent event family once across the week, even when samples overlap."
_INCOMPLETE_NOTICE = "Unmatured, unavailable, excluded and pending samples are omitted from CAR and hit rates."

_PROTOCOL_BUCKET_FIELDS = set("""
    evaluation_protocol_id evaluation_protocol_sha256 protocol_version is_synthetic start_rule
    scoring_formula_version horizon_sessions direction_basis currency price_return_type adjustment_method
    positive_threshold_bps negative_threshold_bps
""".split())
_BUCKET_COUNTS = _SAMPLE_COUNTS | {
    "directional_complete_predictions", "directional_hit_count", "directional_miss_count",
    "independent_event_families",
}
_RATE_FIELDS = {
    "completion_rate_bps", "matured_completion_rate_bps", "abstention_rate_bps", "directional_hit_rate_bps",
}
_DISTRIBUTION_FIELDS = {"sample_count", "min_car", "p25_car", "median_car", "p75_car", "max_car", "mean_car"}
_BUCKET_FIELDS = _PROTOCOL_BUCKET_FIELDS | _BUCKET_COUNTS | _RATE_FIELDS | {
    "independent_event_family_ids", "prediction_ids", "confidence_counts", "car_distribution",
}
_TRACE_FIELDS = set("""
    prediction_id prediction_family_id event_family_id committed_at committed_local_date
    evaluation_protocol_id evaluation_protocol_sha256 target_instrument_id benchmark_instrument_id
    direction direction_basis scoring_bucket judgment_confidence horizon_sessions is_synthetic matured
    effective_state pending_reason review_result_id first_evaluation_id evaluation_kind reason_codes car
    direction_hit input_manifest_sha256
""".split())
_DELAY_CODES = {"target_provider_delayed", "benchmark_provider_delayed"}
_BUCKET_BINDINGS = ("evaluation_protocol_id", "is_synthetic", "horizon_sessions", "direction_basis")


def _week_scope(week_monday, as_of, display_timezone, revision_policy):
    monday = _session_date(week_monday)
    if monday.weekday() != 0:
        fail("week_monday", "monday_required")
    try:
        sunday = monday + timedelta(days=6)
    except OverflowError:
        fail("week_monday", "week_out_of_range")
    choice(revision_policy, REVISION_POLICIES, "revision_policy")
    return monday, sunday, utc_instant(as_of, "as_of"), _timezone(display_timezone)


def _local_date(instant, zone):
    try:
        return instant.astimezone(zone).date()
    except (OverflowError, ValueError):
        fail("committed_local_date", "local_date_out_of_range")


def _readonly_flags(value):
    if value["read_only"] is not True or value["network_called"] is not False or value["model_called"] is not False:
        fail("read_only", "invalid_execution_flags")


def _count_pair(total, families):
    _int(total, "total_predictions")
    _int(families, "independent_event_families", int(total > 0), total)


def _sorted_unique_ids(items, field):
    if type(items) is not list:
        fail(field, "list_required")
    for item in items:
        identifier(item, field)
    if items != sorted(set(items)):
        fail(field, "sorted_unique_ids_required")


def _validate_trace(row, scope):
    _object(row, _TRACE_FIELDS, "trace_record")
    for field in ("prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id"):
        identifier(row[field], field)
    _sha256(row["evaluation_protocol_sha256"], "evaluation_protocol_sha256")
    monday, sunday, cutoff, zone = scope
    committed_at = utc_instant(row["committed_at"], "committed_at")
    local_date = _session_date(row["committed_local_date"])
    if committed_at > cutoff or local_date != _local_date(committed_at, zone) or not monday <= local_date <= sunday:
        fail("committed_local_date", "outside_week_or_cutoff")
    _instrument_basis(row)
    choice(row["direction"], DIRECTIONS, "direction")
    choice(row["scoring_bucket"], {_BUCKETS[row["direction"]]}, "scoring_bucket")
    choice(row["judgment_confidence"], CONFIDENCES, "judgment_confidence")
    _int(row["horizon_sessions"], "horizon_sessions", 1, 5)
    _bool(row["is_synthetic"], "is_synthetic")
    _bool(row["matured"], "matured")

    state = row["effective_state"]
    choice(state, EFFECTIVE_STATES, "effective_state")
    reasons = _validate_reasons(row["reason_codes"], direction_basis=row["direction_basis"],
                                scoring_formula_version=None)
    if state == "pending":
        reason = row["pending_reason"]
        choice(reason, PENDING_SUMMARY_REASONS, "pending_reason")
        if (row["matured"] != (reason == "awaiting_evaluation") or reasons
                or any(row[field] is not None for field in (
                    "review_result_id", "first_evaluation_id", "evaluation_kind", "car", "direction_hit",
                    "input_manifest_sha256",
                ))):
            fail("trace_record", "pending_result_mismatch")
        return committed_at

    if not row["matured"] or row["pending_reason"] is not None:
        fail("trace_record", "mature_result_mismatch")
    identifier(row["review_result_id"], "review_result_id")
    identifier(row["first_evaluation_id"], "first_evaluation_id")
    _sha256(row["input_manifest_sha256"], "input_manifest_sha256")
    kind = row["evaluation_kind"]
    choice(kind, EVALUATION_KINDS, "evaluation_kind")
    if (kind == "first_evaluation") != (row["first_evaluation_id"] == row["review_result_id"]):
        fail("first_evaluation_id", "evaluation_kind_mismatch")
    if state == "evaluated":
        _fixed_return(row["car"], "car")
        if row["scoring_bucket"] == "directional":
            _bool(row["direction_hit"], "direction_hit")
        elif row["direction_hit"] is not None:
            fail("direction_hit", "non_directional_result")
        if reasons:
            fail("reason_codes", "evaluated_result_has_reasons")
    else:
        if row["car"] is not None or row["direction_hit"] is not None:
            fail("trace_record", "unscored_result_has_score")
        if (not reasons <= EXCLUDED_REASON_CODES | UNAVAILABLE_REASON_CODES | _DELAY_CODES
                or not reasons & (UNAVAILABLE_REASON_CODES | EXCLUDED_REASON_CODES)
                or (state == "excluded") != bool(reasons & EXCLUDED_REASON_CODES)):
            fail("reason_codes", "result_state_mismatch")
    return committed_at


def _sample_counts(rows):
    by_direction = Counter(row["scoring_bucket"] for row in rows)
    by_state = Counter(row["effective_state"] for row in rows)
    matured = sum(row["matured"] for row in rows)
    return {
        "total_predictions": len(rows),
        **{f"{bucket}_predictions": by_direction[bucket] for bucket in ("directional", "neutral_or_mixed", "abstained")},
        "matured_predictions": matured,
        "unmatured_predictions": len(rows) - matured,
        "complete_predictions": by_state["evaluated"],
        **{f"{state}_predictions": by_state[state] for state in ("unavailable", "excluded", "pending")},
        "matured_pending_predictions": by_state["pending"] - (len(rows) - matured),
    }


def _top_counts(rows):
    synthetic = sum(row["is_synthetic"] for row in rows)
    return {
        **_sample_counts(rows),
        "synthetic_predictions_count": synthetic,
        "real_predictions_count": len(rows) - synthetic,
        "independent_event_families": len({row["event_family_id"] for row in rows}),
        "revision_recalculations_applied_count": sum(
            row["evaluation_kind"] == "revision_recalculation" for row in rows
        ),
    }


def _rate_bps(numerator, denominator):
    return round(Fraction(numerator, denominator) * 10000) if denominator else None


def _distribution(rows):
    values = sorted(Fraction(row["car"]) for row in rows if row["effective_state"] == "evaluated")
    count = len(values)
    if not count:
        return {"sample_count": 0, **{field: None for field in _DISTRIBUTION_FIELDS - {"sample_count"}}}

    def quantile(percentile):
        index = Fraction(percentile, 100) * (count - 1)
        lo, hi = floor(index), ceil(index)
        return _decimal_text(values[lo] + (index - lo) * (values[hi] - values[lo]))

    return {
        "sample_count": count,
        "min_car": _decimal_text(values[0]),
        "p25_car": quantile(25),
        "median_car": quantile(50),
        "p75_car": quantile(75),
        "max_car": _decimal_text(values[-1]),
        "mean_car": _decimal_text(sum(values, Fraction()) / count),
    }


def _bucket_metrics(rows):
    counts = _sample_counts(rows)
    families = sorted({row["event_family_id"] for row in rows})
    confidence = Counter(row["judgment_confidence"] for row in rows)
    hits = sum(row["direction_hit"] is True for row in rows)
    misses = sum(row["direction_hit"] is False for row in rows)
    directional_complete = hits + misses
    complete = counts["complete_predictions"]
    return {
        **counts,
        "directional_complete_predictions": directional_complete,
        "directional_hit_count": hits,
        "directional_miss_count": misses,
        "completion_rate_bps": _rate_bps(complete, len(rows)),
        "matured_completion_rate_bps": _rate_bps(complete, counts["matured_predictions"]),
        "abstention_rate_bps": _rate_bps(counts["abstained_predictions"], len(rows)),
        "directional_hit_rate_bps": _rate_bps(hits, directional_complete),
        "independent_event_families": len(families),
        "independent_event_family_ids": families,
        "prediction_ids": sorted(row["prediction_id"] for row in rows),
        "confidence_counts": {level: confidence[level] for level in sorted(CONFIDENCES)},
        "car_distribution": _distribution(rows),
    }


def _validate_bucket(bucket, rows):
    _object(bucket, _BUCKET_FIELDS, "bucket")
    identifier(bucket["evaluation_protocol_id"], "evaluation_protocol_id")
    _sha256(bucket["evaluation_protocol_sha256"], "evaluation_protocol_sha256")
    identifier(bucket["protocol_version"], "protocol_version")
    _bool(bucket["is_synthetic"], "is_synthetic")
    choice(bucket["start_rule"], START_RULES, "start_rule")
    formula = _START_FORMULAS[bucket["start_rule"]]
    choice(bucket["scoring_formula_version"], {formula}, "scoring_formula_version")
    _int(bucket["horizon_sessions"], "horizon_sessions", 1, 5)
    choice(bucket["direction_basis"], DIRECTION_BASES, "direction_basis")
    choice(bucket["currency"], {"CNY", "USD", "HKD"}, "currency")
    choice(bucket["price_return_type"], {"price_return", "total_return"}, "price_return_type")
    choice(bucket["adjustment_method"], {"unadjusted", "forward_adjusted", "backward_adjusted"}, "adjustment_method")
    _int(bucket["positive_threshold_bps"], "positive_threshold_bps", 0, 10000)
    _int(bucket["negative_threshold_bps"], "negative_threshold_bps", -10000, 0)
    for field in _BUCKET_COUNTS:
        _int(bucket[field], field)
    for field in _RATE_FIELDS:
        if bucket[field] is not None:
            _int(bucket[field], field, 0, 10000)
    for field in ("independent_event_family_ids", "prediction_ids"):
        _sorted_unique_ids(bucket[field], field)
    confidence = bucket["confidence_counts"]
    _object(confidence, CONFIDENCES, "confidence_counts")
    for level in CONFIDENCES:
        _int(confidence[level], "confidence_count")
    dist = bucket["car_distribution"]
    _object(dist, _DISTRIBUTION_FIELDS, "car_distribution")
    _int(dist["sample_count"], "sample_count")
    for field in _DISTRIBUTION_FIELDS - {"sample_count"}:
        _fixed_return(dist[field], field, nullable=True)
    if len({(row["target_instrument_id"], row["benchmark_instrument_id"]) for row in rows}) != 1:
        fail("bucket", "trace_instrument_scope_mismatch")
    for row in rows:
        if any(bucket[field] != row[field] for field in _BUCKET_BINDINGS):
            fail("bucket", "trace_protocol_scope_mismatch")
        _validate_reasons(row["reason_codes"], direction_basis=row["direction_basis"], scoring_formula_version=formula)
        if row["pending_reason"] == "close_exit_calendar_incomplete" and formula != CLOSE_CLOSE_FORMULA:
            fail("pending_reason", "close_exit_wrong_formula")
    if any(bucket[field] != expected for field, expected in _bucket_metrics(rows).items()):
        fail("bucket", "trace_aggregate_mismatch")


def _disclosure_texts(counts):
    statements = list(_REQUIRED_NON_CLAIMS)
    if counts["synthetic_predictions_count"]:
        statements.append(_SYNTHETIC_NOTICE)
    if counts["total_predictions"] > counts["independent_event_families"]:
        statements.append(_OVERLAP_NOTICE)
    if counts["complete_predictions"] < counts["total_predictions"]:
        statements.append(_INCOMPLETE_NOTICE)
    return statements


def _validate_disclosures(disclosures, counts):
    _object(disclosures, _DISCLOSURE_FIELDS, "disclosures")
    for field, flag in _DISCLOSURE_FLAGS.items():
        if disclosures[field] is not flag:
            fail("disclosures", "invalid_claim_flag")
    statements = disclosures["non_claims"]
    if type(statements) is not list or not 1 <= len(statements) <= 20:
        fail("non_claims", "invalid_list_length")
    for statement in statements:
        _bounded_text(statement, "non_claims", 500)
    if not set(_disclosure_texts(counts)) <= set(statements):
        fail("non_claims", "missing_required_disclosure")


def validate_weekly_review_summary(summary):
    """Validate all trace bindings, denominators, exact rates and the summary hash."""
    _object(summary, _SUMMARY_FIELDS, "weekly_review_summary")
    choice(summary["schema_version"], {WEEKLY_REVIEW_SUMMARY_SCHEMA}, "schema_version")
    choice(summary["summary_version"], {WEEKLY_SUMMARY_VERSION}, "summary_version")
    scope = _week_scope(summary["week_monday"], summary["as_of"], summary["display_timezone"], summary["revision_policy"])
    if _session_date(summary["week_sunday"]) != scope[1]:
        fail("week_sunday", "week_end_mismatch")
    _readonly_flags(summary)
    _bool(summary["results_ledger_present"], "results_ledger_present")
    for field in _TOP_COUNTS | {
        "superseded_predictions_excluded_count", "post_as_of_predictions_excluded_count",
        "unsealed_predictions_excluded_count",
    }:
        _int(summary[field], field)

    rows = summary["trace_records"]
    if type(rows) is not list:
        fail("trace_records", "list_required")
    row_ids, prediction_families, result_ids = set(), set(), set()
    grouped = defaultdict(list)
    previous = None
    for row in rows:
        when = _validate_trace(row, scope)
        prediction_id = row["prediction_id"]
        family = row["prediction_family_id"]
        order = (when, prediction_id)
        if prediction_id in row_ids or family in prediction_families or (previous is not None and order <= previous):
            fail("trace_records", "trace_order_or_duplicate")
        row_results = {row["review_result_id"], row["first_evaluation_id"]} - {None}
        if result_ids.intersection(row_results):
            fail("trace_records", "duplicate_result_id")
        result_ids.update(row_results)
        row_ids.add(prediction_id)
        prediction_families.add(family)
        grouped[row["evaluation_protocol_sha256"]].append(row)
        previous = order

    counts = _top_counts(rows)
    if any(summary[field] != expected for field, expected in counts.items()):
        fail("weekly_review_summary", "trace_aggregate_mismatch")
    for field in ("independent_event_family_ids", "superseded_prediction_ids"):
        _sorted_unique_ids(summary[field], field)
    if summary["independent_event_family_ids"] != sorted({row["event_family_id"] for row in rows}):
        fail("independent_event_family_ids", "trace_families_mismatch")
    superseded = summary["superseded_prediction_ids"]
    if len(superseded) != summary["superseded_predictions_excluded_count"] or row_ids.intersection(superseded):
        fail("superseded_prediction_ids", "superseded_sample_mismatch")
    if not summary["results_ledger_present"] and counts["pending_predictions"] != len(rows):
        fail("results_ledger_present", "result_without_ledger")
    if summary["revision_policy"] == "first_evaluation_only" and counts["revision_recalculations_applied_count"]:
        fail("revision_policy", "revision_not_allowed")

    buckets = summary["buckets"]
    if type(buckets) is not list:
        fail("buckets", "list_required")
    previous = None
    for bucket in buckets:
        _object(bucket, _BUCKET_FIELDS, "bucket")
        digest = bucket["evaluation_protocol_sha256"]
        _sha256(digest, "evaluation_protocol_sha256")
        _validate_bucket(bucket, grouped.pop(digest, ()))
        order = (bucket["evaluation_protocol_id"], digest)
        if previous is not None and order <= previous:
            fail("buckets", "bucket_order_mismatch")
        previous = order
    if grouped:
        fail("buckets", "missing_protocol_bucket")
    _validate_disclosures(summary["disclosures"], counts)
    _sha256(summary["summary_sha256"], "summary_sha256")
    if summary["summary_sha256"] != payload_sha256({key: value for key, value in summary.items() if key != "summary_sha256"}):
        fail("summary_sha256", "digest_mismatch")


def _result_chains_or_empty(review_dir):
    path = review_dir / RESULTS_LEDGER_FILENAME
    candidates = (path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")))
    if any(_linked(candidate) or candidate.exists() for candidate in candidates):
        _, _, chains = _read_results_inventory(review_dir)
        return True, chains
    return False, {}


def _trace_row(prediction, receipt, protocol, calendar, local_date, as_of, first, latest):
    row = {field: prediction[field] for field in (
        "prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
        "evaluation_protocol_sha256", "target_instrument_id", "benchmark_instrument_id", "direction",
        "direction_basis", "judgment_confidence", "is_synthetic",
    )}
    row.update({
        "committed_at": receipt["committed_at"],
        "committed_local_date": local_date.isoformat(),
        "scoring_bucket": _BUCKETS[prediction["direction"]],
        "horizon_sessions": protocol["horizon_sessions"],
    })
    if latest is not None:
        return {
            **row,
            "matured": True,
            "effective_state": latest["state"],
            "pending_reason": None,
            "first_evaluation_id": first["review_result_id"],
            **{field: latest[field] for field in (
                "review_result_id", "evaluation_kind", "reason_codes", "car", "direction_hit", "input_manifest_sha256",
            )},
        }
    maturity = classify_prediction_maturity(
        prediction, receipt, protocol, calendar, as_of=as_of, market_data_checked=False,
    )
    matured = maturity["state"] == "eligible"
    return {
        **row, "matured": matured, "effective_state": "pending",
        "pending_reason": "awaiting_evaluation" if matured else maturity["reason_codes"][0],
        "review_result_id": None, "first_evaluation_id": None, "evaluation_kind": None,
        "reason_codes": [], "car": None, "direction_hit": None, "input_manifest_sha256": None,
    }


def _summarize_weekly_review(review_dir, week_monday, as_of, display_timezone, revision_policy):
    monday, sunday, cutoff, zone = _week_scope(week_monday, as_of, display_timezone, revision_policy)
    root = _safe_path(review_dir)
    results_ledger_present, chains = _result_chains_or_empty(root)
    records, protocols, calendars = _read_prediction_inventory(root)

    active_candidates, superseded_ids = [], set()
    unsealed = post_cutoff = 0
    for record in records.values():
        prediction, receipt = record["prediction"], record["receipt"]
        if receipt is None:
            unsealed += 1
            continue
        committed_at = utc_instant(receipt["committed_at"], "committed_at")
        if committed_at > cutoff:
            post_cutoff += 1
            continue
        predecessor = prediction["supersedes_prediction_id"]
        if predecessor is not None:
            superseded_ids.add(predecessor)
        local_date = _local_date(committed_at, zone)
        if monday <= local_date <= sunday:
            active_candidates.append((committed_at, prediction["prediction_id"], local_date))

    rows, excluded, grouped = [], [], defaultdict(list)
    for _, prediction_id, local_date in sorted(active_candidates):
        if prediction_id in superseded_ids:
            excluded.append(prediction_id)
            continue
        record = records[prediction_id]
        prediction, receipt = record["prediction"], record["receipt"]
        digest = prediction["evaluation_protocol_sha256"]
        protocol = protocols[digest]
        calendar = calendars[prediction["calendar_snapshot_sha256"]]
        first = latest = None
        for result in chains.get(prediction_id, ()):
            if utc_instant(result["calculated_at"], "calculated_at") > cutoff:
                break
            if first is None:
                first = result
            latest = result
            if revision_policy == "first_evaluation_only":
                break
        row = _trace_row(prediction, receipt, protocol, calendar, local_date, as_of, first, latest)
        rows.append(row)
        grouped[digest].append(row)

    buckets = []
    for digest, bucket_rows in grouped.items():
        protocol = protocols[digest]
        metadata = {
            field: protocol[field] for field in _PROTOCOL_BUCKET_FIELDS - {"evaluation_protocol_id", "evaluation_protocol_sha256"}
        }
        buckets.append({
            **metadata,
            "evaluation_protocol_id": protocol["protocol_id"],
            "evaluation_protocol_sha256": digest,
            **_bucket_metrics(bucket_rows),
        })
    counts = _top_counts(rows)
    summary = {
        "schema_version": WEEKLY_REVIEW_SUMMARY_SCHEMA, "summary_version": WEEKLY_SUMMARY_VERSION,
        "week_monday": week_monday, "week_sunday": sunday.isoformat(), "display_timezone": display_timezone,
        "as_of": as_of, "revision_policy": revision_policy,
        "read_only": True, "network_called": False, "model_called": False,
        "results_ledger_present": results_ledger_present,
        **counts,
        "independent_event_family_ids": sorted({row["event_family_id"] for row in rows}),
        "superseded_predictions_excluded_count": len(excluded), "superseded_prediction_ids": sorted(excluded),
        "post_as_of_predictions_excluded_count": post_cutoff, "unsealed_predictions_excluded_count": unsealed,
        "disclosures": {**_DISCLOSURE_FLAGS, "non_claims": _disclosure_texts(counts)},
        "buckets": sorted(buckets, key=lambda bucket: (bucket["evaluation_protocol_id"], bucket["evaluation_protocol_sha256"])),
        "trace_records": rows,
    }
    summary["summary_sha256"] = payload_sha256(summary)
    validate_weekly_review_summary(summary)
    return summary


def summarize_weekly_review(review_dir, *, week_monday, as_of, display_timezone="Asia/Shanghai",
                            revision_policy="latest_as_of"):
    """Read the validated ledgers and summarize the active samples at a historical cutoff."""
    try:
        return _summarize_weekly_review(review_dir, week_monday, as_of, display_timezone, revision_policy)
    except (ValueError, OSError, OverflowError, sqlite3.Error, TypeError, KeyError, RuntimeError):
        raise ValueError("weekly_review_invalid") from None


_WEEKLY_ARTIFACT_NAMES = {
    "summary_json": "summary.json",
    "report_md": "report.md",
    "report_html": "report.html",
}
_WEEKLY_MANIFEST_NAME = "manifest.json"
_WEEKLY_ARCHIVE_NAMES = frozenset((*_WEEKLY_ARTIFACT_NAMES.values(), _WEEKLY_MANIFEST_NAME))
_WEEKLY_FILE_LIMIT = 8 * 1024 * 1024
_WEEKLY_MANIFEST_SUMMARY_FIELDS = (
    "summary_version", "week_monday", "week_sunday", "display_timezone", "as_of",
    "revision_policy", "summary_sha256", "total_predictions", "independent_event_families",
)
_WEEKLY_MANIFEST_FIELDS = set(_WEEKLY_MANIFEST_SUMMARY_FIELDS) | {
    "schema_version", "report_id", "renderer_version", "generated_at", "has_synthetic", "has_real", "artifacts",
    "manifest_sha256",
}
_WEEKLY_VERIFICATION_FIELDS = {
    "schema_version", "status", "read_only", "network_called", "model_called", "report_id", "manifest_sha256",
    "summary_sha256", "ledger_recomputed", "rerender_parity_verified", "total_predictions",
    "independent_event_families",
}
_WEEKLY_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(1, 10))}
_WEEKLY_PUBLISH_ERRORS = {
    "weekly_review_report_exists", "weekly_review_clock_invalid", "weekly_review_clock_regressed",
}
_WEEKLY_INLINE_CONTROLS = str.maketrans({
    code: " " for code in (*range(32), *range(127, 160), 0x2028, 0x2029, *range(0x202A, 0x202F), *range(0x2066, 0x206A))
})


def _weekly_report_id(report_id):
    identifier(report_id, "report_id")
    if report_id.split(".", 1)[0].upper() in _WEEKLY_DEVICES:
        fail("report_id", "reserved_device_name")


def validate_weekly_review_manifest(manifest):
    """Check the weekly archive manifest's exact fields and semantic bindings."""
    _object(manifest, _WEEKLY_MANIFEST_FIELDS, "weekly_manifest")
    choice(manifest["schema_version"], {WEEKLY_REVIEW_MANIFEST_SCHEMA}, "schema_version")
    choice(manifest["summary_version"], {WEEKLY_SUMMARY_VERSION}, "summary_version")
    choice(manifest["renderer_version"], {WEEKLY_RENDERER_VERSION}, "renderer_version")
    _weekly_report_id(manifest["report_id"])
    _, sunday, cutoff, _ = _week_scope(
        manifest["week_monday"], manifest["as_of"], manifest["display_timezone"], manifest["revision_policy"]
    )
    if _session_date(manifest["week_sunday"]) != sunday:
        fail("week_sunday", "week_bounds_mismatch")
    if utc_instant(manifest["generated_at"], "generated_at") < cutoff:
        fail("generated_at", "before_as_of")
    total = manifest["total_predictions"]
    _count_pair(total, manifest["independent_event_families"])
    _bool(manifest["has_synthetic"], "has_synthetic")
    _bool(manifest["has_real"], "has_real")
    if (total > 0) != (manifest["has_synthetic"] or manifest["has_real"]):
        fail("total_predictions", "sample_source_flags_mismatch")
    _sha256(manifest["summary_sha256"], "summary_sha256")
    _sha256(manifest["manifest_sha256"], "manifest_sha256")
    artifacts = manifest["artifacts"]
    _object(artifacts, set(_WEEKLY_ARTIFACT_NAMES), "artifacts")
    for key, filename in _WEEKLY_ARTIFACT_NAMES.items():
        item = artifacts[key]
        _object(item, {"filename", "sha256", "size_bytes"}, "artifact")
        choice(item["filename"], {filename}, "filename")
        _sha256(item["sha256"], "sha256")
        _int(item["size_bytes"], "size_bytes", 1)
    if manifest["manifest_sha256"] != payload_sha256({k: v for k, v in manifest.items() if k != "manifest_sha256"}):
        fail("manifest_sha256", "hash_mismatch")


def validate_weekly_review_verification(verification):
    """Check a strictly read-only weekly archive verification receipt."""
    _object(verification, _WEEKLY_VERIFICATION_FIELDS, "weekly_verification")
    choice(verification["schema_version"], {WEEKLY_REVIEW_VERIFICATION_SCHEMA}, "schema_version")
    choice(verification["status"], {"verified"}, "status")
    _readonly_flags(verification)
    _weekly_report_id(verification["report_id"])
    _sha256(verification["manifest_sha256"], "manifest_sha256")
    _sha256(verification["summary_sha256"], "summary_sha256")
    _bool(verification["ledger_recomputed"], "ledger_recomputed")
    if verification["rerender_parity_verified"] is not True:
        fail("rerender_parity_verified", "required")
    _count_pair(verification["total_predictions"], verification["independent_event_families"])


_WEEKLY_METADATA = (
    "week_monday", "week_sunday", "as_of", "display_timezone", "revision_policy", "results_ledger_present",
)
_WEEKLY_DENOMINATORS = (
    "total_predictions", "directional_predictions", "neutral_or_mixed_predictions", "abstained_predictions",
    "matured_predictions", "unmatured_predictions", "complete_predictions", "unavailable_predictions",
    "excluded_predictions", "pending_predictions", "matured_pending_predictions",
)
_WEEKLY_TOTALS = _WEEKLY_DENOMINATORS + (
    "synthetic_predictions_count", "real_predictions_count", "independent_event_families",
    "superseded_predictions_excluded_count", "post_as_of_predictions_excluded_count",
    "unsealed_predictions_excluded_count", "revision_recalculations_applied_count",
)
_WEEKLY_BUCKET_ROWS = (
    "evaluation_protocol_id", "evaluation_protocol_sha256", "protocol_version", "is_synthetic", "start_rule",
    "scoring_formula_version", "horizon_sessions", "direction_basis", "currency", "price_return_type",
    "adjustment_method", "positive_threshold_bps", "negative_threshold_bps",
    *_WEEKLY_DENOMINATORS,
    "directional_complete_predictions", "directional_hit_count", "directional_miss_count",
    "completion_rate_bps", "matured_completion_rate_bps", "abstention_rate_bps", "directional_hit_rate_bps",
    "independent_event_families", "independent_event_family_ids", "prediction_ids",
)
_WEEKLY_CAR_ROWS = ("sample_count", "min_car", "p25_car", "median_car", "p75_car", "max_car", "mean_car")
_WEEKLY_TRACE_COLUMNS = (
    "prediction_id", "event_family_id", "committed_at", "review_result_id", "effective_state", "pending_reason",
    "reason_codes", "car", "direction_hit",
)


def _weekly_bucket_rows(bucket):
    yield from ((key, bucket[key]) for key in _WEEKLY_BUCKET_ROWS)
    yield from ((f"confidence_{level}_count", bucket["confidence_counts"][level]) for level in ("low", "medium", "high"))
    yield from ((key, bucket["car_distribution"][key]) for key in _WEEKLY_CAR_ROWS)


def _weekly_tables(summary):
    yield "周区间与截点", ("字段", "值"), ((key, summary[key]) for key in _WEEKLY_METADATA)
    yield "全周样本与独立事件", ("字段", "值"), (
        (key, summary[key]) for key in (*_WEEKLY_TOTALS, "independent_event_family_ids", "superseded_prediction_ids")
    )
    for number, bucket in enumerate(summary["buckets"], 1):
        yield f"协议分桶 {number}", ("字段", "值"), _weekly_bucket_rows(bucket)
    yield "逐条追溯", _WEEKLY_TRACE_COLUMNS, (
        tuple(trace[key] for key in _WEEKLY_TRACE_COLUMNS) for trace in summary["trace_records"]
    )


def _weekly_display_text(value):
    if type(value) is list:
        return "、".join(value) if value else "无"
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    return str(value)


def _weekly_text(value, *, markdown):
    text = _redact(_weekly_display_text(value)).translate(_WEEKLY_INLINE_CONTROLS)
    return text.translate(_MARKDOWN_ESCAPES) if markdown else escape(text, quote=True)


def _weekly_source_labels(summary):
    labels = []
    if summary["synthetic_predictions_count"]:
        labels.append(("合成样本", "is_synthetic=true"))
    if summary["real_predictions_count"]:
        labels.append(("真实样本", "is_synthetic=false"))
    return labels


def _weekly_md_row(values, *, labels=False):
    if labels:
        # Column names are fixed schema labels, not caller data.
        cells = (f"\x60{value}\x60" for value in values)
    else:
        cells = (_weekly_text(value, markdown=True) for value in values)
    return "| " + " | ".join(cells) + " |"


def render_weekly_review_markdown(summary):
    """Render a validated weekly summary to deterministic, escaped Markdown."""
    validate_weekly_review_summary(summary)
    labels = _weekly_source_labels(summary)
    source = "、".join(f"{label}（\x60{marker}\x60）" for label, marker in labels) if labels else "无样本"
    lines = ["# 周度样本与结果报告", "", source, "", "## 披露", ""]
    lines.extend("- " + _weekly_text(note, markdown=True) for note in summary["disclosures"]["non_claims"])
    for title, headers, rows in _weekly_tables(summary):
        lines.extend(("", "## " + title, "", _weekly_md_row(headers, labels=True),
                      "| " + " | ".join("---" for _ in headers) + " |"))
        for row in rows:
            if headers == ("字段", "值"):
                lines.append(f"| \x60{row[0]}\x60 | {_weekly_text(row[1], markdown=True)} |")
            else:
                lines.append(_weekly_md_row(row))
    return "\n".join((*lines, ""))


def _weekly_html_row(values, cell):
    return "<tr>" + "".join(f"<{cell}>{_weekly_text(value, markdown=False)}</{cell}>" for value in values) + "</tr>"


def render_weekly_review_html(summary):
    """Render a validated weekly summary to deterministic, escaped HTML."""
    validate_weekly_review_summary(summary)
    labels = _weekly_source_labels(summary)
    source = "、".join(f"{label}（<code>{marker}</code>）" for label, marker in labels) if labels else "无样本"
    lines = [
        "<!doctype html>", '<html lang="zh-CN">', '<head><meta charset="utf-8"><title>周度样本与结果报告</title></head>',
        "<body><main>", "<h1>周度样本与结果报告</h1>", f"<p>{source}</p>", "<section><h2>披露</h2><ul>",
    ]
    lines.extend(f'<li>{_weekly_text(note, markdown=False)}</li>' for note in summary["disclosures"]["non_claims"])
    lines.append("</ul></section>")
    for title, headers, rows in _weekly_tables(summary):
        lines.extend((f"<section><h2>{escape(title, quote=True)}</h2><table>",
                      "<thead>" + _weekly_html_row(headers, "th") + "</thead>", "<tbody>"))
        lines.extend(_weekly_html_row(row, "td") for row in rows)
        lines.append("</tbody></table></section>")
    return "\n".join((*lines, "</main></body></html>", ""))


def _weekly_archive_root(archive_dir, review_dir):
    archive = _safe_path(archive_dir)
    review = None if review_dir is None else _safe_path(review_dir)
    if review is not None and (archive.is_relative_to(review) or review.is_relative_to(archive)):
        raise ValueError
    return archive, review


def _weekly_report_path(archive, report_id):
    # Win32 aliases trailing periods to the name without them.
    if os.name == "nt" and report_id.endswith("."):
        raise ValueError
    return archive / report_id


def _weekly_require_new_target(target):
    if _linked(target) or target.exists():
        raise ValueError("weekly_review_report_exists")


def _weekly_generated_at(clock, generated_at, cutoff):
    if clock is not None and (not callable(clock) or generated_at is not None):
        raise ValueError("weekly_review_clock_invalid")
    try:
        if generated_at is None:
            generated_at = datetime.now(timezone.utc) if clock is None else clock()
            if isinstance(generated_at, datetime):
                if generated_at.utcoffset() != timedelta(0):
                    raise ValueError
                generated_at = generated_at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace(
                    "+00:00", "Z"
                )
        generated = utc_instant(generated_at, "generated_at")
    except Exception:
        raise ValueError("weekly_review_clock_invalid") from None
    if generated < cutoff:
        raise ValueError("weekly_review_clock_regressed")
    return generated_at


def _weekly_json_bytes(value):
    return canonical_json(value).encode("utf-8")


def _weekly_report_bytes(summary):
    return {
        "report_md": render_weekly_review_markdown(summary).encode("utf-8"),
        "report_html": render_weekly_review_html(summary).encode("utf-8"),
    }


def _weekly_manifest_fields(summary):
    return {
        **{key: summary[key] for key in _WEEKLY_MANIFEST_SUMMARY_FIELDS},
        "has_synthetic": summary["synthetic_predictions_count"] > 0,
        "has_real": summary["real_predictions_count"] > 0,
    }


def _weekly_prepare_artifacts(summary, report_id, generated_at):
    by_kind = {"summary_json": _weekly_json_bytes(summary), **_weekly_report_bytes(summary)}
    manifest = {
        "schema_version": WEEKLY_REVIEW_MANIFEST_SCHEMA,
        "renderer_version": WEEKLY_RENDERER_VERSION,
        "report_id": report_id,
        "generated_at": generated_at,
        **_weekly_manifest_fields(summary),
        "artifacts": {
            key: {"filename": filename, "sha256": sha256(by_kind[key]).hexdigest(), "size_bytes": len(by_kind[key])}
            for key, filename in _WEEKLY_ARTIFACT_NAMES.items()
        },
    }
    manifest["manifest_sha256"] = payload_sha256(manifest)
    validate_weekly_review_manifest(manifest)
    artifacts = {
        _WEEKLY_MANIFEST_NAME: _weekly_json_bytes(manifest),
        **{filename: by_kind[key] for key, filename in _WEEKLY_ARTIFACT_NAMES.items()},
    }
    if any(len(data) > _WEEKLY_FILE_LIMIT for data in artifacts.values()):
        raise ValueError
    return manifest, artifacts


def _weekly_rename_noreplace(staging, target):
    if os.name == "nt":
        os.rename(staging, target)
        return
    # POSIX rename can replace an empty directory, even following an existence check.
    import ctypes
    import sys

    libc = ctypes.CDLL(None, use_errno=True)
    source_name, target_name = os.fsencode(staging), os.fsencode(target)
    if sys.platform.startswith("linux"):
        rename = libc.renameat2
        rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        result = rename(-100, source_name, -100, target_name, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        result = rename(source_name, target_name, 4)  # RENAME_EXCL
    else:
        raise OSError
    if result != 0:
        raise OSError(ctypes.get_errno(), "weekly_archive_rename_failed")


def _weekly_write_archive(archive, target, artifacts):
    if _safe_path(archive) != archive:
        raise ValueError
    archive.mkdir(parents=True, exist_ok=True)
    if _safe_path(archive) != archive:
        raise ValueError
    _weekly_require_new_target(target)
    staging = archive / f".staging-{uuid4().hex}"
    staging.mkdir()
    published = False
    try:
        for name, data in artifacts.items():
            with (staging / name).open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        if _weekly_read_artifacts(staging) != artifacts:
            raise ValueError
        _weekly_require_new_target(target)
        try:
            _weekly_rename_noreplace(staging, target)
        except OSError:
            _weekly_require_new_target(target)
            raise
        published = True
    finally:
        if not published and _safe_path(staging) == staging and staging.parent == archive:
            rmtree(staging)


def publish_weekly_review(review_dir, archive_dir, report_id, *, week_monday, as_of,
                          display_timezone="Asia/Shanghai", revision_policy="latest_as_of",
                          generated_at=None, clock=None):
    """Publish a validated weekly review to a new, atomically installed directory."""
    try:
        _weekly_report_id(report_id)
        archive, review = _weekly_archive_root(archive_dir, review_dir)
        target = _weekly_report_path(archive, report_id)
        _weekly_require_new_target(target)
        if archive.exists() and not archive.is_dir():
            raise ValueError
        _, _, cutoff, _ = _week_scope(week_monday, as_of, display_timezone, revision_policy)
        stamp = _weekly_generated_at(clock, generated_at, cutoff)
        summary = summarize_weekly_review(
            review, week_monday=week_monday, as_of=as_of, display_timezone=display_timezone,
            revision_policy=revision_policy,
        )
        manifest, artifacts = _weekly_prepare_artifacts(summary, report_id, stamp)
        _weekly_write_archive(archive, target, artifacts)
        return manifest
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError, AttributeError) as exc:
        if (type(exc) is ValueError and len(exc.args) == 1 and type(exc.args[0]) is str
                and exc.args[0] in _WEEKLY_PUBLISH_ERRORS):
            raise ValueError(exc.args[0]) from None
        raise ValueError("weekly_review_publish_invalid") from None


def _weekly_read_artifacts(path):
    directory = _safe_path(path)
    if not directory.is_dir():
        raise ValueError
    files = {file.name: file for file in directory.iterdir()}
    if files.keys() != _WEEKLY_ARCHIVE_NAMES or any(_linked(file) or not file.is_file() for file in files.values()):
        raise ValueError
    artifacts = {}
    for name, file in files.items():
        if _safe_path(file) != file:
            raise ValueError
        with file.open("rb") as stream:
            data = stream.read(_WEEKLY_FILE_LIMIT + 1)
        if not 1 <= len(data) <= _WEEKLY_FILE_LIMIT:
            raise ValueError
        artifacts[name] = data
    return artifacts


def verify_weekly_review_archive(archive_dir, report_id, *, review_dir=None):
    """Check archived bytes and optionally reproduce the summary from both ledgers."""
    try:
        _weekly_report_id(report_id)
        archive, review = _weekly_archive_root(archive_dir, review_dir)
        artifacts = _weekly_read_artifacts(_weekly_report_path(archive, report_id))
        manifest_bytes = artifacts[_WEEKLY_MANIFEST_NAME]
        manifest = _strict_loads(manifest_bytes.decode("utf-8"))
        validate_weekly_review_manifest(manifest)
        if manifest["report_id"] != report_id or _weekly_json_bytes(manifest) != manifest_bytes:
            raise ValueError
        for key, filename in _WEEKLY_ARTIFACT_NAMES.items():
            item, data = manifest["artifacts"][key], artifacts[filename]
            if item["size_bytes"] != len(data) or item["sha256"] != sha256(data).hexdigest():
                raise ValueError
        summary_bytes = artifacts[_WEEKLY_ARTIFACT_NAMES["summary_json"]]
        summary = _strict_loads(summary_bytes.decode("utf-8"))
        validate_weekly_review_summary(summary)
        if (_weekly_json_bytes(summary) != summary_bytes or
                any(manifest[key] != value for key, value in _weekly_manifest_fields(summary).items())):
            raise ValueError
        if any(artifacts[_WEEKLY_ARTIFACT_NAMES[key]] != data for key, data in _weekly_report_bytes(summary).items()):
            raise ValueError
        if review is not None:
            reproduced = summarize_weekly_review(
                review, **{key: summary[key] for key in ("week_monday", "as_of", "display_timezone", "revision_policy")}
            )
            if reproduced != summary:
                raise ValueError
        verification = {
            "schema_version": WEEKLY_REVIEW_VERIFICATION_SCHEMA, "status": "verified", "read_only": True,
            "network_called": False, "model_called": False, "ledger_recomputed": review is not None,
            "rerender_parity_verified": True,
            **{key: manifest[key] for key in (
                "report_id", "manifest_sha256", "summary_sha256", "total_predictions", "independent_event_families"
            )},
        }
        validate_weekly_review_verification(verification)
        return verification
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        raise ValueError("weekly_review_verification_invalid") from None
