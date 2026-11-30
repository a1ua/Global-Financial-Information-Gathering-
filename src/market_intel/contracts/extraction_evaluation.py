"""Pure contracts for extraction labels, support reviews, and evaluation."""

from collections import Counter
import re

from . import EVENT_CATEGORIES, SHA256, choice, fail, identifier, instant, record, text
from .extraction_runner import (
    EXTRACTION_MODELS, EXTRACTION_RESULT_STATUSES, MAX_EXTRACTION_ITEMS,
    MAX_INPUT_TEXT_CHARS, QUARANTINE_REASON_CODES, derive_extraction_data_status,
)


EVAL_SPLITS = ("dev", "validation")
SUPPORT_VERDICTS = ("supported", "partially_supported", "unsupported", "contradicted_or_hallucinated")
GATE_BLOCKING_REASONS = frozenset({
    "mock_mode_not_gate_eligible", "non_real_data_not_gate_eligible", "dev_split_not_independent_validation",
    "run_stopped_incomplete", "empty_evaluation_set", "support_review_missing_or_incomplete",
    "has_quarantined_items", "has_unsupported_or_contradicted_proposals",
})
GATE_STATUSES = ("not_eligible", "pending_support_review", "needs_remediation", "candidate_ready_for_human_gate_signoff")

_MODELS = EXTRACTION_MODELS
_OUTCOMES = EXTRACTION_RESULT_STATUSES
_MARKETS = {"A", "US", "GLOBAL"}
_RELATIONS = {"supports", "reports", "contradicts"}
_STORAGE_POLICIES = {"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"}
_MODEL_ERROR = re.compile(r"[a-z][a-z0-9_]{0,79}")
_ASCII_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_STATUS_REASONS = {
    "abstained": {"model_abstained_missing_evidence"},
    "quarantined": QUARANTINE_REASON_CODES,
    "not_attempted": {"stopped_after_prior_model_error"},
}
_OFFLINE_FLAGS = {"read_only": True, "network_called": False, "model_called": False}
_CANDIDATE_FIELDS = {"index", "event_id", "event_version_id", "raw_item_id"}
_EXPECTED_FIELDS = {"expected_abstain", "expected_category", "expected_markets", "expected_relation"}
_LABEL_FIELDS = _CANDIDATE_FIELDS | _EXPECTED_FIELDS | {"content_sha256"}
_LABEL_META = ("label_set_id", "dataset_version", "annotator_id")
_REVIEW_FIELDS = _CANDIDATE_FIELDS | {
    "content_sha256", "locator_start", "locator_end", "quote_sha256", "verdict", "review_note",
}
_REVIEW_META = ("review_id", "reviewer_id", "reviewed_at", "support_review_sha256")
_REPLAY_DIGESTS = ("input_manifest_sha256", "replay_sha256")
_SUPPORT_COUNTS = ("accepted_count", "reviewed_count", "unreviewed_count")
_SUPPORT_FIELDS = {*_SUPPORT_COUNTS, "content_support_reviewed", "verdict_counts", "supported_rate_bps"}
_DIAGNOSTIC_FIELDS = _CANDIDATE_FIELDS | _EXPECTED_FIELDS | {
    "storage_policy", "actual_status", "actual_category", "actual_markets", "actual_relation", "actual_reason_code",
    "abstain_decision_match", "category_match", "markets_match", "relation_match", "support_verdict",
}


def _bps(numerator, denominator):
    return numerator * 10_000 // denominator if denominator else None


def derive_diagnostic_matches(item):
    """Return decision and field matches for a diagnostic's expected and actual values."""
    abstain = item["expected_abstain"]
    status = item["actual_status"]
    accepted = status == "accepted"
    return {
        "abstain_decision_match": status == ("abstained" if abstain else "accepted"),
        "category_match": None if abstain else accepted and item["actual_category"] == item["expected_category"],
        "markets_match": None if abstain else accepted and set(item["actual_markets"]) == set(item["expected_markets"]),
        "relation_match": None if abstain else accepted and item["actual_relation"] == item["expected_relation"],
    }


def derive_evaluation_fields(diagnostics):
    """Score decisions over all candidates and fields over all expected extractions."""
    total = len(diagnostics)
    abstentions = sum(item["expected_abstain"] for item in diagnostics)
    extractable = total - abstentions
    statuses = Counter(item["actual_status"] for item in diagnostics)
    outcomes = {status: statuses[status] for status in _OUTCOMES}
    accuracy = {
        "abstain_decision_correct": sum(item["abstain_decision_match"] is True for item in diagnostics),
        "category_exact_matches": sum(item["category_match"] is True for item in diagnostics),
        "markets_exact_matches": sum(item["markets_match"] is True for item in diagnostics),
        "relation_exact_matches": sum(item["relation_match"] is True for item in diagnostics),
        "full_field_exact_matches": sum(
            all(item[field] is True for field in ("category_match", "markets_match", "relation_match"))
            for item in diagnostics
        ),
    }
    rates = {
        "abstain_decision_accuracy_bps": _bps(accuracy["abstain_decision_correct"], total),
        "category_accuracy_bps": _bps(accuracy["category_exact_matches"], extractable),
        "markets_exact_accuracy_bps": _bps(accuracy["markets_exact_matches"], extractable),
        "relation_accuracy_bps": _bps(accuracy["relation_exact_matches"], extractable),
        "full_field_accuracy_bps": _bps(accuracy["full_field_exact_matches"], extractable),
        "quarantine_rate_bps": _bps(outcomes["quarantined"], total),
    }
    return {
        "label_counts": {"expected_extract_count": extractable, "expected_abstain_count": abstentions},
        "outcome_counts": outcomes, "accuracy_counts": accuracy, "rates_bps": rates,
    }


def _support_fields(accepted_count, counts):
    reviewed = sum(counts.values())
    return {
        "accepted_count": accepted_count, "reviewed_count": reviewed, "unreviewed_count": accepted_count - reviewed,
        "content_support_reviewed": accepted_count > 0 and reviewed == accepted_count,
        "verdict_counts": counts, "supported_rate_bps": _bps(counts["supported"], reviewed),
    }


def derive_support_counts(accepted_count, verdicts):
    """Aggregate support verdicts, with the defined rate over reviewed proposals only."""
    observed = Counter(verdict for verdict in verdicts if verdict is not None)
    return _support_fields(accepted_count, {verdict: observed[verdict] for verdict in SUPPORT_VERDICTS})


def derive_gate_assessment(report):
    """Derive the exact gate status from the evaluation and review states."""
    ineligible = (
        (report["mode"] != "live", "mock_mode_not_gate_eligible"),
        (report["data_status"] != "real", "non_real_data_not_gate_eligible"),
        (report["split"] != "validation", "dev_split_not_independent_validation"),
        (report["run_status"] != "completed", "run_stopped_incomplete"),
        (report["denominator_total"] == 0, "empty_evaluation_set"),
    )
    support = report["support_review"]
    reviewed = support["content_support_reviewed"]
    eligible = not any(condition for condition, _ in ineligible)
    reasons = sorted(code for condition, code in (
        *ineligible,
        (not reviewed, "support_review_missing_or_incomplete"),
        (report["outcome_counts"]["quarantined"] > 0, "has_quarantined_items"),
        (support["unsupported_or_contradicted_count"] > 0, "has_unsupported_or_contradicted_proposals"),
    ) if condition)
    if not eligible:
        status = "not_eligible"
    elif not reviewed:
        status = "pending_support_review"
    elif reasons:
        status = "needs_remediation"
    else:
        status = "candidate_ready_for_human_gate_signoff"
    return {"gate_id": "G3-NLP02", "eligible_for_gate_evidence": eligible, "gate_status": status,
            "blocking_reasons": reasons, "auto_closes_gate": False}


def _object(value, fields, path):
    if type(value) is dict and any(type(key) is not str for key in value):
        fail(path, "plain_string_keys_required")
    record(value, fields, path)


def _int(value, path, *, maximum=MAX_EXTRACTION_ITEMS, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not int or not 0 <= value <= maximum:
        fail(path, "integer_out_of_range")


def _bool(value, path):
    if type(value) is not bool:
        fail(path, "boolean_required")


def _digest(value, path):
    if type(value) is not str or not SHA256.fullmatch(value):
        fail(path, "sha256_required")


def _instant(value, path):
    if type(value) is not str or not value.isascii():
        fail(path, "utc_z_timestamp_required")
    return instant(value, path)


def _bounded_items(value, path):
    if type(value) is not list or len(value) > MAX_EXTRACTION_ITEMS:
        fail(path, "bounded_list_required")


def _fixed_flags(payload):
    for field, expected in _OFFLINE_FLAGS.items():
        if payload[field] is not expected:
            fail(field, "fixed_flag_required")


def _candidate_ref(item, path):
    _int(item["index"], path + ".index")
    if item["index"] == 0:
        fail(path + ".index", "positive_index_required")
    for field in ("event_id", "event_version_id", "raw_item_id"):
        identifier(item[field], path + "." + field)
    if "content_sha256" in item:
        _digest(item["content_sha256"], path + ".content_sha256")


def _unique_candidates(items, path):
    for field in ("event_id", "event_version_id"):
        if len({item[field] for item in items}) != len(items):
            fail(path + "." + field, "duplicate_id")


def _class_fields(item, prefix, present, path):
    category, markets, relation = (item[prefix + field] for field in ("category", "markets", "relation"))
    if type(markets) is not list:
        fail(path + "." + prefix + "markets", "list_required")
    if not present:
        if category is not None or markets or relation is not None:
            fail(path, "unexpected_classification")
        return
    choice(category, EVENT_CATEGORIES, path + "." + prefix + "category")
    choice(relation, _RELATIONS, path + "." + prefix + "relation")
    if not 1 <= len(markets) <= len(_MARKETS):
        fail(path + "." + prefix + "markets", "bounded_nonempty_list_required")
    for market in markets:
        choice(market, _MARKETS, path + "." + prefix + "markets")
    if len(set(markets)) != len(markets):
        fail(path + "." + prefix + "markets", "duplicate_market")


def _expected(item, path):
    _bool(item["expected_abstain"], path + ".expected_abstain")
    _class_fields(item, "expected_", not item["expected_abstain"], path)


def validate_extraction_label_set(payload):
    """Validate bounded labels and their independent dataset metadata."""
    _object(payload, {"schema_version", "split", "created_at", "labels", *_LABEL_META, *_REPLAY_DIGESTS}, "labels")
    choice(payload["schema_version"], {"extraction-label-set/0.1"}, "schema_version")
    choice(payload["split"], EVAL_SPLITS, "split")
    for field in _LABEL_META:
        identifier(payload[field], field)
    _instant(payload["created_at"], "created_at")
    for field in _REPLAY_DIGESTS:
        _digest(payload[field], field)
    labels = payload["labels"]
    _bounded_items(labels, "labels")
    for index, item in enumerate(labels, 1):
        _object(item, _LABEL_FIELDS, "label")
        _candidate_ref(item, "label")
        if item["index"] != index:
            fail("label.index", "invalid_index_sequence")
        _expected(item, "label")
    _unique_candidates(labels, "labels")


def validate_support_review_input(payload):
    """Validate private reviewer input without opening files or echoing notes."""
    _object(payload, {"schema_version", "review_id", "reviewer_id", "reviewed_at", "run_id", "result_sha256",
                      "reviews"}, "support_review_input")
    choice(payload["schema_version"], {"extraction-support-review-input/0.1"}, "schema_version")
    for field in ("review_id", "reviewer_id", "run_id"):
        identifier(payload[field], field)
    _instant(payload["reviewed_at"], "reviewed_at")
    _digest(payload["result_sha256"], "result_sha256")
    reviews = payload["reviews"]
    _bounded_items(reviews, "reviews")
    previous = 0
    for item in reviews:
        _object(item, _REVIEW_FIELDS, "review")
        _candidate_ref(item, "review")
        if item["index"] <= previous:
            fail("review.index", "invalid_index_sequence")
        previous = item["index"]
        for field in ("locator_start", "locator_end"):
            _int(item[field], "review." + field, maximum=MAX_INPUT_TEXT_CHARS)
        if not 1 <= item["locator_end"] - item["locator_start"] <= 1000:
            fail("review.locator", "invalid_locator_span")
        _digest(item["quote_sha256"], "review.quote_sha256")
        choice(item["verdict"], SUPPORT_VERDICTS, "review.verdict")
        note = item["review_note"]
        text(note, "review.review_note")
        if len(note) > 300 or _ASCII_CONTROL.search(note):
            fail("review.review_note", "invalid_review_note")
    _unique_candidates(reviews, "reviews")


def _support_types(payload, path):
    for field in _SUPPORT_COUNTS:
        _int(payload[field], path + "." + field)
    _bool(payload["content_support_reviewed"], path + ".content_support_reviewed")
    _int(payload["supported_rate_bps"], path + ".supported_rate_bps", maximum=10_000, nullable=True)
    counts = payload["verdict_counts"]
    _object(counts, set(SUPPORT_VERDICTS), path + ".verdict_counts")
    for verdict in SUPPORT_VERDICTS:
        _int(counts[verdict], path + ".verdict_counts." + verdict)


def _review_meta(payload, path):
    for field in ("review_id", "reviewer_id"):
        identifier(payload[field], path + "." + field)
    _digest(payload["support_review_sha256"], path + ".support_review_sha256")
    return _instant(payload["reviewed_at"], path + ".reviewed_at")


def validate_support_review_verification(payload):
    """Validate the redacted support receipt and all of its derived counts."""
    _object(payload, {"schema_version", "status", "run_id", "result_sha256", *_OFFLINE_FLAGS, *_REVIEW_META,
                      *_REPLAY_DIGESTS, *_SUPPORT_FIELDS}, "support_review_verification")
    choice(payload["schema_version"], {"extraction-support-review-verification/0.1"}, "schema_version")
    choice(payload["status"], {"verified"}, "status")
    _fixed_flags(payload)
    identifier(payload["run_id"], "run_id")
    _review_meta(payload, "support_review_verification")
    for field in (*_REPLAY_DIGESTS, "result_sha256"):
        _digest(payload[field], field)
    _support_types(payload, "support_review_verification")
    expected = _support_fields(payload["accepted_count"], payload["verdict_counts"])
    if any(payload[field] != value for field, value in expected.items()):
        fail("support_review_verification", "derived_counts_mismatch")


def _diagnostic(item, provided):
    path = "diagnostic"
    _object(item, _DIAGNOSTIC_FIELDS, path)
    _candidate_ref(item, path)
    choice(item["storage_policy"], _STORAGE_POLICIES, path + ".storage_policy")
    _expected(item, path)
    status = item["actual_status"]
    choice(status, _OUTCOMES, path + ".actual_status")
    _class_fields(item, "actual_", status == "accepted", path)
    reason = item["actual_reason_code"]
    if status == "accepted":
        if reason is not None:
            fail(path + ".actual_reason_code", "null_required")
    elif status == "model_failed":
        if type(reason) is not str or not _MODEL_ERROR.fullmatch(reason):
            fail(path + ".actual_reason_code", "invalid_reason")
    else:
        choice(reason, _STATUS_REASONS[status], path + ".actual_reason_code")

    for field, expected in derive_diagnostic_matches(item).items():
        if item[field] is not expected:
            fail(path + "." + field, "derived_match_mismatch")
    verdict = item["support_verdict"]
    if verdict is not None:
        if status != "accepted" or not provided:
            fail(path + ".support_verdict", "unexpected_verdict")
        choice(verdict, SUPPORT_VERDICTS, path + ".support_verdict")


def _support_report(support, executed):
    path = "support_review"
    _object(support, {"provided", "unsupported_or_contradicted_count", *_REVIEW_META, *_SUPPORT_FIELDS}, path)
    _bool(support["provided"], path + ".provided")
    _support_types(support, path)
    _int(support["unsupported_or_contradicted_count"], path + ".unsupported_or_contradicted_count")
    if support["provided"]:
        if _review_meta(support, path) < executed:
            fail(path + ".reviewed_at", "review_precedes_execution")
    elif any(support[field] is not None for field in _REVIEW_META):
        fail(path, "unexpected_review_metadata")


def _run_data(payload, total):
    synthetic = payload["is_synthetic"]
    mixed = payload["mixed_test_data"]
    _bool(synthetic, "is_synthetic")
    _bool(mixed, "mixed_test_data")
    if (synthetic and mixed) or (mixed and total < 2) or (synthetic and total == 0):
        fail("data_status", "data_flags_mismatch")
    flags = (True, False) if mixed else (synthetic,) if total else ()
    data_status, _, _ = derive_extraction_data_status(flags)
    choice(payload["data_status"], {data_status}, "data_status")


def _gate_assessment(payload):
    gate = payload["gate_assessment"]
    path = "gate_assessment"
    _object(gate, {"gate_id", "eligible_for_gate_evidence", "gate_status", "blocking_reasons", "auto_closes_gate"}, path)
    choice(gate["gate_id"], {"G3-NLP02"}, path + ".gate_id")
    _bool(gate["eligible_for_gate_evidence"], path + ".eligible_for_gate_evidence")
    choice(gate["gate_status"], GATE_STATUSES, path + ".gate_status")
    if gate["auto_closes_gate"] is not False:
        fail(path + ".auto_closes_gate", "false_required")
    reasons = gate["blocking_reasons"]
    if type(reasons) is not list or len(reasons) > len(GATE_BLOCKING_REASONS):
        fail(path + ".blocking_reasons", "bounded_list_required")
    for reason in reasons:
        choice(reason, GATE_BLOCKING_REASONS, path + ".blocking_reasons")
    if gate != derive_gate_assessment(payload):
        fail(path, "derived_gate_mismatch")


def validate_extraction_evaluation_report(payload):
    """Validate the complete report, deriving all metrics and gate state afresh."""
    _object(payload, {
        "schema_version", "run_id", "executed_at", "mode", "provider", "model", "run_status", "data_status",
        "is_synthetic", "mixed_test_data", "split", "result_sha256", "label_set_sha256", "denominator_total",
        "label_counts", "outcome_counts", "accuracy_counts", "rates_bps", "support_review", "per_item_diagnostics",
        "gate_assessment", *_OFFLINE_FLAGS, *_LABEL_META, *_REPLAY_DIGESTS,
    }, "evaluation")
    choice(payload["schema_version"], {"extraction-evaluation-report/0.1"}, "schema_version")
    _fixed_flags(payload)
    for field in ("run_id", *_LABEL_META):
        identifier(payload[field], field)
    for field in (*_REPLAY_DIGESTS, "result_sha256", "label_set_sha256"):
        _digest(payload[field], field)
    executed = _instant(payload["executed_at"], "executed_at")
    mode = payload["mode"]
    choice(mode, _MODELS, "mode")
    provider, model = _MODELS[mode]
    choice(payload["provider"], {provider}, "provider")
    choice(payload["model"], {model}, "model")
    choice(payload["split"], EVAL_SPLITS, "split")

    items = payload["per_item_diagnostics"]
    total = payload["denominator_total"]
    _bounded_items(items, "per_item_diagnostics")
    _int(total, "denominator_total")
    if len(items) != total:
        fail("denominator_total", "diagnostic_count_mismatch")
    _run_data(payload, total)
    support = payload["support_review"]
    _support_report(support, executed)
    stopped = False
    for index, item in enumerate(items, 1):
        _diagnostic(item, support["provided"])
        if item["index"] != index:
            fail("diagnostic.index", "invalid_index_sequence")
        if payload["data_status"] == "real" and item["storage_policy"] == "full_text_fixture":
            fail("diagnostic.storage_policy", "fixture_policy_requires_synthetic")
        if stopped != (item["actual_status"] == "not_attempted"):
            fail("diagnostic.actual_status", "invalid_stop_sequence")
        stopped = stopped or item["actual_status"] == "model_failed"
    _unique_candidates(items, "per_item_diagnostics")
    choice(payload["run_status"], {"stopped" if stopped else "completed"}, "run_status")

    metrics = derive_evaluation_fields(items)
    for name, expected in metrics.items():
        actual = payload[name]
        _object(actual, set(expected), name)
        rates = name == "rates_bps"
        for field in expected:
            _int(actual[field], name + "." + field, maximum=10_000 if rates else MAX_EXTRACTION_ITEMS,
                 nullable=rates)
        if actual != expected:
            fail(name, "derived_metrics_mismatch")
    expected_support = derive_support_counts(metrics["outcome_counts"]["accepted"],
                                             (item["support_verdict"] for item in items))
    verdicts = expected_support["verdict_counts"]
    expected_support["unsupported_or_contradicted_count"] = verdicts["unsupported"] + verdicts["contradicted_or_hallucinated"]
    if any(support[field] != value for field, value in expected_support.items()):
        fail("support_review", "derived_counts_mismatch")
    _gate_assessment(payload)
