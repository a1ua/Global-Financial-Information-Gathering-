"""Append-only storage and read-only verification for frozen predictions."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import sqlite3

from ..contracts import identifier
from ..contracts.candidate_snapshot import canonical_json, payload_sha256
from ..llm.client import _strict_loads
from ..ops.backup import _linked
from ..pipeline.process.evidence import _safe_path
from .protocol import (
    FROZEN_PREDICTION_RECORD_SCHEMA,
    LOCKED_CORRECTION_CONTEXT_FIELDS,
    PREDICTION_LEDGER_VERIFICATION_SCHEMA,
    PREDICTION_RECEIPT_SCHEMA,
    plan_evaluation_window,
    utc_instant,
    validate_evaluation_protocol,
    validate_prediction_bindings,
    validate_prediction_ledger_verification,
    validate_session_calendar,
)


LEDGER_FILENAME = "review-predictions.db"
_SCHEMA_VERSION = 1
_TABLES = ("evaluation_protocols", "evaluation_calendars", "frozen_predictions", "prediction_commit_receipts")
_PUBLIC_COMMIT_ERRORS = {
    "prediction_id_conflict", "prediction_predecessor_invalid",
    "prediction_clock_invalid", "prediction_clock_regressed",
}


def _fail(reason):
    raise ValueError(reason) from None


def _create_schema(db):
    db.execute("""CREATE TABLE evaluation_protocols(
        protocol_sha256 TEXT PRIMARY KEY, protocol_id TEXT NOT NULL, payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE evaluation_calendars(
        calendar_snapshot_sha256 TEXT PRIMARY KEY, calendar_snapshot_id TEXT NOT NULL, payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE frozen_predictions(
        id TEXT PRIMARY KEY, family_id TEXT NOT NULL, event_family_id TEXT NOT NULL,
        predecessor_id TEXT UNIQUE REFERENCES frozen_predictions(id),
        protocol_sha256 TEXT NOT NULL REFERENCES evaluation_protocols(protocol_sha256),
        calendar_snapshot_sha256 TEXT NOT NULL REFERENCES evaluation_calendars(calendar_snapshot_sha256),
        content_sha256 TEXT NOT NULL, payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE TABLE prediction_commit_receipts(
        prediction_id TEXT PRIMARY KEY REFERENCES frozen_predictions(id),
        content_sha256 TEXT NOT NULL, committed_at TEXT NOT NULL
    ) WITHOUT ROWID""")
    db.execute("""CREATE UNIQUE INDEX prediction_family_root ON frozen_predictions(family_id)
        WHERE predecessor_id IS NULL""")
    for table in _TABLES:
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER {table}_no_{operation.lower()}
                BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'append_only'); END""")

    # Check unique keys on INSERT too. SQLite's REPLACE bypasses DELETE
    # triggers on independent connections that disable recursive triggers.
    db.execute("""CREATE TRIGGER evaluation_protocols_insert_guard BEFORE INSERT ON evaluation_protocols
        WHEN CASE WHEN json_valid(NEW.payload)=0 THEN 1 ELSE
            EXISTS(SELECT 1 FROM evaluation_protocols WHERE protocol_sha256=NEW.protocol_sha256)
            OR json_extract(NEW.payload,'$.protocol_id') IS NOT NEW.protocol_id
            OR json_extract(NEW.payload,'$.protocol_sha256') IS NOT NEW.protocol_sha256
            OR EXISTS(SELECT 1 FROM evaluation_protocols p WHERE p.protocol_id=NEW.protocol_id
                AND json_extract(p.payload,'$.start_rule') IS NOT json_extract(NEW.payload,'$.start_rule'))
        END BEGIN SELECT RAISE(ABORT,'evaluation_protocol_insert_invalid'); END""")
    db.execute("""CREATE TRIGGER evaluation_calendars_insert_guard BEFORE INSERT ON evaluation_calendars
        WHEN CASE WHEN json_valid(NEW.payload)=0 THEN 1 ELSE
            EXISTS(SELECT 1 FROM evaluation_calendars WHERE calendar_snapshot_sha256=NEW.calendar_snapshot_sha256)
            OR json_extract(NEW.payload,'$.calendar_snapshot_id') IS NOT NEW.calendar_snapshot_id
            OR json_extract(NEW.payload,'$.calendar_snapshot_sha256') IS NOT NEW.calendar_snapshot_sha256
        END BEGIN SELECT RAISE(ABORT,'evaluation_calendar_insert_invalid'); END""")
    context_match = " AND ".join(
        f"json_type(p.payload,'$.{field}') IS json_type(NEW.payload,'$.{field}') "
        f"AND json_extract(p.payload,'$.{field}') IS json_extract(NEW.payload,'$.{field}')"
        for field in LOCKED_CORRECTION_CONTEXT_FIELDS
    )
    db.execute(f"""CREATE TRIGGER frozen_predictions_insert_guard BEFORE INSERT ON frozen_predictions
        WHEN CASE WHEN json_valid(NEW.payload)=0 THEN 1 ELSE
            json_type(NEW.payload) IS NOT 'object'
            OR json_type(NEW.payload,'$.prediction_id') IS NOT 'text'
            OR json_type(NEW.payload,'$.prediction_family_id') IS NOT 'text'
            OR json_type(NEW.payload,'$.event_family_id') IS NOT 'text'
            OR json_type(NEW.payload,'$.supersedes_prediction_id')
                IS NOT (CASE WHEN NEW.predecessor_id IS NULL THEN 'null' ELSE 'text' END)
            OR json_extract(NEW.payload,'$.prediction_id') IS NOT NEW.id
            OR json_extract(NEW.payload,'$.prediction_family_id') IS NOT NEW.family_id
            OR json_extract(NEW.payload,'$.event_family_id') IS NOT NEW.event_family_id
            OR json_extract(NEW.payload,'$.supersedes_prediction_id') IS NOT NEW.predecessor_id
            OR json_extract(NEW.payload,'$.evaluation_protocol_sha256') IS NOT NEW.protocol_sha256
            OR json_extract(NEW.payload,'$.calendar_snapshot_sha256') IS NOT NEW.calendar_snapshot_sha256
            OR EXISTS(SELECT 1 FROM frozen_predictions p WHERE p.id=NEW.id
                OR p.predecessor_id=NEW.predecessor_id
                OR (p.family_id=NEW.family_id AND p.predecessor_id IS NULL AND NEW.predecessor_id IS NULL))
            OR (NEW.predecessor_id IS NOT NULL AND NOT EXISTS(
                SELECT 1 FROM frozen_predictions p
                JOIN prediction_commit_receipts r ON r.prediction_id=p.id
                WHERE p.id=NEW.predecessor_id AND {context_match}))
        END BEGIN SELECT RAISE(ABORT,'prediction_insert_invalid'); END""")
    db.execute("""CREATE TRIGGER prediction_commit_receipts_insert_guard
        BEFORE INSERT ON prediction_commit_receipts
        WHEN EXISTS(SELECT 1 FROM prediction_commit_receipts WHERE prediction_id=NEW.prediction_id)
        OR NOT EXISTS(SELECT 1 FROM frozen_predictions p WHERE p.id=NEW.prediction_id
            AND p.content_sha256=NEW.content_sha256
            AND (p.predecessor_id IS NULL OR EXISTS(
                SELECT 1 FROM prediction_commit_receipts r WHERE r.prediction_id=p.predecessor_id)))
        BEGIN SELECT RAISE(ABORT,'prediction_receipt_invalid'); END""")
    db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")


@contextmanager
def _transaction(db, *, write):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _schema(db):
    return [tuple(row) for row in db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
    )]


def _verify_schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
        raise ValueError
    with closing(sqlite3.connect(":memory:")) as expected:
        _create_schema(expected)
        if _schema(db) != _schema(expected):
            raise ValueError


def _preflight(root, *, create=False):
    path = root / LEDGER_FILENAME
    if not root.is_dir() or _linked(path):
        raise ValueError
    for suffix in ("-wal", "-shm", "-journal"):
        marker = path.with_name(path.name + suffix)
        if _linked(marker) or marker.exists():
            raise ValueError
    if not path.exists() and create:
        return path, False
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        header = stream.read(100)
    if create and not header:
        return path, True
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise ValueError
    return path, True


def _payload(text):
    result = _strict_loads(text)
    if canonical_json(result) != text:
        raise ValueError
    return result


def _store_frozen_object(db, table, hash_field, id_field, obj):
    encoded = canonical_json(obj)
    existing = db.execute(f"SELECT {id_field},payload FROM {table} WHERE {hash_field}=?",
                          (obj[hash_field],)).fetchone()
    if existing is None:
        db.execute(f"INSERT INTO {table} VALUES (?,?,?)", (obj[hash_field], obj[id_field], encoded))
    elif tuple(existing) != (obj[id_field], encoded):
        raise ValueError


_RECORD_QUERY = """SELECT p.id,p.family_id,p.event_family_id,p.predecessor_id,p.protocol_sha256,
    p.calendar_snapshot_sha256,p.content_sha256,p.payload,
    q.protocol_id,q.payload AS protocol_payload,c.calendar_snapshot_id,c.payload AS calendar_payload,
    r.content_sha256 AS receipt_hash,r.committed_at
    FROM frozen_predictions p
    LEFT JOIN evaluation_protocols q ON q.protocol_sha256=p.protocol_sha256
    LEFT JOIN evaluation_calendars c ON c.calendar_snapshot_sha256=p.calendar_snapshot_sha256
    LEFT JOIN prediction_commit_receipts r ON r.prediction_id=p.id"""


def _record(row):
    prediction = _payload(row["payload"])
    protocol = _payload(row["protocol_payload"])
    calendar = _payload(row["calendar_payload"])
    digest = payload_sha256(prediction)
    if (row["id"] != prediction["prediction_id"] or row["family_id"] != prediction["prediction_family_id"]
            or row["event_family_id"] != prediction["event_family_id"]
            or row["predecessor_id"] != prediction["supersedes_prediction_id"]
            or row["protocol_sha256"] != protocol["protocol_sha256"]
            or row["calendar_snapshot_sha256"] != calendar["calendar_snapshot_sha256"]
            or row["protocol_id"] != protocol["protocol_id"]
            or row["calendar_snapshot_id"] != calendar["calendar_snapshot_id"]
            or row["content_sha256"] != digest):
        raise ValueError
    receipt = window = None
    if row["receipt_hash"] is None:
        validate_prediction_bindings(prediction, protocol, calendar)
    else:
        receipt = {
            "schema_version": PREDICTION_RECEIPT_SCHEMA, "prediction_id": row["id"],
            "content_sha256": row["receipt_hash"], "committed_at": row["committed_at"],
        }
        window = plan_evaluation_window(prediction, receipt, protocol, calendar)
    return {
        "schema_version": FROZEN_PREDICTION_RECORD_SCHEMA, "prediction": prediction,
        "receipt": receipt, "window_plan": window, "content_sha256": digest,
    }


def _stored(db, identity):
    row = db.execute(_RECORD_QUERY + " WHERE p.id=?", (identity,)).fetchone()
    return None if row is None else _record(row)


def _same_context(prediction, parent):
    return all(prediction[field] == parent[field] for field in LOCKED_CORRECTION_CONTEXT_FIELDS)


def _predecessor(db, prediction):
    identity = prediction["prediction_id"]
    previous = prediction["supersedes_prediction_id"]
    if previous is None:
        duplicate = db.execute("SELECT 1 FROM frozen_predictions WHERE family_id=? AND predecessor_id IS NULL AND id<>?",
                               (prediction["prediction_family_id"], identity)).fetchone()
        if duplicate is not None:
            _fail("prediction_predecessor_invalid")
        return None
    parent = _stored(db, previous)
    successor = db.execute("SELECT 1 FROM frozen_predictions WHERE predecessor_id=? AND id<>?",
                           (previous, identity)).fetchone()
    if parent is None or parent["receipt"] is None or successor is not None or not _same_context(prediction, parent["prediction"]):
        _fail("prediction_predecessor_invalid")
    return parent["receipt"]


def _insert_prediction(db, prediction, protocol, calendar, content_digest):
    _store_frozen_object(db, "evaluation_protocols", "protocol_sha256", "protocol_id", protocol)
    _store_frozen_object(db, "evaluation_calendars", "calendar_snapshot_sha256", "calendar_snapshot_id", calendar)
    db.execute("INSERT INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)", (
        prediction["prediction_id"], prediction["prediction_family_id"], prediction["event_family_id"],
        prediction["supersedes_prediction_id"], prediction["evaluation_protocol_sha256"],
        prediction["calendar_snapshot_sha256"], content_digest, canonical_json(prediction),
    ))


def _parse_commit_time(committed_at):
    try:
        return utc_instant(committed_at, "committed_at")
    except ValueError:
        _fail("prediction_clock_invalid")


def _seal_time(clock, committed_at, prediction, parent):
    try:
        if committed_at is None:
            committed_at = datetime.now(timezone.utc) if clock is None else clock()
            if isinstance(committed_at, datetime):
                if committed_at.utcoffset() != timedelta(0):
                    raise ValueError
                committed_at = committed_at.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except Exception:
        _fail("prediction_clock_invalid")
    moment = _parse_commit_time(committed_at)
    lower_bound = utc_instant(prediction["created_at"], "created_at")
    if parent is not None:
        lower_bound = max(lower_bound, utc_instant(parent["committed_at"], "committed_at"))
    if moment < lower_bound:
        _fail("prediction_clock_regressed")
    return committed_at


def commit_frozen_prediction(review_dir, prediction, protocol, calendar, *, clock=None, committed_at=None):
    """Commit immutable content and then seal it in a separate transaction."""
    try:
        validate_prediction_bindings(prediction, protocol, calendar)
        if clock is not None and (not callable(clock) or committed_at is not None):
            _fail("prediction_clock_invalid")
        # Snapshot validated values before entering the two transactions or calling caller code.
        prediction, protocol, calendar = (_strict_loads(canonical_json(obj)) for obj in (prediction, protocol, calendar))
        explicit_moment = None
        if committed_at is not None:
            explicit_moment = _parse_commit_time(committed_at)
            if explicit_moment < utc_instant(prediction["created_at"], "created_at"):
                _fail("prediction_clock_regressed")
        identity = prediction["prediction_id"]
        content_digest = payload_sha256(prediction)
        root = _safe_path(review_dir)
        path = root / LEDGER_FILENAME
        if prediction["supersedes_prediction_id"] is not None and not _linked(path) and not path.exists():
            _fail("prediction_predecessor_invalid")
        root.mkdir(parents=True, exist_ok=True)
        if _safe_path(root) != root:
            raise ValueError
        path, existed = _preflight(root, create=True)
        with closing(sqlite3.connect(path.as_uri() + ("?mode=rw" if existed else "?mode=rwc"),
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
                current = _stored(db, identity)
                if current is not None and current["prediction"] != prediction:
                    _fail("prediction_id_conflict")
                parent = _predecessor(db, prediction)
                if (explicit_moment is not None and parent is not None
                        and explicit_moment < utc_instant(parent["committed_at"], "committed_at")):
                    _fail("prediction_clock_regressed")
                if current is None:
                    _insert_prediction(db, prediction, protocol, calendar, content_digest)
                elif current["receipt"] is not None:
                    return current

            # Another retry may have sealed the same content between transactions.
            with _transaction(db, write=True):
                current = _stored(db, identity)
                if current is None or current["content_sha256"] != content_digest:
                    raise ValueError
                parent = _predecessor(db, prediction)
                if current["receipt"] is None:
                    stamp = _seal_time(clock, committed_at, prediction, parent)
                    db.execute("INSERT INTO prediction_commit_receipts VALUES (?,?,?)",
                               (identity, content_digest, stamp))
                    current = _stored(db, identity)
                return current
    except ValueError as exc:
        if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _PUBLIC_COMMIT_ERRORS:
            _fail(exc.args[0])
        _fail("prediction_commit_invalid")
    except (OSError, sqlite3.Error, TypeError, KeyError, RuntimeError, OverflowError):
        _fail("prediction_commit_invalid")


def _verify_frozen_objects(db, table, hash_field, id_field, validate):
    start_rules = {}
    for digest, item_id, raw in db.execute(f"SELECT {hash_field},{id_field},payload FROM {table}"):
        obj = _payload(raw)
        validate(obj)
        if digest != obj[hash_field] or item_id != obj[id_field]:
            raise ValueError
        if table == "evaluation_protocols" and start_rules.setdefault(item_id, obj["start_rule"]) != obj["start_rule"]:
            raise ValueError


def _family_chains(records):
    roots, successors = {}, {}
    for identity, record in records.items():
        prediction = record["prediction"]
        family = prediction["prediction_family_id"]
        parent = prediction["supersedes_prediction_id"]
        if parent is None:
            if family in roots:
                raise ValueError
            roots[family] = identity
        else:
            if parent in successors:
                raise ValueError
            successors[parent] = identity
    chains, visited = {}, set()
    for family, identity in roots.items():
        chain = chains[family] = []
        while identity is not None:
            if identity in visited:
                raise ValueError
            visited.add(identity)
            current = records[identity]
            chain.append(current)
            identity = successors.get(identity)
            if identity is not None:
                child = records[identity]
                if current["receipt"] is None or not _same_context(child["prediction"], current["prediction"]):
                    raise ValueError
                if child["receipt"] is not None and utc_instant(child["receipt"]["committed_at"], "committed_at") < utc_instant(
                        current["receipt"]["committed_at"], "committed_at"):
                    raise ValueError
    if len(visited) != len(records):
        raise ValueError
    return chains


def _read_inventory(review_dir):
    try:
        path, _ = _preflight(_safe_path(review_dir))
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
                _verify_frozen_objects(db, "evaluation_protocols", "protocol_sha256", "protocol_id",
                                       validate_evaluation_protocol)
                _verify_frozen_objects(db, "evaluation_calendars", "calendar_snapshot_sha256", "calendar_snapshot_id",
                                       validate_session_calendar)
                records = {row["id"]: _record(row) for row in db.execute(_RECORD_QUERY)}
                return records, _family_chains(records)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        _fail("prediction_ledger_invalid")


def verify_prediction_ledger(review_dir):
    """Verify all stored objects, seals and correction chains without writes."""
    records, chains = _read_inventory(review_dir)
    total = len(records)
    sealed = sum(record["receipt"] is not None for record in records.values())
    synthetic = sum(record["prediction"]["is_synthetic"] for record in records.values())
    report = {
        "schema_version": PREDICTION_LEDGER_VERIFICATION_SCHEMA, "status": "verified", "read_only": True,
        "network_called": False, "model_called": False, "db_schema_version": _SCHEMA_VERSION,
        "predictions_count": total, "sealed_receipts_count": sealed, "prediction_families_count": len(chains),
        "event_families_count": len({record["prediction"]["event_family_id"] for record in records.values()}),
        "corrections_count": total - len(chains), "synthetic_count": synthetic, "real_count": total - synthetic,
        "all_sealed": sealed == total,
    }
    validate_prediction_ledger_verification(report)
    return report


def read_frozen_prediction(review_dir, prediction_id):
    """Return one exact sealed record, or None if missing or awaiting a receipt."""
    identifier(prediction_id, "prediction_id")
    records, _ = _read_inventory(review_dir)
    current = records.get(prediction_id)
    if current is None or current["receipt"] is None:
        return None
    return current


def list_prediction_family_chain(review_dir, prediction_family_id):
    """Return sealed records in predecessor order for one prediction family."""
    identifier(prediction_family_id, "prediction_family_id")
    _, chains = _read_inventory(review_dir)
    return [record for record in chains.get(prediction_family_id, ()) if record["receipt"] is not None]
