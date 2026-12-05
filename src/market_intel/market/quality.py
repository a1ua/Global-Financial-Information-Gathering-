"""Deterministic observation quality gates and point-in-time snapshot assembly."""

from collections import Counter
from fractions import Fraction
from hashlib import sha256
import re

from ..adapters.market.tushare_sample import parse_index_daily_sample
from ..contracts.candidate_snapshot import payload_sha256
from ..review.maturity import (
    CORPORATE_ACTION_FLAGS,
    REVIEW_MARKET_SNAPSHOT_SCHEMA,
    SESSION_ISSUE_CODES,
    build_review_market_snapshot,
)
from .calendar import (
    MARKET_SYNC_RULES_VERSION,
    _date,
    _digest,
    _identifier,
    _instant,
    _record,
    validate_market_calendar_version,
)


MARKET_SYNC_BATCH_SCHEMA = "market-sync-batch/0.1"
MARKET_QUALITY_REPORT_SCHEMA = "market-quality-report/0.1"
MARKET_SNAPSHOT_REQUEST_SCHEMA = "market-snapshot-request/0.1"
OBSERVATION_STATUSES = frozenset({"ok", "provider_delayed", "permanently_missing", "suspended"})
HARD_QUALITY_ERRORS = frozenset({
    "non_trading_session", "premature_availability", "missing_required_price",
    "unexpected_price_on_absent_status", "invalid_price_format", "non_positive_price",
    "ohlc_range_violation",
})
QUALITY_WARNING_CODES = frozenset({"adjusted_corporate_action", "price_jump_warning"})

_SCOPE_FIELDS = (
    "instrument_id", "is_synthetic", "provider_id", "instrument_master_version", "calendar_snapshot_id",
    "calendar_snapshot_sha256", "currency", "price_return_type", "adjustment_method",
)
_SCOPE_IDS = ("instrument_id", "provider_id", "instrument_master_version", "calendar_snapshot_id")
_SCOPE_OPTIONS = {
    "currency": {"CNY", "USD", "HKD"},
    "price_return_type": {"price_return", "total_return"},
    "adjustment_method": {"unadjusted", "forward_adjusted", "backward_adjusted"},
}
_BATCH_FIELDS = set(_SCOPE_FIELDS) | {
    "schema_version", "sync_batch_id", "synced_at", "source_response_sha256", "observations",
}
_REQUEST_FIELDS = set(_SCOPE_FIELDS) - {"calendar_snapshot_sha256"} | {
    "schema_version", "market_snapshot_id", "as_of", "requested_session_ids",
}
_PRICES = ("open", "high", "low", "close")
_OBSERVATION_FIELDS = {
    "observation_id", "supersedes_observation_id", "session_id", "session_date",
    "provider_available_at", "status", "corporate_action_flag", *_PRICES,
}
_REPORT_BINDING = ("sync_batch_id", "instrument_id", "calendar_snapshot_id", "calendar_snapshot_sha256", "synced_at")
_OUTCOMES = ("clean", "flagged", "quarantined")
_REPORT_FIELDS = set(_REPORT_BINDING) | {
    "schema_version", "rules_version", "max_daily_move_bps", "overall_status", "commit_eligible",
    "observations_count", "observation_results", "report_sha256",
    *(f"{outcome}_count" for outcome in _OUTCOMES),
}
_RESULT_FIELDS = {
    "observation_id", "session_id", "session_date", "outcome", "hard_errors", "session_issue_codes", "warnings",
    "daily_move_bps",
}
_RESULT_ORDER = ("session_date", "session_id", "observation_id")
_DECIMAL_PRICE = re.compile(r"-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_QUALITY_INVALID = "market_quality_audit_invalid"
_SNAPSHOT_INVALID = "market_snapshot_export_invalid"
_BINDING_MISMATCH = "market_calendar_binding_mismatch"


def _choice(value, allowed):
    if type(value) is not str or value not in allowed:
        raise ValueError


def _integer(value, minimum, maximum=None):
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError


def _validate_move_limit(value):
    if value is not None:
        _integer(value, 1, 100000)


def _validate_scope(value):
    for field in _SCOPE_IDS:
        _identifier(value[field])
    if type(value["is_synthetic"]) is not bool:
        raise ValueError
    for field, allowed in _SCOPE_OPTIONS.items():
        _choice(value[field], allowed)


def _scope_key(value):
    return payload_sha256({field: value[field] for field in _SCOPE_FIELDS})


def _validate_observation(obs):
    _record(obs, _OBSERVATION_FIELDS)
    for field in ("observation_id", "session_id"):
        _identifier(obs[field])
    predecessor = obs["supersedes_observation_id"]
    _identifier(predecessor, nullable=True)
    if predecessor == obs["observation_id"]:
        raise ValueError
    _date(obs["session_date"])
    _instant(obs["provider_available_at"])
    _choice(obs["status"], OBSERVATION_STATUSES)
    _choice(obs["corporate_action_flag"], CORPORATE_ACTION_FLAGS)
    for field in _PRICES:
        price = obs[field]
        if price is not None:
            if type(price) is not str or len(price) > 32 or _CONTROL.search(price):
                raise ValueError
            price.encode("utf-8")


def validate_market_sync_batch_envelope(batch):
    """Validate batch structure while leaving data-quality faults for the audit."""
    try:
        _record(batch, _BATCH_FIELDS)
        _choice(batch["schema_version"], {MARKET_SYNC_BATCH_SCHEMA})
        _validate_scope(batch)
        _identifier(batch["sync_batch_id"])
        _instant(batch["synced_at"])
        _digest(batch["calendar_snapshot_sha256"])
        _digest(batch["source_response_sha256"])
        observations = batch["observations"]
        if type(observations) is not list or not 1 <= len(observations) <= 500:
            raise ValueError

        observation_ids, session_ids, predecessors = set(), set(), set()
        for obs in observations:
            _validate_observation(obs)
            observation_ids.add(obs["observation_id"])
            session_ids.add(obs["session_id"])
            predecessors.add(obs["supersedes_observation_id"])
        if (len(observation_ids) != len(observations) or len(session_ids) != len(observations)
                or predecessors & observation_ids):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_QUALITY_INVALID) from None


def validate_market_snapshot_request(request):
    """Validate snapshot scope, as-of time and explicit requested session IDs."""
    try:
        _record(request, _REQUEST_FIELDS)
        _choice(request["schema_version"], {MARKET_SNAPSHOT_REQUEST_SCHEMA})
        _validate_scope(request)
        _identifier(request["market_snapshot_id"])
        _instant(request["as_of"])
        sessions = request["requested_session_ids"]
        if type(sessions) is not list or not 1 <= len(sessions) <= 500:
            raise ValueError
        for sid in sessions:
            _identifier(sid)
        if len(set(sessions)) != len(sessions):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_SNAPSHOT_INVALID) from None


def _codes(value, allowed):
    if type(value) is not list:
        raise ValueError
    for code in value:
        _choice(code, allowed)
    if value != sorted(set(value)):
        raise ValueError


def _outcome(errors, issues, warnings):
    if errors:
        return "quarantined"
    return "flagged" if issues or warnings else "clean"


def _overall_status(counts):
    if counts["quarantined"]:
        return "rejected"
    return "flagged" if counts["flagged"] else "clean"


def _validate_result(result, move_limit):
    _record(result, _RESULT_FIELDS)
    _identifier(result["observation_id"])
    _identifier(result["session_id"])
    _date(result["session_date"])
    errors, issues, warnings = (result[field] for field in ("hard_errors", "session_issue_codes", "warnings"))
    _codes(errors, HARD_QUALITY_ERRORS)
    _codes(issues, SESSION_ISSUE_CODES)
    _codes(warnings, QUALITY_WARNING_CODES)
    move = result["daily_move_bps"]
    if move is not None:
        _integer(move, 0)
    _choice(result["outcome"], {_outcome(errors, issues, warnings)})
    if errors and (issues or warnings or move is not None):
        raise ValueError
    if "price_jump_warning" in warnings and (move_limit is None or move is None or move < move_limit):
        raise ValueError


def validate_market_quality_report(report):
    """Verify quality-result ordering, bidirectional counts and canonical hash."""
    try:
        _record(report, _REPORT_FIELDS)
        _choice(report["schema_version"], {MARKET_QUALITY_REPORT_SCHEMA})
        _choice(report["rules_version"], {MARKET_SYNC_RULES_VERSION})
        for field in ("sync_batch_id", "instrument_id", "calendar_snapshot_id"):
            _identifier(report[field])
        _instant(report["synced_at"])
        _digest(report["calendar_snapshot_sha256"])
        _digest(report["report_sha256"])
        move_limit = report["max_daily_move_bps"]
        _validate_move_limit(move_limit)
        observations_count = report["observations_count"]
        _integer(observations_count, 1, 500)
        results = report["observation_results"]
        if type(results) is not list or len(results) != observations_count:
            raise ValueError

        counts, observation_ids, session_ids = Counter(), set(), set()
        previous = None
        for result in results:
            _validate_result(result, move_limit)
            key = tuple(result[field] for field in _RESULT_ORDER)
            if previous is not None and key <= previous:
                raise ValueError
            previous = key
            observation_ids.add(result["observation_id"])
            session_ids.add(result["session_id"])
            counts[result["outcome"]] += 1
        if len(observation_ids) != observations_count or len(session_ids) != observations_count:
            raise ValueError
        for outcome in _OUTCOMES:
            count = report[f"{outcome}_count"]
            _integer(count, 0)
            if count != counts[outcome]:
                raise ValueError
        _choice(report["overall_status"], {_overall_status(counts)})
        if report["commit_eligible"] is not (counts["quarantined"] == 0):
            raise ValueError
        if report["report_sha256"] != payload_sha256({k: v for k, v in report.items() if k != "report_sha256"}):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_QUALITY_INVALID) from None


def _price_faults(obs, errors):
    prices = {field: obs[field] for field in _PRICES if obs[field] is not None}
    if any(field not in prices for field in ("high", "low", "close")):
        errors.add("missing_required_price")
    exact = {}
    for field, value in prices.items():
        if _DECIMAL_PRICE.fullmatch(value):
            exact[field] = Fraction(value)
        else:
            errors.add("invalid_price_format")
    if any(price <= 0 for price in exact.values()):
        errors.add("non_positive_price")
    if not errors.intersection({"missing_required_price", "invalid_price_format", "non_positive_price"}):
        low, high = exact["low"], exact["high"]
        if not low <= exact["close"] <= high or ("open" in exact and not low <= exact["open"] <= high):
            errors.add("ohlc_range_violation")
    return exact


def _observation_faults(obs, calendar_session, synced_at):
    errors = set()
    if calendar_session is None or calendar_session["session_date"] != obs["session_date"]:
        errors.add("non_trading_session")
    available = _instant(obs["provider_available_at"])
    if available > synced_at:
        errors.add("premature_availability")
    if calendar_session is not None:
        boundary = "closes_at" if obs["status"] == "ok" else "opens_at"
        if available < _instant(calendar_session[boundary]):
            errors.add("premature_availability")
    if obs["status"] == "ok":
        exact = _price_faults(obs, errors)
    else:
        exact = {}
        if any(obs[field] is not None for field in _PRICES) or obs["corporate_action_flag"] != "none":
            errors.add("unexpected_price_on_absent_status")
    return errors, exact


def _session_issues(obs, adjustment_method):
    if obs["status"] != "ok":
        return [obs["status"]]
    issues = []
    if obs["open"] is None:
        issues.append("missing_open")
    if adjustment_method == "unadjusted" and obs["corporate_action_flag"] != "none":
        issues.append("unadjusted_corporate_action")
    return issues


def _prior_closes(value):
    if value is None:
        return {}
    if type(value) is not dict:
        raise ValueError
    result = {}
    for session_id, price in value.items():
        _identifier(session_id)
        if type(price) is str and _DECIMAL_PRICE.fullmatch(price):
            price = Fraction(price)
        if type(price) is not Fraction or price <= 0:
            raise ValueError
        result[session_id] = price
    return result


def _calendar_binding_matches(calendar, value):
    return (value["calendar_snapshot_id"] == calendar["calendar_snapshot_id"]
            and value["is_synthetic"] is calendar["is_synthetic"])


def _audit_rows(calendar, batch, limit, prior):
    calendar_sessions = {s["session_id"]: s for s in calendar["sessions"]}
    synced_at = _instant(batch["synced_at"])
    adjustment = batch["adjustment_method"]
    previous_close = None
    for obs in sorted(batch["observations"], key=lambda row: tuple(row[key] for key in _RESULT_ORDER)):
        sid = obs["session_id"]
        errors, exact = _observation_faults(obs, calendar_sessions.get(sid), synced_at)
        issues, warnings, move = [], [], None
        if not errors:
            issues = _session_issues(obs, adjustment)
            if obs["status"] == "ok":
                if adjustment != "unadjusted" and obs["corporate_action_flag"] != "none":
                    warnings.append("adjusted_corporate_action")
                close = exact["close"]
                prior_close = prior.get(sid, previous_close)
                if prior_close is not None:
                    magnitude = abs(close - prior_close) / prior_close
                    move = round(magnitude * 10000)
                    if limit is not None and magnitude >= Fraction(limit, 10000):
                        warnings.append("price_jump_warning")
                previous_close = close
        yield {
            **{field: obs[field] for field in _RESULT_ORDER},
            "outcome": _outcome(errors, issues, warnings), "hard_errors": sorted(errors),
            "session_issue_codes": issues, "warnings": warnings, "daily_move_bps": move,
        }


def audit_market_sync_batch(calendar_version, batch, *, max_daily_move_bps=5000, prior_close_by_session=None):
    """Return deterministic hard-error, issue and exact price-move diagnostics."""
    try:
        validate_market_calendar_version(calendar_version)
        validate_market_sync_batch_envelope(batch)
        _validate_move_limit(max_daily_move_bps)
        prior = _prior_closes(prior_close_by_session)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_QUALITY_INVALID) from None
    if (not _calendar_binding_matches(calendar_version, batch)
            or batch["calendar_snapshot_sha256"] != calendar_version["evaluation_calendar_sha256"]):
        raise ValueError(_BINDING_MISMATCH)

    results = list(_audit_rows(calendar_version, batch, max_daily_move_bps, prior))
    counts = Counter(row["outcome"] for row in results)
    report = {
        "schema_version": MARKET_QUALITY_REPORT_SCHEMA,
        "rules_version": MARKET_SYNC_RULES_VERSION,
        **{field: batch[field] for field in _REPORT_BINDING},
        "max_daily_move_bps": max_daily_move_bps,
        "overall_status": _overall_status(counts),
        "commit_eligible": not counts["quarantined"],
        "observations_count": len(results),
        **{f"{outcome}_count": counts[outcome] for outcome in _OUTCOMES},
        "observation_results": results,
    }
    report["report_sha256"] = payload_sha256(report)
    return report


def build_sync_batch_from_tushare_sample(
    raw_bytes, calendar_version, *, expected_symbol, sync_batch_id, instrument_id, provider_id,
    instrument_master_version, currency, price_return_type, adjustment_method, synced_at,
    provider_available_at, observation_id_prefix, is_synthetic=None,
):
    """Transform the standard offline sample while preserving vendor decimal strings."""
    try:
        validate_market_calendar_version(calendar_version)
        _identifier(observation_id_prefix)
        if is_synthetic is None:
            is_synthetic = calendar_version["is_synthetic"]
        if type(is_synthetic) is not bool:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_QUALITY_INVALID) from None
    if is_synthetic is not calendar_version["is_synthetic"]:
        raise ValueError(_BINDING_MISMATCH)

    try:
        bars = parse_index_daily_sample(raw_bytes, expected_symbol=expected_symbol)
        sessions = {s["session_date"]: s["session_id"] for s in calendar_version["sessions"]}
        exchange = calendar_version["exchange"].lower()
        observations = []
        for bar in sorted(bars, key=lambda row: row["session_date"]):
            day = bar["session_date"]
            observations.append({
                **bar, "observation_id": f"{observation_id_prefix}_{day}", "supersedes_observation_id": None,
                "session_id": sessions.get(day, f"{exchange}_{day}"),
                "provider_available_at": provider_available_at, "status": "ok", "corporate_action_flag": "none",
            })
        batch = {
            "schema_version": MARKET_SYNC_BATCH_SCHEMA,
            "sync_batch_id": sync_batch_id,
            "instrument_id": instrument_id,
            "is_synthetic": is_synthetic,
            "provider_id": provider_id,
            "instrument_master_version": instrument_master_version,
            "calendar_snapshot_id": calendar_version["calendar_snapshot_id"],
            "calendar_snapshot_sha256": calendar_version["evaluation_calendar_sha256"],
            "currency": currency,
            "price_return_type": price_return_type,
            "adjustment_method": adjustment_method,
            "synced_at": synced_at,
            "source_response_sha256": sha256(raw_bytes).hexdigest(),
            "observations": observations,
        }
        validate_market_sync_batch_envelope(batch)
        return batch
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_QUALITY_INVALID) from None


def _assemble_snapshot_rows(calendar, request, observations):
    if type(observations) is not dict or any(type(key) is not str for key in observations):
        raise ValueError
    requested = request["requested_session_ids"]
    indexed = {s["session_id"]: (i, s) for i, s in enumerate(calendar["sessions"])}
    if not set(requested) <= indexed.keys() or not observations.keys() <= set(requested):
        raise ValueError
    indices = [indexed[sid][0] for sid in requested]
    if indices != sorted(indices):
        raise ValueError

    cutoff = _instant(request["as_of"])
    adjustment = request["adjustment_method"]
    bars, issues = [], []
    for sid in requested:
        if sid not in observations:
            issues.append({"session_id": sid, "issue_code": "provider_delayed"})
            continue
        row = observations[sid]
        _record(row, _OBSERVATION_FIELDS | {"synced_at"})
        obs = {field: row[field] for field in _OBSERVATION_FIELDS}
        _validate_observation(obs)
        synced_at = _instant(row["synced_at"])
        errors, _ = _observation_faults(obs, indexed[sid][1], synced_at)
        if obs["session_id"] != sid or synced_at > cutoff or errors:
            raise ValueError
        if obs["status"] == "ok":
            bars.append({
                **{field: obs[field] for field in ("session_id", "session_date", *_PRICES, "corporate_action_flag")},
                "bar_version_id": obs["observation_id"], "available_at": row["synced_at"],
            })
        issues.extend({"session_id": sid, "issue_code": code} for code in _session_issues(obs, adjustment))
    return bars, issues


def assemble_review_market_snapshot(calendar_version, request, observations_by_session):
    """Build a frozen review snapshot from visible, validated observations keyed by session."""
    try:
        validate_market_calendar_version(calendar_version)
        validate_market_snapshot_request(request)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_SNAPSHOT_INVALID) from None
    if not _calendar_binding_matches(calendar_version, request):
        raise ValueError(_BINDING_MISMATCH)

    try:
        bars, issues = _assemble_snapshot_rows(calendar_version, request, observations_by_session)
        return build_review_market_snapshot({
            "schema_version": REVIEW_MARKET_SNAPSHOT_SCHEMA,
            **{field: request[field] for field in (*_SCOPE_IDS, *_SCOPE_OPTIONS, "market_snapshot_id", "is_synthetic")},
            "calendar_snapshot_sha256": calendar_version["evaluation_calendar_sha256"],
            "available_at": request["as_of"],
            "requested_session_ids": request["requested_session_ids"],
            "bars": bars,
            "session_issues": issues,
        })
    except (ValueError, TypeError, OverflowError):
        raise ValueError(_SNAPSHOT_INVALID) from None
