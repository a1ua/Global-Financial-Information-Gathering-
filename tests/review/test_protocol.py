from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.review.predictions import (
    commit_frozen_prediction,
    list_prediction_family_chain,
    read_frozen_prediction,
    verify_prediction_ledger,
)
from market_intel.review.protocol import (
    EVALUATION_PROTOCOL_SCHEMA,
    FROZEN_PREDICTION_RECORD_SCHEMA,
    FROZEN_PREDICTION_SCHEMA,
    PREDICTION_FREEZE_RULES_VERSION,
    PREDICTION_RECEIPT_SCHEMA,
    SESSION_CALENDAR_SCHEMA,
    build_evaluation_protocol,
    build_session_calendar,
    plan_evaluation_window,
    validate_evaluation_protocol,
    validate_evaluation_window_plan,
    validate_frozen_prediction,
    validate_prediction_ledger_verification,
    validate_session_calendar,
)


_OPEN_RULE = "next_session_open_strictly_after_committed_at"
_CLOSE_RULE = "next_session_close_strictly_after_committed_at"
_CREATED = "2026-11-10T01:29:00Z"
_SEAL = "2026-11-10T01:31:00Z"
_TABLE_KEYS = {
    "evaluation_protocols": "protocol_sha256",
    "evaluation_calendars": "calendar_snapshot_sha256",
    "frozen_predictions": "id",
    "prediction_commit_receipts": "prediction_id",
}


class _NoEnvironment(dict):
    def __getitem__(self, name):
        raise AssertionError("environment read")

    __contains__ = __getitem__

    def get(self, name, default=None):
        raise AssertionError("environment read")

    def __iter__(self):
        raise AssertionError("environment read")


class _StrSubclass(str):
    pass


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


def _protocol(**changes):
    return build_evaluation_protocol({
        "schema_version": EVALUATION_PROTOCOL_SCHEMA,
        "protocol_id": "cn_daily_1",
        "protocol_version": "v1",
        "is_synthetic": False,
        "created_at": "2026-11-09T00:00:00Z",
        "start_rule": _OPEN_RULE,
        "horizon_sessions": 2,
        "direction_basis": "benchmark_relative",
        "target_instrument_id": "sse_000001",
        "benchmark_instrument_id": "sse_000300",
        "currency": "CNY",
        "price_return_type": "price_return",
        "adjustment_method": "unadjusted",
        "positive_threshold_bps": 100,
        "negative_threshold_bps": -100,
        "missing_data_policy": "mark_unavailable_no_zero_fill",
        "corporate_action_policy": "exclude_unadjusted_split_or_dividend",
        "overlap_policy": "count_independent_event_family_once",
        "scoring_formula_version": "ar-car-open-close/0.1",
        **changes,
    })


def _calendar(**changes):
    return build_session_calendar({
        "schema_version": SESSION_CALENDAR_SCHEMA,
        "calendar_snapshot_id": "sse_nov_10_12",
        "exchange": "SSE",
        "timezone": "Asia/Shanghai",
        "is_synthetic": False,
        "sessions": [
            {"session_id": f"sse_nov_{day}", "session_date": f"2026-11-{day}",
             "opens_at": f"2026-11-{day}T01:30:00Z", "closes_at": f"2026-11-{day}T07:00:00Z"}
            for day in (10, 11, 12)
        ],
        **changes,
    })


def _prediction(protocol, calendar, **changes):
    return {
        "schema_version": FROZEN_PREDICTION_SCHEMA,
        "prediction_id": "prediction_1",
        "prediction_family_id": "judgment_1",
        "event_family_id": "event_1",
        "event_version_ids": ["event_1_v1"],
        "evidence_ids": ["evidence_a", "evidence_b"],
        "cluster_version_id": None,
        "model_call_id": "call_" + "a" * 32,
        "created_at": _CREATED,
        "evidence_cutoff": "2026-11-10T01:27:00Z",
        "target_instrument_id": protocol["target_instrument_id"],
        "benchmark_instrument_id": protocol["benchmark_instrument_id"],
        "direction": "positive",
        "direction_basis": protocol["direction_basis"],
        "judgment_confidence": "medium",
        "reasoning": "公告与预期一致，风险仍待跟踪。",
        "counter_evidence": ["evidence_b"],
        "abstention_reason": None,
        "evaluation_protocol_id": protocol["protocol_id"],
        "evaluation_protocol_sha256": protocol["protocol_sha256"],
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "rules_version": PREDICTION_FREEZE_RULES_VERSION,
        "input_manifest_sha256": "b" * 64,
        "supersedes_prediction_id": None,
        "is_synthetic": protocol["is_synthetic"],
        **changes,
    }


def _receipt(prediction, committed_at=_SEAL):
    return {
        "schema_version": PREDICTION_RECEIPT_SCHEMA,
        "prediction_id": prediction["prediction_id"],
        "content_sha256": payload_sha256(prediction),
        "committed_at": committed_at,
    }


def _rehash(value, field, **changes):
    body = {key: val for key, val in value.items() if key != field} | changes
    return {**body, field: payload_sha256(body)}


def _file_snapshot(path):
    return path.read_bytes(), path.stat().st_mtime_ns


class ProtocolContractTests(unittest.TestCase):
    def setUp(self):
        self.protocol = _protocol()
        self.calendar = _calendar()
        self.prediction = _prediction(self.protocol, self.calendar)

    def test_protocol_builder_and_hash_enforce_both_directions_of_pairings(self):
        before = deepcopy(self.protocol)
        self.assertEqual(len(self.protocol), 20)
        self.assertEqual(build_evaluation_protocol(self.protocol), self.protocol)
        self.assertEqual(self.protocol, before)
        validate_evaluation_protocol(_protocol(
            protocol_id="cn_close_1", start_rule=_CLOSE_RULE, scoring_formula_version="ar-car-close-close/0.1",
            direction_basis="absolute_return", benchmark_instrument_id=None,
            adjustment_method="forward_adjusted", corporate_action_policy="use_adjusted_series",
        ))
        for changes in (
            {"start_rule": _CLOSE_RULE},
            {"scoring_formula_version": "ar-car-close-close/0.1"},
            {"direction_basis": "absolute_return"},
            {"benchmark_instrument_id": None},
            {"benchmark_instrument_id": self.protocol["target_instrument_id"]},
            {"adjustment_method": "backward_adjusted"},
            {"corporate_action_policy": "use_adjusted_series"},
            {"horizon_sessions": True},
            {"is_synthetic": 0},
            {"positive_threshold_bps": 10001},
            {"negative_threshold_bps": 1},
            {"protocol_id": "判断"},
            {"created_at": "２０２６-11-09T00:00:00Z"},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(ValueError):
                validate_evaluation_protocol(_rehash(self.protocol, "protocol_sha256", **changes))
        for invalid in ({**self.protocol, "protocol_sha256": "c" * 64},
                        _DictSubclass(self.protocol), {**self.protocol, "currency": _StrSubclass("CNY")}):
            with self.assertRaises(ValueError):
                build_evaluation_protocol(invalid)

    def test_calendar_hash_local_day_order_and_session_schema(self):
        self.assertEqual(len(self.calendar), 7)
        validate_session_calendar(self.calendar)
        self.assertEqual(build_session_calendar(self.calendar), self.calendar)
        sessions = self.calendar["sessions"]
        for invalid in (
            {**self.calendar, "calendar_snapshot_sha256": "c" * 64},
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="UTC "),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="No/SuchZone"),
            _rehash(self.calendar, "calendar_snapshot_sha256", is_synthetic=1),
            _rehash(self.calendar, "calendar_snapshot_sha256", sessions=sessions[::-1]),
            _rehash(self.calendar, "calendar_snapshot_sha256", sessions=_ListSubclass(sessions)),
            _rehash(self.calendar, "calendar_snapshot_sha256", sessions=[]),
        ):
            with self.assertRaises(ValueError):
                validate_session_calendar(invalid)
        for changes in (
            {"session_date": "2026-02-30"},
            {"session_date": "2026-11-１１"},
            {"session_id": sessions[1]["session_id"]},
            {"opens_at": sessions[0]["closes_at"]},
            {"opens_at": "2026-11-09T15:59:59Z"},
            {"closes_at": "2026-11-10T16:00:00Z"},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(ValueError):
                validate_session_calendar(_rehash(
                    self.calendar, "calendar_snapshot_sha256", sessions=[{**sessions[0], **changes}, *sessions[1:]],
                ))

    def test_prediction_required_fields_types_and_context(self):
        self.assertEqual(len(self.prediction), 26)
        validate_frozen_prediction(self.prediction)
        for changes in (
            {"evidence_cutoff": _SEAL},
            {"direction": "uncertain"},
            {"abstention_reason": "冲突证据不足"},
            {"counter_evidence": ["outside_evidence"]},
            {"counter_evidence": ["evidence_b", "evidence_b"]},
            {"evidence_ids": []},
            {"evidence_ids": ["evidence_b", "evidence_a"]},
            {"supersedes_prediction_id": self.prediction["prediction_id"]},
            {"direction_basis": "absolute_return"},
            {"benchmark_instrument_id": None},
            {"model_call_id": "call_" + "A" * 32},
            {"is_synthetic": 0},
            {"reasoning": "hidden_canary\n"},
            {"reasoning": "\ud800"},
            {"reasoning": "字" * 2001},
        ):
            with self.subTest(fields=tuple(changes)):
                with self.assertRaises(ValueError) as caught:
                    validate_frozen_prediction({**self.prediction, **changes})
                self.assertNotIn("hidden_canary", str(caught.exception))
        for key in ("direction", "judgment_confidence", "evaluation_protocol_sha256", "calendar_snapshot_id"):
            invalid = deepcopy(self.prediction)
            del invalid[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_frozen_prediction(invalid)

    def test_r04_commit_time_strictly_excludes_the_open_for_both_scoring_protocols(self):
        close = _protocol(protocol_id="cn_close_1", start_rule=_CLOSE_RULE,
                          scoring_formula_version="ar-car-close-close/0.1")
        sessions = self.calendar["sessions"]
        for protocol in (self.protocol, close):
            prediction = _prediction(protocol, self.calendar)
            for committed, expected, excluded in (
                ("2026-11-10T01:29:59.999999Z", sessions[:2], 0),
                ("2026-11-10T01:30:00Z", sessions[1:], 1),
                (_SEAL, sessions[1:], 1),
            ):
                with self.subTest(rule=protocol["start_rule"], committed=committed):
                    plan = plan_evaluation_window(prediction, _receipt(prediction, committed), protocol, self.calendar)
                    self.assertEqual(len(plan), 17)
                    self.assertEqual(plan["sessions"], expected)
                    self.assertEqual(plan["excluded_pre_commit_sessions_count"], excluded)
                    self.assertEqual(plan["status"], "planned")
                    validate_evaluation_window_plan(plan)
        for committed, expected in (("2026-11-11T01:30:00Z", sessions[2:]),
                                    ("2026-11-12T07:00:00Z", [])):
            plan = plan_evaluation_window(self.prediction, _receipt(self.prediction, committed),
                                          self.protocol, self.calendar)
            self.assertEqual(plan["status"], "pending_insufficient_calendar")
            self.assertEqual(plan["sessions"], expected)

    def test_window_scoring_buckets_and_dependency_hashes(self):
        for direction, bucket in (
            ("positive", "directional"), ("negative", "directional"),
            ("neutral", "neutral_or_mixed"), ("mixed", "neutral_or_mixed"), ("uncertain", "abstained"),
        ):
            with self.subTest(direction=direction):
                prediction = {**self.prediction, "direction": direction,
                              "abstention_reason": "待澄清" if direction == "uncertain" else None}
                plan = plan_evaluation_window(prediction, _receipt(prediction), self.protocol, self.calendar)
                self.assertEqual(plan["scoring_bucket"], bucket)
        receipt = _receipt(self.prediction)
        for invalid in (
            {**receipt, "content_sha256": "c" * 64}, {**receipt, "prediction_id": "other"},
            {**receipt, "committed_at": "2026-11-10T01:28:00Z"}, {**receipt, "extra": "hidden_canary"},
        ):
            with self.assertRaises(ValueError):
                plan_evaluation_window(self.prediction, invalid, self.protocol, self.calendar)
        for changes in (
            {"status": "pending_insufficient_calendar"},
            {"sessions": []},
            {"sessions": self.calendar["sessions"][:2]},
            {"excluded_pre_commit_sessions_count": False},
            {"horizon_sessions": 1},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(ValueError):
                validate_evaluation_window_plan({**plan, **changes})


class PredictionLedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="b54-review-"))).resolve()
        self.review_dir = self.root / "review #"
        self.db = self.review_dir / "review-predictions.db"
        self.protocol = _protocol()
        self.calendar = _calendar()
        self.prediction = _prediction(self.protocol, self.calendar)

    def commit(self, prediction=None, protocol=None, calendar=None, **time):
        return commit_frozen_prediction(
            self.review_dir,
            self.prediction if prediction is None else prediction,
            self.protocol if protocol is None else protocol,
            self.calendar if calendar is None else calendar,
            **(time if time else {"committed_at": _SEAL}),
        )

    def correction(self, identity="prediction_2", **changes):
        return {**self.prediction, "prediction_id": identity, "supersedes_prediction_id": "prediction_1", **changes}

    def test_phase_one_is_durable_before_clock_and_unsealed_retry_is_idempotent(self):
        self.review_dir.mkdir()
        self.db.touch()
        empty = _file_snapshot(self.db)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("empty file opened for verification")):
            with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                verify_prediction_ledger(self.review_dir)
        self.assertEqual(_file_snapshot(self.db), empty)
        clock_samples = []

        def clock_after_payload_commit():
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM frozen_predictions").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM prediction_commit_receipts").fetchone()[0], 0)
            clock_samples.append(True)
            return datetime(2026, 11, 10, 1, 28, tzinfo=timezone.utc)

        with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
            self.commit(clock=clock_after_payload_commit)
        self.assertEqual(clock_samples, [True])
        counts = verify_prediction_ledger(self.review_dir)
        self.assertEqual((counts["predictions_count"], counts["sealed_receipts_count"], counts["all_sealed"]),
                         (1, 0, False))
        self.assertEqual(list_prediction_family_chain(self.review_dir, "judgment_1"), [])
        self.assertIsNone(read_frozen_prediction(self.review_dir, "prediction_1"))
        with self.assertRaisesRegex(ValueError, "^prediction_predecessor_invalid$"):
            self.commit(self.correction())
        sealed = self.commit()
        self.assertEqual(set(sealed), {"schema_version", "prediction", "receipt", "window_plan", "content_sha256"})
        self.assertEqual(sealed["schema_version"], FROZEN_PREDICTION_RECORD_SCHEMA)
        self.assertEqual(sealed["receipt"], _receipt(self.prediction))
        self.assertEqual(sealed["content_sha256"], payload_sha256(self.prediction))
        self.assertEqual(sealed["window_plan"]["sessions"], self.calendar["sessions"][1:])
        frozen = _file_snapshot(self.db)
        self.assertEqual(self.commit(clock=lambda: self.fail("sealed retry resampled")), sealed)
        self.assertEqual(self.commit(committed_at="2026-11-13T00:00:00Z"), sealed)
        self.assertEqual(_file_snapshot(self.db), frozen)
        self.assertEqual(read_frozen_prediction(self.review_dir, "prediction_1"), sealed)

    def test_commit_rejects_missing_and_cross_bound_inputs_before_writing(self):
        missing = dict(self.prediction)
        del missing["reasoning"]
        future = _protocol(created_at=_SEAL)
        mismatch = _calendar(calendar_snapshot_id="other_calendar")
        cases = (
            (missing, self.protocol, self.calendar),
            (_prediction(future, self.calendar), future, self.calendar),
            (self.prediction, self.protocol, mismatch),
            ({**self.prediction, "target_instrument_id": "other_target"}, self.protocol, self.calendar),
            ({**self.prediction, "is_synthetic": True}, self.protocol, self.calendar),
            ({**self.prediction, "evaluation_protocol_id": "other_protocol"}, self.protocol, self.calendar),
        )
        for prediction, protocol, calendar in cases:
            with self.assertRaises(ValueError):
                self.commit(prediction, protocol, calendar)
            self.assertFalse(self.review_dir.exists())

    def test_explicit_commit_time_is_validated_before_creating_ledger(self):
        cases = (
            ("invalid-time", "prediction_clock_invalid"),
            ("2026-11-10T09:31:00+08:00", "prediction_clock_invalid"),
            (12345, "prediction_clock_invalid"),
            (_StrSubclass(_SEAL), "prediction_clock_invalid"),
            ("2026-11-10T01:28:59.999999Z", "prediction_clock_regressed"),
        )
        for committed_at, error in cases:
            with self.subTest(committed_at=committed_at):
                with self.assertRaisesRegex(ValueError, f"^{error}$"):
                    self.commit(committed_at=committed_at)
                self.assertFalse(self.review_dir.exists())
        self.assertEqual(self.commit(committed_at=_CREATED)["receipt"], _receipt(self.prediction, _CREATED))

    def test_sealed_retry_validates_explicit_time_and_preserves_receipt(self):
        sealed = self.commit()
        frozen = _file_snapshot(self.db)
        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
            self.commit(committed_at="invalid-time")
        with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
            self.commit(committed_at="2026-11-10T01:28:59.999999Z")
        self.assertEqual(self.commit(committed_at="2026-11-10T01:31:01Z"), sealed)
        self.assertEqual(_file_snapshot(self.db), frozen)

    def test_correction_chain_freezes_context_and_does_not_fork(self):
        first = self.commit()
        with self.assertRaisesRegex(ValueError, "^prediction_id_conflict$"):
            self.commit({**self.prediction, "reasoning": "修改已封存内容"})
        changed_protocol = _protocol(protocol_id="other_protocol", target_instrument_id="other_target")
        changed_calendar = _calendar(calendar_snapshot_id="other_calendar")
        correction_identity = {"prediction_id": "prediction_2", "supersedes_prediction_id": "prediction_1"}
        for pred, protocol, calendar in (
            (self.correction(event_family_id="other_event"), self.protocol, self.calendar),
            (self.correction(prediction_family_id="other_family"), self.protocol, self.calendar),
            (_prediction(changed_protocol, self.calendar, **correction_identity), changed_protocol, self.calendar),
            (_prediction(self.protocol, changed_calendar, **correction_identity), self.protocol, changed_calendar),
        ):
            with self.assertRaisesRegex(ValueError, "^prediction_predecessor_invalid$"):
                self.commit(pred, protocol, calendar)
        frozen = _file_snapshot(self.db)
        rejected = self.correction("rejected_correction")
        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
            self.commit(rejected, committed_at="invalid-time")
        with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
            self.commit(rejected, committed_at="2026-11-10T01:30:59.999999Z")
        self.assertEqual(_file_snapshot(self.db), frozen)
        self.assertEqual(list_prediction_family_chain(self.review_dir, "judgment_1"), [first])
        correction = self.correction(reasoning="更新后的判断", direction="negative")
        second = self.commit(correction, committed_at="2026-11-10T01:31:01Z")
        with self.assertRaisesRegex(ValueError, "^prediction_predecessor_invalid$"):
            self.commit(self.correction("fork"))
        third = self.commit(self.correction("prediction_3", supersedes_prediction_id="prediction_2"),
                            committed_at="2026-11-10T01:31:01Z")
        self.assertEqual(read_frozen_prediction(self.review_dir, "prediction_1"), first)
        self.assertEqual(list_prediction_family_chain(self.review_dir, "judgment_1"), [first, second, third])
        receipt = verify_prediction_ledger(self.review_dir)
        self.assertEqual((receipt["predictions_count"], receipt["prediction_families_count"],
                          receipt["event_families_count"], receipt["corrections_count"]), (3, 1, 1, 2))

    def test_sql_guards_block_update_delete_replace_and_a_second_root(self):
        self.commit()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA recursive_triggers=OFF")
            for table, key in _TABLE_KEYS.items():
                with self.subTest(table=table):
                    for command in (
                        f"UPDATE {table} SET {key}={key}",
                        f"DELETE FROM {table}",
                        f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
                    ):
                        with self.assertRaises(sqlite3.IntegrityError), db:
                            db.execute(command)
                    with self.assertRaises(sqlite3.OperationalError), db:
                        db.execute(f"INSERT OR REPLACE INTO {table}(rowid) VALUES (1)")
            replacement = {**self.prediction, "prediction_id": "new_root"}
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute("INSERT OR REPLACE INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)", (
                    replacement["prediction_id"], replacement["prediction_family_id"], replacement["event_family_id"],
                    None, self.protocol["protocol_sha256"], self.calendar["calendar_snapshot_sha256"],
                    payload_sha256(replacement), canonical_json(replacement),
                ))
        self.assertEqual(verify_prediction_ledger(self.review_dir)["predictions_count"], 1)

    def test_schema_and_content_drift_are_detected_even_if_the_other_is_intact(self):
        self.commit()
        with closing(sqlite3.connect(self.db)) as db, db:
            name, sql = db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND tbl_name='frozen_predictions'"
                " AND upper(sql) LIKE '%BEFORE UPDATE%'",
            ).fetchone()
            db.execute(f'DROP TRIGGER "{name}"')
        with self.assertRaises(ValueError):
            verify_prediction_ledger(self.review_dir)
        with closing(sqlite3.connect(self.db)) as db, db:
            altered = {**self.prediction, "reasoning": "绕过触发器修改内容"}
            db.execute("UPDATE frozen_predictions SET payload=? WHERE id=?",
                       (canonical_json(altered), self.prediction["prediction_id"]))
            db.execute(sql)
        with self.assertRaises(ValueError):
            verify_prediction_ledger(self.review_dir)

    def test_verification_counts_and_read_paths_have_no_side_effects(self):
        first = self.commit()
        before = _file_snapshot(self.db)
        with patch.object(os, "environ", _NoEnvironment()):
            reply = verify_prediction_ledger(self.review_dir)
            self.assertEqual(read_frozen_prediction(self.review_dir, "prediction_1"), first)
            self.assertEqual(list_prediction_family_chain(self.review_dir, "judgment_1"), [first])
        self.assertEqual(_file_snapshot(self.db), before)
        self.assertEqual(list(self.review_dir.iterdir()), [self.db])
        self.assertEqual(len(reply), 14)
        self.assertEqual((reply["synthetic_count"], reply["real_count"], reply["sealed_receipts_count"]), (0, 1, 1))
        validate_prediction_ledger_verification(reply)
        for changes in (
            {"all_sealed": False}, {"sealed_receipts_count": 0}, {"sealed_receipts_count": 2},
            {"real_count": 0}, {"synthetic_count": 1}, {"prediction_families_count": 2},
            {"event_families_count": 0}, {"event_families_count": 2}, {"db_schema_version": True},
            {"read_only": 1}, {"network_called": 0}, {"all_sealed": 1},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(ValueError):
                validate_prediction_ledger_verification({**reply, **changes})

    def test_header_and_each_sidecar_are_checked_before_sqlite_connect(self):
        self.commit()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.db.with_name(self.db.name + suffix)
            sidecar.write_bytes(b"sidecar canary")
            before = _file_snapshot(sidecar)
            with self.subTest(sidecar=suffix):
                self.assert_read_rejected_before_connect(self.review_dir)
                self.assertEqual(_file_snapshot(sidecar), before)
            sidecar.unlink()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = _file_snapshot(self.db)
        self.assertEqual(before[0][18:20], b"\x02\x02")
        self.assert_read_rejected_before_connect(self.review_dir)
        self.assertEqual(_file_snapshot(self.db), before)
        self.assertEqual(list(self.review_dir.iterdir()), [self.db])

    def assert_read_rejected_before_connect(self, review_dir):
        with patch.object(sqlite3, "connect", side_effect=AssertionError("SQLite opened past preflight")):
            for read in (
                lambda: verify_prediction_ledger(review_dir),
                lambda: read_frozen_prediction(review_dir, "prediction_1"),
                lambda: list_prediction_family_chain(review_dir, "judgment_1"),
            ):
                with self.assertRaises(ValueError):
                    read()

    def link_directory(self, target, link):
        if os.name == "nt":
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, "could not create NTFS junction fixture")
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)

    def test_unc_live_and_dangling_links_are_rejected(self):
        self.commit()
        alias = self.root / "alias"
        self.link_directory(self.review_dir, alias)
        self.assert_read_rejected_before_connect(alias)
        self.assert_read_rejected_before_connect("//server/share")
        junction_target = self.root / "temporary_target"
        junction_target.mkdir()
        sidecar = self.db.with_name(self.db.name + "-journal")
        self.link_directory(junction_target, sidecar)
        junction_target.rmdir()
        self.assert_read_rejected_before_connect(self.review_dir)

    def invoke_cli(self, *argv):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(os, "environ", _NoEnvironment()), \
                patch.object(cli.argparse, "ArgumentParser", side_effect=AssertionError("argparse used")), \
                patch.object(cli.getopt, "getopt", side_effect=AssertionError("getopt used")):
            code = cli.main([str(arg) for arg in argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_cli_failure(self, expected, *argv):
        code, stdout, stderr = self.invoke_cli(*argv)
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr), {"status": "failed", "error_type": "ValueError", "reason": expected})

    def test_cli_strict_json_and_protocol_freeze(self):
        path = self.root / "protocol.json"
        spec = {key: value for key, value in self.protocol.items() if key != "protocol_sha256"}
        body = canonical_json(spec).encode("utf-8")
        max_bytes = 1024 * 1024
        path.write_bytes(body + b" " * (max_bytes - len(body)))
        before = _file_snapshot(path)
        code, stdout, stderr = self.invoke_cli("freeze-evaluation-protocol", "--input", path)
        self.assertEqual((code, stderr, json.loads(stdout)), (0, "", self.protocol))
        self.assertEqual(_file_snapshot(path), before)
        for body in (
            body + b" " * max_bytes, b'{"x":0,"x":1}', b'{"x":NaN}', b'{"x":Infinity}', b"\xff",
            canonical_json({**self.protocol, "protocol_sha256": "c" * 64}).encode("utf-8"),
        ):
            path.write_bytes(body)
            self.assert_cli_failure("evaluation_protocol_invalid", "freeze-evaluation-protocol", "--input", path)
        self.assert_cli_failure("evaluation_protocol_invalid", "freeze-evaluation-protocol", "--unknown")
        self.assert_cli_failure("prediction_ledger_invalid", "verify-prediction-ledger", "--review-dir", "//server/share")

    def test_cli_commit_verify_and_overlap_rejection(self):
        paths = [self.root / f"{name}.json" for name in ("protocol", "calendar", "prediction")]
        for path, value in zip(paths, (self.protocol, self.calendar, self.prediction)):
            path.write_text(canonical_json(value), encoding="utf-8")
        before = [_file_snapshot(path) for path in paths]
        inputs = ["--protocol", paths[0], "--calendar", paths[1], "--prediction", paths[2],
                  "--committed-at", _SEAL]
        self.assert_cli_failure("prediction_commit_invalid", "commit-prediction", "--review-dir", self.root, *inputs)
        self.assertFalse((self.root / self.db.name).exists())
        self.assert_cli_failure("prediction_commit_invalid", "commit-prediction", "--review-dir", paths[0], *inputs)
        code, stdout, stderr = self.invoke_cli("commit-prediction", "--review-dir", self.review_dir, *inputs)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout), read_frozen_prediction(self.review_dir, "prediction_1"))
        code, stdout, stderr = self.invoke_cli("verify-prediction-ledger", "--review-dir", self.review_dir)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout), verify_prediction_ledger(self.review_dir))
        self.assertEqual([_file_snapshot(path) for path in paths], before)
