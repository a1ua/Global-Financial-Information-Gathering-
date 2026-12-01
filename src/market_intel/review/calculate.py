"""Exact REV-02 evaluation and append-only price revision ledger."""

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import re
import sqlite3

from ..contracts import choice, fail, identifier
from ..contracts.abnormal_return import _decimal_text
from ..contracts.candidate_snapshot import canonical_json, payload_sha256
from ..ops.backup import _linked
from ..pipeline.process.evidence import _safe_path
from .maturity import (
    EXCLUDED_REASON_CODES,
    OPEN_CLOSE_FORMULA,
    UNAVAILABLE_REASON_CODES,
    _read_prediction_inventory,
    _validate_reasons,
    classify_prediction_maturity,
    validate_maturity_queue_entry,
    validate_review_market_snapshot,
)
from .predictions import _payload, _schema, _transaction
from .protocol import (
    DIRECTIONS, DIRECTION_BASES, SCORING_FORMULAS, _BUCKETS, _bool, _id_list, _int, _object,
    _session_date, _sha256, utc_instant,
)


RESULTS_LEDGER_FILENAME = "review-results.db"
REVIEW_RESULT_SCHEMA = "review-result/0.1"
REVIEW_EVALUATION_OUTCOME_SCHEMA = "review-evaluation-outcome/0.1"
REVIEW_RESULTS_VERIFICATION_SCHEMA = "review-results-ledger-verification/0.1"
REVIEW_ALGORITHM_VERSION = "rev02-ar-car/0.1"
EVALUATION_KINDS = frozenset({"first_evaluation", "revision_recalculation"})
REVIEW_RESULT_STATES = frozenset({"evaluated", "unavailable", "excluded"})
LOCKED_REVISION_CONTEXT_FIELDS = (
    "prediction_id", "prediction_family_id", "event_family_id", "prediction_content_sha256",
    "committed_at", "evaluation_protocol_id", "evaluation_protocol_sha256",
    "calendar_snapshot_id", "calendar_snapshot_sha256", "algorithm_version",
    "scoring_formula_version", "is_synthetic",
)

_ENTRY_FIELDS = (
    "prediction_id", "prediction_family_id", "event_family_id", "committed_at",
    "evaluation_protocol_id", "evaluation_protocol_sha256", "calendar_snapshot_id",
    "calendar_snapshot_sha256", "scoring_formula_version", "direction_basis",
    "scoring_bucket", "horizon_sessions", "start_session_id", "end_session_id", "is_synthetic",
)
_MANIFEST_FIELDS = (
    "algorithm_version", "benchmark_market_snapshot_id", "benchmark_market_snapshot_sha256",
    "calendar_snapshot_id", "calendar_snapshot_sha256", "committed_at", "evaluation_protocol_id",
    "evaluation_protocol_sha256", "prediction_content_sha256", "prediction_id",
    "target_market_snapshot_id", "target_market_snapshot_sha256",
)
_RESULT_FIELDS = set(_ENTRY_FIELDS) | set(_MANIFEST_FIELDS) | set("""
    schema_version review_result_id overlap_event_family_ids direction input_manifest_sha256
    evaluation_kind supersedes_review_result_id as_of calculated_at state reason_codes
    segments target_return benchmark_return car direction_hit
""".split())
_SEGMENT_FIELDS = set("""
    session_id session_date basis target_bar_version_id benchmark_bar_version_id
    target_return benchmark_return abnormal_return
""".split())
_OUTCOME_FIELDS = {"schema_version", "status", "persisted", "idempotent_replay", "maturity_entry", "review_result"}
_COUNT_FIELDS = set("""
    snapshots_count results_count first_evaluations_count revision_recalculations_count
    evaluated_count unavailable_count excluded_count synthetic_count real_count
    distinct_predictions_count distinct_event_families_count
""".split())
_VERIFICATION_FIELDS = _COUNT_FIELDS | {
    "schema_version", "status", "read_only", "network_called", "model_called", "db_schema_version",
}
_RETURN = re.compile(r"-?(?:0|[1-9][0-9]*)\.[0-9]{8}")
_DELAY_CODES = {"target_provider_delayed", "benchmark_provider_delayed"}
_DB_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, OverflowError)


def _fixed_return(value, field, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or not _RETURN.fullmatch(value) or value == "-0.00000000":
        fail(field, "invalid_fixed_return")


def _validate_identity(result_id, kind, predecessor):
    identifier(result_id, "review_result_id")
    choice(kind, EVALUATION_KINDS, "evaluation_kind")
    identifier(predecessor, "supersedes_review_result_id", nullable=True)
    if (kind == "first_evaluation") != (predecessor is None) or predecessor == result_id:
        fail("supersedes_review_result_id", "evaluation_kind_mismatch")


def compute_review_input_manifest_sha256(payload):
    """Hash the 12 frozen input fields, excluding result ID and calculation time."""
    if type(payload) is not dict or any(type(key) is not str for key in payload):
        fail("input_manifest_sha256", "invalid_manifest")
    try:
        fields = {key: payload[key] for key in _MANIFEST_FIELDS}
    except KeyError:
        fail("input_manifest_sha256", "invalid_manifest")
    choice(fields["algorithm_version"], {REVIEW_ALGORITHM_VERSION}, "algorithm_version")
    utc_instant(fields["committed_at"], "committed_at")
    optional = ("benchmark_market_snapshot_id", "benchmark_market_snapshot_sha256")
    if (fields[optional[0]] is None) != (fields[optional[1]] is None):
        fail("input_manifest_sha256", "benchmark_binding_mismatch")
    for field, value in fields.items():
        if field in optional and value is None:
            continue
        if field.endswith("_sha256"):
            _sha256(value, field)
        elif field.endswith("_id"):
            identifier(value, field)
    return payload_sha256(fields)


def _validate_segments(result, relative, open_close):
    previous_date = None
    ids = set()
    for index, segment in enumerate(result["segments"]):
        _object(segment, _SEGMENT_FIELDS, "segment")
        session_id = segment["session_id"]
        identifier(session_id, "session_id")
        day = _session_date(segment["session_date"])
        if session_id in ids or (previous_date is not None and day <= previous_date):
            fail("segments", "invalid_session_order")
        ids.add(session_id)
        previous_date = day
        basis = "open_to_close" if open_close and index == 0 else "close_to_close"
        choice(segment["basis"], {basis}, "basis")
        identifier(segment["target_bar_version_id"], "target_bar_version_id")
        identifier(segment["benchmark_bar_version_id"], "benchmark_bar_version_id", nullable=True)
        for field in ("target_return", "benchmark_return", "abnormal_return"):
            _fixed_return(segment[field], field, nullable=field == "benchmark_return")
        if any((segment[field] is not None) != relative
               for field in ("benchmark_bar_version_id", "benchmark_return")):
            fail("segments", "benchmark_basis_mismatch")
        if not relative and segment["abnormal_return"] != segment["target_return"]:
            fail("segments", "absolute_return_mismatch")
    start, end = result["start_session_id"], result["end_session_id"]
    segments = result["segments"]
    if segments[-1]["session_id"] != end or (open_close and segments[0]["session_id"] != start):
        fail("segments", "window_binding_mismatch")
    if not open_close and start in ids:
        fail("segments", "window_binding_mismatch")


def validate_review_result(result):
    _object(result, _RESULT_FIELDS, "review_result")
    choice(result["schema_version"], {REVIEW_RESULT_SCHEMA}, "schema_version")
    _validate_identity(result["review_result_id"], result["evaluation_kind"], result["supersedes_review_result_id"])
    for field in ("prediction_family_id", "event_family_id", "start_session_id", "end_session_id"):
        identifier(result[field], field)
    _id_list(result["overlap_event_family_ids"], "overlap_event_family_ids", 1)
    if result["event_family_id"] not in result["overlap_event_family_ids"]:
        fail("overlap_event_family_ids", "event_family_required")
    choice(result["direction"], DIRECTIONS, "direction")
    choice(result["scoring_bucket"], {_BUCKETS[result["direction"]]}, "scoring_bucket")
    choice(result["direction_basis"], DIRECTION_BASES, "direction_basis")
    relative = result["direction_basis"] == "benchmark_relative"
    if any((result[field] is not None) != relative
           for field in ("benchmark_market_snapshot_id", "benchmark_market_snapshot_sha256")):
        fail("direction_basis", "benchmark_basis_mismatch")
    _sha256(result["input_manifest_sha256"], "input_manifest_sha256")
    if result["input_manifest_sha256"] != compute_review_input_manifest_sha256(result):
        fail("input_manifest_sha256", "hash_mismatch")
    if not (utc_instant(result["committed_at"], "committed_at") <= utc_instant(result["as_of"], "as_of")
            <= utc_instant(result["calculated_at"], "calculated_at")):
        fail("calculated_at", "invalid_time_order")
    _bool(result["is_synthetic"], "is_synthetic")
    _int(result["horizon_sessions"], "horizon_sessions", 1, 5)
    choice(result["scoring_formula_version"], SCORING_FORMULAS, "scoring_formula_version")
    open_close = result["scoring_formula_version"] == OPEN_CLOSE_FORMULA
    if (result["start_session_id"] == result["end_session_id"]) != (open_close and result["horizon_sessions"] == 1):
        fail("end_session_id", "window_binding_mismatch")
    choice(result["state"], REVIEW_RESULT_STATES, "state")
    reasons = _validate_reasons(result["reason_codes"], direction_basis=result["direction_basis"],
                                scoring_formula_version=result["scoring_formula_version"])
    if type(result["segments"]) is not list:
        fail("segments", "list_required")
    for field in ("target_return", "benchmark_return", "car"):
        _fixed_return(result[field], field, nullable=True)
    scored = result["state"] == "evaluated"
    hit = result["direction_hit"]
    if hit is not None:
        _bool(hit, "direction_hit")
    if (hit is not None) != (scored and result["scoring_bucket"] == "directional"):
        fail("direction_hit", "scoring_bucket_mismatch")
    if scored:
        if (reasons or len(result["segments"]) != result["horizon_sessions"]
                or result["target_return"] is None or result["car"] is None
                or (result["benchmark_return"] is not None) != relative):
            fail("state", "evaluated_result_mismatch")
        _validate_segments(result, relative, open_close)
    else:
        if result["segments"] or any(result[field] is not None for field in ("target_return", "benchmark_return", "car")):
            fail("state", "unscored_result_mismatch")
        if (not reasons <= (UNAVAILABLE_REASON_CODES | EXCLUDED_REASON_CODES | _DELAY_CODES)
                or not reasons & (UNAVAILABLE_REASON_CODES | EXCLUDED_REASON_CODES)
                or (result["state"] == "excluded") != bool(reasons & EXCLUDED_REASON_CODES)):
            fail("state", "reason_codes_mismatch")


def validate_review_evaluation_outcome(outcome):
    _object(outcome, _OUTCOME_FIELDS, "review_evaluation_outcome")
    choice(outcome["schema_version"], {REVIEW_EVALUATION_OUTCOME_SCHEMA}, "schema_version")
    choice(outcome["status"], {"recorded", "pending_not_recorded"}, "status")
    for field in ("persisted", "idempotent_replay"):
        _bool(outcome[field], field)
    entry, result = outcome["maturity_entry"], outcome["review_result"]
    validate_maturity_queue_entry(entry)
    if outcome["status"] == "pending_not_recorded":
        if outcome["persisted"] or outcome["idempotent_replay"] or result is not None or entry["state"] != "pending":
            fail("status", "pending_outcome_mismatch")
        return
    if not outcome["persisted"] or entry["state"] == "pending":
        fail("status", "recorded_outcome_mismatch")
    validate_review_result(result)
    expected_state = "evaluated" if entry["state"] == "eligible" else entry["state"]
    if (result["state"] != expected_state or result["reason_codes"] != entry["reason_codes"]
            or result["prediction_content_sha256"] != entry["content_sha256"]
            or any(result[field] != entry[field] for field in _ENTRY_FIELDS)):
        fail("review_result", "maturity_entry_mismatch")


def validate_review_results_verification(report):
    _object(report, _VERIFICATION_FIELDS, "review_results_verification")
    choice(report["schema_version"], {REVIEW_RESULTS_VERIFICATION_SCHEMA}, "schema_version")
    choice(report["status"], {"verified"}, "status")
    if report["read_only"] is not True or report["network_called"] is not False or report["model_called"] is not False:
        fail("read_only", "verification_flags_mismatch")
    _int(report["db_schema_version"], "db_schema_version", 1, 1)
    for field in _COUNT_FIELDS:
        _int(report[field], field)
    count = report["results_count"]
    roots = report["first_evaluations_count"]
    families = report["distinct_event_families_count"]
    if (roots + report["revision_recalculations_count"] != count
            or sum(report[f"{state}_count"] for state in REVIEW_RESULT_STATES) != count
            or report["synthetic_count"] + report["real_count"] != count
            or report["distinct_predictions_count"] != roots
            or (count == 0) != (families == 0)
            or (count and (families > roots or report["snapshots_count"] < 1))):
        fail("results_count", "verification_counts_mismatch")



def _fail(reason):
    raise ValueError(reason) from None


def _clock_moment(stamp):
    try:
        return utc_instant(stamp, "calculated_at")
    except ValueError:
        _fail("review_clock_invalid")


def _calculation_stamp(clock, stamp, earliest):
    if stamp is None:
        try:
            stamp = datetime.now(timezone.utc) if clock is None else clock()
            if isinstance(stamp, datetime):
                if stamp.utcoffset() != timedelta(0):
                    raise ValueError
                stamp = stamp.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        except Exception:
            _fail("review_clock_invalid")
    if _clock_moment(stamp) < earliest:
        _fail("review_clock_regressed")
    return stamp


def _check_clock(clock, stamp, as_of):
    if clock is not None and (not callable(clock) or stamp is not None):
        _fail("review_clock_invalid")
    if stamp is not None and _clock_moment(stamp) < as_of:
        _fail("review_clock_regressed")


def _direction_hit(car, direction, protocol):
    if direction == "positive":
        limit = Fraction(protocol["positive_threshold_bps"], 10000)
        return car >= limit if limit else car > 0
    if direction == "negative":
        limit = Fraction(protocol["negative_threshold_bps"], 10000)
        return car <= limit if limit else car < 0
    return None


def _leg_returns(snapshot, session_ids, *, open_close):
    bars = {bar["session_id"]: bar for bar in snapshot["bars"]}
    ordered = [bars[session_id] for session_id in session_ids]
    prices = [Fraction(bar["close"]) for bar in ordered]
    if open_close:
        prices.insert(0, Fraction(ordered[0]["open"]))
    else:
        ordered = ordered[1:]
    return ordered, [last / first - 1 for first, last in zip(prices, prices[1:])]


def _score(result, entry, protocol, target, benchmark):
    open_close = result["scoring_formula_version"] == OPEN_CLOSE_FORMULA
    session_ids = entry["required_session_ids"]
    target_bars, target_returns = _leg_returns(target, session_ids, open_close=open_close)
    if benchmark is None:
        benchmark_bars, benchmark_returns = [None] * len(target_bars), [None] * len(target_bars)
        exact_benchmark = None
    else:
        benchmark_bars, benchmark_returns = _leg_returns(benchmark, session_ids, open_close=open_close)
        exact_benchmark = sum(benchmark_returns, Fraction())
    exact_car = Fraction()
    for index, (target_bar, target_return, benchmark_bar, benchmark_return) in enumerate(
        zip(target_bars, target_returns, benchmark_bars, benchmark_returns, strict=True)
    ):
        abnormal = target_return if benchmark_return is None else target_return - benchmark_return
        exact_car += abnormal
        result["segments"].append({
            "session_id": target_bar["session_id"], "session_date": target_bar["session_date"],
            "basis": "open_to_close" if open_close and index == 0 else "close_to_close",
            "target_bar_version_id": target_bar["bar_version_id"],
            "benchmark_bar_version_id": None if benchmark_bar is None else benchmark_bar["bar_version_id"],
            "target_return": _decimal_text(target_return),
            "benchmark_return": None if benchmark_return is None else _decimal_text(benchmark_return),
            "abnormal_return": _decimal_text(abnormal),
        })
    result["target_return"] = _decimal_text(sum(target_returns, Fraction()))
    result["benchmark_return"] = None if exact_benchmark is None else _decimal_text(exact_benchmark)
    result["car"] = _decimal_text(exact_car)
    result["direction_hit"] = _direction_hit(exact_car, result["direction"], protocol)


def _result(entry, prediction, protocol, target, benchmark, *, as_of, calculated_at, review_result_id,
            evaluation_kind, supersedes_review_result_id):
    result = {key: entry[key] for key in _ENTRY_FIELDS}
    result.update(
        schema_version=REVIEW_RESULT_SCHEMA,
        review_result_id=review_result_id,
        overlap_event_family_ids=[entry["event_family_id"]],
        prediction_content_sha256=entry["content_sha256"],
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        direction=prediction["direction"],
        target_market_snapshot_id=target["market_snapshot_id"],
        target_market_snapshot_sha256=target["manifest_sha256"],
        benchmark_market_snapshot_id=None if benchmark is None else benchmark["market_snapshot_id"],
        benchmark_market_snapshot_sha256=None if benchmark is None else benchmark["manifest_sha256"],
        evaluation_kind=evaluation_kind,
        supersedes_review_result_id=supersedes_review_result_id,
        as_of=as_of,
        calculated_at=calculated_at,
        state="evaluated" if entry["state"] == "eligible" else entry["state"],
        reason_codes=list(entry["reason_codes"]),
        segments=[],
        target_return=None,
        benchmark_return=None,
        car=None,
        direction_hit=None,
    )
    result["input_manifest_sha256"] = compute_review_input_manifest_sha256(result)
    if result["state"] == "evaluated":
        _score(result, entry, protocol, target, benchmark)
    validate_review_result(result)
    return result


def _classify(prediction, receipt, protocol, calendar, as_of, target, benchmark):
    entry = classify_prediction_maturity(
        prediction, receipt, protocol, calendar, as_of=as_of, target_snapshot=target,
        benchmark_snapshot=benchmark, market_data_checked=True,
    )
    if any(code.endswith("_snapshot_missing") for code in entry["reason_codes"]):
        _fail("review_evaluation_invalid")
    return entry


def calculate_review_result(prediction, receipt, protocol, calendar, target_snapshot, benchmark_snapshot=None,
                            *, as_of, review_result_id, calculated_at,
                            evaluation_kind="first_evaluation", supersedes_review_result_id=None):
    """Compute a mature result from frozen inputs using exact unrounded returns."""
    _validate_identity(review_result_id, evaluation_kind, supersedes_review_result_id)
    if _clock_moment(calculated_at) < utc_instant(as_of, "as_of"):
        _fail("review_clock_regressed")
    entry = _classify(prediction, receipt, protocol, calendar, as_of, target_snapshot, benchmark_snapshot)
    if entry["state"] == "pending":
        _fail("review_evaluation_invalid")
    return _result(
        entry, prediction, protocol, target_snapshot, benchmark_snapshot, as_of=as_of, calculated_at=calculated_at,
        review_result_id=review_result_id, evaluation_kind=evaluation_kind,
        supersedes_review_result_id=supersedes_review_result_id,
    )


_SNAPSHOT_COLUMNS = {
    "manifest_sha256": "manifest_sha256", "market_snapshot_id": "market_snapshot_id",
    "instrument_id": "instrument_id", "calendar_snapshot_sha256": "calendar_snapshot_sha256",
}
_RESULT_COLUMNS = {
    "id": "review_result_id", "prediction_id": "prediction_id", "evaluation_protocol_id": "evaluation_protocol_id",
    "algorithm_version": "algorithm_version", "target_market_snapshot_sha256": "target_market_snapshot_sha256",
    "benchmark_market_snapshot_sha256": "benchmark_market_snapshot_sha256",
    "input_manifest_sha256": "input_manifest_sha256", "evaluation_kind": "evaluation_kind",
    "predecessor_id": "supersedes_review_result_id", "calculated_at": "calculated_at",
}
_SCHEMA_VERSION = 1


def _column_mismatches(columns, *, nullable=()):
    comparisons = []
    for column, field in columns.items():
        expected_type = f"(CASE WHEN NEW.{column} IS NULL THEN 'null' ELSE 'text' END)" if column in nullable else "'text'"
        comparisons.extend((
            f"json_type(NEW.payload,'$.{field}') IS NOT {expected_type}",
            f"json_extract(NEW.payload,'$.{field}') IS NOT NEW.{column}",
        ))
    return " OR ".join(comparisons)


def _create_schema(db):
    db.execute("""CREATE TABLE review_market_snapshots(
        manifest_sha256 TEXT PRIMARY KEY, market_snapshot_id TEXT NOT NULL, instrument_id TEXT NOT NULL,
        calendar_snapshot_sha256 TEXT NOT NULL, payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE review_results(
        id TEXT PRIMARY KEY, prediction_id TEXT NOT NULL, evaluation_protocol_id TEXT NOT NULL,
        algorithm_version TEXT NOT NULL,
        target_market_snapshot_sha256 TEXT NOT NULL REFERENCES review_market_snapshots(manifest_sha256),
        benchmark_market_snapshot_sha256 TEXT REFERENCES review_market_snapshots(manifest_sha256),
        input_manifest_sha256 TEXT NOT NULL UNIQUE, evaluation_kind TEXT NOT NULL,
        predecessor_id TEXT UNIQUE REFERENCES review_results(id),
        calculated_at TEXT NOT NULL, result_sha256 TEXT NOT NULL, payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE UNIQUE INDEX review_results_first_eval_root ON review_results(prediction_id)
        WHERE predecessor_id IS NULL""")
    for table in ("review_market_snapshots", "review_results"):
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER {table}_no_{operation.lower()} BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'append_only'); END""")
    snapshot_mismatch = _column_mismatches(_SNAPSHOT_COLUMNS)
    db.execute(f"""CREATE TRIGGER review_market_snapshots_insert_guard BEFORE INSERT ON review_market_snapshots
        WHEN CASE WHEN json_valid(NEW.payload)=0 THEN 1 ELSE
            json_type(NEW.payload) IS NOT 'object'
            OR {snapshot_mismatch}
            OR EXISTS(SELECT 1 FROM review_market_snapshots WHERE manifest_sha256=NEW.manifest_sha256)
        END BEGIN SELECT RAISE(ABORT,'review_market_snapshot_insert_invalid'); END""")
    result_mismatch = _column_mismatches(_RESULT_COLUMNS, nullable=("predecessor_id", "benchmark_market_snapshot_sha256"))
    same_context = " AND ".join(
        f"json_type(p.payload,'$.{field}') IS json_type(NEW.payload,'$.{field}') "
        f"AND json_extract(p.payload,'$.{field}') IS json_extract(NEW.payload,'$.{field}')"
        for field in LOCKED_REVISION_CONTEXT_FIELDS
    )
    db.execute(f"""CREATE TRIGGER review_results_insert_guard BEFORE INSERT ON review_results
        WHEN CASE WHEN json_valid(NEW.payload)=0 THEN 1 ELSE
            json_type(NEW.payload) IS NOT 'object'
            OR {result_mismatch}
            OR NEW.evaluation_kind IS NOT
                (CASE WHEN NEW.predecessor_id IS NULL THEN 'first_evaluation' ELSE 'revision_recalculation' END)
            OR NOT EXISTS(SELECT 1 FROM review_market_snapshots WHERE manifest_sha256=NEW.target_market_snapshot_sha256)
            OR (NEW.benchmark_market_snapshot_sha256 IS NOT NULL AND NOT EXISTS(
                SELECT 1 FROM review_market_snapshots WHERE manifest_sha256=NEW.benchmark_market_snapshot_sha256))
            OR EXISTS(SELECT 1 FROM review_results r WHERE r.id=NEW.id
                OR r.input_manifest_sha256=NEW.input_manifest_sha256 OR r.predecessor_id=NEW.predecessor_id
                OR (r.prediction_id=NEW.prediction_id AND r.predecessor_id IS NULL AND NEW.predecessor_id IS NULL))
            OR (NEW.predecessor_id IS NOT NULL AND NOT EXISTS(
                SELECT 1 FROM review_results p WHERE p.id=NEW.predecessor_id AND {same_context}))
        END BEGIN SELECT RAISE(ABORT,'review_result_insert_invalid'); END""")
    db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")


def _verify_schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
        raise ValueError
    with closing(sqlite3.connect(":memory:")) as expected:
        _create_schema(expected)
        if _schema(db) != _schema(expected):
            raise ValueError


def _preflight(root, *, writable=False):
    path = root / RESULTS_LEDGER_FILENAME
    for marker in (path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        if _linked(marker) or (marker != path and marker.exists()):
            raise ValueError
    if writable and not path.exists():
        return path, False
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        header = stream.read(100)
    if writable and not header:
        return path, True
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise ValueError
    return path, True


def _result_row(row):
    result = _payload(row["payload"])
    validate_review_result(result)
    if (any(row[column] != result[field] for column, field in _RESULT_COLUMNS.items())
            or row["result_sha256"] != payload_sha256(result)):
        raise ValueError
    return result


def _stored_result(db, identity):
    row = db.execute("SELECT * FROM review_results WHERE id=?", (identity,)).fetchone()
    return None if row is None else _result_row(row)


def _same_context(result, predecessor):
    return all(result[field] == predecessor[field] for field in LOCKED_REVISION_CONTEXT_FIELDS)


def _store_snapshot(db, snapshot):
    values = tuple(snapshot[field] for field in _SNAPSHOT_COLUMNS.values()) + (canonical_json(snapshot),)
    existing = db.execute("SELECT * FROM review_market_snapshots WHERE manifest_sha256=?", (values[0],)).fetchone()
    if existing is None:
        db.execute("INSERT INTO review_market_snapshots VALUES (?,?,?,?,?)", values)
    elif tuple(existing) != values:
        raise ValueError


def _write_result(db, draft, target, benchmark, clock, explicit):
    identity = draft["review_result_id"]
    current = _stored_result(db, identity)
    if current is not None and any(
        current[field] != draft[field] for field in _RESULT_FIELDS - {"as_of", "calculated_at"}
    ):
        _fail("review_result_id_conflict")

    earliest = utc_instant(draft["as_of"], "as_of")
    predecessor_id = draft["supersedes_review_result_id"]
    if predecessor_id is not None:
        parent = _stored_result(db, predecessor_id)
        if parent is None or not _same_context(draft, parent):
            _fail("review_predecessor_invalid")
        earliest = max(earliest, utc_instant(parent["calculated_at"], "calculated_at"))
        if explicit is not None and _clock_moment(explicit) < earliest:
            _fail("review_clock_regressed")
    if current is not None:
        return current, True
    if db.execute("SELECT 1 FROM review_results WHERE input_manifest_sha256=?",
                  (draft["input_manifest_sha256"],)).fetchone() is not None:
        _fail("review_input_already_evaluated")
    if predecessor_id is None:
        if db.execute("SELECT 1 FROM review_results WHERE prediction_id=?", (draft["prediction_id"],)).fetchone():
            _fail("review_first_evaluation_exists")
    elif db.execute("SELECT 1 FROM review_results WHERE predecessor_id=?", (predecessor_id,)).fetchone():
        _fail("review_predecessor_invalid")

    result = {**draft, "calculated_at": _calculation_stamp(clock, explicit, earliest)}
    _store_snapshot(db, target)
    if benchmark is not None:
        _store_snapshot(db, benchmark)
    db.execute("INSERT INTO review_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
        *(result[field] for field in _RESULT_COLUMNS.values()), payload_sha256(result), canonical_json(result),
    ))
    return result, False



_PUBLIC_EVALUATION_ERRORS = {
    "review_clock_invalid", "review_clock_regressed", "review_prediction_not_found",
    "review_as_of_before_commit", "review_result_id_conflict", "review_input_already_evaluated",
    "review_first_evaluation_exists", "review_predecessor_invalid", "review_evaluation_invalid",
}


def _outcome(entry, result=None, *, replay=False):
    outcome = {
        "schema_version": REVIEW_EVALUATION_OUTCOME_SCHEMA,
        "status": "pending_not_recorded" if result is None else "recorded",
        "persisted": result is not None, "idempotent_replay": replay,
        "maturity_entry": entry, "review_result": result,
    }
    validate_review_evaluation_outcome(outcome)
    return outcome


def evaluate_and_record_prediction(review_dir, prediction_id, *, as_of, review_result_id, target_snapshot=None,
                                   benchmark_snapshot=None, calculated_at=None, evaluation_kind="first_evaluation",
                                   supersedes_review_result_id=None, clock=None):
    """Evaluate a sealed prediction and append the complete result atomically."""
    try:
        root = _safe_path(review_dir)
        identifier(prediction_id, "prediction_id")
        _validate_identity(review_result_id, evaluation_kind, supersedes_review_result_id)
        cutoff = utc_instant(as_of, "as_of")
        _check_clock(clock, calculated_at, cutoff)
        path, exists = _preflight(root, writable=True)
        records, protocols, calendars = _read_prediction_inventory(root)
        frozen = records.get(prediction_id)
        if frozen is None or frozen["receipt"] is None:
            _fail("review_prediction_not_found")
        prediction, receipt = frozen["prediction"], frozen["receipt"]
        if cutoff < utc_instant(receipt["committed_at"], "committed_at"):
            _fail("review_as_of_before_commit")
        protocol = protocols[prediction["evaluation_protocol_sha256"]]
        calendar = calendars[prediction["calendar_snapshot_sha256"]]
        entry = _classify(prediction, receipt, protocol, calendar, as_of, target_snapshot, benchmark_snapshot)
        if entry["state"] == "pending":
            return _outcome(entry)
        if supersedes_review_result_id is not None and not exists:
            _fail("review_predecessor_invalid")

        target = _payload(canonical_json(target_snapshot))
        benchmark = None if benchmark_snapshot is None else _payload(canonical_json(benchmark_snapshot))
        draft = _result(
            entry, prediction, protocol, target, benchmark, as_of=as_of, calculated_at=as_of,
            review_result_id=review_result_id, evaluation_kind=evaluation_kind,
            supersedes_review_result_id=supersedes_review_result_id,
        )
        stamp = calculated_at
        if not exists:
            stamp = _calculation_stamp(clock, stamp, cutoff)
            if _safe_path(root) != root:
                raise ValueError
            path, exists = _preflight(root, writable=True)

        with closing(sqlite3.connect(path.as_uri() + ("?mode=rw" if exists else "?mode=rwc"),
                                     uri=True, isolation_level=None, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ValueError
            with _transaction(db, write=True):
                if db.execute("PRAGMA user_version").fetchone()[0] == 0 and not _schema(db):
                    _create_schema(db)
                _verify_schema(db)
                result, replay = _write_result(db, draft, target, benchmark, clock, stamp)
                return _outcome(entry, result, replay=replay)
    except ValueError as exc:
        if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _PUBLIC_EVALUATION_ERRORS:
            _fail(exc.args[0])
        _fail("review_evaluation_invalid")
    except _DB_ERRORS:
        _fail("review_evaluation_invalid")


def _result_chains(results):
    roots, successors = {}, {}
    for identity, result in results.items():
        previous = result["supersedes_review_result_id"]
        if previous is None:
            key = result["prediction_id"]
            if key in roots:
                raise ValueError
            roots[key] = identity
        else:
            if previous in successors:
                raise ValueError
            parent = results[previous]
            if (not _same_context(result, parent) or utc_instant(result["calculated_at"], "calculated_at")
                    < utc_instant(parent["calculated_at"], "calculated_at")):
                raise ValueError
            successors[previous] = identity
    chains, visited = {}, set()
    for prediction_id, identity in roots.items():
        chain = chains[prediction_id] = []
        while identity is not None:
            if identity in visited:
                raise ValueError
            visited.add(identity)
            chain.append(results[identity])
            identity = successors.get(identity)
    if len(visited) != len(results):
        raise ValueError
    return chains


def _verified_snapshots(db):
    snapshots = {}
    for row in db.execute("SELECT * FROM review_market_snapshots"):
        snapshot = _payload(row["payload"])
        validate_review_market_snapshot(snapshot)
        if any(row[column] != snapshot[field] for column, field in _SNAPSHOT_COLUMNS.items()):
            raise ValueError
        snapshots[row["manifest_sha256"]] = snapshot
    return snapshots


def _verify_recalculation(result, snapshots, records, protocols, calendars):
    frozen = records[result["prediction_id"]]
    prediction, receipt = frozen["prediction"], frozen["receipt"]
    if receipt is None:
        raise ValueError
    target = snapshots[result["target_market_snapshot_sha256"]]
    digest = result["benchmark_market_snapshot_sha256"]
    benchmark = None if digest is None else snapshots[digest]
    recalculated = calculate_review_result(
        prediction, receipt, protocols[prediction["evaluation_protocol_sha256"]],
        calendars[prediction["calendar_snapshot_sha256"]], target, benchmark, as_of=result["as_of"],
        review_result_id=result["review_result_id"], calculated_at=result["calculated_at"],
        evaluation_kind=result["evaluation_kind"], supersedes_review_result_id=result["supersedes_review_result_id"],
    )
    if result != recalculated:
        raise ValueError


def _read_results_inventory(review_dir):
    try:
        root = _safe_path(review_dir)
        path, _ = _preflight(root)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            with _transaction(db, write=False):
                _verify_schema(db)
                if [tuple(row) for row in db.execute("PRAGMA integrity_check")] != [("ok",)]:
                    raise ValueError
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise ValueError
                snapshots = _verified_snapshots(db)
                results = {row["id"]: _result_row(row) for row in db.execute("SELECT * FROM review_results")}
        # A result only references an already sealed prediction. Capture results
        # first so a concurrent append cannot introduce a newer dependency.
        records, protocols, calendars = _read_prediction_inventory(root)
        for result in results.values():
            _verify_recalculation(result, snapshots, records, protocols, calendars)
        return len(snapshots), results, _result_chains(results)
    except _DB_ERRORS:
        _fail("review_results_ledger_invalid")


def verify_review_results_ledger(review_dir):
    """Verify both ledgers and independently recompute each historical evaluation."""
    snapshots, results, chains = _read_results_inventory(review_dir)
    states = Counter(result["state"] for result in results.values())
    synthetic = sum(result["is_synthetic"] for result in results.values())
    report = {
        "schema_version": REVIEW_RESULTS_VERIFICATION_SCHEMA, "status": "verified",
        "read_only": True, "network_called": False, "model_called": False,
        "db_schema_version": _SCHEMA_VERSION, "snapshots_count": snapshots,
        "results_count": len(results), "first_evaluations_count": len(chains),
        "revision_recalculations_count": len(results) - len(chains),
        "evaluated_count": states["evaluated"], "unavailable_count": states["unavailable"],
        "excluded_count": states["excluded"], "synthetic_count": synthetic, "real_count": len(results) - synthetic,
        "distinct_predictions_count": len(chains),
        "distinct_event_families_count": len({result["event_family_id"] for result in results.values()}),
    }
    validate_review_results_verification(report)
    return report


def read_review_result(review_dir, review_result_id):
    """Read one verified result by immutable ID."""
    identifier(review_result_id, "review_result_id")
    _, results, _ = _read_results_inventory(review_dir)
    return results.get(review_result_id)


def list_prediction_review_chain(review_dir, prediction_id):
    """Read a verified evaluation chain in predecessor order."""
    identifier(prediction_id, "prediction_id")
    _, _, chains = _read_results_inventory(review_dir)
    return chains.get(prediction_id, [])

