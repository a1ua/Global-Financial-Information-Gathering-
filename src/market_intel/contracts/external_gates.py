"""Pure contracts for offline external-gate readiness and evidence."""

from datetime import date
import re

from . import SHA256, choice, fail, identifier, instant, record


DAILY_CAP_MICRO_UNITS = 10_000_000
DAILY_TOKEN_CAP = 100_000
ACCEPTANCE_GAPS = (
    "actual_session_open_arrival_semantics",
    "historical_revision_retention_terms",
    "live_license_scope_signoff",
)
_SAFETY_FLAGS = {"read_only": True, "network_called": False, "model_called": False}
_EVIDENCE_FLAGS = {
    **_SAFETY_FLAGS, "invoice_verified": False, "settlement_allowed": False, "switch_allowed": False,
}
_LEDGER_ID = re.compile(r"ledger_[0-9a-f]{32}")
_CALL_ID = re.compile(r"call_[0-9a-f]{32}")
_SYMBOLS = {"SSE": re.compile(r"[0-9]{6}\.SH"), "SZSE": re.compile(r"[0-9]{6}\.SZ")}
_LEDGER_BLOCKERS = {
    "uninitialized": "ledger_not_initialized",
    "unbound": "ledger_unbound_adoption_required",
    "unsupported_journal_mode": "ledger_unsupported_journal_mode",
    "binding_error": "ledger_binding_error",
    "symlink_forbidden": "ledger_symlink_forbidden",
}
_SAMPLE_BLOCKERS = {
    "not_evaluated": "sample_not_provided",
    "invalid": "sample_invalid",
    "incomplete": "sample_coverage_incomplete",
}
_CONSUMPTION_FIELDS = {"consumed_micro_units", "consumed_tokens"}
_CALL_COUNT_FIELDS = {"day_pending_calls", "day_failed_calls", "day_succeeded_calls"}
_BUDGET_COUNTS = _CONSUMPTION_FIELDS | _CALL_COUNT_FIELDS | {
    "daily_cap_micro_units", "daily_token_cap", "remaining_micro_units", "remaining_tokens",
}
_NLP_FIELDS = {
    "evaluated", "ready_for_controlled_smoke", "provider", "model", "isolated_backup_marker_present",
    "ledger_status", "ledger_id", "key_env_checked", "key_env_present", "key_format_valid", "budget",
    "blocking_reasons",
}
_MARKET_FIELDS = {
    "evaluated", "ready_for_sample_acceptance", "exchange", "symbol", "start_date", "end_date",
    "calendar_status", "calendar_snapshot_sha256", "sample_audit_status", "response_sha256",
    "blocking_reasons", "remaining_acceptance_gaps",
}
_NLP_EVIDENCE_FIELDS = {
    "ledger_id", "call_id", "call_status", "provider", "model", "budget_day_utc", "currency",
    "started_at", "finished_at", "input_tokens", "output_tokens", "reserved_cost_micro_units",
    "charged_cost_micro_units", "correlation_status", "response_id_sha256", "evidence_gaps",
    "receipt_comparison",
}
_MARKET_COUNT_FIELDS = {
    "expected_sessions_count", "observed_sessions_count", "missing_sessions_count",
    "duplicate_sessions_count", "unexpected_sessions_count",
}
_MARKET_EVIDENCE_FIELDS = _MARKET_COUNT_FIELDS | {
    "exchange", "symbol", "start_date", "end_date", "calendar_id", "calendar_snapshot_sha256",
    "response_sha256", "coverage_status", "scope_diagnostics", "revision_comparison",
}
_RECEIPT_LOCAL_FIELDS = ("response_id_sha256", "input_tokens", "output_tokens")
_RECEIPT_FIELDS = {
    *_RECEIPT_LOCAL_FIELDS, "provider", "model", "utc_day", "currency", "billed_micro_units",
}


def derive_nlp_blocking_reasons(nlp):
    """Build the complete, sorted blockers from a readiness observation."""
    if not nlp["evaluated"]:
        return []
    budget = nlp["budget"]
    status = nlp["ledger_status"]
    blockers = []
    if nlp["isolated_backup_marker_present"]:
        blockers.append("isolated_restore_not_live")
    if status in _LEDGER_BLOCKERS:
        blockers.append(_LEDGER_BLOCKERS[status])
    if status == "unbound" and nlp["ledger_id"] is None:
        blockers.append("ledger_schema3_required")
    if not nlp["key_env_checked"]:
        blockers.append("key_env_not_checked")
    elif not nlp["key_env_present"]:
        blockers.append("deepseek_key_missing")
    elif not nlp["key_format_valid"]:
        blockers.append("deepseek_key_format_invalid")
    if budget["remaining_micro_units"] == 0 or budget["remaining_tokens"] == 0:
        blockers.append("daily_budget_exhausted")
    if budget["day_pending_calls"] > 0:
        blockers.append("pending_calls_present")
    return sorted(blockers)


def derive_market_blocking_reasons(market):
    if not market["evaluated"]:
        return []
    blockers = [] if market["calendar_status"] == "valid" else ["calendar_invalid"]
    sample_blocker = _SAMPLE_BLOCKERS.get(market["sample_audit_status"])
    if sample_blocker:
        blockers.append(sample_blocker)
    return sorted(blockers)


def derive_preflight_reason_codes(report):
    reasons = ["read_only_preflight", "no_network_calls"]
    if report["nlp01_deepseek"]["evaluated"]:
        reasons.append("nlp01_evaluated")
    if report["mkt01_market"]["evaluated"]:
        reasons.append("mkt01_evaluated")
    reasons.append("preflight_ready" if report["overall_ready"] else "preflight_blocked")
    return reasons


def derive_evidence_reason_codes(report):
    reasons = ["read_only_evidence_assembly", "no_raw_secrets_or_paths"]
    nlp, market = report["nlp01_evidence"], report["mkt01_evidence"]
    if nlp is not None:
        reasons.append("nlp01_evidence_included")
        if nlp["receipt_comparison"] is not None:
            reasons.append("nlp01_receipt_compared")
    if market is not None:
        reasons.append("mkt01_evidence_included")
        if market["revision_comparison"] is not None:
            reasons.append("mkt01_revision_compared")
    return reasons


def _match(value, pattern, field, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or not pattern.fullmatch(value):
        fail(field, "invalid_format")


def _count(value, field, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not int or value < 0:
        fail(field, "nonnegative_integer_required")


def _calendar_date(value, field, *, nullable=False):
    if nullable and value is None:
        return None
    if type(value) is not str:
        fail(field, "invalid_date")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        fail(field, "invalid_date")
    if day.isoformat() != value:
        fail(field, "invalid_date")
    return day


def _flag(value, field):
    if type(value) is not bool:
        fail(field, "boolean_required")


def _fixed_flags(payload, flags):
    for field, expected in flags.items():
        if payload[field] is not expected:
            fail(field, "fixed_safety_flag_required")


def _enum_list(value, allowed, field, *, expected=None):
    if type(value) is not list:
        fail(field, "array_required")
    for item in value:
        choice(item, allowed, field)
    distinct = set(value)
    if len(distinct) != len(value) or (expected is not None and distinct != expected):
        fail(field, "invalid_enum_list")


def _exact_list(value, expected, field):
    if type(value) is not list or value != expected:
        fail(field, "derived_list_mismatch")


def _budget(budget, bound):
    record(budget, _BUDGET_COUNTS | {"currency"}, "budget")
    choice(budget["currency"], {"CNY"}, "budget.currency")
    for field in _BUDGET_COUNTS:
        _count(budget[field], "budget." + field)
    if (budget["daily_cap_micro_units"] != DAILY_CAP_MICRO_UNITS
            or budget["daily_token_cap"] != DAILY_TOKEN_CAP):
        fail("budget", "daily_cap_mismatch")
    if (budget["remaining_micro_units"] != max(0, DAILY_CAP_MICRO_UNITS - budget["consumed_micro_units"])
            or budget["remaining_tokens"] != max(0, DAILY_TOKEN_CAP - budget["consumed_tokens"])):
        fail("budget", "remaining_budget_mismatch")
    has_calls = any(budget[field] for field in _CALL_COUNT_FIELDS)
    if (has_calls and not bound) or (not has_calls and any(budget[field] for field in _CONSUMPTION_FIELDS)):
        fail("budget", "consumption_state_mismatch")


def _nlp_preflight(nlp):
    path = "nlp01_deepseek"
    record(nlp, _NLP_FIELDS, path)
    for field in ("evaluated", "ready_for_controlled_smoke", "isolated_backup_marker_present", "key_env_checked"):
        _flag(nlp[field], f"{path}.{field}")
    choice(nlp["provider"], {"deepseek"}, f"{path}.provider")
    choice(nlp["model"], {"deepseek-flash"}, f"{path}.model")
    status = nlp["ledger_status"]
    choice(status, _LEDGER_BLOCKERS.keys() | {"not_evaluated", "bound_ok"}, f"{path}.ledger_status")
    if nlp["evaluated"] == (status == "not_evaluated"):
        fail(f"{path}.ledger_status", "evaluation_state_mismatch")
    identity = nlp["ledger_id"]
    _match(identity, _LEDGER_ID, f"{path}.ledger_id", nullable=status != "bound_ok")
    if identity is not None and status not in {"bound_ok", "unbound"}:
        fail(f"{path}.ledger_id", "ledger_status_mismatch")
    checked, present, valid = nlp["key_env_checked"], nlp["key_env_present"], nlp["key_format_valid"]
    if not nlp["evaluated"] and (checked or nlp["isolated_backup_marker_present"]):
        fail(path, "evaluation_state_mismatch")
    if checked:
        _flag(present, f"{path}.key_env_present")
        _flag(valid, f"{path}.key_format_valid")
        if valid and not present:
            fail(f"{path}.key_format_valid", "key_observation_mismatch")
    elif present is not None or valid is not None:
        fail(path, "key_observation_mismatch")
    _budget(nlp["budget"], status == "bound_ok")
    blocking = derive_nlp_blocking_reasons(nlp)
    _exact_list(nlp["blocking_reasons"], blocking, f"{path}.blocking_reasons")
    if nlp["ready_for_controlled_smoke"] != (nlp["evaluated"] and not blocking):
        fail(f"{path}.ready_for_controlled_smoke", "readiness_mismatch")


def _market_scope(market, *, required):
    exchange = market["exchange"]
    if exchange is not None or required:
        choice(exchange, _SYMBOLS, "market.exchange")
    symbol = market["symbol"]
    if symbol is not None or required:
        if exchange is None:
            fail("market.symbol", "exchange_required")
        _match(symbol, _SYMBOLS[exchange], "market.symbol")
    start = _calendar_date(market["start_date"], "market.start_date", nullable=not required)
    end = _calendar_date(market["end_date"], "market.end_date", nullable=not required)
    if start is not None and end is not None and (start > end or start.year != end.year):
        fail("market", "invalid_date_scope")
    return start, end


def _market_preflight(market):
    path = "mkt01_market"
    record(market, _MARKET_FIELDS, path)
    _flag(market["evaluated"], f"{path}.evaluated")
    _flag(market["ready_for_sample_acceptance"], f"{path}.ready_for_sample_acceptance")
    calendar, sample = market["calendar_status"], market["sample_audit_status"]
    choice(calendar, {"not_evaluated", "valid", "invalid"}, f"{path}.calendar_status")
    choice(sample, _SAMPLE_BLOCKERS.keys() | {"complete"}, f"{path}.sample_audit_status")
    sample_read = sample != "not_evaluated"
    if market["evaluated"] != (calendar != "not_evaluated" or sample_read):
        fail(path, "evaluation_state_mismatch")
    if market["evaluated"]:
        choice(market["exchange"], _SYMBOLS, f"{path}.exchange")
        _market_scope(market, required=sample_read)
    elif any(market[field] is not None for field in ("exchange", "symbol", "start_date", "end_date")):
        fail(path, "evaluation_state_mismatch")
    for field, present in (("calendar_snapshot_sha256", calendar == "valid"),
                           ("response_sha256", sample_read)):
        value = market[field]
        _match(value, SHA256, f"{path}.{field}", nullable=not present)
        if not present and value is not None:
            fail(f"{path}.{field}", "observation_status_mismatch")
    if sample in {"complete", "incomplete"} and calendar != "valid":
        fail(f"{path}.sample_audit_status", "valid_calendar_required")
    expected_gaps = list(ACCEPTANCE_GAPS) if market["evaluated"] else []
    _exact_list(market["remaining_acceptance_gaps"], expected_gaps, f"{path}.remaining_acceptance_gaps")
    blockers = derive_market_blocking_reasons(market)
    _exact_list(market["blocking_reasons"], blockers, f"{path}.blocking_reasons")
    if market["ready_for_sample_acceptance"] != (market["evaluated"] and not blockers and sample == "complete"):
        fail(f"{path}.ready_for_sample_acceptance", "readiness_mismatch")


def validate_external_gate_preflight(payload):
    """Reject malformed, inconsistent readiness reports without I/O."""
    record(payload, _SAFETY_FLAGS.keys() | {
        "schema_version", "evaluated_at", "budget_day_utc", "workspace_sha256", "overall_ready",
        "nlp01_deepseek", "mkt01_market", "reason_codes",
    }, "external_gate_preflight")
    choice(payload["schema_version"], {"external-gate-preflight/0.1"}, "schema_version")
    _fixed_flags(payload, _SAFETY_FLAGS)
    stamp = payload["evaluated_at"]
    instant(stamp, "evaluated_at")
    _calendar_date(payload["budget_day_utc"], "budget_day_utc")
    if payload["budget_day_utc"] != stamp[:10]:
        fail("budget_day_utc", "evaluation_day_mismatch")
    _match(payload["workspace_sha256"], SHA256, "workspace_sha256")
    _flag(payload["overall_ready"], "overall_ready")
    nlp, market = payload["nlp01_deepseek"], payload["mkt01_market"]
    _nlp_preflight(nlp)
    _market_preflight(market)
    ready = [track[field] for track, field in (
        (nlp, "ready_for_controlled_smoke"), (market, "ready_for_sample_acceptance"),
    ) if track["evaluated"]]
    if not ready or payload["overall_ready"] != all(ready):
        fail("overall_ready", "track_readiness_mismatch")
    reasons = set(derive_preflight_reason_codes(payload))
    _enum_list(payload["reason_codes"], reasons, "reason_codes", expected=reasons)


def _receipt_comparison(receipt, nlp):
    path = "receipt_comparison"
    record(receipt, {
        "claim_sha256", "status", "missing_local_fields", "mismatched_fields", "amount_comparison",
    }, path)
    _match(receipt["claim_sha256"], SHA256, f"{path}.claim_sha256")
    choice(receipt["status"], {"unverified_comparison"}, f"{path}.status")
    choice(receipt["amount_comparison"], {"configured_estimate_only", "not_comparable_currency_mismatch"},
           f"{path}.amount_comparison")
    missing = {field for field in _RECEIPT_LOCAL_FIELDS if nlp[field] is None}
    _enum_list(receipt["missing_local_fields"], _RECEIPT_LOCAL_FIELDS, f"{path}.missing_local_fields",
               expected=missing)
    mismatched = receipt["mismatched_fields"]
    _enum_list(mismatched, _RECEIPT_FIELDS - missing, f"{path}.mismatched_fields")
    currency_mismatch = receipt["amount_comparison"] == "not_comparable_currency_mismatch"
    if currency_mismatch != ("currency" in mismatched) or (currency_mismatch and "billed_micro_units" in mismatched):
        fail(path, "amount_comparison_mismatch")


def _nlp_evidence(nlp):
    path = "nlp01_evidence"
    record(nlp, _NLP_EVIDENCE_FIELDS, path)
    _match(nlp["ledger_id"], _LEDGER_ID, f"{path}.ledger_id")
    _match(nlp["call_id"], _CALL_ID, f"{path}.call_id")
    identifier(nlp["provider"], f"{path}.provider")
    if (nlp["provider"], nlp["model"]) != ("mock", "mock-candidates/0.1"):
        identifier(nlp["model"], f"{path}.model")
    choice(nlp["currency"], {"CNY", "USD"}, f"{path}.currency")
    status = nlp["call_status"]
    choice(status, {"pending", "failed", "succeeded"}, f"{path}.call_status")
    _calendar_date(nlp["budget_day_utc"], f"{path}.budget_day_utc")
    start = instant(nlp["started_at"], f"{path}.started_at", nullable=True)
    finish = instant(nlp["finished_at"], f"{path}.finished_at", nullable=True)
    if ((start is not None and start.date().isoformat() != nlp["budget_day_utc"])
            or (start is not None and finish is not None and finish < start)
            or (status == "pending" and finish is not None)):
        fail(path, "call_time_mismatch")
    incoming, outgoing = nlp["input_tokens"], nlp["output_tokens"]
    reserved, charged = nlp["reserved_cost_micro_units"], nlp["charged_cost_micro_units"]
    for field in ("input_tokens", "output_tokens", "reserved_cost_micro_units", "charged_cost_micro_units"):
        _count(nlp[field], f"{path}.{field}", nullable=True)
    if (incoming is None) != (outgoing is None) or (status != "succeeded" and incoming is not None):
        fail(path, "usage_state_mismatch")
    if reserved is not None and charged is not None:
        if charged > reserved or (incoming is None and charged != reserved):
            fail(path, "call_cost_mismatch")
    correlation = nlp["correlation_status"]
    choice(correlation, {"absent", "recorded", "id_unavailable", "failure_recorded"}, f"{path}.correlation_status")
    response_hash = nlp["response_id_sha256"]
    hash_required = correlation in {"recorded", "failure_recorded"}
    _match(response_hash, SHA256, f"{path}.response_id_sha256", nullable=not hash_required)
    if ((not hash_required and response_hash is not None)
            or (correlation in {"recorded", "id_unavailable"} and (status != "succeeded" or incoming is None))
            or (correlation == "failure_recorded" and status != "failed")):
        fail(path, "correlation_state_mismatch")
    gaps = ["supplier_receipt_missing"]
    if response_hash is None:
        gaps.append("response_hash_missing")
    if incoming is None:
        gaps.append("usage_missing")
    _exact_list(nlp["evidence_gaps"], sorted(gaps), f"{path}.evidence_gaps")
    if nlp["receipt_comparison"] is not None:
        _receipt_comparison(nlp["receipt_comparison"], nlp)


def _date_list(value, field):
    if type(value) is not list:
        fail(field, "array_required")
    days = [_calendar_date(day, field) for day in value]
    if any(left >= right for left, right in zip(days, days[1:])):
        fail(field, "invalid_order_or_duplicate")
    return days


def _market_evidence(market):
    path = "mkt01_evidence"
    record(market, _MARKET_EVIDENCE_FIELDS, path)
    start, end = _market_scope(market, required=True)
    identifier(market["calendar_id"], f"{path}.calendar_id")
    _match(market["calendar_snapshot_sha256"], SHA256, f"{path}.calendar_snapshot_sha256")
    _match(market["response_sha256"], SHA256, f"{path}.response_sha256")
    coverage = market["coverage_status"]
    choice(coverage, {"complete", "incomplete"}, f"{path}.coverage_status")
    for field in _MARKET_COUNT_FIELDS:
        _count(market[field], f"{path}.{field}")
    expected, observed, missing, duplicate, unexpected = (
        market[f"{field}_sessions_count"] for field in ("expected", "observed", "missing", "duplicate", "unexpected")
    )
    unique = expected - missing + unexpected
    if (not 1 <= expected <= (end - start).days + 1 or missing > expected
            or duplicate > unique or observed < unique + duplicate or (not duplicate and observed != unique)):
        fail(path, "coverage_counts_mismatch")
    if (coverage == "complete") != (missing == duplicate == unexpected == 0):
        fail(f"{path}.coverage_status", "coverage_status_mismatch")
    diagnostics = market["scope_diagnostics"]
    record(diagnostics, {"outside_requested_range", "inside_range_not_scheduled"}, "scope_diagnostics")
    outside = _date_list(diagnostics["outside_requested_range"], "scope_diagnostics.outside_requested_range")
    inside = _date_list(diagnostics["inside_range_not_scheduled"], "scope_diagnostics.inside_range_not_scheduled")
    if (len(outside) + len(inside) != unexpected or expected + len(inside) > (end - start).days + 1
            or any(start <= day <= end for day in outside)
            or any(not start <= day <= end for day in inside)):
        fail("scope_diagnostics", "coverage_scope_mismatch")
    if market["revision_comparison"] is not None:
        _revision_comparison(market, start, end, expected)


def _revision_comparison(market, start, end, expected):
    path = "revision_comparison"
    revision = market[path]
    record(revision, {"after_response_sha256", "status", "changed_sessions_count", "changed_dates"}, path)
    _match(revision["after_response_sha256"], SHA256, f"{path}.after_response_sha256")
    status = revision["status"]
    choice(status, {"unchanged", "changed", "coverage_incomplete"}, f"{path}.status")
    changed = revision["changed_sessions_count"]
    _count(changed, f"{path}.changed_sessions_count")
    days = _date_list(revision["changed_dates"], f"{path}.changed_dates")
    if (len(days) != changed or changed > expected or any(not start <= day <= end for day in days)
            or (status == "changed") != (changed > 0)):
        fail(path, "revision_counts_mismatch")
    if market["coverage_status"] == "incomplete" and status != "coverage_incomplete":
        fail(f"{path}.status", "complete_coverage_required")
    if (market["coverage_status"] == "complete"
            and revision["after_response_sha256"] == market["response_sha256"] and status != "unchanged"):
        fail(f"{path}.status", "identical_samples_mismatch")


def validate_external_gate_evidence(payload):
    """Reject malformed, unsafe or inconsistent evidence packages without I/O."""
    record(payload, _EVIDENCE_FLAGS.keys() | {
        "schema_version", "assembled_at", "workspace_sha256", "nlp01_evidence", "mkt01_evidence",
        "reason_codes",
    }, "external_gate_evidence")
    choice(payload["schema_version"], {"external-gate-evidence/0.1"}, "schema_version")
    _fixed_flags(payload, _EVIDENCE_FLAGS)
    instant(payload["assembled_at"], "assembled_at")
    nlp, market = payload["nlp01_evidence"], payload["mkt01_evidence"]
    if nlp is None and market is None:
        fail("external_gate_evidence", "evidence_track_required")
    _match(payload["workspace_sha256"], SHA256, "workspace_sha256", nullable=nlp is None)
    if nlp is not None:
        _nlp_evidence(nlp)
    if market is not None:
        _market_evidence(market)
    reasons = set(derive_evidence_reason_codes(payload))
    _enum_list(payload["reason_codes"], reasons, "reason_codes", expected=reasons)
