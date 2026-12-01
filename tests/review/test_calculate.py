"""Developer regressions for exact REV-02 evaluation and the append-only result ledger."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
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
from market_intel.review import calculate
from market_intel.review.calculate import (
    RESULTS_LEDGER_FILENAME,
    calculate_review_result,
    compute_review_input_manifest_sha256,
    evaluate_and_record_prediction,
    list_prediction_review_chain,
    read_review_result,
    validate_review_evaluation_outcome,
    validate_review_result,
    validate_review_results_verification,
    verify_review_results_ledger,
)
from market_intel.review.maturity import REVIEW_MARKET_SNAPSHOT_SCHEMA, build_review_market_snapshot
from market_intel.review.predictions import commit_frozen_prediction

from .test_protocol import (
    _CLOSE_RULE,
    _NoEnvironment,
    _SEAL,
    _calendar,
    _file_snapshot,
    _prediction,
    _protocol,
    _receipt,
)


_AS_OF = "2026-11-12T08:00:00Z"
_EARLY = "2026-11-12T06:59:59.999999Z"
_CALC_AT = "2026-11-12T08:00:01Z"
_REV_AT = "2026-11-12T08:00:02Z"


def _snapshot(protocol, calendar, leg, prices, *, id_suffix="v1", days=(11, 12), issues=()):
    bars = []
    derived = list(issues)
    for day, (opens, closes) in zip(days, prices, strict=True):
        identity = f"sse_nov_{day}"
        if closes is None:
            continue
        bars.append({
            "bar_version_id": f"{leg}_{day}_{id_suffix}",
            "session_id": identity,
            "session_date": f"2026-11-{day}",
            "available_at": f"2026-11-{day}T07:00:00Z",
            "open": opens,
            "high": "999999999999",
            "low": "0.00000001",
            "close": closes,
            "corporate_action_flag": "none",
        })
        if opens is None:
            derived.append((identity, "missing_open"))
    return build_review_market_snapshot({
        "schema_version": REVIEW_MARKET_SNAPSHOT_SCHEMA,
        "market_snapshot_id": f"{leg}_{id_suffix}",
        "instrument_id": protocol[f"{leg}_instrument_id"],
        "is_synthetic": protocol["is_synthetic"],
        "available_at": f"2026-11-{days[-1]}T07:00:00Z",
        "provider_id": "synthetic_prices",
        "instrument_master_version": "synthetic_master_v1",
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "currency": protocol["currency"],
        "price_return_type": protocol["price_return_type"],
        "adjustment_method": protocol["adjustment_method"],
        "requested_session_ids": [f"sse_nov_{day}" for day in days],
        "bars": bars,
        "session_issues": [
            {"session_id": day, "issue_code": issue} for day, issue in sorted(derived)
        ],
    })


class ReviewCalculationTests(unittest.TestCase):
    def calculate_absolute(self, prices, *, direction="positive", **changes):
        protocol = _protocol(
            is_synthetic=True, direction_basis="absolute_return", benchmark_instrument_id=None,
            horizon_sessions=len(prices), **changes,
        )
        calendar = _calendar(is_synthetic=True)
        prediction = _prediction(
            protocol, calendar, direction=direction,
            abstention_reason="synthetic abstention" if direction == "uncertain" else None,
        )
        target = _snapshot(protocol, calendar, "target", prices, days=(11, 12)[:len(prices)])
        return calculate_review_result(
            prediction, _receipt(prediction), protocol, calendar, target,
            as_of=_AS_OF, calculated_at=_CALC_AT, review_result_id="result_fraction",
        )

    def test_exact_relative_segments_and_input_manifest(self):
        protocol = _protocol(is_synthetic=True)
        calendar = _calendar(is_synthetic=True)
        prediction = _prediction(protocol, calendar)
        receipt = _receipt(prediction)
        target = _snapshot(protocol, calendar, "target", [("3", "4"), ("50", "5")])
        benchmark = _snapshot(protocol, calendar, "benchmark", [("3", "3"), ("50", "4")])
        inputs = (prediction, receipt, protocol, calendar, target, benchmark)
        before = deepcopy(inputs)
        with patch.object(os, "environ", _NoEnvironment()):
            result = calculate_review_result(
                *inputs, as_of=_AS_OF, calculated_at=_CALC_AT, review_result_id="result_1",
            )
            validate_review_result(result)
        self.assertEqual(inputs, before)
        self.assertEqual(result["state"], "evaluated")
        self.assertEqual(result["target_return"], "0.58333333")
        self.assertEqual(result["benchmark_return"], "0.33333333")
        self.assertEqual(result["car"], "0.25000000")
        self.assertIs(result["direction_hit"], True)
        self.assertEqual(result["overlap_event_family_ids"], [prediction["event_family_id"]])
        self.assertEqual(
            [(item["basis"], item["target_return"], item["benchmark_return"], item["abnormal_return"])
             for item in result["segments"]],
            [("open_to_close", "0.33333333", "0.00000000", "0.33333333"),
             ("close_to_close", "0.25000000", "0.33333333", "-0.08333333")],
        )
        manifest_fields = (
            "algorithm_version", "benchmark_market_snapshot_id", "benchmark_market_snapshot_sha256",
            "calendar_snapshot_id", "calendar_snapshot_sha256", "committed_at",
            "evaluation_protocol_id", "evaluation_protocol_sha256", "prediction_content_sha256",
            "prediction_id", "target_market_snapshot_id", "target_market_snapshot_sha256",
        )
        manifest = {key: result[key] for key in manifest_fields}
        expected = payload_sha256(manifest)
        self.assertEqual(result["input_manifest_sha256"], expected)
        self.assertEqual(compute_review_input_manifest_sha256(result), expected)
        self.assertEqual(compute_review_input_manifest_sha256(manifest), expected)

    def test_close_close_uses_only_closes_and_adds_an_exit_session(self):
        protocol = _protocol(
            is_synthetic=True, start_rule=_CLOSE_RULE, scoring_formula_version="ar-car-close-close/0.1",
            direction_basis="absolute_return", benchmark_instrument_id=None,
        )
        calendar = _calendar(is_synthetic=True)
        prediction = _prediction(protocol, calendar)
        target = _snapshot(
            protocol, calendar, "target", [(None, "4"), (None, "5"), (None, "6")],
            days=(10, 11, 12),
        )
        result = calculate_review_result(
            prediction, _receipt(prediction, "2026-11-10T01:29:59Z"), protocol, calendar, target,
            as_of=_AS_OF, calculated_at=_CALC_AT, review_result_id="result_close",
        )
        self.assertEqual((result["start_session_id"], result["end_session_id"]), ("sse_nov_10", "sse_nov_12"))
        self.assertEqual(
            [(item["session_id"], item["basis"], item["abnormal_return"]) for item in result["segments"]],
            [("sse_nov_11", "close_to_close", "0.25000000"), ("sse_nov_12", "close_to_close", "0.20000000")],
        )
        self.assertEqual(result["car"], "0.45000000")
        self.assertIsNone(result["benchmark_return"])
        self.assertTrue(all(segment["benchmark_bar_version_id"] is None for segment in result["segments"]))

    def test_bankers_rounding_and_sum_before_rounding(self):
        cases = (
            ("200000001", "positive", "0.00000000"),
            ("199999999", "negative", "0.00000000"),
            ("200000003", "positive", "0.00000002"),
            ("199999997", "negative", "-0.00000002"),
        )
        for close, direction, expected in cases:
            with self.subTest(close=close):
                result = self.calculate_absolute(
                    [("200000000", close)], direction=direction,
                    positive_threshold_bps=0, negative_threshold_bps=0,
                )
                self.assertEqual(result["car"], expected)
                self.assertIs(result["direction_hit"], True)
        result = self.calculate_absolute([("200000000", "200000001"), (None, "200000002")])
        self.assertEqual([item["abnormal_return"] for item in result["segments"]], ["0.00000000"] * 2)
        self.assertEqual(result["car"], "0.00000001")

    def test_thresholds_use_exact_car_and_direction_strictness(self):
        cases = (
            ("positive", "101000000", 100, -100, "0.01000000", True),
            ("positive", "100999999.99999999", 100, -100, "0.01000000", False),
            ("negative", "99000000", 100, -100, "-0.01000000", True),
            ("negative", "99000000.00000001", 100, -100, "-0.01000000", False),
            ("positive", "100000000", 0, 0, "0.00000000", False),
            ("negative", "100000000", 0, 0, "0.00000000", False),
            ("positive", "99000000", 0, 0, "-0.01000000", False),
            ("negative", "101000000", 0, 0, "0.01000000", False),
        )
        for direction, close, positive, negative, car, hit in cases:
            with self.subTest(direction=direction, close=close, threshold=(positive, negative)):
                result = self.calculate_absolute(
                    [("100000000", close)], direction=direction,
                    positive_threshold_bps=positive, negative_threshold_bps=negative,
                )
                self.assertEqual(result["car"], car)
                self.assertIs(result["direction_hit"], hit)

    def test_nondirectional_results_keep_returns_without_direction_hit(self):
        for direction, bucket in (("neutral", "neutral_or_mixed"), ("mixed", "neutral_or_mixed"),
                                  ("uncertain", "abstained")):
            with self.subTest(direction=direction):
                result = self.calculate_absolute([("100", "111")], direction=direction)
                self.assertEqual((result["scoring_bucket"], result["car"]), (bucket, "0.11000000"))
                self.assertIsNone(result["direction_hit"])

    def test_result_validator_rejects_invalid_shape_binding_and_types(self):
        result = self.calculate_absolute([("100", "111")])
        for changes in (
            {"car": "-0.00000000"}, {"car": "０.11000000"}, {"car": "0.1100000"},
            {"direction_hit": 1}, {"direction_hit": None}, {"scoring_bucket": "abstained"},
            {"overlap_event_family_ids": []}, {"benchmark_return": "0.00000000"},
            {"benchmark_market_snapshot_id": "some_benchmark"}, {"state": "pending"},
            {"segments": []}, {"supersedes_review_result_id": result["review_result_id"]},
            {"horizon_sessions": True}, {"start_session_id": "other_session"},
            {"calculated_at": _EARLY}, {"target_market_snapshot_sha256": "0" * 64},
            {"prediction_id": "canary\ud800"},
            {"segments": [{**result["segments"][0], "basis": "close_to_close"}]},
            {"segments": [{**result["segments"][0], "abnormal_return": "0.00000000"}]},
        ):
            with self.subTest(fields=tuple(changes)), self.assertRaises(ValueError):
                validate_review_result(result | changes)


class ReviewResultsLedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary)
        self.review = self.root / "review"
        self.database = self.review / RESULTS_LEDGER_FILENAME
        self.predictions = self.review / "review-predictions.db"
        self.protocol = _protocol(is_synthetic=True)
        self.calendar = _calendar(is_synthetic=True)
        self.prediction = _prediction(self.protocol, self.calendar)
        commit_frozen_prediction(self.review, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        self.target = self.snapshot("target", [("100", "105"), ("106", "110")])
        self.benchmark = self.snapshot("benchmark", [("100", "100"), ("100", "100")])
        self.revised = self.snapshot("target", [("100", "101"), ("101", "99")], id_suffix="v2")

    def snapshot(self, leg, prices, **kwargs):
        return _snapshot(self.protocol, self.calendar, leg, prices, **kwargs)

    def evaluate(self, **changes):
        options = {
            "as_of": _AS_OF,
            "calculated_at": _CALC_AT,
            "review_result_id": "first",
            "target_snapshot": self.target,
            "benchmark_snapshot": self.benchmark,
        } | changes
        return evaluate_and_record_prediction(self.review, self.prediction["prediction_id"], **options)

    def revise(self, **changes):
        return self.evaluate(**({
            "calculated_at": _REV_AT,
            "review_result_id": "second",
            "target_snapshot": self.revised,
            "evaluation_kind": "revision_recalculation",
            "supersedes_review_result_id": "first",
        } | changes))

    def test_pending_rows_and_cli_exit_two_leave_results_database_absent(self):
        early = self.evaluate(as_of=_EARLY, target_snapshot=None, benchmark_snapshot=None)
        self.assertEqual(early["maturity_entry"]["reason_codes"], ["window_not_closed"])
        delayed_target = self.snapshot(
            "target", [("100", "105"), (None, None)],
            issues=(("sse_nov_12", "provider_delayed"),),
        )
        delayed = self.evaluate(target_snapshot=delayed_target)
        self.assertEqual(delayed["maturity_entry"]["reason_codes"], ["target_provider_delayed"])
        for outcome in (early, delayed):
            validate_review_evaluation_outcome(outcome)
            self.assertEqual(outcome["status"], "pending_not_recorded")
            self.assertIs(outcome["persisted"], False)
            self.assertIs(outcome["idempotent_replay"], False)
            self.assertIsNone(outcome["review_result"])
        code, stdout, stderr = self.run_cli([
            "evaluate-prediction", "--review-dir", str(self.review),
            "--prediction-id", self.prediction["prediction_id"], "--review-result-id", "first",
            "--as-of", _EARLY, "--calculated-at", _CALC_AT,
        ])
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout), early)
        self.assertFalse(self.database.exists())

    def test_unavailable_and_excluded_are_persisted_without_scores(self):
        target = self.snapshot("target", [(None, "105"), ("106", "110")])
        first = self.evaluate(target_snapshot=target)
        suspended = self.snapshot(
            "target", [(None, None), ("106", "110")],
            id_suffix="suspended", issues=(("sse_nov_11", "suspended"),),
        )
        revised = self.revise(target_snapshot=suspended)
        for outcome, state in ((first, "unavailable"), (revised, "excluded")):
            validate_review_evaluation_outcome(outcome)
            result = outcome["review_result"]
            self.assertEqual(result["state"], state)
            self.assertEqual(result["segments"], [])
            self.assertEqual(result["reason_codes"], outcome["maturity_entry"]["reason_codes"])
            for field in ("target_return", "benchmark_return", "car", "direction_hit"):
                self.assertIsNone(result[field])
        verified = verify_review_results_ledger(self.review)
        self.assertEqual((verified["unavailable_count"], verified["excluded_count"]), (1, 1))

    def test_pretransaction_arguments_snapshot_binding_and_clock_errors(self):
        before = _file_snapshot(self.predictions)
        cases = (
            ({"calculated_at": "nonutc"}, "review_clock_invalid"),
            ({"calculated_at": _EARLY}, "review_clock_regressed"),
            ({"calculated_at": 0}, "review_clock_invalid"),
            ({"as_of": "2026-11-10T01:30:59Z"}, "review_as_of_before_commit"),
            ({"target_snapshot": None}, "review_evaluation_invalid"),
            ({"target_snapshot": self.benchmark}, "review_evaluation_invalid"),
            ({"target_snapshot": self.snapshot("target", [("100", "105")], days=(11,))},
             "review_evaluation_invalid"),
            ({"evaluation_kind": "revision_recalculation", "supersedes_review_result_id": "unknown"},
             "review_predecessor_invalid"),
        )
        for options, reason in cases:
            with self.subTest(fields=tuple(options)), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.evaluate(**options)
            self.assertFalse(self.database.exists())
        self.assertEqual(_file_snapshot(self.predictions), before)

    def test_append_replay_and_revision_conflicts(self):
        first = self.evaluate()["review_result"]
        after_first = _file_snapshot(self.database)
        replay = self.evaluate(as_of=_REV_AT, calculated_at=_REV_AT)
        self.assertIs(replay["idempotent_replay"], True)
        self.assertEqual(replay["review_result"], first)
        self.assertEqual(_file_snapshot(self.database), after_first)
        for options, reason in (
            ({"calculated_at": "invalid"}, "review_clock_invalid"),
            ({"review_result_id": "duplicate"}, "review_input_already_evaluated"),
            ({"target_snapshot": self.revised}, "review_result_id_conflict"),
            ({"review_result_id": "different_root", "target_snapshot": self.revised}, "review_first_evaluation_exists"),
        ):
            with self.subTest(fields=tuple(options)), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.evaluate(**options)
        with self.assertRaisesRegex(ValueError, "^review_clock_regressed$"):
            self.revise(calculated_at=_AS_OF)
        self.assertEqual(_file_snapshot(self.database), after_first)

        second = self.revise()["review_result"]
        self.assertEqual(second["supersedes_review_result_id"], "first")
        self.assertNotEqual(second["input_manifest_sha256"], first["input_manifest_sha256"])
        self.assertNotEqual(second["car"], first["car"])
        self.assertEqual(self.revise()["review_result"], second)
        with self.assertRaisesRegex(ValueError, "^review_clock_regressed$"):
            self.revise(calculated_at=_AS_OF)

        third_snapshot = self.snapshot("target", [("100", "107"), ("107", "112")], id_suffix="v3")
        after_second = _file_snapshot(self.database)
        with self.assertRaisesRegex(ValueError, "^review_predecessor_invalid$"):
            self.revise(target_snapshot=third_snapshot, review_result_id="fork")
        self.assertEqual(_file_snapshot(self.database), after_second)
        third = self.revise(
            target_snapshot=third_snapshot, review_result_id="third", supersedes_review_result_id="second",
        )["review_result"]
        self.assertEqual(read_review_result(self.review, "first"), first)
        self.assertEqual(
            list_prediction_review_chain(self.review, self.prediction["prediction_id"]), [first, second, third],
        )

    def test_append_only_triggers_also_block_external_replace(self):
        self.evaluate()
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA recursive_triggers=OFF")
            for table, field in (("review_market_snapshots", "manifest_sha256"), ("review_results", "id")):
                for query in (f"UPDATE {table} SET {field}={field}", f"DELETE FROM {table}",
                              f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}"):
                    with self.subTest(table=table, operation=query.split()[0]):
                        with self.assertRaises(sqlite3.IntegrityError):
                            db.execute(query)
            db.rollback()
        self.assertEqual(verify_review_results_ledger(self.review)["results_count"], 1)

    def replace_result_payload_for_tamper_test(self, result):
        with closing(sqlite3.connect(self.database)) as db, db:
            triggers = list(db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='review_results' "
                "AND instr(upper(sql), 'BEFORE UPDATE') > 0"
            ))
            self.assertEqual(len(triggers), 1)
            (name, ddl), = triggers
            db.execute(f'DROP TRIGGER "{name}"')
            db.execute(
                "UPDATE review_results SET payload=?, result_sha256=? WHERE id='first'",
                (canonical_json(result), payload_sha256(result)),
            )
            db.execute(ddl)

    def test_readonly_verifier_recomputes_car_and_hit_even_with_rehashed_payload(self):
        result = self.evaluate()["review_result"]
        for changes in ({"car": "0.00000000"}, {"direction_hit": not result["direction_hit"]}):
            with self.subTest(fields=tuple(changes)):
                tampered = result | changes
                validate_review_result(tampered)
                self.replace_result_payload_for_tamper_test(tampered)
                before = _file_snapshot(self.database)
                with self.assertRaises(ValueError):
                    verify_review_results_ledger(self.review)
                self.assertEqual(_file_snapshot(self.database), before)
        self.replace_result_payload_for_tamper_test(result)
        self.assertEqual(verify_review_results_ledger(self.review)["results_count"], 1)

    def test_verifier_keeps_consistent_view_during_a_concurrent_append(self):
        self.evaluate()
        read_predictions = calculate._read_prediction_inventory

        def read_then_append(review_dir):
            older_inventory = read_predictions(review_dir)
            second = _prediction(
                self.protocol, self.calendar, prediction_id="prediction_2",
                prediction_family_id="judgment_2", event_family_id="event_2",
            )
            commit_frozen_prediction(review_dir, second, self.protocol, self.calendar, committed_at=_SEAL)
            with patch.object(calculate, "_read_prediction_inventory", read_predictions):
                outcome = evaluate_and_record_prediction(
                    review_dir, second["prediction_id"], as_of=_AS_OF, calculated_at=_REV_AT,
                    review_result_id="concurrent_result", target_snapshot=self.target,
                    benchmark_snapshot=self.benchmark,
                )
            self.assertEqual(outcome["status"], "recorded")
            return older_inventory

        with patch.object(calculate, "_read_prediction_inventory", side_effect=read_then_append) as read:
            report = verify_review_results_ledger(self.review)
            read.assert_called_once()
        self.assertEqual(report["results_count"], 1)
        self.assertEqual(verify_review_results_ledger(self.review)["results_count"], 2)

    def reject_result_path_before_connect(self):
        real_connect = sqlite3.connect

        def check_path(path, *args, **kwargs):
            self.assertNotIn(self.database.name, str(path), "attempted to open suspect result database")
            return real_connect(path, *args, **kwargs)

        with patch("sqlite3.connect", side_effect=check_path):
            with self.assertRaises(ValueError):
                verify_review_results_ledger(self.review)

    def test_schema_and_wal_rejection(self):
        self.evaluate()
        path_before = _file_snapshot(self.database)
        wal_header = bytearray(path_before[0])
        wal_header[18:20] = b"\x02\x02"
        self.database.write_bytes(wal_header)
        self.reject_result_path_before_connect()
        self.database.write_bytes(path_before[0])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE unexpected (payload TEXT)")
        with self.assertRaises(ValueError):
            verify_review_results_ledger(self.review)

    def test_readonly_preflight_refuses_sidecar_files_and_junctions(self):
        self.evaluate()
        before = _file_snapshot(self.database)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.database.with_name(self.database.name + suffix)
            with self.subTest(suffix=suffix):
                sidecar.write_bytes(b"fixture")
                try:
                    self.reject_result_path_before_connect()
                finally:
                    sidecar.unlink()
        if os.name == "nt":
            target = self.root / "junction_target"
            target.mkdir()
            sidecar = self.database.with_name(self.database.name + "-wal")
            process = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(sidecar), str(target)],
                capture_output=True, check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            try:
                self.reject_result_path_before_connect()
                target.rmdir()
                self.assertFalse(sidecar.exists())
                self.reject_result_path_before_connect()
            finally:
                sidecar.rmdir()
        self.assertEqual(_file_snapshot(self.database), before)

    def run_cli(self, args):
        stdout, stderr = StringIO(), StringIO()
        with (redirect_stdout(stdout), redirect_stderr(stderr), patch.object(os, "environ", _NoEnvironment()),
              patch("argparse.ArgumentParser", side_effect=AssertionError("used argparse")),
              patch("getopt.getopt", side_effect=AssertionError("used getopt"))):
            code = cli.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_record_verify_replay_and_readers_without_environment_or_writes(self):
        target = self.root / "target.json"
        bench = self.root / "benchmark.json"
        target.write_text(canonical_json(self.target), encoding="utf-8")
        bench.write_text(canonical_json(self.benchmark), encoding="utf-8")
        evaluate = [
            "evaluate-prediction", "--review-dir", str(self.review),
            "--prediction-id", self.prediction["prediction_id"], "--review-result-id", "first",
            "--as-of", _AS_OF, "--calculated-at", _CALC_AT,
            "--target-snapshot", str(target), "--benchmark-snapshot", str(bench),
        ]
        verify = ["verify-review-results-ledger", "--review-dir", str(self.review)]
        code, stdout, stderr = self.run_cli(evaluate)
        self.assertEqual((code, stderr), (0, ""))
        outcome = json.loads(stdout)
        validate_review_evaluation_outcome(outcome)
        before = (_file_snapshot(self.database), _file_snapshot(self.predictions))
        code, stdout, stderr = self.run_cli(evaluate)
        self.assertEqual((code, stderr), (0, ""))
        self.assertIs(json.loads(stdout)["idempotent_replay"], True)
        code, stdout, stderr = self.run_cli(verify)
        self.assertEqual((code, stderr), (0, ""))
        verified = json.loads(stdout)
        validate_review_results_verification(verified)
        self.assertEqual((verified["snapshots_count"], verified["results_count"]), (2, 1))
        with patch.object(os, "environ", _NoEnvironment()):
            self.assertEqual(read_review_result(self.review, "first"), outcome["review_result"])
            self.assertIsNone(read_review_result(self.review, "unknown"))
        for command in (evaluate[0], verify[0]):
            with self.subTest(command=command):
                for flag in ("--help", "-h"):
                    code, stdout, stderr = self.run_cli([command, flag])
                    self.assertEqual((code, stderr), (0, ""))
                    self.assertIn(command, stdout)
                code, stdout, stderr = self.run_cli([command, "--secret-canary"])
                self.assertEqual((code, stdout), (1, ""))
                self.assertNotIn("secret-canary", stderr)
        self.assertEqual((_file_snapshot(self.database), _file_snapshot(self.predictions)), before)

    def test_cli_rejects_invalid_snapshot_input_before_creating_result_database(self):
        snapshot_path = self.root / "target.json"
        args = [
            "evaluate-prediction", "--review-dir", str(self.review),
            "--prediction-id", self.prediction["prediction_id"], "--review-result-id", "first",
            "--as-of", _AS_OF, "--calculated-at", _CALC_AT,
        ]
        invalid_inputs = (
            b"\xef\xbb\xbf{}",
            b'{"duplicate": 1, "duplicate": 2}',
            b'{"number": NaN}',
            b'{"number": Infinity}',
            b" " * (1024 * 1024 + 1),
        )
        for payload in invalid_inputs:
            with self.subTest(length=len(payload), prefix=payload[:5]):
                snapshot_path.write_bytes(payload)
                code, stdout, stderr = self.run_cli([*args, "--target-snapshot", str(snapshot_path)])
                self.assertEqual((code, stdout), (1, ""))
                self.assertEqual(json.loads(stderr)["reason"], "review_evaluation_invalid")
                self.assertFalse(self.database.exists())
        overlapping_path = self.review / "overlap.json"
        overlapping_path.write_text(canonical_json(self.target), encoding="utf-8")
        code, stdout, stderr = self.run_cli([*args, "--target-snapshot", str(overlapping_path)])
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr)["reason"], "review_evaluation_invalid")
        self.assertFalse(self.database.exists())

    def test_outcome_and_verification_validate_aggregate_and_cross_object_bindings(self):
        outcome = self.evaluate()
        for changes in (
            {"persisted": 1},
            {"status": "pending_not_recorded"},
            {"maturity_entry": outcome["maturity_entry"] | {"event_family_id": "different_family"}},
        ):
            with self.assertRaises(ValueError):
                validate_review_evaluation_outcome(outcome | changes)
        verification = verify_review_results_ledger(self.review)
        for changes in (
            {"synthetic_count": True}, {"read_only": False}, {"network_called": True},
            {"first_evaluations_count": 0}, {"excluded_count": 1}, {"distinct_event_families_count": 0},
            {"distinct_predictions_count": 2}, {"snapshots_count": 0},
        ):
            with self.assertRaises(ValueError):
                validate_review_results_verification(verification | changes)

