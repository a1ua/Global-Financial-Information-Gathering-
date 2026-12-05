"""Append-only market observations, calendar versions, and frozen as-of snapshots."""

from contextlib import closing, contextmanager
import json
import sqlite3

from ..contracts.candidate_snapshot import canonical_json, payload_sha256
from ..ops.backup import _linked
from ..pipeline.process.evidence import _safe_path
from ..review.maturity import validate_review_market_snapshot
from .calendar import (
    _digest,
    _identifier,
    _instant,
    _record,
    export_evaluation_session_calendar,
    validate_market_calendar_version,
)
from .quality import (
    MARKET_SNAPSHOT_REQUEST_SCHEMA,
    _SCOPE_FIELDS,
    _scope_key,
    _validate_move_limit,
    _validate_observation,
    assemble_review_market_snapshot,
    audit_market_sync_batch,
    validate_market_quality_report,
    validate_market_snapshot_request,
    validate_market_sync_batch_envelope,
)


# The schema, trigger guards, and receipt validators follow the operations.

_CALENDARS = "SELECT * FROM market_calendars"
_BATCHES = "SELECT * FROM market_sync_batches"
_OBSERVATIONS = "SELECT * FROM market_observations"
_SNAPSHOTS = "SELECT * FROM frozen_market_snapshots"


class _LedgerError(ValueError):
    """A public ledger reason selected after checking trusted fields."""


@contextmanager
def _operation(reason):
    try:
        yield
    except _LedgerError as exc:
        raise ValueError(str(exc)) from None
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, sqlite3.Error, OverflowError):
        raise ValueError(reason) from None


def _preflight(root):
    """Require a plain rollback-mode database, or a safe missing destination."""
    if _safe_path(root) != root or _linked(root) or (root.exists() and not root.is_dir()):
        raise ValueError
    path = root / MARKET_LEDGER_FILENAME
    for artifact in (path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        if _linked(artifact) or (artifact != path and artifact.exists()):
            raise ValueError
    if not path.exists():
        return path, False
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError
    return path, True


@contextmanager
def _reader(root, *, missing="market_ledger_missing"):
    path, exists = _preflight(root)
    if not exists:
        raise _LedgerError(missing)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN")
        _verify_schema(db)
        yield db


@contextmanager
def _writer(root, *, create=False):
    path, exists = _preflight(root)
    if not exists and not create:
        raise _LedgerError("market_ledger_missing")
    mode = "rw" if exists else "rwc"
    with closing(sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise ValueError
        with db:
            db.execute("BEGIN IMMEDIATE")
            if (not exists and db.execute("PRAGMA user_version").fetchone() == (0,)
                    and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None):
                _create_schema(db)
            _verify_schema(db)
            yield db


def _canonical_payload(encoded, validate):
    if type(encoded) is not str:
        raise ValueError
    value = json.loads(encoded)
    validate(value)
    if canonical_json(value) != encoded:
        raise ValueError
    return value


def _calendar_row(calendar):
    return (
        calendar["calendar_snapshot_id"], calendar["supersedes_calendar_snapshot_id"],
        calendar["exchange"], int(calendar["is_synthetic"]), calendar["evaluation_calendar_sha256"],
        calendar["version_sha256"], canonical_json(calendar),
    )


def _batch_row(batch, report):
    return (
        batch["sync_batch_id"], batch["instrument_id"], int(batch["is_synthetic"]), batch["provider_id"],
        batch["instrument_master_version"], batch["calendar_snapshot_id"], batch["calendar_snapshot_sha256"],
        batch["currency"], batch["price_return_type"], batch["adjustment_method"], batch["synced_at"],
        payload_sha256(batch), canonical_json(batch), canonical_json(report),
    )


def _observation_row(batch_id, scope, synced_at, observation):
    return (
        observation["observation_id"], batch_id, observation["supersedes_observation_id"], scope,
        observation["session_id"], observation["session_date"], observation["provider_available_at"], synced_at,
        observation["status"], canonical_json(observation),
    )


def _snapshot_row(snapshot):
    return (
        snapshot["market_snapshot_id"], snapshot["instrument_id"], snapshot["calendar_snapshot_id"],
        snapshot["calendar_snapshot_sha256"], snapshot["available_at"], snapshot["manifest_sha256"],
        canonical_json(snapshot),
    )


def _decode_calendar(row):
    calendar = _canonical_payload(row[-1], validate_market_calendar_version)
    if row != _calendar_row(calendar):
        raise ValueError
    return calendar


def _decode_batch(row):
    batch = _canonical_payload(row[-2], validate_market_sync_batch_envelope)
    report = _canonical_payload(row[-1], validate_market_quality_report)
    validate_market_sync_record(_sync_receipt(batch, report, replay=False))
    if row != _batch_row(batch, report):
        raise ValueError
    return batch, report


def _decode_observation(row):
    observation = _canonical_payload(row[-1], _validate_observation)
    batch_id, scope, synced_at = row[1], row[3], row[7]
    _identifier(batch_id)
    _digest(scope)
    _instant(synced_at)
    if row != _observation_row(batch_id, scope, synced_at, observation):
        raise ValueError
    return {**observation, "sync_batch_id": batch_id, "scope_key": scope, "synced_at": synced_at}


def _decode_snapshot(row):
    snapshot = _canonical_payload(row[-1], validate_review_market_snapshot)
    if row != _snapshot_row(snapshot):
        raise ValueError
    return snapshot


def _calendar_receipt(calendar, *, replay):
    return {
        "schema_version": MARKET_CALENDAR_RECORD_SCHEMA,
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "version_sha256": calendar["version_sha256"],
        "evaluation_calendar_sha256": calendar["evaluation_calendar_sha256"],
        "idempotent_replay": replay,
        "calendar": calendar,
    }


def _sync_receipt(batch, report, *, replay):
    return {
        "schema_version": MARKET_SYNC_RECORD_SCHEMA, "sync_batch_id": batch["sync_batch_id"],
        "batch_sha256": payload_sha256(batch), "idempotent_replay": replay,
        "observations_stored_count": len(batch["observations"]),
        "revisions_count": sum(obs["supersedes_observation_id"] is not None for obs in batch["observations"]),
        "quality_report": report,
    }


def _snapshot_receipt(snapshot, *, replay):
    return {
        "schema_version": MARKET_SNAPSHOT_RECORD_SCHEMA, "market_snapshot_id": snapshot["market_snapshot_id"],
        "manifest_sha256": snapshot["manifest_sha256"], "idempotent_replay": replay, "snapshot": snapshot,
    }


def _select_calendar(db, calendar_id):
    row = db.execute(_CALENDARS + " WHERE calendar_snapshot_id=?", (calendar_id,)).fetchone()
    return None if row is None else _decode_calendar(row)


def _require_calendar(db, value):
    calendar = _select_calendar(db, value["calendar_snapshot_id"])
    if calendar is None:
        raise _LedgerError("market_calendar_missing")
    if (value["is_synthetic"] != calendar["is_synthetic"]
            or ("calendar_snapshot_sha256" in value
                and value["calendar_snapshot_sha256"] != calendar["evaluation_calendar_sha256"])):
        raise _LedgerError("market_calendar_binding_mismatch")
    return calendar


def _same_calendar_scope(child, parent):
    return (child["exchange"], child["is_synthetic"]) == (parent["exchange"], parent["is_synthetic"])


def _check_calendar_commit(db, calendar, row):
    identity, predecessor = row[:2]
    current = db.execute(_CALENDARS + " WHERE calendar_snapshot_id=?", (identity,)).fetchone()
    if current is not None:
        _decode_calendar(current)
        if current != row:
            raise _LedgerError("market_calendar_id_conflict")
        return True
    if predecessor is not None:
        prior = _select_calendar(db, predecessor)
        if (prior is None or not _same_calendar_scope(calendar, prior)
                or db.execute("SELECT 1 FROM market_calendars WHERE predecessor_id=?",
                              (predecessor,)).fetchone() is not None):
            raise _LedgerError("market_calendar_predecessor_invalid")
    if db.execute("SELECT 1 FROM market_calendars WHERE evaluation_calendar_sha256=?",
                  (calendar["evaluation_calendar_sha256"],)).fetchone() is not None:
        raise _LedgerError("market_calendar_id_conflict")
    return False


def commit_market_calendar(market_dir, calendar_version):
    """Append a validated calendar version, or replay an identical receipt."""
    with _operation("market_calendar_commit_invalid"):
        validate_market_calendar_version(calendar_version)
        row = _calendar_row(calendar_version)
        calendar = json.loads(row[-1])
        root = _safe_path(market_dir)
        _, exists = _preflight(root)
        if exists:
            with _reader(root) as db:
                if _check_calendar_commit(db, calendar, row):
                    return _calendar_receipt(calendar, replay=True)
        else:
            if calendar["supersedes_calendar_snapshot_id"] is not None:
                raise _LedgerError("market_calendar_predecessor_invalid")
            root.mkdir(parents=True, exist_ok=True)

        with _writer(root, create=not exists) as db:
            replay = _check_calendar_commit(db, calendar, row)
            if not replay:
                db.execute("INSERT INTO market_calendars VALUES (?,?,?,?,?,?,?)", row)
            return _calendar_receipt(calendar, replay=replay)


def _same_observation_scope(child, parent):
    return (child["scope_key"], child["session_id"]) == (parent["scope_key"], parent["session_id"])


def _observation_clocks_advance(child, parent):
    return (_instant(child["synced_at"]) > _instant(parent["synced_at"])
            and _instant(child["provider_available_at"]) >= _instant(parent["provider_available_at"]))


def _check_observation_revision(db, observation, scope, synced_at):
    identity = observation["observation_id"]
    predecessor = observation["supersedes_observation_id"]
    session = observation["session_id"]
    if db.execute("SELECT 1 FROM market_observations WHERE observation_id=?", (identity,)).fetchone() is not None:
        raise _LedgerError("market_observation_id_conflict")
    if predecessor is None:
        if db.execute(
            "SELECT 1 FROM market_observations WHERE scope_key=? AND session_id=? AND predecessor_id IS NULL",
            (scope, session),
        ).fetchone() is not None:
            raise _LedgerError("market_revision_predecessor_required")
        return

    parent_row = db.execute(_OBSERVATIONS + " WHERE observation_id=?", (predecessor,)).fetchone()
    if parent_row is None:
        raise _LedgerError("market_observation_predecessor_invalid")
    parent = _decode_observation(parent_row)
    child = {**observation, "scope_key": scope, "synced_at": synced_at}
    if (not _same_observation_scope(child, parent)
            or db.execute("SELECT 1 FROM market_observations WHERE predecessor_id=?",
                          (predecessor,)).fetchone() is not None):
        raise _LedgerError("market_observation_predecessor_invalid")
    if not _observation_clocks_advance(child, parent):
        raise _LedgerError("market_sync_clock_regressed")


def _check_frozen_scope(db, batch, scope):
    requested = {observation["session_id"] for observation in batch["observations"]}
    cutoff = _instant(batch["synced_at"])
    rows = db.execute(
        _SNAPSHOTS + " WHERE instrument_id=? AND calendar_snapshot_id=? AND calendar_snapshot_sha256=?",
        (batch["instrument_id"], batch["calendar_snapshot_id"], batch["calendar_snapshot_sha256"]),
    )
    for row in rows:
        snapshot = _decode_snapshot(row)
        if (_scope_key(snapshot) == scope and requested.intersection(snapshot["requested_session_ids"])
                and cutoff <= _instant(snapshot["available_at"])):
            raise _LedgerError("market_sync_clock_regressed")


def _check_batch_commit(db, batch, report, scope):
    current = db.execute(_BATCHES + " WHERE sync_batch_id=?", (batch["sync_batch_id"],)).fetchone()
    if current is not None:
        existing_batch, existing_report = _decode_batch(current)
        if canonical_json(existing_batch) != canonical_json(batch) or canonical_json(existing_report) != canonical_json(report):
            raise _LedgerError("market_sync_batch_id_conflict")
        return True
    for observation in batch["observations"]:
        _check_observation_revision(db, observation, scope, batch["synced_at"])
    _check_frozen_scope(db, batch, scope)
    return False


def commit_market_sync_batch(market_dir, batch, *, max_daily_move_bps=5000):
    """Audit and append one batch atomically while preserving revisions and frozen views."""
    with _operation("market_sync_commit_invalid"):
        validate_market_sync_batch_envelope(batch)
        _validate_move_limit(max_daily_move_bps)
        batch = json.loads(canonical_json(batch))
        root = _safe_path(market_dir)
        scope = _scope_key(batch)
        with _reader(root, missing="market_calendar_missing") as db:
            calendar = _require_calendar(db, batch)
            report = audit_market_sync_batch(calendar, batch, max_daily_move_bps=max_daily_move_bps)
            if not report["commit_eligible"]:
                raise _LedgerError("market_quality_rejected")
            if _check_batch_commit(db, batch, report, scope):
                return _sync_receipt(batch, report, replay=True)

        with _writer(root) as db:
            # The locked check catches races with a new revision or a newly frozen view.
            if _require_calendar(db, batch) != calendar:
                raise _LedgerError("market_calendar_binding_mismatch")
            replay = _check_batch_commit(db, batch, report, scope)
            if not replay:
                db.execute("INSERT INTO market_sync_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", _batch_row(batch, report))
                db.executemany(
                    "INSERT INTO market_observations VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (_observation_row(batch["sync_batch_id"], scope, batch["synced_at"], observation)
                     for observation in batch["observations"]),
                )
            return _sync_receipt(batch, report, replay=replay)


def _snapshot_request(snapshot):
    return {
        "schema_version": MARKET_SNAPSHOT_REQUEST_SCHEMA,
        **{key: snapshot[key] for key in _SCOPE_FIELDS if key != "calendar_snapshot_sha256"},
        "market_snapshot_id": snapshot["market_snapshot_id"],
        "as_of": snapshot["available_at"],
        "requested_session_ids": snapshot["requested_session_ids"],
    }


def _without_observation_columns(observation):
    return {key: value for key, value in observation.items() if key not in {"sync_batch_id", "scope_key", "synced_at"}}


def _observation_membership(db, observation, known_batches):
    batch_id = observation["sync_batch_id"]
    if batch_id not in known_batches:
        row = db.execute(_BATCHES + " WHERE sync_batch_id=?", (batch_id,)).fetchone()
        if row is None:
            raise ValueError
        batch, _ = _decode_batch(row)
        known_batches[batch_id] = batch, {item["observation_id"]: item for item in batch["observations"]}
    batch, members = known_batches[batch_id]
    if (_scope_key(batch) != observation["scope_key"] or batch["synced_at"] != observation["synced_at"]
            or members.get(observation["observation_id"]) != _without_observation_columns(observation)):
        raise ValueError


def _snapshot_from_db(db, request):
    calendar = _require_calendar(db, request)
    requested = request["requested_session_ids"]
    wanted = set(requested)
    if [session["session_id"] for session in calendar["sessions"] if session["session_id"] in wanted] != requested:
        raise ValueError

    scope = _scope_key({**request, "calendar_snapshot_sha256": calendar["evaluation_calendar_sha256"]})
    rows = db.execute(
        _OBSERVATIONS + " WHERE scope_key=? AND session_id IN (" + ",".join("?" for _ in requested) + ")",
        (scope, *requested),
    )
    limit = _instant(request["as_of"])
    latest, batch_cache = {}, {}
    for row in rows:
        observation = _decode_observation(row)
        time = _instant(observation["synced_at"])
        if time <= limit:
            _observation_membership(db, observation, batch_cache)
            sid = observation["session_id"]
            previous = latest.get(sid)
            if previous is not None and time == previous[0]:
                raise ValueError
            if previous is None or time > previous[0]:
                latest[sid] = time, observation
    visible = {
        sid: {**_without_observation_columns(observation), "synced_at": observation["synced_at"]}
        for sid, (_, observation) in latest.items()
    }
    return assemble_review_market_snapshot(calendar, request, visible)


def build_market_snapshot_from_ledger(market_dir, request):
    """Rebuild an as-of review snapshot without modifying the ledger."""
    with _operation("market_snapshot_export_invalid"):
        validate_market_snapshot_request(request)
        with _reader(_safe_path(market_dir)) as db:
            return _snapshot_from_db(db, request)


def _check_frozen_snapshot(db, snapshot):
    current = db.execute(_SNAPSHOTS + " WHERE market_snapshot_id=?", (snapshot["market_snapshot_id"],)).fetchone()
    if current is None:
        return False
    _decode_snapshot(current)
    if current != _snapshot_row(snapshot):
        raise _LedgerError("market_snapshot_id_conflict")
    return True


def freeze_market_snapshot_from_ledger(market_dir, request):
    """Compute and append one as-of view inside a rollback-mode transaction."""
    with _operation("market_snapshot_freeze_invalid"):
        validate_market_snapshot_request(request)
        request = json.loads(canonical_json(request))
        root = _safe_path(market_dir)
        with _reader(root) as db:
            snapshot = _snapshot_from_db(db, request)
            if _check_frozen_snapshot(db, snapshot):
                return _snapshot_receipt(snapshot, replay=True)
        with _writer(root) as db:
            snapshot = _snapshot_from_db(db, request)
            replay = _check_frozen_snapshot(db, snapshot)
            if not replay:
                db.execute("INSERT INTO frozen_market_snapshots VALUES (?,?,?,?,?,?,?)", _snapshot_row(snapshot))
            return _snapshot_receipt(snapshot, replay=replay)


def _chains(items, predecessor_field, can_follow, *, scope=None):
    successors, roots, root_keys = {}, [], set()
    for identity, item in items.items():
        predecessor = item[predecessor_field]
        if predecessor is None:
            if scope is not None:
                key = scope(item)
                if key in root_keys:
                    raise ValueError
                root_keys.add(key)
            roots.append(identity)
        else:
            if predecessor not in items or predecessor in successors or not can_follow(item, items[predecessor]):
                raise ValueError
            successors[predecessor] = identity

    chains, count = {}, 0
    for identity in roots:
        chain = chains[identity] = []
        while identity is not None:
            chain.append(items[identity])
            identity = successors.get(identity)
        count += len(chain)
    if count != len(items):
        raise ValueError
    return chains


def _calendar_inventory(db):
    calendars = {row[0]: _decode_calendar(row) for row in db.execute(_CALENDARS)}
    chains = _chains(calendars, "supersedes_calendar_snapshot_id", _same_calendar_scope)
    return calendars, chains


def _valid_observation_edge(child, parent):
    return _same_observation_scope(child, parent) and _observation_clocks_advance(child, parent)


def _observation_inventory(db, calendars):
    expected_rows = {}
    batches_count = 0
    for row in db.execute(_BATCHES):
        batch, report = _decode_batch(row)
        batches_count += 1
        calendar = calendars.get(batch["calendar_snapshot_id"])
        if (calendar is None
                or audit_market_sync_batch(calendar, batch, max_daily_move_bps=report["max_daily_move_bps"]) != report):
            raise ValueError
        scope = _scope_key(batch)
        for observation in batch["observations"]:
            identity = observation["observation_id"]
            if identity in expected_rows:
                raise ValueError
            expected_rows[identity] = _observation_row(batch["sync_batch_id"], scope, batch["synced_at"], observation)
    observations = {}
    for row in db.execute(_OBSERVATIONS):
        if expected_rows.pop(row[0], None) != row:
            raise ValueError
        observations[row[0]] = _decode_observation(row)
    if expected_rows:
        raise ValueError
    chains = _chains(
        observations, "supersedes_observation_id", _valid_observation_edge,
        scope=lambda item: (item["scope_key"], item["session_id"]),
    )
    return batches_count, observations, chains


def verify_market_ledger(market_dir):
    """Verify schema, complete chains, audited payloads and historical replay in a read transaction."""
    with _operation("market_ledger_invalid"):
        with _reader(_safe_path(market_dir)) as db:
            if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                    or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
                raise ValueError
            calendars, calendar_chains = _calendar_inventory(db)
            batches_count, observations, observation_chains = _observation_inventory(db, calendars)
            snapshots_count = 0
            for row in db.execute(_SNAPSHOTS):
                snapshot = _decode_snapshot(row)
                request = _snapshot_request(snapshot)
                validate_market_snapshot_request(request)
                try:
                    replayed = _snapshot_from_db(db, request)
                except _LedgerError:
                    raise ValueError from None
                if replayed != snapshot:
                    raise ValueError
                snapshots_count += 1
            synthetic = sum(calendar["is_synthetic"] for calendar in calendars.values())
            report = {
                "schema_version": MARKET_LEDGER_VERIFICATION_SCHEMA, "status": "verified",
                "read_only": True, "network_called": False, "model_called": False, "db_schema_version": _DB_VERSION,
                "calendars_count": len(calendars), "calendar_revisions_count": len(calendars) - len(calendar_chains),
                "sync_batches_count": batches_count, "observations_count": len(observations),
                "observation_revisions_count": len(observations) - len(observation_chains),
                "frozen_snapshots_count": snapshots_count, "synthetic_calendars_count": synthetic,
                "real_calendars_count": len(calendars) - synthetic,
            }
            validate_market_ledger_verification(report)
            return report


def read_market_calendar(market_dir, calendar_snapshot_id):
    """Read a validated immutable calendar by ID, or None for an unknown ID."""
    with _operation("market_ledger_invalid"):
        _identifier(calendar_snapshot_id)
        with _reader(_safe_path(market_dir)) as db:
            return _select_calendar(db, calendar_snapshot_id)


def export_calendar_from_ledger(market_dir, calendar_snapshot_id):
    """Read and export a stored calendar in the upstream evaluation format."""
    with _operation("market_calendar_invalid"):
        _identifier(calendar_snapshot_id)
        with _reader(_safe_path(market_dir)) as db:
            calendar = _select_calendar(db, calendar_snapshot_id)
            if calendar is None:
                raise _LedgerError("market_calendar_missing")
            return export_evaluation_session_calendar(calendar)


def list_market_calendar_chain(market_dir, root_calendar_snapshot_id):
    """Return immutable calendars from a known root through its latest correction."""
    with _operation("market_ledger_invalid"):
        _identifier(root_calendar_snapshot_id)
        with _reader(_safe_path(market_dir)) as db:
            _, chains = _calendar_inventory(db)
            return chains.get(root_calendar_snapshot_id, [])


def list_observation_revisions(
    market_dir, *, instrument_id, is_synthetic, provider_id, instrument_master_version, calendar_snapshot_id,
    currency, price_return_type, adjustment_method, session_id,
):
    """Read a scoped session's revision chain, with system receipt times and batch IDs."""
    with _operation("market_ledger_invalid"):
        request = {
            "schema_version": MARKET_SNAPSHOT_REQUEST_SCHEMA, "market_snapshot_id": "observation_chain",
            "instrument_id": instrument_id, "is_synthetic": is_synthetic, "provider_id": provider_id,
            "instrument_master_version": instrument_master_version, "calendar_snapshot_id": calendar_snapshot_id,
            "currency": currency, "price_return_type": price_return_type, "adjustment_method": adjustment_method,
            "as_of": "2000-01-01T00:00:00Z", "requested_session_ids": [session_id],
        }
        validate_market_snapshot_request(request)
        with _reader(_safe_path(market_dir)) as db:
            calendar = _require_calendar(db, request)
            scope = _scope_key({**request, "calendar_snapshot_sha256": calendar["evaluation_calendar_sha256"]})
            rows = db.execute(_OBSERVATIONS + " WHERE scope_key=? AND session_id=?", (scope, session_id))
            observations = {row[0]: _decode_observation(row) for row in rows}
            if not observations:
                return []
            chains = _chains(observations, "supersedes_observation_id", _valid_observation_edge)
            if len(chains) != 1:
                raise ValueError
            cache = {}
            chain = next(iter(chains.values()))
            for observation in chain:
                _observation_membership(db, observation, cache)
            return [{key: value for key, value in observation.items() if key != "scope_key"} for observation in chain]


def read_frozen_market_snapshot(market_dir, market_snapshot_id):
    """Read a validated frozen review snapshot, or None for an unknown ID."""
    with _operation("market_ledger_invalid"):
        _identifier(market_snapshot_id)
        with _reader(_safe_path(market_dir)) as db:
            row = db.execute(_SNAPSHOTS + " WHERE market_snapshot_id=?", (market_snapshot_id,)).fetchone()
            if row is None:
                return None
            snapshot = _decode_snapshot(row)
            request = _snapshot_request(snapshot)
            validate_market_snapshot_request(request)
            try:
                replayed = _snapshot_from_db(db, request)
            except _LedgerError:
                raise ValueError from None
            if replayed != snapshot:
                raise ValueError
            return snapshot


MARKET_LEDGER_FILENAME = "market-sync.db"
MARKET_CALENDAR_RECORD_SCHEMA = "market-calendar-record/0.1"
MARKET_SYNC_RECORD_SCHEMA = "market-sync-record/0.1"
MARKET_SNAPSHOT_RECORD_SCHEMA = "market-snapshot-record/0.1"
MARKET_LEDGER_VERIFICATION_SCHEMA = "market-ledger-verification/0.1"

_DB_VERSION = 1

_MARKET_TABLES = {
    "market_calendars": """CREATE TABLE market_calendars(
        calendar_snapshot_id TEXT PRIMARY KEY,
        predecessor_id TEXT UNIQUE REFERENCES market_calendars(calendar_snapshot_id),
        exchange TEXT NOT NULL,
        is_synthetic INTEGER NOT NULL CHECK(is_synthetic IN (0, 1)),
        evaluation_calendar_sha256 TEXT NOT NULL UNIQUE,
        version_sha256 TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE(calendar_snapshot_id, evaluation_calendar_sha256)
    ) WITHOUT ROWID""",
    "market_sync_batches": """CREATE TABLE market_sync_batches(
        sync_batch_id TEXT PRIMARY KEY,
        instrument_id TEXT NOT NULL,
        is_synthetic INTEGER NOT NULL CHECK(is_synthetic IN (0, 1)),
        provider_id TEXT NOT NULL,
        instrument_master_version TEXT NOT NULL,
        calendar_snapshot_id TEXT NOT NULL,
        calendar_snapshot_sha256 TEXT NOT NULL,
        currency TEXT NOT NULL,
        price_return_type TEXT NOT NULL,
        adjustment_method TEXT NOT NULL,
        synced_at TEXT NOT NULL,
        batch_sha256 TEXT NOT NULL,
        payload TEXT NOT NULL,
        quality_report_payload TEXT NOT NULL,
        FOREIGN KEY(calendar_snapshot_id, calendar_snapshot_sha256)
            REFERENCES market_calendars(calendar_snapshot_id, evaluation_calendar_sha256)
    ) WITHOUT ROWID""",
    "market_observations": """CREATE TABLE market_observations(
        observation_id TEXT PRIMARY KEY,
        sync_batch_id TEXT NOT NULL REFERENCES market_sync_batches(sync_batch_id),
        predecessor_id TEXT UNIQUE REFERENCES market_observations(observation_id),
        scope_key TEXT NOT NULL,
        session_id TEXT NOT NULL,
        session_date TEXT NOT NULL,
        provider_available_at TEXT NOT NULL,
        synced_at TEXT NOT NULL,
        status TEXT NOT NULL,
        payload TEXT NOT NULL
    ) WITHOUT ROWID""",
    "frozen_market_snapshots": """CREATE TABLE frozen_market_snapshots(
        market_snapshot_id TEXT PRIMARY KEY,
        instrument_id TEXT NOT NULL,
        calendar_snapshot_id TEXT NOT NULL,
        calendar_snapshot_sha256 TEXT NOT NULL,
        available_at TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        payload TEXT NOT NULL,
        FOREIGN KEY(calendar_snapshot_id, calendar_snapshot_sha256)
            REFERENCES market_calendars(calendar_snapshot_id, evaluation_calendar_sha256)
    ) WITHOUT ROWID""",
}
_MARKET_SCOPE_COLUMNS = (
    "instrument_id", "is_synthetic", "provider_id", "instrument_master_version", "calendar_snapshot_id",
    "calendar_snapshot_sha256", "currency", "price_return_type", "adjustment_method",
)
_SYNC_REPORT_COLUMNS = (
    "sync_batch_id", "instrument_id", "calendar_snapshot_id", "calendar_snapshot_sha256", "synced_at",
)
_VERIFICATION_COUNTS = (
    "calendars_count", "calendar_revisions_count", "sync_batches_count", "observations_count",
    "observation_revisions_count", "frozen_snapshots_count", "synthetic_calendars_count",
    "real_calendars_count",
)


def _ledger_receipt(record, schema, fields):
    _record(record, fields | {"schema_version", "idempotent_replay"})
    if (type(record["schema_version"]) is not str or record["schema_version"] != schema
            or type(record["idempotent_replay"]) is not bool):
        raise ValueError


def validate_market_calendar_record(record):
    """Validate a calendar receipt against its immutable, versioned payload."""
    try:
        _ledger_receipt(record, MARKET_CALENDAR_RECORD_SCHEMA, {
            "calendar_snapshot_id", "version_sha256", "evaluation_calendar_sha256", "calendar",
        })
        _identifier(record["calendar_snapshot_id"])
        _digest(record["version_sha256"])
        _digest(record["evaluation_calendar_sha256"])
        calendar = record["calendar"]
        validate_market_calendar_version(calendar)
        if any(record[field] != calendar[field] for field in (
                "calendar_snapshot_id", "version_sha256", "evaluation_calendar_sha256")):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("market_calendar_commit_invalid") from None


def validate_market_sync_record(record):
    """Validate committed batch counters and their eligible quality report."""
    try:
        _ledger_receipt(record, MARKET_SYNC_RECORD_SCHEMA, {
            "sync_batch_id", "batch_sha256", "observations_stored_count", "revisions_count", "quality_report",
        })
        _identifier(record["sync_batch_id"])
        _digest(record["batch_sha256"])
        stored, revisions = record["observations_stored_count"], record["revisions_count"]
        if type(stored) is not int or stored < 1 or type(revisions) is not int or not 0 <= revisions <= stored:
            raise ValueError
        report = record["quality_report"]
        validate_market_quality_report(report)
        if (report["commit_eligible"] is not True or report["sync_batch_id"] != record["sync_batch_id"]
                or report["observations_count"] != stored):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("market_sync_commit_invalid") from None


def validate_market_snapshot_record(record):
    """Validate a frozen market snapshot and its receipt identity and hash."""
    try:
        _ledger_receipt(record, MARKET_SNAPSHOT_RECORD_SCHEMA, {
            "market_snapshot_id", "manifest_sha256", "snapshot",
        })
        _identifier(record["market_snapshot_id"])
        _digest(record["manifest_sha256"])
        snapshot = record["snapshot"]
        validate_review_market_snapshot(snapshot)
        if any(record[field] != snapshot[field] for field in ("market_snapshot_id", "manifest_sha256")):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("market_snapshot_freeze_invalid") from None


def validate_market_ledger_verification(report):
    """Validate read-only ledger verification flags and count invariants."""
    try:
        _record(report, set(_VERIFICATION_COUNTS) | {
            "schema_version", "status", "read_only", "network_called", "model_called", "db_schema_version",
        })
        if (type(report["schema_version"]) is not str or report["schema_version"] != MARKET_LEDGER_VERIFICATION_SCHEMA
                or type(report["status"]) is not str or report["status"] != "verified"
                or report["read_only"] is not True or report["network_called"] is not False
                or report["model_called"] is not False or type(report["db_schema_version"]) is not int
                or report["db_schema_version"] != _DB_VERSION):
            raise ValueError
        if any(type(report[field]) is not int or report[field] < 0 for field in _VERIFICATION_COUNTS):
            raise ValueError
        calendars = report["calendars_count"]
        if (report["calendar_revisions_count"] > calendars
                or report["observation_revisions_count"] > report["observations_count"]
                or report["synthetic_calendars_count"] + report["real_calendars_count"] != calendars
                or (calendars == 0 and any(report[field] for field in (
                    "sync_batches_count", "observations_count", "frozen_snapshots_count",
                )))):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("market_ledger_invalid") from None


def _json_column_checks(columns, *, json_col="payload"):
    checks = []
    for entry in columns:
        field, column = (entry, entry) if isinstance(entry, str) else entry
        kind = f"json_type(NEW.{json_col},'$.{field}')"
        if column == "is_synthetic":
            checks.append(f"({kind} IS NOT 'true' AND {kind} IS NOT 'false')")
        elif column == "predecessor_id":
            checks.append(f"{kind} IS NOT (CASE WHEN NEW.{column} IS NULL THEN 'null' ELSE 'text' END)")
        else:
            checks.append(f"{kind} IS NOT 'text'")
        checks.append(f"json_extract(NEW.{json_col},'$.{field}') IS NOT NEW.{column}")
    return checks


def _check_hash_column(column):
    return f"(length(NEW.{column}) IS NOT 64 OR NEW.{column} GLOB '*[^0-9a-f]*')"


def _same_calendar_from_json():
    return """NOT EXISTS(
        SELECT 1 FROM market_calendars AS c
        WHERE c.calendar_snapshot_id=NEW.calendar_snapshot_id
          AND c.evaluation_calendar_sha256=NEW.calendar_snapshot_sha256
          AND c.is_synthetic=json_extract(NEW.payload,'$.is_synthetic')
    )"""


def _sql_utc_key(expr):
    # Stored UTC timestamps allow zero to six fractional digits.
    # Pad to fixed width so UTC ordering uses only exact text comparisons.
    fraction = f"substr({expr},21,max(0,length({expr})-21))"
    return f"(substr({expr},1,19) || substr({fraction} || '000000',1,6))"


def _guard_market_calendars():
    return [
        *_json_column_checks((
            "calendar_snapshot_id", ("supersedes_calendar_snapshot_id", "predecessor_id"),
            "exchange", "is_synthetic", "evaluation_calendar_sha256", "version_sha256",
        )),
        _check_hash_column("evaluation_calendar_sha256"), _check_hash_column("version_sha256"),
        """EXISTS(
            SELECT 1 FROM market_calendars
            WHERE calendar_snapshot_id=NEW.calendar_snapshot_id
               OR evaluation_calendar_sha256=NEW.evaluation_calendar_sha256
               OR predecessor_id=NEW.predecessor_id
        )""",
        """(NEW.predecessor_id IS NOT NULL AND (
            NEW.predecessor_id=NEW.calendar_snapshot_id OR NOT EXISTS(
                SELECT 1 FROM market_calendars AS predecessor
                WHERE predecessor.calendar_snapshot_id=NEW.predecessor_id
                  AND predecessor.exchange=NEW.exchange AND predecessor.is_synthetic=NEW.is_synthetic
            )
        ))""",
    ]


def _guard_market_sync_batches():
    return [
        *_json_column_checks((*_MARKET_SCOPE_COLUMNS, "sync_batch_id", "synced_at")),
        *_json_column_checks(_SYNC_REPORT_COLUMNS, json_col="quality_report_payload"),
        _check_hash_column("batch_sha256"),
        "json_type(NEW.payload,'$.observations') IS NOT 'array'",
        "json_array_length(NEW.payload,'$.observations') NOT BETWEEN 1 AND 500",
        "json_type(NEW.quality_report_payload) IS NOT 'object'",
        "json_extract(NEW.quality_report_payload,'$.schema_version') IS NOT 'market-quality-report/0.1'",
        "json_type(NEW.quality_report_payload,'$.commit_eligible') IS NOT 'true'",
        "json_type(NEW.quality_report_payload,'$.observations_count') IS NOT 'integer'",
        """json_extract(NEW.quality_report_payload,'$.observations_count')
            IS NOT json_array_length(NEW.payload,'$.observations')""",
        "json_type(NEW.quality_report_payload,'$.quarantined_count') IS NOT 'integer'",
        "json_extract(NEW.quality_report_payload,'$.quarantined_count') IS NOT 0",
        "EXISTS(SELECT 1 FROM market_sync_batches WHERE sync_batch_id=NEW.sync_batch_id)",
        _same_calendar_from_json(),
    ]


def _guard_market_observations():
    same_batch_scope = " AND ".join(f"b.{field}=other.{field}" for field in _MARKET_SCOPE_COLUMNS)
    same_snapshot_scope = " AND ".join(
        f"b.{field}=json_extract(s.payload,'$.{field}')" for field in _MARKET_SCOPE_COLUMNS
    )
    new_synced = _sql_utc_key("NEW.synced_at")
    prior_synced = _sql_utc_key("p.synced_at")
    new_provider = _sql_utc_key("NEW.provider_available_at")
    prior_provider = _sql_utc_key("p.provider_available_at")
    snapshot_time = _sql_utc_key("s.available_at")
    return [
        *_json_column_checks((
            "observation_id", ("supersedes_observation_id", "predecessor_id"),
            "session_id", "session_date", "provider_available_at", "status",
        )),
        _check_hash_column("scope_key"),
        """NOT EXISTS(
            SELECT 1 FROM market_sync_batches AS b
                JOIN json_each(b.payload,'$.observations') AS entry
            WHERE b.sync_batch_id=NEW.sync_batch_id AND b.synced_at=NEW.synced_at
              AND CASE WHEN entry.type='object' THEN json(entry.value)=json(NEW.payload) ELSE 0 END
        )""",
        """EXISTS(
            SELECT 1 FROM market_observations
            WHERE observation_id=NEW.observation_id OR predecessor_id=NEW.predecessor_id
               OR (NEW.predecessor_id IS NULL AND predecessor_id IS NULL
                   AND scope_key=NEW.scope_key AND session_id=NEW.session_id)
        )""",
        # Compare authoritative batch scope as well as the stored SHA-256.
        # SQLite has no built-in SHA-256; Python verification recomputes it.
        f"""EXISTS(
            SELECT 1 FROM market_observations AS p
                JOIN market_sync_batches AS other ON other.sync_batch_id=p.sync_batch_id
                JOIN market_sync_batches AS b ON b.sync_batch_id=NEW.sync_batch_id
            WHERE p.session_id=NEW.session_id AND p.scope_key<>NEW.scope_key AND {same_batch_scope}
        )""",
        f"""(NEW.predecessor_id IS NOT NULL AND (
            NEW.predecessor_id=NEW.observation_id OR NOT EXISTS(
                SELECT 1 FROM market_observations AS p
                    JOIN market_sync_batches AS other ON other.sync_batch_id=p.sync_batch_id
                    JOIN market_sync_batches AS b ON b.sync_batch_id=NEW.sync_batch_id
                WHERE p.observation_id=NEW.predecessor_id AND p.scope_key=NEW.scope_key
                  AND p.session_id=NEW.session_id AND p.session_date=NEW.session_date
                  AND {same_batch_scope} AND {new_synced}>{prior_synced} AND {new_provider}>={prior_provider}
            )
        ))""",
        f"""EXISTS(
            SELECT 1 FROM frozen_market_snapshots AS s
                JOIN market_sync_batches AS b ON b.sync_batch_id=NEW.sync_batch_id
                JOIN json_each(s.payload,'$.requested_session_ids') AS covered
            WHERE s.instrument_id=b.instrument_id AND s.calendar_snapshot_id=b.calendar_snapshot_id
              AND {same_snapshot_scope} AND covered.value=NEW.session_id AND {new_synced}<={snapshot_time}
        )""",
    ]


def _guard_frozen_market_snapshots():
    return [
        *_json_column_checks((
            "market_snapshot_id", "instrument_id", "calendar_snapshot_id", "calendar_snapshot_sha256",
            "available_at", "manifest_sha256",
        )),
        *[f"json_type(NEW.payload,'$.{field}') IS NOT 'text'" for field in (
            "provider_id", "instrument_master_version", "currency", "price_return_type", "adjustment_method",
        )],
        "(json_type(NEW.payload,'$.is_synthetic') IS NOT 'true' AND json_type(NEW.payload,'$.is_synthetic') IS NOT 'false')",
        "json_type(NEW.payload,'$.requested_session_ids') IS NOT 'array'",
        _check_hash_column("manifest_sha256"),
        "EXISTS(SELECT 1 FROM frozen_market_snapshots WHERE market_snapshot_id=NEW.market_snapshot_id)",
        _same_calendar_from_json(),
    ]


def _create_schema(db):
    for statement in _MARKET_TABLES.values():
        db.execute(statement)
    db.execute("""CREATE UNIQUE INDEX market_observation_root
        ON market_observations(scope_key, session_id) WHERE predecessor_id IS NULL""")

    guards = (
        ("market_calendars", "market-calendar-version/0.1", _guard_market_calendars()),
        ("market_sync_batches", "market-sync-batch/0.1", _guard_market_sync_batches()),
        ("market_observations", None, _guard_market_observations()),
        ("frozen_market_snapshots", "review-market-snapshot/0.1", _guard_frozen_market_snapshots()),
    )
    for table, schema, guard in guards:
        for operation in ("UPDATE", "DELETE"):
            db.execute(f"""CREATE TRIGGER {table}_no_{operation.lower()}
                BEFORE {operation} ON {table} BEGIN SELECT RAISE(ABORT,'append_only'); END""")

        json_columns = ("payload", "quality_report_payload") if table == "market_sync_batches" else ("payload",)
        invalid = " OR ".join(
            f"typeof(NEW.{column}) IS NOT 'text' OR json_valid(NEW.{column}) IS NOT 1" for column in json_columns
        )
        checks = ["json_type(NEW.payload) IS NOT 'object'"]
        if schema is not None:
            checks.append(f"json_extract(NEW.payload,'$.schema_version') IS NOT '{schema}'")
        checks.extend(guard)
        rejected = "\n            OR ".join(checks)
        db.execute(f"""CREATE TRIGGER {table}_insert_guard
            BEFORE INSERT ON {table} WHEN CASE WHEN {invalid} THEN 1 ELSE
                {rejected}
            END BEGIN SELECT RAISE(ABORT,'market_ledger_insert_invalid'); END""")

    db.execute(f"PRAGMA user_version={_DB_VERSION}")


def _verify_schema(db):
    def schema(connection):
        return [tuple(row) for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        )]

    if db.execute("PRAGMA user_version").fetchone()[0] != _DB_VERSION:
        raise ValueError
    reference = sqlite3.connect(":memory:")
    try:
        _create_schema(reference)
        if schema(db) != schema(reference):
            raise ValueError
    finally:
        reference.close()

