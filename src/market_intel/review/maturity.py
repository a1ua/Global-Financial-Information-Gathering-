"""Frozen market snapshots and receipt-anchored maturity classification."""

from collections import Counter, defaultdict
from contextlib import closing
from fractions import Fraction
import re
import sqlite3

from ..contracts import choice, fail, identifier
from ..contracts.candidate_snapshot import payload_sha256
from ..pipeline.process.evidence import _safe_path
from . import predictions
from .protocol import (
    DIRECTION_BASES, SCORING_FORMULAS, _bool, _int, _object, _session_date, _sha256,
    plan_evaluation_window, utc_instant, validate_evaluation_protocol, validate_session_calendar,
)


REVIEW_MARKET_SNAPSHOT_SCHEMA = "review-market-snapshot/0.1"
MATURITY_QUEUE_ENTRY_SCHEMA = "maturity-queue-entry/0.1"
MATURITY_QUEUE_SCHEMA = "maturity-queue/0.1"
OPEN_CLOSE_FORMULA = "ar-car-open-close/0.1"
CLOSE_CLOSE_FORMULA = "ar-car-close-close/0.1"
SESSION_ISSUE_CODES = frozenset({
    "provider_delayed", "permanently_missing", "suspended", "missing_open", "unadjusted_corporate_action",
})
CORPORATE_ACTION_FLAGS = frozenset({"none", "split", "dividend", "split_and_dividend"})
MATURITY_STATES = frozenset({"pending", "eligible", "unavailable", "excluded"})
_CALENDAR_REASONS = frozenset({"window_calendar_incomplete", "close_exit_calendar_incomplete"})
_SNAPSHOT_MISSING_CODES = frozenset({"target_snapshot_missing", "benchmark_snapshot_missing"})
_WINDOW_REASONS = _CALENDAR_REASONS | {"window_not_closed"}
PENDING_REASON_CODES = _WINDOW_REASONS | _SNAPSHOT_MISSING_CODES | {
    "target_provider_delayed", "benchmark_provider_delayed",
}
UNAVAILABLE_REASON_CODES = frozenset({
    "target_permanently_missing", "benchmark_permanently_missing", "target_missing_open", "benchmark_missing_open",
})
EXCLUDED_REASON_CODES = frozenset({
    "target_suspended", "benchmark_suspended", "target_unadjusted_corporate_action",
    "benchmark_unadjusted_corporate_action",
})
ALL_MATURITY_REASON_CODES = PENDING_REASON_CODES | UNAVAILABLE_REASON_CODES | EXCLUDED_REASON_CODES

_SNAPSHOT_FIELDS = set("""schema_version market_snapshot_id instrument_id is_synthetic available_at
provider_id instrument_master_version calendar_snapshot_id calendar_snapshot_sha256 currency price_return_type
adjustment_method requested_session_ids bars session_issues manifest_sha256""".split())
_BAR_FIELDS = set("""bar_version_id session_id session_date available_at open high low close
corporate_action_flag bar_sha256""".split())
_ENTRY_FIELDS = set("""schema_version prediction_id prediction_family_id event_family_id content_sha256
committed_at evaluation_protocol_id evaluation_protocol_sha256 calendar_snapshot_id calendar_snapshot_sha256
scoring_formula_version direction_basis scoring_bucket horizon_sessions start_session_id end_session_id
window_closes_at required_session_ids state reason_codes superseded_by_prediction_id is_synthetic""".split())
_ENTRY_IDS = ("prediction_id", "prediction_family_id", "event_family_id", "evaluation_protocol_id",
              "calendar_snapshot_id")
_ENTRY_HASHES = ("content_sha256", "evaluation_protocol_sha256", "calendar_snapshot_sha256")
_QUEUE_FIELDS = {
    "schema_version", "as_of", "read_only", "network_called", "model_called", "market_data_checked",
    "total_entries", "post_as_of_predictions_excluded_count", "unsealed_predictions_excluded_count", "entries",
} | {f"{state}_count" for state in MATURITY_STATES}
_MARKET_SCOPE_FIELDS = ("currency", "price_return_type", "adjustment_method", "is_synthetic")
_ABSENT_BAR_REASONS = {"provider_delayed", "permanently_missing", "suspended"}
_PRICE = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?")


def _ordered_ids(items, label, minimum, maximum):
    if type(items) is not list or not minimum <= len(items) <= maximum:
        fail(label, "invalid_list_length")
    for item in items:
        identifier(item, label)
    if len(set(items)) != len(items):
        fail(label, "unique_ids_required")


def _price(value, field):
    if type(value) is not str or not _PRICE.fullmatch(value):
        fail(field, "positive_price_required")
    exact = Fraction(value)
    if exact <= 0:
        fail(field, "positive_price_required")
    return exact


def _digest_shape(value, fields, digest_field, label, fill):
    if fill and type(value) is dict and digest_field not in value:
        fields = fields - {digest_field}
    _object(value, fields, label)


def _checked_digest(value, field):
    digest = payload_sha256({key: item for key, item in value.items() if key != field})
    if field in value:
        _sha256(value[field], field)
        if value[field] != digest:
            fail(field, "payload_hash_mismatch")
    return digest


def _check_bar(bar, cutoff, fill):
    _digest_shape(bar, _BAR_FIELDS, "bar_sha256", "bar", fill)
    identifier(bar["bar_version_id"], "bar_version_id")
    identifier(bar["session_id"], "session_id")
    day = _session_date(bar["session_date"])
    if utc_instant(bar["available_at"], "bar.available_at") > cutoff:
        fail("bar.available_at", "bar_after_snapshot")
    low = _price(bar["low"], "low")
    high = _price(bar["high"], "high")
    close = _price(bar["close"], "close")
    if not low <= close <= high or (bar["open"] is not None and not low <= _price(bar["open"], "open") <= high):
        fail("bar", "price_outside_range")
    choice(bar["corporate_action_flag"], CORPORATE_ACTION_FLAGS, "corporate_action_flag")
    return day, _checked_digest(bar, "bar_sha256")


def _snapshot(spec, *, fill):
    _digest_shape(spec, _SNAPSHOT_FIELDS, "manifest_sha256", "market_snapshot", fill)
    choice(spec["schema_version"], {REVIEW_MARKET_SNAPSHOT_SCHEMA}, "schema_version")
    for field in ("market_snapshot_id", "instrument_id", "provider_id", "instrument_master_version",
                  "calendar_snapshot_id"):
        identifier(spec[field], field)
    _bool(spec["is_synthetic"], "is_synthetic")
    cutoff = utc_instant(spec["available_at"], "snapshot.available_at")
    _sha256(spec["calendar_snapshot_sha256"], "calendar_snapshot_sha256")
    choice(spec["currency"], {"CNY", "USD", "HKD"}, "currency")
    choice(spec["price_return_type"], {"price_return", "total_return"}, "price_return_type")
    choice(spec["adjustment_method"], {"unadjusted", "forward_adjusted", "backward_adjusted"}, "adjustment_method")
    requested = spec["requested_session_ids"]
    _ordered_ids(requested, "requested_session_ids", 1, 500)
    indices = {session_id: index for index, session_id in enumerate(requested)}

    bars = spec["bars"]
    if type(bars) is not list or len(bars) > len(requested):
        fail("bars", "invalid_list_length")
    versions, bar_by_session, frozen_bars = set(), {}, []
    previous_index, previous_day = -1, None
    for bar in bars:
        day, digest = _check_bar(bar, cutoff, fill)
        index = indices.get(bar["session_id"], -1)
        version = bar["bar_version_id"]
        if index <= previous_index or (previous_day is not None and day <= previous_day) or version in versions:
            fail("bars", "unexpected_or_unordered_bar")
        previous_index, previous_day = index, day
        versions.add(version)
        bar_by_session[bar["session_id"]] = bar
        frozen_bars.append({**bar, "bar_sha256": digest})

    issues = spec["session_issues"]
    if type(issues) is not list or len(issues) > 1000:
        fail("session_issues", "invalid_list_length")
    by_session = defaultdict(set)
    previous_key = (-1, "")
    for issue in issues:
        _object(issue, {"session_id", "issue_code"}, "session_issue")
        session_id, code = issue["session_id"], issue["issue_code"]
        identifier(session_id, "session_id")
        choice(code, SESSION_ISSUE_CODES, "issue_code")
        key = (indices.get(session_id, -1), code)
        if key[0] < 0 or key <= previous_key:
            fail("session_issues", "unexpected_or_unordered_issue")
        previous_key = key
        by_session[session_id].add(code)

    for session_id in requested:
        bar = bar_by_session.get(session_id)
        codes = by_session[session_id]
        if bar is None and not codes.intersection(_ABSENT_BAR_REASONS):
            fail("session_issues", "missing_bar_without_issue")
        if bar is not None and codes.intersection({"provider_delayed", "permanently_missing"}):
            fail("session_issues", "unexpected_absent_bar_issue")
        if ("missing_open" in codes) != (bar is not None and bar["open"] is None):
            fail("session_issues", "missing_open_mismatch")
        corporate_action = (
            spec["adjustment_method"] == "unadjusted" and bar is not None and bar["corporate_action_flag"] != "none"
        )
        if ("unadjusted_corporate_action" in codes) != corporate_action:
            fail("session_issues", "corporate_action_mismatch")

    frozen = {**spec, "bars": frozen_bars, "requested_session_ids": list(requested),
              "session_issues": [dict(issue) for issue in issues]}
    return {**frozen, "manifest_sha256": _checked_digest(frozen, "manifest_sha256")}


def validate_review_market_snapshot(snapshot):
    """Check exact fields, OHLC, issues and canonical hashes."""
    _snapshot(snapshot, fill=False)


def build_review_market_snapshot(spec):
    """Freeze a detached copy and fill only absent hashes."""
    return _snapshot(spec, fill=True)


def _validate_reasons(codes, *, direction_basis, scoring_formula_version):
    if type(codes) is not list or len(codes) > len(ALL_MATURITY_REASON_CODES):
        fail("reason_codes", "invalid_reason_list")
    for code in codes:
        choice(code, ALL_MATURITY_REASON_CODES, "reason_code")
    unique = set(codes)
    if codes != sorted(unique):
        fail("reason_codes", "sorted_unique_reasons_required")
    if direction_basis == "absolute_return" and any(code.startswith("benchmark_") for code in codes):
        fail("reason_codes", "unexpected_benchmark_issue")
    if scoring_formula_version == CLOSE_CLOSE_FORMULA and any(code.endswith("_missing_open") for code in codes):
        fail("reason_codes", "unexpected_open_issue")
    return unique


def validate_maturity_queue_entry(entry):
    """Check exact maturity fields and the reason/state equivalences."""
    _object(entry, _ENTRY_FIELDS, "maturity_entry")
    choice(entry["schema_version"], {MATURITY_QUEUE_ENTRY_SCHEMA}, "schema_version")
    for field in _ENTRY_IDS:
        identifier(entry[field], field)
    for field in _ENTRY_HASHES:
        _sha256(entry[field], field)
    utc_instant(entry["committed_at"], "committed_at")
    formula, basis = entry["scoring_formula_version"], entry["direction_basis"]
    choice(formula, SCORING_FORMULAS, "scoring_formula_version")
    choice(basis, DIRECTION_BASES, "direction_basis")
    choice(entry["scoring_bucket"], {"directional", "neutral_or_mixed", "abstained"}, "scoring_bucket")
    horizon = entry["horizon_sessions"]
    _int(horizon, "horizon_sessions", 1, 5)
    _bool(entry["is_synthetic"], "is_synthetic")
    successor = entry["superseded_by_prediction_id"]
    identifier(successor, "superseded_by_prediction_id", nullable=True)
    if successor == entry["prediction_id"]:
        fail("superseded_by_prediction_id", "self_reference")
    state = entry["state"]
    choice(state, MATURITY_STATES, "state")
    codes = _validate_reasons(entry["reason_codes"], direction_basis=basis, scoring_formula_version=formula)
    start, end, closes = (entry[field] for field in ("start_session_id", "end_session_id", "window_closes_at"))
    sessions = entry["required_session_ids"]
    length = horizon + (formula == CLOSE_CLOSE_FORMULA)
    _ordered_ids(sessions, "required_session_ids", 0, length)
    if codes.intersection(_WINDOW_REASONS) and len(codes) != 1:
        fail("reason_codes", "window_reason_must_stand_alone")
    if "close_exit_calendar_incomplete" in codes and formula != CLOSE_CLOSE_FORMULA:
        fail("reason_codes", "unexpected_close_exit_issue")
    incomplete = bool(codes.intersection(_CALENDAR_REASONS))
    if incomplete:
        if start is not None or end is not None or closes is not None or sessions:
            fail("maturity_entry", "incomplete_calendar_window_mismatch")
    else:
        identifier(start, "start_session_id")
        identifier(end, "end_session_id")
        utc_instant(closes, "window_closes_at")
        if len(sessions) != length or sessions[0] != start or sessions[-1] != end:
            fail("required_session_ids", "window_bounds_mismatch")

    derived = _state_for_reasons(codes)
    if state != derived or (state in {"unavailable", "excluded"} and codes.intersection(_SNAPSHOT_MISSING_CODES)):
        fail("maturity_entry", "state_reasons_mismatch")


def _state_for_reasons(codes):
    if codes.intersection(EXCLUDED_REASON_CODES):
        return "excluded"
    if codes.intersection(UNAVAILABLE_REASON_CODES):
        return "unavailable"
    return "pending" if codes else "eligible"


def validate_maturity_queue(queue):
    """Verify ordered as-of entries, reporting flags, and aggregate counts."""
    _object(queue, _QUEUE_FIELDS, "maturity_queue")
    choice(queue["schema_version"], {MATURITY_QUEUE_SCHEMA}, "schema_version")
    cutoff = utc_instant(queue["as_of"], "as_of")
    if queue["read_only"] is not True or queue["network_called"] is not False or queue["model_called"] is not False:
        fail("maturity_queue", "fixed_flags_required")
    checked = queue["market_data_checked"]
    _bool(checked, "market_data_checked")
    for field in _QUEUE_FIELDS - {"schema_version", "as_of", "read_only", "network_called", "model_called",
                                  "market_data_checked", "entries"}:
        _int(queue[field], field)
    entries = queue["entries"]
    if type(entries) is not list:
        fail("entries", "list_required")
    seen, counts, previous = set(), Counter(), None
    for entry in entries:
        validate_maturity_queue_entry(entry)
        identity = entry["prediction_id"]
        committed = utc_instant(entry["committed_at"], "committed_at")
        key = (committed, identity)
        if committed > cutoff or identity in seen or (previous is not None and key <= previous):
            fail("entries", "future_duplicate_or_unordered_prediction")
        if not checked and set(entry["reason_codes"]) - _WINDOW_REASONS:
            fail("entries", "market_reasons_without_market_data")
        seen.add(identity)
        previous = key
        counts[entry["state"]] += 1
    if queue["total_entries"] != len(entries) or any(queue[f"{state}_count"] != counts[state]
                                                     for state in MATURITY_STATES):
        fail("maturity_queue", "inconsistent_counts")


def _bind_snapshot(snapshot, instrument_id, protocol, calendar, cutoff):
    validate_review_market_snapshot(snapshot)
    if (instrument_id is None or snapshot["instrument_id"] != instrument_id
            or any(snapshot[field] != protocol[field] for field in _MARKET_SCOPE_FIELDS)
            or any(snapshot[field] != calendar[field] for field in ("calendar_snapshot_id", "calendar_snapshot_sha256"))
            or utc_instant(snapshot["available_at"], "snapshot.available_at") > cutoff):
        fail("market_snapshot", "snapshot_binding_mismatch")
    indexed = {session["session_id"]: (index, session) for index, session in enumerate(calendar["sessions"])}
    previous = -1
    for session_id in snapshot["requested_session_ids"]:
        if session_id not in indexed or indexed[session_id][0] <= previous:
            fail("requested_session_ids", "calendar_order_mismatch")
        previous = indexed[session_id][0]
    for bar in snapshot["bars"]:
        session = indexed[bar["session_id"]][1]
        if (bar["session_date"] != session["session_date"]
                or utc_instant(bar["available_at"], "bar.available_at") < utc_instant(session["closes_at"], "closes_at")):
            fail("bar", "bar_calendar_mismatch")


def classify_prediction_maturity(prediction, receipt, protocol, calendar, *, as_of, target_snapshot=None,
                                 benchmark_snapshot=None, market_data_checked=None, superseded_by_prediction_id=None):
    """Classify a sealed prediction without reading either ledger."""
    plan = plan_evaluation_window(prediction, receipt, protocol, calendar)
    cutoff = utc_instant(as_of, "as_of")
    if cutoff < utc_instant(receipt["committed_at"], "committed_at"):
        fail("as_of", "as_of_before_commit")
    legs = {"target": target_snapshot, "benchmark": benchmark_snapshot}
    supplied = any(snapshot is not None for snapshot in legs.values())
    checked = supplied if market_data_checked is None else market_data_checked
    _bool(checked, "market_data_checked")
    if supplied and not checked:
        fail("market_data_checked", "snapshots_require_market_checks")
    for leg, snapshot in legs.items():
        if snapshot is not None:
            _bind_snapshot(snapshot, protocol[f"{leg}_instrument_id"], protocol, calendar, cutoff)

    formula = protocol["scoring_formula_version"]
    sessions = plan["sessions"]
    reasons = set()
    if plan["status"] == "pending_insufficient_calendar":
        reasons.add("window_calendar_incomplete")
    elif formula == CLOSE_CLOSE_FORMULA:
        last = sessions[-1]["session_id"]
        exit_index = next(index for index, session in enumerate(calendar["sessions"])
                          if session["session_id"] == last) + 1
        if exit_index == len(calendar["sessions"]):
            reasons.add("close_exit_calendar_incomplete")
        else:
            sessions = [*sessions, calendar["sessions"][exit_index]]
    if reasons:
        sessions = []
    closes = sessions[-1]["closes_at"] if sessions else None
    required = [session["session_id"] for session in sessions]
    if closes is not None:
        if cutoff < utc_instant(closes, "window_closes_at"):
            reasons.add("window_not_closed")
        elif checked:
            reasons.update(_market_reasons(legs, protocol, required))

    entry = {
        "schema_version": MATURITY_QUEUE_ENTRY_SCHEMA,
        **{field: plan[field] for field in (*_ENTRY_IDS, *_ENTRY_HASHES, "committed_at", "scoring_bucket",
                                           "horizon_sessions", "is_synthetic")},
        "scoring_formula_version": formula, "direction_basis": protocol["direction_basis"],
        "start_session_id": required[0] if required else None, "end_session_id": required[-1] if required else None,
        "window_closes_at": closes, "required_session_ids": required, "state": _state_for_reasons(reasons),
        "reason_codes": sorted(reasons), "superseded_by_prediction_id": superseded_by_prediction_id,
    }
    validate_maturity_queue_entry(entry)
    return entry


def _market_reasons(legs, protocol, required):
    reasons = set()
    required_ids = set(required)
    needs_open = protocol["scoring_formula_version"] == OPEN_CLOSE_FORMULA
    for leg, snapshot in legs.items():
        if protocol[f"{leg}_instrument_id"] is None:
            continue
        if snapshot is None or not required_ids.issubset(snapshot["requested_session_ids"]):
            reasons.add(f"{leg}_snapshot_missing")
            continue
        for issue in snapshot["session_issues"]:
            session_id, code = issue["session_id"], issue["issue_code"]
            if session_id in required_ids and (code != "missing_open" or (needs_open and session_id == required[0])):
                reasons.add(f"{leg}_{code}")
    # An incomplete set of tied legs cannot be returned as unavailable or
    # excluded, whose schemas require coverage of all necessary snapshots.
    if reasons.intersection(_SNAPSHOT_MISSING_CODES):
        return reasons.intersection(PENDING_REASON_CODES)
    return reasons


def _read_prediction_inventory(review_dir):
    path, _ = predictions._preflight(_safe_path(review_dir))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        with predictions._transaction(db, write=False):
            predictions._verify_schema(db)
            if [tuple(row) for row in db.execute("PRAGMA integrity_check")] != [("ok",)]:
                raise ValueError
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError
            predictions._verify_frozen_objects(db, "evaluation_protocols", "protocol_sha256", "protocol_id",
                                               validate_evaluation_protocol)
            predictions._verify_frozen_objects(db, "evaluation_calendars", "calendar_snapshot_sha256",
                                               "calendar_snapshot_id", validate_session_calendar)
            records, protocols, calendars = {}, {}, {}
            for row in db.execute(predictions._RECORD_QUERY):
                records[row["id"]] = predictions._record(row)
                if row["protocol_sha256"] not in protocols:
                    protocols[row["protocol_sha256"]] = predictions._payload(row["protocol_payload"])
                if row["calendar_snapshot_sha256"] not in calendars:
                    calendars[row["calendar_snapshot_sha256"]] = predictions._payload(row["calendar_payload"])
            predictions._family_chains(records)
    return records, protocols, calendars


def _snapshot_index(snapshots, cutoff):
    if type(snapshots) is not list or len(snapshots) > 200:
        fail("snapshots", "invalid_snapshot_list")
    by_scope, identities = {}, set()
    for snapshot in snapshots:
        validate_review_market_snapshot(snapshot)
        identity = snapshot["market_snapshot_id"]
        scope = (snapshot["instrument_id"], snapshot["calendar_snapshot_sha256"],
                 *(snapshot[key] for key in _MARKET_SCOPE_FIELDS))
        if identity in identities or scope in by_scope:
            fail("snapshots", "duplicate_snapshot")
        if utc_instant(snapshot["available_at"], "snapshot.available_at") > cutoff:
            fail("snapshots", "future_snapshot")
        identities.add(identity)
        by_scope[scope] = snapshot
    return by_scope


def build_maturity_queue(review_dir, *, as_of, snapshots=None):
    """Build a point-in-time queue from a single validated ledger read."""
    try:
        cutoff = utc_instant(as_of, "as_of")
        checked = snapshots is not None
        index = _snapshot_index(snapshots, cutoff) if checked else {}
        records, protocols, calendars = _read_prediction_inventory(review_dir)
        unsealed = future = 0
        visible, successors = [], {}
        for record in records.values():
            receipt = record["receipt"]
            prediction = record["prediction"]
            if receipt is None:
                unsealed += 1
            else:
                committed = utc_instant(receipt["committed_at"], "committed_at")
                if committed > cutoff:
                    future += 1
                else:
                    visible.append((committed, receipt["prediction_id"]))
                    parent = prediction["supersedes_prediction_id"]
                    if parent is not None:
                        successors[parent] = receipt["prediction_id"]

        entries = []
        for _, identity in sorted(visible):
            prediction, receipt = records[identity]["prediction"], records[identity]["receipt"]
            protocol = protocols[prediction["evaluation_protocol_sha256"]]
            calendar = calendars[prediction["calendar_snapshot_sha256"]]
            scope = (prediction["calendar_snapshot_sha256"], *(protocol[key] for key in _MARKET_SCOPE_FIELDS))
            entries.append(classify_prediction_maturity(
                prediction, receipt, protocol, calendar, as_of=as_of,
                target_snapshot=index.get((prediction["target_instrument_id"], *scope)),
                benchmark_snapshot=index.get((prediction["benchmark_instrument_id"], *scope)),
                market_data_checked=checked, superseded_by_prediction_id=successors.get(identity),
            ))
        counts = Counter(entry["state"] for entry in entries)
        queue = {
            "schema_version": MATURITY_QUEUE_SCHEMA, "as_of": as_of, "read_only": True, "network_called": False,
            "model_called": False, "market_data_checked": checked, "total_entries": len(entries),
            "post_as_of_predictions_excluded_count": future, "unsealed_predictions_excluded_count": unsealed,
            **{f"{state}_count": counts[state] for state in sorted(MATURITY_STATES)}, "entries": entries,
        }
        validate_maturity_queue(queue)
        return queue
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        raise ValueError("maturity_queue_invalid") from None
