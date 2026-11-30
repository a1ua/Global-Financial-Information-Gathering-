"""Pure contracts for strict-cutoff report drafts and citation gates."""

from hashlib import sha256
import re

from . import EVENT_CATEGORIES, SHA256, choice, fail, identifier, instant, record, text
from .candidate_snapshot import payload_sha256
from .extraction_runner import derive_extraction_data_status


REPORT_SELECTION_RULES_VERSION = "rpt01-strict-cutoff/0.1"
REPORT_CITATION_GATE_RULES_VERSION = "rpt01-citation-gate/0.1"
WATCH_CODE_SEVERITIES = {
    "content_support_not_reviewed": "warning",
    "extraction_conflict_or_contradiction": "warning",
    "extraction_not_accepted_items_present": "warning",
    "late_items_excluded_after_cutoff": "info",
    "missing_receipt_items_excluded": "warning",
    "mixed_test_data": "blocking",
    "no_eligible_facts_before_cutoff": "info",
    "source_metadata_only": "warning",
    "synthetic_fixture_present": "warning",
    "unsupported_or_contradicted_proposal_excluded": "warning",
}
CITATION_VIOLATION_CODES = frozenset({
    "draft_schema_invalid", "manifest_hash_mismatch", "source_provenance_mismatch",
    "after_cutoff_input", "missing_or_late_receipt", "dangling_citation", "content_hash_mismatch",
    "quote_mismatch", "metadata_only_violation", "ungrounded_interpretation", "rejected_proposal_in_facts",
})
INTERPRETATION_BASIS_TYPES = ("conflict_note", "model_interpretation", "analyst_note")

_MODES = ("store", "extraction_overlay")
_STORAGE_POLICIES = {"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"}
_QUALITIES = {"validated_fixture", "structurally_valid", "needs_review", "metadata_only"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CALL_ID = re.compile(r"call_[0-9a-f]{32}")
_DETAIL = re.compile(r"[a-z][a-z0-9_]{0,79}")
_OFFLINE_FLAGS = {"read_only": True, "network_called": False, "model_called": False}
_OVERLAY_PROVENANCE = ("replay_sha256", "input_manifest_sha256", "extraction_run_id", "extraction_result_sha256")
_PROVENANCE_FIELDS = {"workspace_sha256", "support_review_sha256", *_OVERLAY_PROVENANCE}
_MANIFEST_FIELDS = {"raw_item_ids", "event_version_ids", "evidence_ids", "extraction_call_ids"}
_EXCLUDED_FIELDS = {
    "after_cutoff", "missing_receipt", "excluded_synthetic", "superseded_older_versions",
    "extraction_not_accepted", "rejected_by_support_review",
}
_CITATION_FIELDS = {"raw_item_id", "evidence_id", "content_sha256", "locator", "quote_sha256"}
_FACT_FIELDS = set("""fact_id source_origin event_id event_version_id version source_id source_tier
storage_policy normalization_version category markets title fact_summary relation claim_key quote timestamps
extraction_call_id extraction_quality support_verdict is_synthetic citations""".split())
_DRAFT_FIELDS = set("""schema_version rules_version source_mode information_cutoff include_synthetic
data_status is_synthetic mixed_test_data content_support_check empty_topics_omitted source_provenance
input_manifest input_manifest_sha256 excluded_counts section_counts facts interpretations watch_items
categories_present reason_codes""".split()) | _OFFLINE_FLAGS.keys()
_GATE_FIELDS = set("""schema_version rules_version source_mode information_cutoff draft_sha256
input_manifest_sha256 publication_allowed citation_check checked_facts_count checked_citations_count
checked_interpretations_count violation_count violations reason_codes""".split()) | _OFFLINE_FLAGS.keys()


def derive_source_manifest(facts):
    """Return sorted citation closure for the selected facts."""
    return {
        "raw_item_ids": sorted({fact["citations"][0]["raw_item_id"] for fact in facts}),
        "event_version_ids": sorted({fact["event_version_id"] for fact in facts}),
        "evidence_ids": sorted({fact["citations"][0]["evidence_id"] for fact in facts}),
        "extraction_call_ids": sorted({fact["extraction_call_id"] for fact in facts
                                       if fact["extraction_call_id"] is not None}),
    }


def derive_draft_data_status(facts):
    return derive_extraction_data_status(fact["is_synthetic"] for fact in facts)


def derive_watch_counts(draft):
    """Count the triggered observation codes in contract order."""
    facts, excluded = draft["facts"], draft["excluded_counts"]
    counts = {
        "content_support_not_reviewed": sum(fact["support_verdict"] is None for fact in facts),
        "extraction_conflict_or_contradiction": sum(fact["relation"] == "contradicts" for fact in facts),
        "extraction_not_accepted_items_present": excluded["extraction_not_accepted"],
        "late_items_excluded_after_cutoff": excluded["after_cutoff"],
        "missing_receipt_items_excluded": excluded["missing_receipt"],
        "mixed_test_data": len(facts) if draft["mixed_test_data"] else 0,
        "no_eligible_facts_before_cutoff": 0 if facts else 1,
        "source_metadata_only": sum(fact["storage_policy"] == "metadata_only" for fact in facts),
        "synthetic_fixture_present": len(facts) if draft["is_synthetic"] else 0,
        "unsupported_or_contradicted_proposal_excluded": excluded["rejected_by_support_review"],
    }
    return {code: counts[code] for code in sorted(counts) if counts[code]}


def derive_content_support_check(draft):
    if draft["source_mode"] == "store" or draft["source_provenance"]["support_review_sha256"] is None:
        return "not_performed"
    if draft["excluded_counts"]["rejected_by_support_review"]:
        return "reviewed_with_rejections"
    flags = [fact["support_verdict"] is not None for fact in draft["facts"]]
    if flags and all(flags):
        return "all_reviewed_supported"
    if any(flags):
        return "partial_reviewed"
    return "not_performed"


def derive_draft_reason_codes(draft):
    return sorted({"strict_cutoff_enforced", "empty_topics_omitted", *derive_watch_counts(draft)})


def derive_gate_reason_codes(violations):
    if not violations:
        return ["citation_gate_passed"]
    return sorted({"publication_blocked_invalid_citation", *(violation["code"] for violation in violations)})


def _object(value, fields, path):
    if type(value) is dict and any(type(key) is not str for key in value):
        fail(path, "plain_string_keys_required")
    record(value, fields, path)


def _list(value, path):
    if type(value) is not list:
        fail(path, "list_required")


def _int(value, path, *, minimum=0):
    if type(value) is not int or value < minimum:
        fail(path, "integer_out_of_range")


def _bool(value, path):
    if type(value) is not bool:
        fail(path, "boolean_required")


def _match(value, pattern, path, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or not pattern.fullmatch(value):
        fail(path, "invalid_format")


def _utc(value, path, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not str or not value.isascii():
        fail(path, "utc_z_timestamp_required")
    return instant(value, path)


def _text(value, path, maximum=None, *, no_controls=True):
    text(value, path)
    if (no_controls and _CONTROL.search(value)) or (maximum is not None and len(value) > maximum):
        fail(path, "invalid_text")


def _fixed_header(payload, schema, rules):
    choice(payload["schema_version"], {schema}, "schema_version")
    choice(payload["rules_version"], {rules}, "rules_version")
    for field, expected in _OFFLINE_FLAGS.items():
        if payload[field] is not expected:
            fail(field, "fixed_flag_required")
    choice(payload["source_mode"], _MODES, "source_mode")
    return _utc(payload["information_cutoff"], "information_cutoff")


def _provenance(draft):
    mode, provenance = draft["source_mode"], draft["source_provenance"]
    _object(provenance, _PROVENANCE_FIELDS, "source_provenance")
    if mode == "store":
        _match(provenance["workspace_sha256"], SHA256, "source_provenance.workspace_sha256")
        if any(provenance[field] is not None for field in (*_OVERLAY_PROVENANCE, "support_review_sha256")):
            fail("source_provenance", "source_provenance_mismatch")
    else:
        if provenance["workspace_sha256"] is not None:
            fail("source_provenance", "source_provenance_mismatch")
        for field in ("replay_sha256", "input_manifest_sha256", "extraction_result_sha256"):
            _match(provenance[field], SHA256, "source_provenance." + field)
        identifier(provenance["extraction_run_id"], "source_provenance.extraction_run_id")
        _match(provenance["support_review_sha256"], SHA256, "source_provenance.support_review_sha256", nullable=True)


def _excluded_counts(draft):
    counts = draft["excluded_counts"]
    _object(counts, _EXCLUDED_FIELDS, "excluded_counts")
    for field in counts:
        _int(counts[field], "excluded_counts." + field)
    if draft["source_mode"] == "store":
        if counts["extraction_not_accepted"] or counts["rejected_by_support_review"]:
            fail("excluded_counts", "source_provenance_mismatch")
    elif counts["missing_receipt"] or counts["superseded_older_versions"]:
        fail("excluded_counts", "source_provenance_mismatch")
    if draft["source_provenance"]["support_review_sha256"] is None and counts["rejected_by_support_review"]:
        fail("excluded_counts", "review_required")


def _citation(fact):
    citations = fact["citations"]
    _list(citations, "fact.citations")
    if len(citations) != 1:
        fail("fact.citations", "single_citation_required")
    citation = citations[0]
    _object(citation, _CITATION_FIELDS, "citation")
    for field in ("raw_item_id", "evidence_id"):
        identifier(citation[field], "citation." + field)
    for field in ("content_sha256", "quote_sha256"):
        _match(citation[field], SHA256, "citation." + field)
    locator = citation["locator"]
    _object(locator, {"field", "offset_unit", "start", "end"}, "citation.locator")
    choice(locator["field"], {"normalized_text"}, "citation.locator.field")
    choice(locator["offset_unit"], {"unicode_code_point"}, "citation.locator.offset_unit")
    _int(locator["start"], "citation.locator.start")
    _int(locator["end"], "citation.locator.end", minimum=1)
    return citation


def _fact_timestamps(fact, cutoff, include_synthetic):
    timestamps = fact["timestamps"]
    _object(timestamps, {"source_published_at", "first_seen_at", "effective_available_at", "receipt_committed_at"},
            "fact.timestamps")
    _utc(timestamps["source_published_at"], "fact.timestamps.source_published_at", nullable=True)
    seen = _utc(timestamps["first_seen_at"], "fact.timestamps.first_seen_at")
    available = _utc(timestamps["effective_available_at"], "fact.timestamps.effective_available_at")
    receipt = _utc(timestamps["receipt_committed_at"], "fact.timestamps.receipt_committed_at", nullable=True)
    if seen > available or available > cutoff:
        fail("fact.timestamps", "after_cutoff_input")
    if fact["is_synthetic"]:
        if not include_synthetic or receipt is not None:
            fail("fact", "synthetic_scope_mismatch")
    elif receipt is None or receipt > available:
        fail("fact.timestamps.receipt_committed_at", "missing_or_late_receipt")
    return available


def _fact(fact, draft, cutoff):
    _object(fact, _FACT_FIELDS, "fact")
    for field in ("fact_id", "event_id", "event_version_id", "source_id"):
        identifier(fact[field], "fact." + field)
    _bool(fact["is_synthetic"], "fact.is_synthetic")
    _int(fact["version"], "fact.version", minimum=1)
    store = draft["source_mode"] == "store"
    choice(fact["source_origin"], {"store_bundle" if store else "extraction_proposal"}, "fact.source_origin")
    _match(fact["extraction_call_id"], _CALL_ID, "fact.extraction_call_id", nullable=store)
    if store and fact["extraction_call_id"] is not None:
        fail("fact.extraction_call_id", "source_provenance_mismatch")
    if fact["support_verdict"] is not None:
        choice(fact["support_verdict"], {"supported", "partially_supported"}, "fact.support_verdict")
        if store or draft["source_provenance"]["support_review_sha256"] is None:
            fail("fact.support_verdict", "review_required")
    choice(fact["source_tier"], {"primary", "secondary"}, "fact.source_tier")
    choice(fact["storage_policy"], _STORAGE_POLICIES, "fact.storage_policy")
    choice(fact["extraction_quality"], _QUALITIES, "fact.extraction_quality")
    if not fact["is_synthetic"] and (fact["storage_policy"] == "full_text_fixture"
                                     or fact["extraction_quality"] == "validated_fixture"):
        fail("fact", "fixture_requires_synthetic")
    choice(fact["category"], EVENT_CATEGORIES, "fact.category")
    markets = fact["markets"]
    _list(markets, "fact.markets")
    if not 1 <= len(markets) <= 3:
        fail("fact.markets", "invalid_market_count")
    for market in markets:
        choice(market, {"A", "US", "GLOBAL"}, "fact.markets")
    if len(set(markets)) != len(markets):
        fail("fact.markets", "duplicate_market")
    choice(fact["relation"], {"supports", "reports", "contradicts"}, "fact.relation")
    choice(fact["claim_key"], {"fact_summary", "title"}, "fact.claim_key")
    for field, limit in (("normalization_version", None), ("title", 300), ("fact_summary", 600)):
        _text(fact[field], "fact." + field, limit)
    quote = fact["quote"]
    _text(quote, "fact.quote", 1000, no_controls=False)
    available = _fact_timestamps(fact, cutoff, draft["include_synthetic"])
    citation = _citation(fact)
    start, end = citation["locator"]["start"], citation["locator"]["end"]
    metadata = fact["storage_policy"] == "metadata_only"
    if metadata != (fact["extraction_quality"] == "metadata_only") or (metadata and not (
        fact["title"] == fact["fact_summary"] == quote and fact["relation"] == "reports"
        and fact["claim_key"] == "title" and start == 0 and end == len(quote)
    )):
        fail("fact.storage_policy", "metadata_only_violation")
    if end - start != len(quote) or citation["quote_sha256"] != sha256(quote.encode("utf-8")).hexdigest():
        fail("citation", "quote_mismatch")
    return available, fact["event_id"], fact["event_version_id"]


def _unique(items, fields, path):
    for field in fields:
        if len({item[field] for item in items}) != len(items):
            fail(path + "." + field, "duplicate_id")


def _exact_list(value, expected, path):
    _list(value, path)
    if any(type(item) is not str for item in value) or value != expected:
        fail(path, "derived_list_mismatch")


def _manifest(draft):
    manifest = draft["input_manifest"]
    _object(manifest, _MANIFEST_FIELDS, "input_manifest")
    expected = derive_source_manifest(draft["facts"])
    for field, ids in expected.items():
        values = manifest[field]
        _list(values, "input_manifest." + field)
        if any(type(value) is not str for value in values) or values != ids:
            fail("input_manifest", "manifest_closure_mismatch")
    _match(draft["input_manifest_sha256"], SHA256, "input_manifest_sha256")
    if draft["input_manifest_sha256"] != payload_sha256(manifest):
        fail("input_manifest_sha256", "manifest_hash_mismatch")


def _interpretations(value, fact_ids):
    _list(value, "interpretations")
    for item in value:
        _object(item, {"interpretation_id", "basis_type", "fact_ids", "statement", "uncertainty_note"}, "interpretation")
        identifier(item["interpretation_id"], "interpretation.interpretation_id")
        choice(item["basis_type"], INTERPRETATION_BASIS_TYPES, "interpretation.basis_type")
        refs = item["fact_ids"]
        _list(refs, "interpretation.fact_ids")
        for reference in refs:
            identifier(reference, "interpretation.fact_ids")
        if not refs or len(set(refs)) != len(refs) or not set(refs) <= fact_ids:
            fail("interpretation.fact_ids", "ungrounded_interpretation")
        _text(item["statement"], "interpretation.statement", 600)
        _text(item["uncertainty_note"], "interpretation.uncertainty_note", 300)
    _unique(value, ("interpretation_id",), "interpretations")


def _watches(draft):
    watches = draft["watch_items"]
    _list(watches, "watch_items")
    expected = derive_watch_counts(draft)
    for item in watches:
        _object(item, {"watch_id", "code", "severity", "count", "summary"}, "watch")
        identifier(item["watch_id"], "watch.watch_id")
        choice(item["code"], WATCH_CODE_SEVERITIES, "watch.code")
        choice(item["severity"], {WATCH_CODE_SEVERITIES[item["code"]]}, "watch.severity")
        _int(item["count"], "watch.count", minimum=1)
        _text(item["summary"], "watch.summary", 300)
        if expected.get(item["code"]) != item["count"]:
            fail("watch.count", "derived_watch_mismatch")
    if [item["code"] for item in watches] != list(expected):
        fail("watch_items", "derived_watches_mismatch")
    _unique(watches, ("watch_id",), "watch_items")


def validate_report_selection_draft(payload):
    """Require exact citation closure, cutoff ordering and derived section state."""
    _object(payload, _DRAFT_FIELDS, "draft")
    cutoff = _fixed_header(payload, "report-selection-draft/0.1", REPORT_SELECTION_RULES_VERSION)
    for field in ("include_synthetic", "is_synthetic", "mixed_test_data"):
        _bool(payload[field], field)
    if payload["empty_topics_omitted"] is not True:
        fail("empty_topics_omitted", "fixed_flag_required")
    _provenance(payload)
    _excluded_counts(payload)
    facts = payload["facts"]
    _list(facts, "facts")
    previous = None
    for fact in facts:
        key = _fact(fact, payload, cutoff)
        if previous is not None and key <= previous:
            fail("facts", "invalid_fact_order")
        previous = key
    _unique(facts, ("fact_id", "event_id", "event_version_id"), "facts")

    status, synthetic, mixed = derive_draft_data_status(facts)
    choice(payload["data_status"], {status}, "data_status")
    if payload["is_synthetic"] is not synthetic or payload["mixed_test_data"] is not mixed:
        fail("data_status", "derived_data_flags_mismatch")
    choice(payload["content_support_check"], {derive_content_support_check(payload)}, "content_support_check")
    _manifest(payload)
    _interpretations(payload["interpretations"], {fact["fact_id"] for fact in facts})
    _watches(payload)
    counts = payload["section_counts"]
    expected_counts = {field + "_count": len(payload[field]) for field in ("facts", "interpretations", "watch_items")}
    _object(counts, set(expected_counts), "section_counts")
    for field, expected in expected_counts.items():
        _int(counts[field], "section_counts." + field)
        if counts[field] != expected:
            fail("section_counts", "derived_counts_mismatch")
    _exact_list(payload["categories_present"], sorted({fact["category"] for fact in facts}), "categories_present")
    _exact_list(payload["reason_codes"], derive_draft_reason_codes(payload), "reason_codes")


def validate_report_citation_gate(payload):
    """Require a fail-closed publication outcome derived from typed violations."""
    _object(payload, _GATE_FIELDS, "gate")
    _fixed_header(payload, "report-citation-gate/0.1", REPORT_CITATION_GATE_RULES_VERSION)
    for field in ("draft_sha256", "input_manifest_sha256"):
        _match(payload[field], SHA256, field)
    for field in ("checked_facts_count", "checked_citations_count", "checked_interpretations_count", "violation_count"):
        _int(payload[field], field)
    violations = payload["violations"]
    _list(violations, "violations")
    for item in violations:
        _object(item, {"code", "fact_id", "event_version_id", "detail_code"}, "violation")
        choice(item["code"], CITATION_VIOLATION_CODES, "violation.code")
        for field in ("fact_id", "event_version_id"):
            identifier(item[field], "violation." + field, nullable=True)
        _match(item["detail_code"], _DETAIL, "violation.detail_code")
    if payload["violation_count"] != len(violations):
        fail("violation_count", "derived_count_mismatch")
    allowed = not violations
    if payload["publication_allowed"] is not allowed:
        fail("publication_allowed", "derived_permission_mismatch")
    choice(payload["citation_check"], {"passed" if allowed else "failed"}, "citation_check")
    _exact_list(payload["reason_codes"], derive_gate_reason_codes(violations), "reason_codes")
