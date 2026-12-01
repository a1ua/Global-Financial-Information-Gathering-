"""Pure protocol contracts and receipt-anchored evaluation window planning."""

from datetime import date
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..contracts import SHA256, ContractError, choice, fail, identifier, instant, record, text
from ..contracts.candidate_snapshot import payload_sha256


EVALUATION_PROTOCOL_SCHEMA = "evaluation-protocol/0.1"
SESSION_CALENDAR_SCHEMA = "evaluation-session-calendar/0.1"
FROZEN_PREDICTION_SCHEMA = "frozen-prediction/0.1"
PREDICTION_RECEIPT_SCHEMA = "prediction-commit-receipt/0.1"
EVALUATION_WINDOW_PLAN_SCHEMA = "evaluation-window-plan/0.1"
PREDICTION_LEDGER_VERIFICATION_SCHEMA = "prediction-ledger-verification/0.1"
FROZEN_PREDICTION_RECORD_SCHEMA = "frozen-prediction-record/0.1"
PREDICTION_FREEZE_RULES_VERSION = "rev01-prediction-freeze/0.1"

_START_FORMULAS = {
    "next_session_open_strictly_after_committed_at": "ar-car-open-close/0.1",
    "next_session_close_strictly_after_committed_at": "ar-car-close-close/0.1",
}
START_RULES = frozenset(_START_FORMULAS)
SCORING_FORMULAS = frozenset(_START_FORMULAS.values())
_BUCKETS = {
    "positive": "directional",
    "negative": "directional",
    "neutral": "neutral_or_mixed",
    "mixed": "neutral_or_mixed",
    "uncertain": "abstained",
}
DIRECTIONS = frozenset(_BUCKETS)
DIRECTION_BASES = frozenset({"benchmark_relative", "absolute_return"})
CONFIDENCES = frozenset({"low", "medium", "high"})
LOCKED_CORRECTION_CONTEXT_FIELDS = (
    "prediction_family_id", "event_family_id", "target_instrument_id", "benchmark_instrument_id",
    "direction_basis", "evaluation_protocol_id", "evaluation_protocol_sha256",
    "calendar_snapshot_id", "calendar_snapshot_sha256", "is_synthetic",
)

_PROTOCOL_FIELDS = set("""schema_version protocol_id protocol_version is_synthetic created_at
start_rule horizon_sessions direction_basis target_instrument_id benchmark_instrument_id currency
price_return_type adjustment_method positive_threshold_bps negative_threshold_bps missing_data_policy
corporate_action_policy overlap_policy scoring_formula_version protocol_sha256""".split())
_CALENDAR_FIELDS = set("""schema_version calendar_snapshot_id exchange timezone is_synthetic
sessions calendar_snapshot_sha256""".split())
_SESSION_FIELDS = {"session_id", "session_date", "opens_at", "closes_at"}
_PREDICTION_FIELDS = set("""schema_version prediction_id prediction_family_id event_family_id event_version_ids
evidence_ids cluster_version_id model_call_id created_at evidence_cutoff target_instrument_id benchmark_instrument_id
direction direction_basis judgment_confidence reasoning counter_evidence abstention_reason evaluation_protocol_id
evaluation_protocol_sha256 calendar_snapshot_id calendar_snapshot_sha256 rules_version input_manifest_sha256
supersedes_prediction_id is_synthetic""".split())
_RECEIPT_FIELDS = {"schema_version", "prediction_id", "content_sha256", "committed_at"}
_PLAN_FIELDS = set("""schema_version prediction_id prediction_family_id event_family_id content_sha256
committed_at evaluation_protocol_id evaluation_protocol_sha256 calendar_snapshot_id calendar_snapshot_sha256
start_rule horizon_sessions status scoring_bucket excluded_pre_commit_sessions_count sessions is_synthetic""".split())
_VERIFICATION_COUNTS = set("""predictions_count sealed_receipts_count prediction_families_count event_families_count
corrections_count synthetic_count real_count""".split())
_VERIFICATION_FIELDS = _VERIFICATION_COUNTS | {
    "schema_version", "status", "read_only", "network_called", "model_called", "db_schema_version", "all_sealed",
}
_RECORD_FIELDS = {"schema_version", "prediction", "receipt", "window_plan", "content_sha256"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ZONE = re.compile(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*")
_CALL_ID = re.compile(r"call_[0-9a-f]{32}")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f]")


def _object(value, fields, label):
    if type(value) is dict and any(type(key) is not str for key in value):
        fail(label, "plain_string_keys_required")
    record(value, fields, label)


def _bool(value, field):
    if type(value) is not bool:
        fail(field, "boolean_required")


def _int(value, field, low=0, high=None):
    if type(value) is not int or value < low or (high is not None and value > high):
        fail(field, "integer_out_of_range")


def _sha256(value, field):
    if type(value) is not str or SHA256.fullmatch(value) is None:
        fail(field, "sha256_required")


def utc_instant(value, field):
    """Parse an ASCII UTC timestamp without exposing a rejected timestamp."""
    if type(value) is not str or not value.isascii():
        fail(field, "utc_z_timestamp_required")
    try:
        return instant(value, field)
    except ContractError as exc:
        raise exc from None


def _session_date(value):
    if type(value) is str and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    fail("session_date", "invalid_date")


def _timezone(value):
    if type(value) is not str or not _ZONE.fullmatch(value) or {".", ".."}.intersection(value.split("/")):
        fail("timezone", "unknown_timezone")
    try:
        return ZoneInfo(value)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        pass
    fail("timezone", "unknown_timezone")


def _bounded_text(value, field, maximum):
    try:
        text(value, field)
    except ContractError as exc:
        raise exc from None
    if len(value) > maximum or _CONTROLS.search(value):
        fail(field, "invalid_text")


def _id_list(value, field, minimum):
    if type(value) is not list or not minimum <= len(value) <= 100:
        fail(field, "invalid_id_list_length")
    for item in value:
        identifier(item, field)
    if value != sorted(set(value)):
        fail(field, "sorted_unique_ids_required")


def _instrument_basis(payload):
    identifier(payload["target_instrument_id"], "target_instrument_id")
    benchmark = payload["benchmark_instrument_id"]
    identifier(benchmark, "benchmark_instrument_id", nullable=True)
    basis = payload["direction_basis"]
    choice(basis, DIRECTION_BASES, "direction_basis")
    if (basis == "absolute_return") != (benchmark is None) or benchmark == payload["target_instrument_id"]:
        fail("benchmark_instrument_id", "benchmark_basis_mismatch")


def _validate_protocol_fields(protocol):
    choice(protocol["schema_version"], {EVALUATION_PROTOCOL_SCHEMA}, "schema_version")
    identifier(protocol["protocol_id"], "protocol_id")
    identifier(protocol["protocol_version"], "protocol_version")
    _bool(protocol["is_synthetic"], "is_synthetic")
    utc_instant(protocol["created_at"], "created_at")
    choice(protocol["start_rule"], START_RULES, "start_rule")
    choice(protocol["scoring_formula_version"], SCORING_FORMULAS, "scoring_formula_version")
    if protocol["scoring_formula_version"] != _START_FORMULAS[protocol["start_rule"]]:
        fail("scoring_formula_version", "start_rule_mismatch")
    _int(protocol["horizon_sessions"], "horizon_sessions", 1, 5)
    _instrument_basis(protocol)
    choice(protocol["currency"], {"CNY", "USD", "HKD"}, "currency")
    choice(protocol["price_return_type"], {"price_return", "total_return"}, "price_return_type")
    choice(protocol["adjustment_method"], {"unadjusted", "forward_adjusted", "backward_adjusted"},
           "adjustment_method")
    action = protocol["corporate_action_policy"]
    choice(action, {"exclude_unadjusted_split_or_dividend", "use_adjusted_series"}, "corporate_action_policy")
    if (protocol["adjustment_method"] == "unadjusted") != (action == "exclude_unadjusted_split_or_dividend"):
        fail("corporate_action_policy", "adjustment_method_mismatch")
    _int(protocol["positive_threshold_bps"], "positive_threshold_bps", 0, 10000)
    _int(protocol["negative_threshold_bps"], "negative_threshold_bps", -10000, 0)
    choice(protocol["missing_data_policy"], {"mark_unavailable_no_zero_fill"}, "missing_data_policy")
    choice(protocol["overlap_policy"], {"count_independent_event_family_once"}, "overlap_policy")


def _validate_digest_object(value, fields, digest_field, check_fields, label, *, allow_missing=False):
    has_digest = type(value) is dict and any(type(key) is str and key == digest_field for key in value)
    _object(value, fields - {digest_field} if allow_missing and not has_digest else fields, label)
    check_fields(value)
    digest = payload_sha256({key: item for key, item in value.items() if key != digest_field})
    if has_digest:
        _sha256(value[digest_field], digest_field)
        if value[digest_field] != digest:
            fail(digest_field, "payload_hash_mismatch")
    return digest


def validate_evaluation_protocol(protocol):
    """Validate the exact policy and its canonical content digest."""
    _validate_digest_object(
        protocol, _PROTOCOL_FIELDS, "protocol_sha256", _validate_protocol_fields, "protocol",
    )


def build_evaluation_protocol(spec):
    """Fill a missing digest or verify the supplied digest on a copy."""
    digest = _validate_digest_object(
        spec, _PROTOCOL_FIELDS, "protocol_sha256", _validate_protocol_fields, "protocol", allow_missing=True,
    )
    return {**spec, "protocol_sha256": digest}


def _sessions(value, minimum, maximum, *, zone=None, committed=None):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        fail("sessions", "invalid_session_count")
    previous_close = previous_date = None
    ids = set()
    for session in value:
        _object(session, _SESSION_FIELDS, "session")
        session_id = session["session_id"]
        identifier(session_id, "session_id")
        day = _session_date(session["session_date"])
        opens = utc_instant(session["opens_at"], "opens_at")
        closes = utc_instant(session["closes_at"], "closes_at")
        if (session_id in ids or opens >= closes
                or (previous_close is not None and (opens <= previous_close or day <= previous_date))):
            fail("sessions", "duplicate_or_overlapping_session")
        if committed is not None and opens <= committed:
            fail("opens_at", "session_not_after_commit")
        if zone is not None:
            try:
                local_dates = opens.astimezone(zone).date(), closes.astimezone(zone).date()
            except (ValueError, OverflowError):
                fail("session_date", "timezone_date_mismatch")
            if local_dates != (day, day):
                fail("session_date", "timezone_date_mismatch")
        ids.add(session_id)
        previous_close, previous_date = closes, day


def _validate_calendar_fields(calendar):
    choice(calendar["schema_version"], {SESSION_CALENDAR_SCHEMA}, "schema_version")
    identifier(calendar["calendar_snapshot_id"], "calendar_snapshot_id")
    choice(calendar["exchange"], {"SSE", "SZSE", "US", "GLOBAL"}, "exchange")
    _bool(calendar["is_synthetic"], "is_synthetic")
    _sessions(calendar["sessions"], 1, 500, zone=_timezone(calendar["timezone"]))


def validate_session_calendar(calendar):
    """Validate ordered, nonoverlapping sessions in the given IANA zone."""
    _validate_digest_object(
        calendar, _CALENDAR_FIELDS, "calendar_snapshot_sha256", _validate_calendar_fields, "calendar",
    )


def build_session_calendar(spec):
    """Freeze a calendar and verify any caller-supplied digest."""
    digest = _validate_digest_object(
        spec, _CALENDAR_FIELDS, "calendar_snapshot_sha256", _validate_calendar_fields,
        "calendar", allow_missing=True,
    )
    return {**spec, "sessions": [dict(session) for session in spec["sessions"]], "calendar_snapshot_sha256": digest}


def validate_frozen_prediction(prediction):
    """Require complete prediction content with exact references and abstention semantics."""
    _object(prediction, _PREDICTION_FIELDS, "prediction")
    choice(prediction["schema_version"], {FROZEN_PREDICTION_SCHEMA}, "schema_version")
    choice(prediction["rules_version"], {PREDICTION_FREEZE_RULES_VERSION}, "rules_version")
    for field in ("prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
                  "calendar_snapshot_id"):
        identifier(prediction[field], field)
    for field in ("cluster_version_id", "supersedes_prediction_id"):
        identifier(prediction[field], field, nullable=True)
    if prediction["supersedes_prediction_id"] == prediction["prediction_id"]:
        fail("supersedes_prediction_id", "self_reference")
    call_id = prediction["model_call_id"]
    if call_id is not None and (type(call_id) is not str or _CALL_ID.fullmatch(call_id) is None):
        fail("model_call_id", "invalid_call_id")
    created = utc_instant(prediction["created_at"], "created_at")
    if utc_instant(prediction["evidence_cutoff"], "evidence_cutoff") > created:
        fail("evidence_cutoff", "evidence_after_creation")
    for field in ("event_version_ids", "evidence_ids"):
        _id_list(prediction[field], field, 1)
    counter = prediction["counter_evidence"]
    _id_list(counter, "counter_evidence", 0)
    if not set(counter).issubset(prediction["evidence_ids"]):
        fail("counter_evidence", "evidence_reference_mismatch")
    _instrument_basis(prediction)
    choice(prediction["direction"], DIRECTIONS, "direction")
    choice(prediction["judgment_confidence"], CONFIDENCES, "judgment_confidence")
    _bounded_text(prediction["reasoning"], "reasoning", 2000)
    abstention = prediction["abstention_reason"]
    if (prediction["direction"] == "uncertain") != (abstention is not None):
        fail("abstention_reason", "direction_abstention_mismatch")
    if abstention is not None:
        _bounded_text(abstention, "abstention_reason", 500)
    for field in ("evaluation_protocol_sha256", "calendar_snapshot_sha256", "input_manifest_sha256"):
        _sha256(prediction[field], field)
    _bool(prediction["is_synthetic"], "is_synthetic")


def validate_prediction_bindings(prediction, protocol, calendar):
    """Validate three input objects and bind the prediction to both frozen inputs."""
    validate_frozen_prediction(prediction)
    validate_evaluation_protocol(protocol)
    validate_session_calendar(calendar)
    if (prediction["evaluation_protocol_id"] != protocol["protocol_id"]
            or prediction["evaluation_protocol_sha256"] != protocol["protocol_sha256"]
            or any(prediction[key] != protocol[key] for key in (
                "target_instrument_id", "benchmark_instrument_id", "direction_basis", "is_synthetic",
            ))
            or utc_instant(protocol["created_at"], "protocol.created_at")
            > utc_instant(prediction["created_at"], "prediction.created_at")):
        fail("protocol", "prediction_protocol_mismatch")
    if any(prediction[key] != calendar[key] for key in (
        "calendar_snapshot_id", "calendar_snapshot_sha256", "is_synthetic",
    )):
        fail("calendar", "prediction_calendar_mismatch")


def validate_prediction_commit_receipt(receipt):
    """Validate the immutable receipt shape."""
    _object(receipt, _RECEIPT_FIELDS, "receipt")
    choice(receipt["schema_version"], {PREDICTION_RECEIPT_SCHEMA}, "schema_version")
    identifier(receipt["prediction_id"], "prediction_id")
    _sha256(receipt["content_sha256"], "content_sha256")
    utc_instant(receipt["committed_at"], "committed_at")


def _bound_commit(prediction, receipt):
    validate_prediction_commit_receipt(receipt)
    if receipt["prediction_id"] != prediction["prediction_id"] or receipt["content_sha256"] != payload_sha256(prediction):
        fail("receipt", "prediction_receipt_mismatch")
    committed = utc_instant(receipt["committed_at"], "committed_at")
    if committed < utc_instant(prediction["created_at"], "created_at"):
        fail("committed_at", "commit_before_creation")
    return committed


def validate_evaluation_window_plan(plan):
    """Require a chronological window and a status derived from its size."""
    _object(plan, _PLAN_FIELDS, "window_plan")
    choice(plan["schema_version"], {EVALUATION_WINDOW_PLAN_SCHEMA}, "schema_version")
    for field in ("prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
                  "calendar_snapshot_id"):
        identifier(plan[field], field)
    for field in ("content_sha256", "evaluation_protocol_sha256", "calendar_snapshot_sha256"):
        _sha256(plan[field], field)
    committed = utc_instant(plan["committed_at"], "committed_at")
    choice(plan["start_rule"], START_RULES, "start_rule")
    horizon = plan["horizon_sessions"]
    _int(horizon, "horizon_sessions", 1, 5)
    choice(plan["status"], {"planned", "pending_insufficient_calendar"}, "status")
    choice(plan["scoring_bucket"], _BUCKETS.values(), "scoring_bucket")
    _int(plan["excluded_pre_commit_sessions_count"], "excluded_pre_commit_sessions_count")
    _bool(plan["is_synthetic"], "is_synthetic")
    _sessions(plan["sessions"], 0, horizon, committed=committed)
    if (len(plan["sessions"]) == horizon) != (plan["status"] == "planned"):
        fail("status", "window_size_status_mismatch")


def plan_evaluation_window(prediction, receipt, protocol, calendar):
    """Apply R04 to all supported protocols, excluding opens at or before commit."""
    validate_prediction_bindings(prediction, protocol, calendar)
    committed = _bound_commit(prediction, receipt)
    horizon = protocol["horizon_sessions"]
    eligible = [session for session in calendar["sessions"] if utc_instant(session["opens_at"], "opens_at") > committed]
    sessions = [dict(session) for session in eligible[:horizon]]
    plan = {
        "schema_version": EVALUATION_WINDOW_PLAN_SCHEMA,
        **{key: prediction[key] for key in (
            "prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
            "evaluation_protocol_sha256", "calendar_snapshot_id", "calendar_snapshot_sha256", "is_synthetic",
        )},
        "content_sha256": receipt["content_sha256"],
        "committed_at": receipt["committed_at"],
        "start_rule": protocol["start_rule"],
        "horizon_sessions": horizon,
        "status": "planned" if len(sessions) == horizon else "pending_insufficient_calendar",
        "scoring_bucket": _BUCKETS[prediction["direction"]],
        "excluded_pre_commit_sessions_count": len(calendar["sessions"]) - len(eligible),
        "sessions": sessions,
    }
    validate_evaluation_window_plan(plan)
    return plan


def validate_frozen_prediction_record(payload):
    """Validate the returned prediction, receipt, plan, and their bindings."""
    _object(payload, _RECORD_FIELDS, "prediction_record")
    choice(payload["schema_version"], {FROZEN_PREDICTION_RECORD_SCHEMA}, "schema_version")
    prediction, receipt, plan = (payload[key] for key in ("prediction", "receipt", "window_plan"))
    validate_frozen_prediction(prediction)
    _bound_commit(prediction, receipt)
    validate_evaluation_window_plan(plan)
    _sha256(payload["content_sha256"], "content_sha256")
    if (payload["content_sha256"] != receipt["content_sha256"]
            or any(plan[key] != receipt[key] for key in ("content_sha256", "committed_at"))
            or any(plan[key] != prediction[key] for key in (
                "prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
                "evaluation_protocol_sha256", "calendar_snapshot_id", "calendar_snapshot_sha256", "is_synthetic",
            ))
            or plan["scoring_bucket"] != _BUCKETS[prediction["direction"]]):
        fail("prediction_record", "record_binding_mismatch")


def validate_prediction_ledger_verification(payload):
    """Check the read-only verification receipt and its count invariants."""
    _object(payload, _VERIFICATION_FIELDS, "ledger_verification")
    choice(payload["schema_version"], {PREDICTION_LEDGER_VERIFICATION_SCHEMA}, "schema_version")
    choice(payload["status"], {"verified"}, "status")
    if payload["read_only"] is not True or payload["network_called"] is not False or payload["model_called"] is not False:
        fail("ledger_verification", "fixed_flags_required")
    _int(payload["db_schema_version"], "db_schema_version", 1, 1)
    for field in _VERIFICATION_COUNTS:
        _int(payload[field], field)
    count = payload["predictions_count"]
    sealed = payload["sealed_receipts_count"]
    families = payload["prediction_families_count"]
    events = payload["event_families_count"]
    _bool(payload["all_sealed"], "all_sealed")
    if (payload["synthetic_count"] + payload["real_count"] != count
            or families + payload["corrections_count"] != count
            or sealed > count or payload["all_sealed"] != (sealed == count)
            or (count == 0 and events != 0)
            or (count > 0 and (not families or not 1 <= events <= count))):
        fail("ledger_verification", "inconsistent_ledger_counts")
