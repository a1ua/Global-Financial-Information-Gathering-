"""Pure contracts for candidate extraction and literal evidence binding."""

from collections import Counter
import re

from . import EVENT_CATEGORIES, SHA256, choice, fail, identifier, instant, record, text


EXTRACTION_PROMPT_VERSION = "nlp02-extraction/0.1"
EXTRACTION_RULES_VERSION = "nlp02-evidence-binding/0.1"
EXTRACTION_WIRE_SCHEMA_VERSION = "nlp02-extraction-wire/0.1"
EXTRACTOR_VERSION = "nlp02-extraction-runner/0.1"
PARAMETERS = {"temperature": 0}
MAX_EXTRACTION_ITEMS = 10
MAX_INPUT_TEXT_CHARS = 1500
MAX_INPUT_TEXT_UTF8_BYTES = 3000

EXTRACTION_MODELS = {
    "mock": ("mock", "mock-extraction-v1"),
    "live": ("deepseek", "deepseek-flash"),
}
EXTRACTION_RESULT_STATUSES = ("accepted", "abstained", "quarantined", "model_failed", "not_attempted")
QUARANTINE_REASON_CODES = frozenset({
    "inconsistent_abstain_payload", "missing_required_fields", "invalid_control_chars",
    "duplicate_market", "metadata_only_body_fact_forbidden", "ungrounded_entity_name",
    "ungrounded_entity_code", "duplicate_entity", "quote_not_found", "quote_ambiguous",
})

_MARKETS = ("A", "US", "GLOBAL")
_ENTITY_TYPES = ("index", "stock", "sector", "commodity", "currency", "institution", "country", "other")
_RELATIONS = ("supports", "reports", "contradicts")
_CLAIM_KEYS = ("fact_summary", "title")
_STORAGE_POLICIES = {"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"}
_DATA_STATUSES = {"empty", "real", "synthetic", "mixed"}

EXTRACTION_WIRE_OUTPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["abstain", "abstain_reason", "title", "fact_summary", "category", "markets", "entities",
                 "relation", "claim_key", "quote"],
    "properties": {
        "abstain": {"type": "boolean"},
        "abstain_reason": {"type": "string", "minLength": 0, "maxLength": 120},
        "title": {"type": "string", "minLength": 0, "maxLength": 300},
        "fact_summary": {"type": "string", "minLength": 0, "maxLength": 600},
        "category": {
            "type": "string",
            "enum": ["macro", "policy", "company", "fund_flow", "geopolitics", "sentiment", "calendar", "other"],
        },
        "markets": {"type": "array", "minItems": 0, "maxItems": 3,
                    "items": {"type": "string", "enum": list(_MARKETS)}},
        "entities": {
            "type": "array", "minItems": 0, "maxItems": 10,
            "items": {
                "type": "object", "additionalProperties": False, "required": ["name", "code", "type"],
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 120},
                    "code": {"type": "string", "minLength": 0, "maxLength": 32},
                    "type": {"type": "string", "enum": list(_ENTITY_TYPES)},
                },
            },
        },
        "relation": {"type": "string", "enum": list(_RELATIONS)},
        "claim_key": {"type": "string", "enum": list(_CLAIM_KEYS)},
        "quote": {"type": "string", "minLength": 0, "maxLength": 1000},
    },
}

_PROPOSAL_FIELDS = set("""schema_version is_synthetic raw_item_id source_id storage_policy content_sha256
normalization_version title fact_summary category markets entities relation claim_key locator quote
validation_status extraction_method extractor_version extraction_quality content_support_reviewed""".split())
_RESULT_FIELDS = set("""schema_version run_id executed_at mode provider model prompt_version rules_version
wire_schema_version live_called model_called written_to_production_db content_support_reviewed workspace_sha256
replay_sha256 input_manifest_sha256 ledger_id data_status is_synthetic mixed_test_data max_items
replay_candidate_count selected_count counts status results reason_codes""".split())
_ITEM_FIELDS = set("""index event_id event_version_id raw_item_id source_id storage_policy content_sha256
is_synthetic input_truncated input_char_count status call_id cache_hit reason_code proposal""".split())
_VERIFICATION_FIELDS = set("""schema_version status read_only network_called model_called content_support_reviewed
run_id mode input_manifest_sha256 replay_sha256 result_sha256 selected_count verified_proposals_count abstained_count
quarantined_count model_failed_count not_attempted_count data_status is_synthetic mixed_test_data""".split())
_PROPOSAL_BINDINGS = ("raw_item_id", "source_id", "storage_policy", "content_sha256", "is_synthetic")
_LEDGER_ID = re.compile(r"ledger_[0-9a-f]{32}")
_CALL_ID = re.compile(r"call_[0-9a-f]{32}")
_MODEL_ERROR_REASON = re.compile(r"[a-z][a-z0-9_]{0,79}")
_ASCII_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _match(value, pattern, field, *, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not str or not pattern.fullmatch(value):
        fail(field, "invalid_format")


def _bool(value, field):
    if type(value) is not bool:
        fail(field, "boolean_required")


def _int(value, field, *, minimum=0, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        fail(field, "integer_out_of_range")


def _bounded_text(value, field, maximum, *, no_controls=False):
    text(value, field)
    if len(value) > maximum:
        fail(field, "text_too_long")
    if no_controls and _ASCII_CONTROL.search(value):
        fail(field, "invalid_control_chars")


def _storage(obj, field):
    _bool(obj["is_synthetic"], field + ".is_synthetic")
    choice(obj["storage_policy"], _STORAGE_POLICIES, field + ".storage_policy")
    if not obj["is_synthetic"] and obj["storage_policy"] == "full_text_fixture":
        fail(field, "fixture_policy_requires_synthetic")


def _validate_entities(entities):
    field = "proposal.entities"
    if type(entities) is not list or len(entities) > 10:
        fail(field, "bounded_list_required")
    seen = set()
    for entity in entities:
        record(entity, {"name", "code", "type"}, field)
        _bounded_text(entity["name"], field + ".name", 120, no_controls=True)
        if entity["code"] is not None:
            _bounded_text(entity["code"], field + ".code", 32, no_controls=True)
        choice(entity["type"], _ENTITY_TYPES, field + ".type")
        identity = (entity["name"], entity["code"], entity["type"])
        if identity in seen:
            fail(field, "duplicate_entity")
        seen.add(identity)


def validate_extraction_proposal(proposal):
    """Validate the structure of one accepted proposal and its literal locator."""
    record(proposal, _PROPOSAL_FIELDS, "proposal")
    for field, expected in (
        ("schema_version", "extraction-proposal/0.1"), ("validation_status", "exact_quote_match"),
        ("extraction_method", "model"), ("extractor_version", EXTRACTOR_VERSION),
    ):
        choice(proposal[field], {expected}, "proposal." + field)
    if proposal["content_support_reviewed"] is not False:
        fail("proposal.content_support_reviewed", "false_required")
    for field in ("raw_item_id", "source_id"):
        identifier(proposal[field], "proposal." + field)
    _storage(proposal, "proposal")
    _match(proposal["content_sha256"], SHA256, "proposal.content_sha256")
    text(proposal["normalization_version"], "proposal.normalization_version")
    _bounded_text(proposal["title"], "proposal.title", 300, no_controls=True)
    _bounded_text(proposal["fact_summary"], "proposal.fact_summary", 600, no_controls=True)
    _bounded_text(proposal["quote"], "proposal.quote", 1000)
    choice(proposal["category"], EVENT_CATEGORIES, "proposal.category")
    markets = proposal["markets"]
    if type(markets) is not list or not 1 <= len(markets) <= len(_MARKETS):
        fail("proposal.markets", "bounded_nonempty_list_required")
    for market in markets:
        choice(market, _MARKETS, "proposal.markets")
    if len(set(markets)) != len(markets):
        fail("proposal.markets", "duplicate_market")
    _validate_entities(proposal["entities"])
    choice(proposal["relation"], _RELATIONS, "proposal.relation")
    choice(proposal["claim_key"], _CLAIM_KEYS, "proposal.claim_key")

    loc = proposal["locator"]
    record(loc, {"field", "offset_unit", "start", "end"}, "proposal.locator")
    choice(loc["field"], {"normalized_text"}, "proposal.locator.field")
    choice(loc["offset_unit"], {"unicode_code_point"}, "proposal.locator.offset_unit")
    _int(loc["start"], "proposal.locator.start")
    _int(loc["end"], "proposal.locator.end", minimum=loc["start"] + 1)
    if loc["end"] - loc["start"] != len(proposal["quote"]):
        fail("proposal.locator", "quote_length_mismatch")
    metadata_only = proposal["storage_policy"] == "metadata_only"
    expected_quality = "metadata_only" if metadata_only else "structurally_valid"
    choice(proposal["extraction_quality"], {expected_quality}, "proposal.extraction_quality")
    if metadata_only and not (
        proposal["title"] == proposal["fact_summary"] == proposal["quote"]
        and proposal["relation"] == "reports" and proposal["claim_key"] == "title" and loc["start"] == 0
    ):
        fail("proposal", "metadata_only_body_fact_forbidden")


def derive_extraction_data_status(flags):
    """Return data status and the two flags for a selected candidate cohort."""
    distinct = set(flags)
    if not distinct:
        return "empty", False, False
    if distinct == {True}:
        return "synthetic", True, False
    if distinct == {False}:
        return "real", False, False
    return "mixed", False, True


def derive_extraction_reason_codes(result):
    """Return the exact sorted reason codes for a structurally valid result."""
    counts = result["counts"]
    reasons = ["content_support_not_reviewed", "not_written_to_production_db", result["mode"] + "_mode"]
    reasons.extend(code for condition, code in (
        (result["selected_count"] == 0, "empty_replay"),
        (result["replay_candidate_count"] > result["selected_count"], "bounded_by_max_items"),
        (counts["accepted"] > 0, "has_accepted_proposals"),
        (counts["abstained"] > 0, "has_abstained_items"),
        (counts["quarantined"] > 0, "has_quarantined_items"),
        (result["status"] == "stopped", "stopped_on_model_error"),
        (result["is_synthetic"], "synthetic_inputs_only"),
        (result["mixed_test_data"], "mixed_synthetic_and_real_inputs"),
        (any(item["input_truncated"] for item in result["results"]), "input_text_truncated"),
    ) if condition)
    return sorted(reasons)


def _validate_item(item, index):
    path = "result.items"
    record(item, _ITEM_FIELDS, path)
    _int(item["index"], path + ".index", minimum=index, maximum=index)
    for field in ("event_id", "event_version_id", "raw_item_id", "source_id"):
        identifier(item[field], path + "." + field)
    _storage(item, path)
    _match(item["content_sha256"], SHA256, path + ".content_sha256")
    _bool(item["input_truncated"], path + ".input_truncated")
    _int(item["input_char_count"], path + ".input_char_count", minimum=1, maximum=MAX_INPUT_TEXT_CHARS)
    status = item["status"]
    choice(status, EXTRACTION_RESULT_STATUSES, path + ".status")
    if status in {"accepted", "abstained", "quarantined"}:
        _match(item["call_id"], _CALL_ID, path + ".call_id")
        _bool(item["cache_hit"], path + ".cache_hit")
    elif item["call_id"] is not None or item["cache_hit"] is not None:
        fail(path, "unexpected_call_metadata")

    proposal = item["proposal"]
    reason = item["reason_code"]
    if status == "accepted":
        if reason is not None:
            fail(path + ".reason_code", "null_required")
        validate_extraction_proposal(proposal)
        if any(proposal[field] != item[field] for field in _PROPOSAL_BINDINGS):
            fail(path + ".proposal", "candidate_binding_mismatch")
        if proposal["locator"]["end"] > item["input_char_count"]:
            fail(path + ".proposal.locator", "quote_outside_input_window")
    else:
        if proposal is not None:
            fail(path + ".proposal", "null_required")
        if status == "model_failed":
            _match(reason, _MODEL_ERROR_REASON, path + ".reason_code")
        else:
            allowed = {
                "abstained": {"model_abstained_missing_evidence"},
                "quarantined": QUARANTINE_REASON_CODES,
                "not_attempted": {"stopped_after_prior_model_error"},
            }
            choice(reason, allowed[status], path + ".reason_code")


def _validate_data(payload, expected):
    choice(payload["data_status"], _DATA_STATUSES, "data_status")
    _bool(payload["is_synthetic"], "is_synthetic")
    _bool(payload["mixed_test_data"], "mixed_test_data")
    if (payload["data_status"], payload["is_synthetic"], payload["mixed_test_data"]) != expected:
        fail("data_status", "data_flags_mismatch")


def validate_extraction_run_result(payload):
    """Validate a complete run result without reading replay files or a ledger."""
    record(payload, _RESULT_FIELDS, "result")
    for field, expected in (
        ("schema_version", "extraction-run-result/0.1"), ("prompt_version", EXTRACTION_PROMPT_VERSION),
        ("rules_version", EXTRACTION_RULES_VERSION), ("wire_schema_version", EXTRACTION_WIRE_SCHEMA_VERSION),
    ):
        choice(payload[field], {expected}, field)
    identifier(payload["run_id"], "run_id")
    instant(payload["executed_at"], "executed_at")
    mode = payload["mode"]
    choice(mode, EXTRACTION_MODELS, "mode")
    provider, model = EXTRACTION_MODELS[mode]
    choice(payload["provider"], {provider}, "provider")
    choice(payload["model"], {model}, "model")
    for field in ("written_to_production_db", "content_support_reviewed"):
        if payload[field] is not False:
            fail(field, "false_required")
    for field in ("workspace_sha256", "replay_sha256", "input_manifest_sha256"):
        _match(payload[field], SHA256, field)
    _match(payload["ledger_id"], _LEDGER_ID, "ledger_id", nullable=True)
    for field in ("live_called", "model_called"):
        _bool(payload[field], field)
    _int(payload["max_items"], "max_items", minimum=1, maximum=MAX_EXTRACTION_ITEMS)
    _int(payload["replay_candidate_count"], "replay_candidate_count")
    _int(payload["selected_count"], "selected_count")
    items = payload["results"]
    selected = min(payload["replay_candidate_count"], payload["max_items"])
    if payload["selected_count"] != selected or type(items) is not list or len(items) != selected:
        fail("selected_count", "selection_mismatch")

    counts = payload["counts"]
    record(counts, set(EXTRACTION_RESULT_STATUSES), "counts")
    for status in EXTRACTION_RESULT_STATUSES:
        _int(counts[status], "counts." + status)
    stopped = False
    for index, item in enumerate(items, 1):
        _validate_item(item, index)
        if stopped != (item["status"] == "not_attempted"):
            fail("result.items", "invalid_stop_sequence")
        stopped = stopped or item["status"] == "model_failed"
    for field in ("event_id", "event_version_id"):
        if len({item[field] for item in items}) != selected:
            fail("result.items." + field, "duplicate_id")
    actual_counts = Counter(item["status"] for item in items)
    if any(counts[status] != actual_counts[status] for status in EXTRACTION_RESULT_STATUSES):
        fail("counts", "status_counts_mismatch")
    choice(payload["status"], {"stopped" if stopped else "completed"}, "status")

    attempted = selected > counts["not_attempted"]
    if payload["model_called"] != attempted or (payload["ledger_id"] is not None) != attempted:
        fail("model_called", "call_and_ledger_mismatch")
    live = mode == "live" and any(item["status"] != "not_attempted" and item["cache_hit"] is not True for item in items)
    if payload["live_called"] != live:
        fail("live_called", "live_call_mismatch")
    _validate_data(payload, derive_extraction_data_status(item["is_synthetic"] for item in items))
    reason_codes = payload["reason_codes"]
    if (type(reason_codes) is not list or any(type(code) is not str for code in reason_codes)
            or reason_codes != derive_extraction_reason_codes(payload)):
        fail("reason_codes", "derived_reasons_mismatch")


def validate_extraction_verification(payload):
    """Validate the read-only verification summary and its cross-field counts."""
    record(payload, _VERIFICATION_FIELDS, "verification")
    choice(payload["schema_version"], {"extraction-run-verification/0.1"}, "schema_version")
    choice(payload["status"], {"verified"}, "status")
    for field, expected in (("read_only", True), ("network_called", False), ("model_called", False),
                            ("content_support_reviewed", False)):
        if payload[field] is not expected:
            fail(field, "fixed_flag_required")
    identifier(payload["run_id"], "run_id")
    choice(payload["mode"], EXTRACTION_MODELS, "mode")
    for field in ("input_manifest_sha256", "replay_sha256", "result_sha256"):
        _match(payload[field], SHA256, field)
    selected = payload["selected_count"]
    _int(selected, "selected_count", maximum=MAX_EXTRACTION_ITEMS)
    count_fields = ("verified_proposals_count", "abstained_count", "quarantined_count",
                    "model_failed_count", "not_attempted_count")
    for field in count_fields:
        _int(payload[field], field)
    if selected != sum(payload[field] for field in count_fields):
        fail("selected_count", "status_counts_mismatch")
    failed = payload["model_failed_count"]
    if failed not in (0, 1) or (failed == 0 and payload["not_attempted_count"] != 0):
        fail("model_failed_count", "invalid_stop_counts")

    synthetic, mixed = payload["is_synthetic"], payload["mixed_test_data"]
    _bool(synthetic, "is_synthetic")
    _bool(mixed, "mixed_test_data")
    if (synthetic and mixed) or (mixed and selected < 2) or (synthetic and selected == 0):
        fail("data_status", "data_flags_mismatch")
    flags = (True, False) if mixed else (synthetic,) if selected else ()
    _validate_data(payload, derive_extraction_data_status(flags))
