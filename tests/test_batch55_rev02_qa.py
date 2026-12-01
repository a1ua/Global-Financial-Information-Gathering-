"""Independent adversarial QA suite for Batch55 (B55-REV02-MATURITY-CALCULATE)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.review import calculate as calc_mod
from market_intel.review import maturity as mat_mod
from market_intel.review.calculate import (
    EVALUATION_KINDS,
    LOCKED_REVISION_CONTEXT_FIELDS,
    RESULTS_LEDGER_FILENAME,
    REVIEW_ALGORITHM_VERSION,
    REVIEW_EVALUATION_OUTCOME_SCHEMA,
    REVIEW_RESULT_SCHEMA,
    REVIEW_RESULT_STATES,
    REVIEW_RESULTS_VERIFICATION_SCHEMA,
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
from market_intel.review.maturity import (
    ALL_MATURITY_REASON_CODES,
    CORPORATE_ACTION_FLAGS,
    EXCLUDED_REASON_CODES,
    MATURITY_QUEUE_ENTRY_SCHEMA,
    MATURITY_QUEUE_SCHEMA,
    MATURITY_STATES,
    PENDING_REASON_CODES,
    REVIEW_MARKET_SNAPSHOT_SCHEMA,
    SESSION_ISSUE_CODES,
    UNAVAILABLE_REASON_CODES,
    build_maturity_queue,
    build_review_market_snapshot,
    classify_prediction_maturity,
    validate_maturity_queue,
    validate_maturity_queue_entry,
    validate_review_market_snapshot,
)
from market_intel.review.predictions import LEDGER_FILENAME, commit_frozen_prediction
from market_intel.review.protocol import (
    EVALUATION_PROTOCOL_SCHEMA,
    FROZEN_PREDICTION_SCHEMA,
    PREDICTION_FREEZE_RULES_VERSION,
    PREDICTION_RECEIPT_SCHEMA,
    SESSION_CALENDAR_SCHEMA,
    build_evaluation_protocol,
    build_session_calendar,
)


_OPEN_RULE = "next_session_open_strictly_after_committed_at"
_CLOSE_RULE = "next_session_close_strictly_after_committed_at"
_OPEN_FORMULA = "ar-car-open-close/0.1"
_CLOSE_FORMULA = "ar-car-close-close/0.1"
_CANARY = "CANARY_SECRET_B55_8842aa"
_CREATED = "2026-11-10T01:29:00Z"
_SEAL = "2026-11-10T01:31:00Z"


class _StrictNoEnv(dict):
    def _deny(self, *args, **kwargs):
        raise AssertionError("os.environ must not be read")

    __getitem__ = _deny
    __contains__ = _deny
    __iter__ = _deny
    __len__ = _deny
    get = _deny
    keys = _deny
    values = _deny
    items = _deny
    copy = _deny
    setdefault = _deny
    pop = _deny


class _StrSub(str):
    pass


class _DictSub(dict):
    pass


class _ListSub(list):
    pass


class _IntSub(int):
    pass


def _file_sig(path: Path):
    st = path.stat()
    return path.read_bytes(), st.st_mtime_ns


def _mk_junction(link: Path, target: Path):
    proc = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"mklink /J failed: {proc.stderr}")


def _make_sessions(dates):
    return [
        {
            "session_id": f"sse_{d.replace('-', '_')}",
            "session_date": d,
            "opens_at": f"{d}T01:30:00Z",
            "closes_at": f"{d}T07:00:00Z",
        }
        for d in dates
    ]


_SIX_DATES = (
    "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17",
)


def _calendar(dates=_SIX_DATES, *, is_synthetic=True, calendar_id="sse_cal_b55"):
    return build_session_calendar({
        "schema_version": SESSION_CALENDAR_SCHEMA,
        "calendar_snapshot_id": calendar_id,
        "exchange": "SSE",
        "timezone": "Asia/Shanghai",
        "is_synthetic": is_synthetic,
        "sessions": _make_sessions(dates),
    })


def _protocol(**overrides):
    spec = {
        "schema_version": EVALUATION_PROTOCOL_SCHEMA,
        "protocol_id": "proto_open_b55",
        "protocol_version": "v1",
        "is_synthetic": True,
        "created_at": "2026-11-09T00:00:00Z",
        "start_rule": _OPEN_RULE,
        "horizon_sessions": 2,
        "direction_basis": "benchmark_relative",
        "target_instrument_id": "sse_600519",
        "benchmark_instrument_id": "sse_000300",
        "currency": "CNY",
        "price_return_type": "price_return",
        "adjustment_method": "unadjusted",
        "positive_threshold_bps": 50,
        "negative_threshold_bps": -50,
        "missing_data_policy": "mark_unavailable_no_zero_fill",
        "corporate_action_policy": "exclude_unadjusted_split_or_dividend",
        "overlap_policy": "count_independent_event_family_once",
        "scoring_formula_version": _OPEN_FORMULA,
    }
    spec.update(overrides)
    if spec["adjustment_method"] != "unadjusted" and "corporate_action_policy" not in overrides:
        spec["corporate_action_policy"] = "use_adjusted_series"
    if spec["direction_basis"] == "absolute_return" and "benchmark_instrument_id" not in overrides:
        spec["benchmark_instrument_id"] = None
    if spec["start_rule"] == _CLOSE_RULE and "scoring_formula_version" not in overrides:
        spec["scoring_formula_version"] = _CLOSE_FORMULA
        if "protocol_id" not in overrides:
            spec["protocol_id"] = "proto_close_b55"
    return build_evaluation_protocol(spec)


def _prediction(protocol, calendar, **overrides):
    pred = {
        "schema_version": FROZEN_PREDICTION_SCHEMA,
        "prediction_id": "pred_b55_01",
        "prediction_family_id": "pfam_b55_01",
        "event_family_id": "efam_b55_01",
        "event_version_ids": ["ev_v1"],
        "evidence_ids": ["evi_01"],
        "cluster_version_id": None,
        "model_call_id": None,
        "created_at": _CREATED,
        "evidence_cutoff": "2026-11-10T01:28:00Z",
        "target_instrument_id": protocol["target_instrument_id"],
        "benchmark_instrument_id": protocol["benchmark_instrument_id"],
        "direction": "positive",
        "direction_basis": protocol["direction_basis"],
        "judgment_confidence": "medium",
        "reasoning": "Offline deterministic synthetic judgment for QA.",
        "counter_evidence": [],
        "abstention_reason": None,
        "evaluation_protocol_id": protocol["protocol_id"],
        "evaluation_protocol_sha256": protocol["protocol_sha256"],
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "rules_version": PREDICTION_FREEZE_RULES_VERSION,
        "input_manifest_sha256": "a" * 64,
        "supersedes_prediction_id": None,
        "is_synthetic": protocol["is_synthetic"],
    }
    pred.update(overrides)
    if pred["direction"] == "uncertain" and "abstention_reason" not in overrides:
        pred["abstention_reason"] = "Insufficient offline evidence."
    return pred


def _receipt(prediction, committed_at=_SEAL):
    return {
        "schema_version": PREDICTION_RECEIPT_SCHEMA,
        "prediction_id": prediction["prediction_id"],
        "content_sha256": payload_sha256(prediction),
        "committed_at": committed_at,
    }


def _snapshot_spec(
    protocol, calendar, leg, *, session_ids=None, bar_overrides=None, issues=None,
    snapshot_id=None, available_at=None,
):
    sessions_by_id = {s["session_id"]: s for s in calendar["sessions"]}
    if session_ids is None:
        session_ids = [s["session_id"] for s in calendar["sessions"][1:3]]
    bar_overrides = bar_overrides or {}
    issues = issues or {}
    bars, issue_rows = [], []
    for sid in session_ids:
        sess = sessions_by_id[sid]
        codes = sorted(set(issues.get(sid, ())))
        ov = bar_overrides.get(sid, {})
        absent = ov is None or (set(codes) & {"provider_delayed", "permanently_missing"}) or (
            "suspended" in codes and not ov.get("_keep_bar")
        )
        if not absent:
            bar = {
                "bar_version_id": f"{leg}_{sid}_{snapshot_id or 'v1'}",
                "session_id": sid,
                "session_date": sess["session_date"],
                "available_at": sess["closes_at"],
                "open": None if "missing_open" in codes else "100",
                "high": "1000000000",
                "low": "0.00000001",
                "close": "105",
                "corporate_action_flag": "split" if "unadjusted_corporate_action" in codes else "none",
            }
            for k, v in ov.items():
                if k != "_keep_bar":
                    bar[k] = v
            if bar["open"] is None and "missing_open" not in codes:
                codes = sorted(set(codes) | {"missing_open"})
            if (protocol["adjustment_method"] == "unadjusted"
                    and bar["corporate_action_flag"] != "none"
                    and "unadjusted_corporate_action" not in codes):
                codes = sorted(set(codes) | {"unadjusted_corporate_action"})
            bars.append(bar)
        for c in codes:
            issue_rows.append({"session_id": sid, "issue_code": c})
    return {
        "schema_version": REVIEW_MARKET_SNAPSHOT_SCHEMA,
        "market_snapshot_id": snapshot_id or f"{leg}_snap_v1",
        "instrument_id": protocol[f"{leg}_instrument_id"],
        "is_synthetic": protocol["is_synthetic"],
        "available_at": available_at or sessions_by_id[session_ids[-1]]["closes_at"],
        "provider_id": "qa_offline_provider",
        "instrument_master_version": "qa_master_v1",
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "currency": protocol["currency"],
        "price_return_type": protocol["price_return_type"],
        "adjustment_method": protocol["adjustment_method"],
        "requested_session_ids": list(session_ids),
        "bars": bars,
        "session_issues": issue_rows,
    }


def _rehash_snapshot(snap, **changes):
    copy = deepcopy(snap)
    copy.update(changes)
    copy.pop("manifest_sha256", None)
    for bar in copy["bars"]:
        bar.pop("bar_sha256", None)
    return build_review_market_snapshot(copy)


class Batch55Rev02QATests(unittest.TestCase):
    def _run_cli(self, argv):
        out, err = StringIO(), StringIO()
        with (
            patch("os.environ", _StrictNoEnv()),
            patch("argparse.ArgumentParser", side_effect=AssertionError("argparse forbidden")),
            patch("getopt.getopt", side_effect=AssertionError("getopt forbidden")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def _base_bundle(self, **proto_overrides):
        cal = _calendar()
        proto = _protocol(**proto_overrides)
        pred = _prediction(proto, cal)
        rcpt = _receipt(pred)
        return pred, rcpt, proto, cal

    # ------------------------------------------------------------------
    # 1. Exported symbols, frozen constants, exact field counts
    # ------------------------------------------------------------------
    def test_01_exported_symbols_constants_and_exact_field_counts(self):
        expected_maturity_exports = (
            "REVIEW_MARKET_SNAPSHOT_SCHEMA",
            "MATURITY_QUEUE_ENTRY_SCHEMA",
            "MATURITY_QUEUE_SCHEMA",
            "SESSION_ISSUE_CODES",
            "CORPORATE_ACTION_FLAGS",
            "MATURITY_STATES",
            "PENDING_REASON_CODES",
            "UNAVAILABLE_REASON_CODES",
            "EXCLUDED_REASON_CODES",
            "ALL_MATURITY_REASON_CODES",
            "validate_review_market_snapshot",
            "build_review_market_snapshot",
            "validate_maturity_queue_entry",
            "validate_maturity_queue",
            "classify_prediction_maturity",
            "build_maturity_queue",
        )
        for name in expected_maturity_exports:
            self.assertTrue(hasattr(mat_mod, name), f"maturity.py missing export {name}")

        expected_calculate_exports = (
            "RESULTS_LEDGER_FILENAME",
            "REVIEW_RESULT_SCHEMA",
            "REVIEW_EVALUATION_OUTCOME_SCHEMA",
            "REVIEW_RESULTS_VERIFICATION_SCHEMA",
            "REVIEW_ALGORITHM_VERSION",
            "EVALUATION_KINDS",
            "REVIEW_RESULT_STATES",
            "LOCKED_REVISION_CONTEXT_FIELDS",
            "validate_review_result",
            "validate_review_evaluation_outcome",
            "validate_review_results_verification",
            "compute_review_input_manifest_sha256",
            "calculate_review_result",
            "evaluate_and_record_prediction",
            "verify_review_results_ledger",
            "read_review_result",
            "list_prediction_review_chain",
        )
        for name in expected_calculate_exports:
            self.assertTrue(hasattr(calc_mod, name), f"calculate.py missing export {name}")

        self.assertEqual(REVIEW_MARKET_SNAPSHOT_SCHEMA, "review-market-snapshot/0.1")
        self.assertEqual(MATURITY_QUEUE_ENTRY_SCHEMA, "maturity-queue-entry/0.1")
        self.assertEqual(MATURITY_QUEUE_SCHEMA, "maturity-queue/0.1")
        self.assertEqual(RESULTS_LEDGER_FILENAME, "review-results.db")
        self.assertEqual(REVIEW_RESULT_SCHEMA, "review-result/0.1")
        self.assertEqual(REVIEW_EVALUATION_OUTCOME_SCHEMA, "review-evaluation-outcome/0.1")
        self.assertEqual(REVIEW_RESULTS_VERIFICATION_SCHEMA, "review-results-ledger-verification/0.1")
        self.assertEqual(REVIEW_ALGORITHM_VERSION, "rev02-ar-car/0.1")
        self.assertEqual(SESSION_ISSUE_CODES, frozenset({
            "provider_delayed", "permanently_missing", "suspended", "missing_open", "unadjusted_corporate_action",
        }))
        self.assertEqual(CORPORATE_ACTION_FLAGS, frozenset({"none", "split", "dividend", "split_and_dividend"}))
        self.assertEqual(MATURITY_STATES, frozenset({"pending", "eligible", "unavailable", "excluded"}))
        self.assertEqual(PENDING_REASON_CODES, frozenset({
            "window_calendar_incomplete", "close_exit_calendar_incomplete", "window_not_closed",
            "target_snapshot_missing", "benchmark_snapshot_missing",
            "target_provider_delayed", "benchmark_provider_delayed",
        }))
        self.assertEqual(UNAVAILABLE_REASON_CODES, frozenset({
            "target_permanently_missing", "benchmark_permanently_missing",
            "target_missing_open", "benchmark_missing_open",
        }))
        self.assertEqual(EXCLUDED_REASON_CODES, frozenset({
            "target_suspended", "benchmark_suspended",
            "target_unadjusted_corporate_action", "benchmark_unadjusted_corporate_action",
        }))
        self.assertEqual(
            ALL_MATURITY_REASON_CODES,
            PENDING_REASON_CODES | UNAVAILABLE_REASON_CODES | EXCLUDED_REASON_CODES,
        )
        self.assertEqual(EVALUATION_KINDS, frozenset({"first_evaluation", "revision_recalculation"}))
        self.assertEqual(REVIEW_RESULT_STATES, frozenset({"evaluated", "unavailable", "excluded"}))
        self.assertEqual(len(LOCKED_REVISION_CONTEXT_FIELDS), 12)
        self.assertEqual(len(set(LOCKED_REVISION_CONTEXT_FIELDS)), 12)

        # Build canonical instances and verify exact field counts + missing/extra key rejection
        pred, rcpt, proto, cal = self._base_bundle()
        as_of = "2026-11-12T08:00:00Z"
        calc_at = "2026-11-12T08:00:01Z"
        t_snap = build_review_market_snapshot(
            _snapshot_spec(proto, cal, "target", issues={"sse_2026_11_12": ("missing_open",)})
        )
        b_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark"))
        entry = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_snap, benchmark_snapshot=b_snap,
        )
        result = calculate_review_result(
            pred, rcpt, proto, cal, t_snap, b_snap, as_of=as_of,
            review_result_id="res_01", calculated_at=calc_at,
        )
        outcome = {
            "schema_version": REVIEW_EVALUATION_OUTCOME_SCHEMA,
            "status": "recorded",
            "persisted": True,
            "idempotent_replay": False,
            "maturity_entry": entry,
            "review_result": result,
        }
        queue = {
            "schema_version": MATURITY_QUEUE_SCHEMA,
            "as_of": as_of,
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "market_data_checked": True,
            "total_entries": 1,
            "pending_count": 0,
            "eligible_count": 1,
            "unavailable_count": 0,
            "excluded_count": 0,
            "post_as_of_predictions_excluded_count": 0,
            "unsealed_predictions_excluded_count": 0,
            "entries": [entry],
        }
        verif = {
            "schema_version": REVIEW_RESULTS_VERIFICATION_SCHEMA,
            "status": "verified",
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "db_schema_version": 1,
            "snapshots_count": 2,
            "results_count": 1,
            "first_evaluations_count": 1,
            "revision_recalculations_count": 0,
            "evaluated_count": 1,
            "unavailable_count": 0,
            "excluded_count": 0,
            "synthetic_count": 1,
            "real_count": 0,
            "distinct_predictions_count": 1,
            "distinct_event_families_count": 1,
        }

        self.assertEqual(len(t_snap), 16)
        self.assertEqual(len(t_snap["bars"][0]), 10)
        self.assertEqual(len(t_snap["session_issues"][0]), 2)
        self.assertEqual(len(entry), 22)
        self.assertEqual(len(queue), 14)
        self.assertEqual(len(result), 37)
        self.assertEqual(len(result["segments"][0]), 8)
        self.assertEqual(len(outcome), 6)
        self.assertEqual(len(verif), 17)

        for obj, validator, name in (
            (t_snap, validate_review_market_snapshot, "snapshot"),
            (entry, validate_maturity_queue_entry, "entry"),
            (queue, validate_maturity_queue, "queue"),
            (result, validate_review_result, "result"),
            (outcome, validate_review_evaluation_outcome, "outcome"),
            (verif, validate_review_results_verification, "verif"),
        ):
            validator(obj)
            for k in list(obj):
                with self.subTest(schema=name, missing=k), self.assertRaises(ContractError):
                    bad = deepcopy(obj)
                    del bad[k]
                    validator(bad)
            with self.subTest(schema=name, extra="extra_field"), self.assertRaises(ContractError):
                validator({**obj, "extra_field": 1})

        # Sub-object exact keys: bar (10), session_issue (2), segment (8)
        for k in list(t_snap["bars"][0]):
            bad = deepcopy(t_snap)
            del bad["bars"][0][k]
            with self.assertRaises(ContractError):
                validate_review_market_snapshot(bad)
        bad_bar = deepcopy(t_snap)
        bad_bar["bars"][0]["extra"] = "x"
        with self.assertRaises(ContractError):
            validate_review_market_snapshot(bad_bar)

        for k in ("session_id", "issue_code"):
            bad = deepcopy(t_snap)
            del bad["session_issues"][0][k]
            with self.assertRaises(ContractError):
                validate_review_market_snapshot(bad)
        bad_iss = deepcopy(t_snap)
        bad_iss["session_issues"][0]["extra"] = "x"
        with self.assertRaises(ContractError):
            validate_review_market_snapshot(bad_iss)

        for k in list(result["segments"][0]):
            bad = deepcopy(result)
            del bad["segments"][0][k]
            with self.assertRaises(ContractError):
                validate_review_result(bad)
        bad_seg = deepcopy(result)
        bad_seg["segments"][0]["extra"] = "x"
        with self.assertRaises(ContractError):
            validate_review_result(bad_seg)

    # ------------------------------------------------------------------
    # 2. Strict types, subclasses, Unicode/ASCII/prices/returns, no mutation, zero canary echo, zero env
    # ------------------------------------------------------------------
    def test_02_strict_types_subclasses_ascii_prices_returns_controls_and_zero_canary_echo(self):
        pred, rcpt, proto, cal = self._base_bundle()
        as_of = "2026-11-12T08:00:00Z"
        calc_at = "2026-11-12T08:00:01Z"
        t_spec = _snapshot_spec(proto, cal, "target")
        t_snap = build_review_market_snapshot(t_spec)
        b_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark"))
        entry = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_snap, benchmark_snapshot=b_snap,
        )
        result = calculate_review_result(
            pred, rcpt, proto, cal, t_snap, b_snap, as_of=as_of,
            review_result_id="res_02", calculated_at=calc_at,
        )
        outcome = {
            "schema_version": REVIEW_EVALUATION_OUTCOME_SCHEMA,
            "status": "recorded",
            "persisted": True,
            "idempotent_replay": False,
            "maturity_entry": entry,
            "review_result": result,
        }
        queue = {
            "schema_version": MATURITY_QUEUE_SCHEMA,
            "as_of": as_of,
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "market_data_checked": True,
            "total_entries": 1,
            "pending_count": 0,
            "eligible_count": 1,
            "unavailable_count": 0,
            "excluded_count": 0,
            "post_as_of_predictions_excluded_count": 0,
            "unsealed_predictions_excluded_count": 0,
            "entries": [entry],
        }
        verif = {
            "schema_version": REVIEW_RESULTS_VERIFICATION_SCHEMA,
            "status": "verified",
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "db_schema_version": 1,
            "snapshots_count": 2,
            "results_count": 1,
            "first_evaluations_count": 1,
            "revision_recalculations_count": 0,
            "evaluated_count": 1,
            "unavailable_count": 0,
            "excluded_count": 0,
            "synthetic_count": 1,
            "real_count": 0,
            "distinct_predictions_count": 1,
            "distinct_event_families_count": 1,
        }

        # Zero os.environ reads + zero input mutation on all pure functions
        orig = deepcopy((t_spec, t_snap, b_snap, pred, rcpt, proto, cal, entry, queue, result, outcome, verif))
        with patch("os.environ", _StrictNoEnv()):
            validate_review_market_snapshot(t_snap)
            built = build_review_market_snapshot(t_spec)
            self.assertEqual(built, t_snap)
            validate_maturity_queue_entry(entry)
            validate_maturity_queue(queue)
            validate_review_result(result)
            validate_review_evaluation_outcome(outcome)
            validate_review_results_verification(verif)
            self.assertEqual(compute_review_input_manifest_sha256(result), result["input_manifest_sha256"])
            classify_prediction_maturity(pred, rcpt, proto, cal, as_of=as_of,
                                         target_snapshot=t_snap, benchmark_snapshot=b_snap)
            calculate_review_result(pred, rcpt, proto, cal, t_snap, b_snap, as_of=as_of,
                                    review_result_id="res_02", calculated_at=calc_at)
        self.assertEqual((t_spec, t_snap, b_snap, pred, rcpt, proto, cal, entry, queue, result, outcome, verif), orig)

        # Subclass dict, subclass dict keys, subclass list, subclass str, subclass int, bool<->int confusion
        def _with_subkey(d):
            items = list(d.items())
            k0, v0 = items[0]
            out = {_StrSub(k0): v0}
            for k, v in items[1:]:
                out[k] = v
            return out

        for obj, validator in (
            (t_snap, validate_review_market_snapshot),
            (t_spec, build_review_market_snapshot),
            (entry, validate_maturity_queue_entry),
            (queue, validate_maturity_queue),
            (result, validate_review_result),
            (outcome, validate_review_evaluation_outcome),
            (verif, validate_review_results_verification),
        ):
            for bad in (_DictSub(obj), _with_subkey(obj)):
                with self.assertRaises(ContractError):
                    validator(bad)

        # Subclass key for manifest_sha256 specifically in build_review_market_snapshot
        sub_manifest = {(_StrSub(k) if k == "manifest_sha256" else k): v for k, v in t_snap.items()}
        with self.assertRaises(ContractError):
            build_review_market_snapshot(sub_manifest)

        # Price format attacks
        bad_prices = (
            "0", "0.0", "0.00000000", "-1", "-0.01", "+10", "0010", "00.5", "01.5",
            "1.", ".5", "1e2", "1E2", " 10", "10 ", "10\n", "１００", "١٠٠",
            "1000000000000", "1.123456789", 100, 100.0, True, False, _StrSub("100"),
            f"{_CANARY}", "100\ud800",
        )
        for p in bad_prices:
            bad = deepcopy(t_spec)
            bad["bars"][0]["close"] = p
            with self.subTest(price=p), self.assertRaises(ContractError) as ctx:
                build_review_market_snapshot(bad)
            self.assertNotIn(_CANARY, str(ctx.exception))

        # Valid extreme prices: 0.00000001 and 999999999999.99999999
        extreme = deepcopy(t_spec)
        extreme["bars"][0].update(low="0.00000001", open="0.00000001", close="999999999999.99999999",
                                  high="999999999999.99999999")
        validate_review_market_snapshot(build_review_market_snapshot(extreme))

        # Calendar date validation (2026-02-29 invalid, 2024-02-29 valid leap day)
        for bad_date in ("2026-02-29", "2026-02-30", "2026-13-01", "２０２６-11-11", "2026-11-11\n", _StrSub("2026-11-11")):
            bad = deepcopy(t_spec)
            bad["bars"][0]["session_date"] = bad_date
            with self.subTest(bad_date=bad_date), self.assertRaises(ContractError):
                build_review_market_snapshot(bad)
        leap = deepcopy(t_spec)
        leap["bars"][0]["session_date"] = "2024-02-29"
        leap["bars"][1]["session_date"] = "2024-03-01"
        validate_review_market_snapshot(build_review_market_snapshot(leap))

        # Non-ASCII IDs / timestamps / hashes / lone surrogates / control chars / zero canary echo
        for bad_str in (
            f"{_CANARY}\x00", f"{_CANARY}\x1f", f"{_CANARY}\x7f", f"{_CANARY}\ud800", f"{_CANARY}\udfff",
            f" { _CANARY }", f"{_CANARY}中文", _StrSub("valid_id"),
        ):
            bad = deepcopy(t_spec)
            bad["provider_id"] = bad_str
            with self.assertRaises(ContractError) as ctx:
                build_review_market_snapshot(bad)
            self.assertNotIn(_CANARY, str(ctx.exception))

        for bad_ts in (
            "2026-11-12T07:00:00+00:00", "2026-11-12T07:00:00+08:00", "2026-11-12T07:00:00",
            "２０２６-11-12T07:00:00Z", "2026-11-12T07:00:00Z\n", _StrSub("2026-11-12T07:00:00Z"),
            f"{_CANARY}",
        ):
            bad = deepcopy(t_spec)
            bad["available_at"] = bad_ts
            with self.assertRaises(ContractError) as ctx:
                build_review_market_snapshot(bad)
            self.assertNotIn(_CANARY, str(ctx.exception))

        # Fixed return string attacks in review-result/0.1
        for bad_ret in (
            "-0.00000000", "+0.00000000", "0.0", "0.0000000", "0.000000000", "00.00000000",
            "-00.00000001", "０.00000000", "0.00000000\n", _StrSub("0.00000000"), 0, 0.0, _CANARY,
        ):
            with self.subTest(bad_ret=bad_ret), self.assertRaises(ContractError) as ctx:
                validate_review_result(result | {"car": bad_ret})
            self.assertNotIn(_CANARY, str(ctx.exception))

        # Int/Bool/List subclass strictness across schemas
        for bad_entry in (
            entry | {"horizon_sessions": True},
            entry | {"horizon_sessions": _IntSub(2)},
            entry | {"is_synthetic": 1},
            entry | {"is_synthetic": 0},
            entry | {"required_session_ids": _ListSub(entry["required_session_ids"])},
            entry | {"reason_codes": _ListSub(entry["reason_codes"])},
        ):
            with self.assertRaises(ContractError):
                validate_maturity_queue_entry(bad_entry)

        for bad_queue in (
            queue | {"total_entries": True},
            queue | {"total_entries": _IntSub(1)},
            queue | {"read_only": 1},
            queue | {"network_called": 0},
            queue | {"model_called": 0},
            queue | {"market_data_checked": 1},
            queue | {"entries": _ListSub(queue["entries"])},
        ):
            with self.assertRaises(ContractError):
                validate_maturity_queue(bad_queue)

        for bad_verif in (
            verif | {"db_schema_version": True},
            verif | {"db_schema_version": _IntSub(1)},
            verif | {"results_count": _IntSub(1)},
            verif | {"read_only": 1},
            verif | {"network_called": 0},
            verif | {"model_called": 0},
        ):
            with self.assertRaises(ContractError):
                validate_review_results_verification(bad_verif)

        for bad_res in (
            result | {"horizon_sessions": True},
            result | {"horizon_sessions": _IntSub(2)},
            result | {"is_synthetic": 1},
            result | {"direction_hit": 1},
            result | {"direction_hit": 0},
            result | {"segments": _ListSub(result["segments"])},
            result | {"overlap_event_family_ids": _ListSub(result["overlap_event_family_ids"])},
            result | {"reason_codes": _ListSub(result["reason_codes"])},
        ):
            with self.assertRaises(ContractError):
                validate_review_result(bad_res)

        for bad_out in (
            outcome | {"persisted": 1},
            outcome | {"idempotent_replay": 0},
        ):
            with self.assertRaises(ContractError):
                validate_review_evaluation_outcome(bad_out)

    # ------------------------------------------------------------------
    # 3. Bidirectional invariants: snapshot, maturity entry, maturity queue
    # ------------------------------------------------------------------
    def test_03_market_snapshot_and_maturity_bidirectional_invariants(self):
        pred, rcpt, proto, cal = self._base_bundle()
        s1, s2 = "sse_2026_11_11", "sse_2026_11_12"

        # 3a. Empty bars=[] allowed when every requested session has an absent-bar issue
        all_missing = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target",
            issues={s1: ("permanently_missing",), s2: ("provider_delayed",)},
        ))
        self.assertEqual(all_missing["bars"], [])
        validate_review_market_snapshot(all_missing)

        # Flat bar WITH suspended issue is explicitly permitted by §2.1
        flat_susp = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target",
            bar_overrides={s1: {"_keep_bar": True, "open": "100", "high": "100", "low": "100", "close": "100"}},
            issues={s1: ("suspended",)},
        ))
        self.assertEqual(len(flat_susp["bars"]), 2)
        validate_review_market_snapshot(flat_susp)

        # Explicit None for bar_sha256 or manifest_sha256 must be rejected even in build_review_market_snapshot
        spec = _snapshot_spec(proto, cal, "target")
        with self.assertRaises(ContractError):
            build_review_market_snapshot({**spec, "manifest_sha256": None})
        bad_bar_hash = deepcopy(spec)
        bad_bar_hash["bars"][0]["bar_sha256"] = None
        with self.assertRaises(ContractError):
            build_review_market_snapshot(bad_bar_hash)

        # OHLC range checks when open is None vs non-None
        bad_ohlc_cases = (
            {"low": "106", "close": "105", "high": "110", "open": None},  # close < low with null open
            {"low": "90", "close": "111", "high": "110", "open": None},   # close > high with null open
            {"low": "100", "open": "99", "close": "105", "high": "110"},  # open < low
            {"low": "100", "open": "111", "close": "105", "high": "110"}, # open > high
        )
        for ov in bad_ohlc_cases:
            bad = _snapshot_spec(proto, cal, "target", bar_overrides={s1: ov})
            with self.subTest(ohlc=ov), self.assertRaises(ContractError):
                build_review_market_snapshot(bad)

        # Bidirectional unadjusted_corporate_action for all 3 non-none flags & adjusted methods
        for flag in ("split", "dividend", "split_and_dividend"):
            # unadjusted + flag -> MUST have unadjusted_corporate_action
            bad = _snapshot_spec(proto, cal, "target", bar_overrides={s1: {"corporate_action_flag": flag}})
            bad["session_issues"] = []
            with self.assertRaises(ContractError):
                build_review_market_snapshot(bad)
            # forward_adjusted / backward_adjusted + flag -> MUST NOT have unadjusted_corporate_action
            for method in ("forward_adjusted", "backward_adjusted"):
                adj_proto = _protocol(adjustment_method=method)
                ok = build_review_market_snapshot(
                    _snapshot_spec(adj_proto, cal, "target", bar_overrides={s1: {"corporate_action_flag": flag}})
                )
                self.assertEqual(ok["session_issues"], [])
                bad_adj = deepcopy(ok)
                bad_adj.pop("manifest_sha256")
                bad_adj["session_issues"] = [{"session_id": s1, "issue_code": "unadjusted_corporate_action"}]
                with self.assertRaises(ContractError):
                    build_review_market_snapshot(bad_adj)

        # 3b. Maturity entry bidirectional invariants
        as_of = "2026-11-12T08:00:00Z"
        eligible = classify_prediction_maturity(pred, rcpt, proto, cal, as_of=as_of)
        bad_entries = (
            # calendar incomplete must null bounds and empty required
            eligible | {"state": "pending", "reason_codes": ["window_calendar_incomplete"]},
            # close_exit_calendar_incomplete forbidden under open-close
            eligible | {
                "state": "pending", "reason_codes": ["close_exit_calendar_incomplete"],
                "start_session_id": None, "end_session_id": None,
                "window_closes_at": None, "required_session_ids": [],
            },
            # null bounds without calendar incomplete reason
            eligible | {
                "state": "pending", "reason_codes": ["window_not_closed"],
                "start_session_id": None, "end_session_id": None,
                "window_closes_at": None, "required_session_ids": [],
            },
            # missing_open forbidden under close-close
            eligible | {
                "scoring_formula_version": _CLOSE_FORMULA,
                "required_session_ids": [s1, s2, "sse_2026_11_13"],
                "end_session_id": "sse_2026_11_13",
                "state": "unavailable",
                "reason_codes": ["target_missing_open"],
            },
            # benchmark_* forbidden under absolute_return
            eligible | {
                "direction_basis": "absolute_return",
                "state": "excluded",
                "reason_codes": ["benchmark_suspended"],
            },
            # unavailable cannot include snapshot_missing
            eligible | {
                "state": "unavailable",
                "reason_codes": ["benchmark_snapshot_missing", "target_missing_open"],
            },
            # excluded cannot include snapshot_missing
            eligible | {
                "state": "excluded",
                "reason_codes": ["target_snapshot_missing", "benchmark_suspended"],
            },
            # unavailable cannot include excluded code
            eligible | {
                "state": "unavailable",
                "reason_codes": ["benchmark_suspended", "target_missing_open"],
            },
            # unsorted or duplicate reason_codes
            eligible | {
                "state": "pending",
                "reason_codes": ["target_provider_delayed", "benchmark_provider_delayed"],
            },
            eligible | {
                "state": "pending",
                "reason_codes": ["target_provider_delayed", "target_provider_delayed"],
            },
            # wrong required_session_ids length for close-close (needs H+1)
            eligible | {"scoring_formula_version": _CLOSE_FORMULA},
        )
        for bad_e in bad_entries:
            with self.subTest(bad_e=(bad_e["state"], bad_e["reason_codes"])), self.assertRaises(ContractError):
                validate_maturity_queue_entry(bad_e)

        # 3c. Maturity queue ordering (including same-instant timestamp spelling) & market_data_checked=False guard
        e1 = dict(eligible, prediction_id="pred_b", committed_at="2026-11-10T01:31:00.000000Z")
        e2 = dict(eligible, prediction_id="pred_a", committed_at="2026-11-10T01:31:00Z")
        base_q = {
            "schema_version": MATURITY_QUEUE_SCHEMA,
            "as_of": as_of,
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "market_data_checked": False,
            "total_entries": 2,
            "pending_count": 0,
            "eligible_count": 2,
            "unavailable_count": 0,
            "excluded_count": 0,
            "post_as_of_predictions_excluded_count": 0,
            "unsealed_predictions_excluded_count": 0,
            "entries": [e1, e2],  # out of order because instants equal and pred_b > pred_a!
        }
        with self.assertRaises(ContractError):
            validate_maturity_queue(base_q)
        validate_maturity_queue(base_q | {"entries": [e2, e1]})

        # market_data_checked=False forbids any market-derived reason code
        for state, rcode in (
            ("pending", "target_snapshot_missing"),
            ("pending", "target_provider_delayed"),
            ("unavailable", "target_missing_open"),
            ("excluded", "target_suspended"),
        ):
            e_bad = dict(eligible, state=state, reason_codes=[rcode])
            q_bad = {
                **base_q, "total_entries": 1, "eligible_count": 0, f"{state}_count": 1,
                "market_data_checked": False, "entries": [e_bad],
            }
            with self.subTest(state=state, rcode=rcode), self.assertRaises(ContractError):
                validate_maturity_queue(q_bad)

    # ------------------------------------------------------------------
    # 4. Bidirectional invariants: review-result, outcome, verification
    # ------------------------------------------------------------------
    def test_04_review_result_outcome_and_verification_bidirectional_invariants(self):
        # Test H=1 open-close (start == end) vs H=1 close-close (start != end)
        pred_oc1, rcpt_oc1, proto_oc1, cal = self._base_bundle(horizon_sessions=1)
        t_oc1 = build_review_market_snapshot(_snapshot_spec(proto_oc1, cal, "target", session_ids=["sse_2026_11_11"]))
        b_oc1 = build_review_market_snapshot(_snapshot_spec(proto_oc1, cal, "benchmark", session_ids=["sse_2026_11_11"]))
        res_oc1 = calculate_review_result(
            pred_oc1, rcpt_oc1, proto_oc1, cal, t_oc1, b_oc1,
            as_of="2026-11-11T07:00:00Z", review_result_id="r_oc1", calculated_at="2026-11-11T07:00:00Z",
        )
        self.assertEqual(res_oc1["start_session_id"], res_oc1["end_session_id"])
        validate_review_result(res_oc1)

        pred_cc1, rcpt_cc1, proto_cc1, cal = self._base_bundle(
            horizon_sessions=1, start_rule=_CLOSE_RULE, direction_basis="absolute_return",
        )
        t_cc1 = build_review_market_snapshot(
            _snapshot_spec(proto_cc1, cal, "target", session_ids=["sse_2026_11_11", "sse_2026_11_12"])
        )
        res_cc1 = calculate_review_result(
            pred_cc1, rcpt_cc1, proto_cc1, cal, t_cc1, None,
            as_of="2026-11-12T07:00:00Z", review_result_id="r_cc1", calculated_at="2026-11-12T07:00:00Z",
        )
        self.assertNotEqual(res_cc1["start_session_id"], res_cc1["end_session_id"])
        self.assertEqual(len(res_cc1["segments"]), 1)
        self.assertEqual(res_cc1["segments"][0]["basis"], "close_to_close")
        validate_review_result(res_cc1)

        # Violate start == end <=> open-close & H == 1
        with self.assertRaises(ContractError):
            validate_review_result(res_cc1 | {"start_session_id": res_cc1["end_session_id"]})
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"end_session_id": "sse_2026_11_12"})

        # Violate close-close start_session_id not in segments
        bad_cc_seg = deepcopy(res_cc1)
        bad_cc_seg["segments"][0]["session_id"] = res_cc1["start_session_id"]
        with self.assertRaises(ContractError):
            validate_review_result(bad_cc_seg)

        # Violate evaluation_kind <=> supersedes_review_result_id
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"evaluation_kind": "revision_recalculation"})
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"supersedes_review_result_id": "other_res"})
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {
                "evaluation_kind": "revision_recalculation",
                "supersedes_review_result_id": res_oc1["review_result_id"],
            })

        # Violate committed_at <= as_of <= calculated_at
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"as_of": "2026-11-10T01:30:59Z"})
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"calculated_at": "2026-11-11T06:59:59Z"})

        # Violate overlap_event_family_ids must include event_family_id & sorted unique
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"overlap_event_family_ids": ["other_fam"]})
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"overlap_event_family_ids": ["z_fam", res_oc1["event_family_id"]]})

        # Violate input_manifest_sha256 tampering
        with self.assertRaises(ContractError):
            validate_review_result(res_oc1 | {"input_manifest_sha256": "0" * 64})
        # compute_review_input_manifest_sha256 rejects partial benchmark binding & subclasses
        manifest = {k: res_oc1[k] for k in (
            "algorithm_version", "benchmark_market_snapshot_id", "benchmark_market_snapshot_sha256",
            "calendar_snapshot_id", "calendar_snapshot_sha256", "committed_at",
            "evaluation_protocol_id", "evaluation_protocol_sha256", "prediction_content_sha256",
            "prediction_id", "target_market_snapshot_id", "target_market_snapshot_sha256",
        )}
        self.assertEqual(compute_review_input_manifest_sha256(manifest), res_oc1["input_manifest_sha256"])
        for bad_m in (
            _DictSub(manifest),
            manifest | {"benchmark_market_snapshot_id": None},
            manifest | {"benchmark_market_snapshot_sha256": None},
            {k: v for k, v in manifest.items() if k != "prediction_id"},
        ):
            with self.assertRaises(ContractError):
                compute_review_input_manifest_sha256(bad_m)

        # Violate unscored states carrying returns / segments / hit / wrong reasons
        base_unscored = {
            **res_oc1,
            "state": "unavailable",
            "reason_codes": ["target_missing_open"],
            "segments": [],
            "target_return": None,
            "benchmark_return": None,
            "car": None,
            "direction_hit": None,
        }
        validate_review_result(base_unscored)
        for bad_u in (
            base_unscored | {"reason_codes": ["target_provider_delayed"]},
            base_unscored | {"reason_codes": ["target_snapshot_missing", "target_missing_open"]},
            base_unscored | {"reason_codes": ["target_suspended"]},
            base_unscored | {"state": "excluded", "reason_codes": ["target_missing_open"]},
            base_unscored | {"car": "0.00000000"},
            base_unscored | {"direction_hit": False},
            base_unscored | {"segments": res_oc1["segments"]},
        ):
            with self.assertRaises(ContractError):
                validate_review_result(bad_u)

        # Outcome cross-checks (all 16 fields + pending_not_recorded invariants)
        entry_oc1 = classify_prediction_maturity(
            pred_oc1, rcpt_oc1, proto_oc1, cal, as_of="2026-11-11T07:00:00Z",
            target_snapshot=t_oc1, benchmark_snapshot=b_oc1,
        )
        ok_outcome = {
            "schema_version": REVIEW_EVALUATION_OUTCOME_SCHEMA,
            "status": "recorded",
            "persisted": True,
            "idempotent_replay": False,
            "maturity_entry": entry_oc1,
            "review_result": res_oc1,
        }
        validate_review_evaluation_outcome(ok_outcome)
        for bad_out in (
            ok_outcome | {"persisted": False},
            ok_outcome | {"review_result": None},
            ok_outcome | {"review_result": base_unscored},
            ok_outcome | {"maturity_entry": entry_oc1 | {"horizon_sessions": 2, "required_session_ids": ["sse_2026_11_11", "sse_2026_11_12"], "end_session_id": "sse_2026_11_12"}},
        ):
            with self.assertRaises(ContractError):
                validate_review_evaluation_outcome(bad_out)

        pending_entry = classify_prediction_maturity(
            pred_oc1, rcpt_oc1, proto_oc1, cal, as_of="2026-11-11T06:59:59.999999Z",
        )
        ok_pending = {
            "schema_version": REVIEW_EVALUATION_OUTCOME_SCHEMA,
            "status": "pending_not_recorded",
            "persisted": False,
            "idempotent_replay": False,
            "maturity_entry": pending_entry,
            "review_result": None,
        }
        validate_review_evaluation_outcome(ok_pending)
        for bad_p in (
            ok_pending | {"persisted": True},
            ok_pending | {"idempotent_replay": True},
            ok_pending | {"review_result": res_oc1},
            ok_pending | {"maturity_entry": entry_oc1},
        ):
            with self.assertRaises(ContractError):
                validate_review_evaluation_outcome(bad_p)

        # Verification count invariants (including empty ledger and impossible revision-without-root)
        zero_verif = {
            "schema_version": REVIEW_RESULTS_VERIFICATION_SCHEMA,
            "status": "verified",
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "db_schema_version": 1,
            "snapshots_count": 0,
            "results_count": 0,
            "first_evaluations_count": 0,
            "revision_recalculations_count": 0,
            "evaluated_count": 0,
            "unavailable_count": 0,
            "excluded_count": 0,
            "synthetic_count": 0,
            "real_count": 0,
            "distinct_predictions_count": 0,
            "distinct_event_families_count": 0,
        }
        validate_review_results_verification(zero_verif)
        for bad_v in (
            zero_verif | {"distinct_event_families_count": 1},
            zero_verif | {
                "snapshots_count": 1, "results_count": 1, "first_evaluations_count": 0,
                "revision_recalculations_count": 1, "evaluated_count": 1, "synthetic_count": 1,
                "distinct_predictions_count": 0, "distinct_event_families_count": 1,
            },
            zero_verif | {
                "snapshots_count": 0, "results_count": 1, "first_evaluations_count": 1,
                "evaluated_count": 1, "synthetic_count": 1,
                "distinct_predictions_count": 1, "distinct_event_families_count": 1,
            },
            zero_verif | {
                "snapshots_count": 1, "results_count": 1, "first_evaluations_count": 1,
                "evaluated_count": 1, "synthetic_count": 1,
                "distinct_predictions_count": 1, "distinct_event_families_count": 2,
            },
        ):
            with self.assertRaises(ContractError):
                validate_review_results_verification(bad_v)

    # ------------------------------------------------------------------
    # 5. R05 Maturity Queue, Anti-Lookahead & Full Precedence Matrix
    # ------------------------------------------------------------------
    def test_05_r05_maturity_precedence_anti_lookahead_and_queue_isolation(self):
        with TemporaryDirectory() as tmp:
            review = Path(tmp) / "review"
            cal = _calendar()
            proto = _protocol(horizon_sessions=2)
            p1 = _prediction(proto, cal, prediction_id="p_v1", prediction_family_id="fam_1", event_family_id="ev_1")
            p2 = _prediction(
                proto, cal, prediction_id="p_v2", prediction_family_id="fam_1", event_family_id="ev_1",
                supersedes_prediction_id="p_v1",
            )
            p3 = _prediction(
                proto, cal, prediction_id="p_v3", prediction_family_id="fam_1", event_family_id="ev_1",
                supersedes_prediction_id="p_v2",
            )
            p_unsealed = _prediction(
                proto, cal, prediction_id="p_unsealed", prediction_family_id="fam_unsealed", event_family_id="ev_u",
            )
            commit_frozen_prediction(review, p1, proto, cal, committed_at="2026-11-10T01:31:00Z")
            commit_frozen_prediction(review, p2, proto, cal, committed_at="2026-11-11T02:00:00Z")
            commit_frozen_prediction(review, p3, proto, cal, committed_at="2026-11-12T02:00:00Z")
            with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
                commit_frozen_prediction(review, p_unsealed, proto, cal, clock=lambda: "BAD_CLOCK")

            pred_db = review / LEDGER_FILENAME
            before = _file_sig(pred_db)

            # Check anti-lookahead on superseded_by_prediction_id at 3 cutoffs under _StrictNoEnv
            with patch("os.environ", _StrictNoEnv()):
                q_t1 = build_maturity_queue(review, as_of="2026-11-11T01:59:59.999999Z")
                q_t2 = build_maturity_queue(review, as_of="2026-11-12T01:59:59.999999Z")
                q_t3 = build_maturity_queue(review, as_of="2026-11-12T07:00:00Z")
            self.assertEqual(_file_sig(pred_db), before)

            # At t1: only p_v1 visible; must NOT leak p_v2 in superseded_by_prediction_id
            self.assertEqual(q_t1["total_entries"], 1)
            self.assertEqual(q_t1["post_as_of_predictions_excluded_count"], 2)
            self.assertEqual(q_t1["unsealed_predictions_excluded_count"], 1)
            self.assertIsNone(q_t1["entries"][0]["superseded_by_prediction_id"])

            # At t2: p_v1 -> p_v2 visible; p_v2 must NOT leak p_v3
            self.assertEqual([e["prediction_id"] for e in q_t2["entries"]], ["p_v1", "p_v2"])
            self.assertEqual(q_t2["entries"][0]["superseded_by_prediction_id"], "p_v2")
            self.assertIsNone(q_t2["entries"][1]["superseded_by_prediction_id"])
            self.assertEqual(q_t2["post_as_of_predictions_excluded_count"], 1)

            # At t3 (exact window close for p_v1): all 3 visible, chain p_v1->p_v2->p_v3
            self.assertEqual([e["prediction_id"] for e in q_t3["entries"]], ["p_v1", "p_v2", "p_v3"])
            self.assertEqual(q_t3["entries"][0]["superseded_by_prediction_id"], "p_v2")
            self.assertEqual(q_t3["entries"][1]["superseded_by_prediction_id"], "p_v3")
            self.assertIsNone(q_t3["entries"][2]["superseded_by_prediction_id"])
            self.assertEqual(q_t3["entries"][0]["state"], "eligible")  # exact window_closes_at == as_of
            self.assertEqual(q_t3["entries"][1]["state"], "pending")   # p_v2 starts Nov 12, ends Nov 13 > Nov 12
            self.assertEqual(q_t3["entries"][2]["state"], "pending")   # p_v3 starts Nov 13, ends Nov 16 > Nov 12

        # Exact microsecond boundary for window_closes_at
        pred, rcpt, proto, cal = self._base_bundle(horizon_sessions=2)
        e_before = classify_prediction_maturity(pred, rcpt, proto, cal, as_of="2026-11-12T06:59:59.999999Z")
        e_exact = classify_prediction_maturity(pred, rcpt, proto, cal, as_of="2026-11-12T07:00:00Z")
        self.assertEqual((e_before["state"], e_before["reason_codes"]), ("pending", ["window_not_closed"]))
        self.assertEqual((e_exact["state"], e_exact["reason_codes"]), ("eligible", []))

        # Full R05 precedence matrix & negative non-blocking rules
        s0, s1, s2, s3 = "sse_2026_11_10", "sse_2026_11_11", "sse_2026_11_12", "sse_2026_11_13"
        as_of = "2026-11-13T07:00:00Z"
        # Extra sessions s0/s3 carrying suspended must NOT affect required [s1, s2]
        t_wide = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target", session_ids=[s0, s1, s2, s3],
            issues={s0: ("suspended",), s3: ("permanently_missing",)},
        ))
        b_wide = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark", session_ids=[s0, s1, s2, s3]))
        e_wide = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_wide, benchmark_snapshot=b_wide,
        )
        self.assertEqual((e_wide["state"], e_wide["reason_codes"]), ("eligible", []))

        # missing_open on S_2 under open-close does NOT block
        t_s2_open = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target", session_ids=[s1, s2], issues={s2: ("missing_open",)},
        ))
        b_ok = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark", session_ids=[s1, s2]))
        e_s2 = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_s2_open, benchmark_snapshot=b_ok,
        )
        self.assertEqual((e_s2["state"], e_s2["reason_codes"]), ("eligible", []))

        # Flat-bar suspended MUST still exclude!
        t_flat_susp = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target", session_ids=[s1, s2],
            bar_overrides={s2: {"_keep_bar": True, "open": "100", "high": "100", "low": "100", "close": "100"}},
            issues={s2: ("suspended",)},
        ))
        e_flat = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_flat_susp, benchmark_snapshot=b_ok,
        )
        self.assertEqual((e_flat["state"], e_flat["reason_codes"]), ("excluded", ["target_suspended"]))

        # Combined precedence: excluded > unavailable > pending
        t_combo = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target", session_ids=[s1, s2],
            issues={s1: ("missing_open",), s2: ("provider_delayed",)},
        ))
        b_combo = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "benchmark", session_ids=[s1, s2],
            issues={s2: ("unadjusted_corporate_action",)},
        ))
        e_combo = classify_prediction_maturity(
            pred, rcpt, proto, cal, as_of=as_of, target_snapshot=t_combo, benchmark_snapshot=b_combo,
        )
        self.assertEqual(e_combo["state"], "excluded")
        self.assertEqual(
            e_combo["reason_codes"],
            ["benchmark_unadjusted_corporate_action", "target_missing_open", "target_provider_delayed"],
        )

        # backward_adjusted with split_and_dividend + close-close with missing_open on S_1 -> eligible
        p_cc, r_cc, proto_cc, cal_cc = self._base_bundle(
            start_rule=_CLOSE_RULE, adjustment_method="backward_adjusted",
        )
        t_cc = build_review_market_snapshot(_snapshot_spec(
            proto_cc, cal_cc, "target", session_ids=[s1, s2, s3],
            bar_overrides={s1: {"open": None, "corporate_action_flag": "split_and_dividend"}},
        ))
        b_cc = build_review_market_snapshot(_snapshot_spec(proto_cc, cal_cc, "benchmark", session_ids=[s1, s2, s3]))
        e_cc = classify_prediction_maturity(
            p_cc, r_cc, proto_cc, cal_cc, as_of=as_of, target_snapshot=t_cc, benchmark_snapshot=b_cc,
        )
        self.assertEqual((e_cc["state"], e_cc["reason_codes"]), ("eligible", []))

        # Reject extra benchmark_snapshot on absolute_return
        p_abs, r_abs, proto_abs, cal_abs = self._base_bundle(direction_basis="absolute_return")
        t_abs = build_review_market_snapshot(_snapshot_spec(proto_abs, cal_abs, "target", session_ids=[s1, s2]))
        with self.assertRaises(ContractError):
            classify_prediction_maturity(
                p_abs, r_abs, proto_abs, cal_abs, as_of=as_of,
                target_snapshot=t_abs, benchmark_snapshot=b_ok,
            )

        # Reject currency / price_return_type / adjustment_method / is_synthetic / pre-close bar mismatches
        for field, val in (
            ("currency", "USD"),
            ("price_return_type", "total_return"),
            ("adjustment_method", "forward_adjusted"),
            ("is_synthetic", False),
            ("available_at", "2026-11-13T07:00:00.000001Z"),
        ):
            bad_snap = _rehash_snapshot(b_ok, **{field: val})
            with self.subTest(mismatch=field), self.assertRaises(ContractError):
                classify_prediction_maturity(
                    pred, rcpt, proto, cal, as_of=as_of,
                    target_snapshot=t_s2_open, benchmark_snapshot=bad_snap,
                )

    # ------------------------------------------------------------------
    # 6. Exact Fraction AR/CAR (H=1,3,5), Sum-Before-Rounding, Float64 Killer & BPS Boundaries
    # ------------------------------------------------------------------
    def test_06_exact_fraction_ar_car_multi_session_bankers_rounding_and_bps_boundaries(self):
        # 6a. Hand-calculated H=3 open-close benchmark_relative
        cal = _calendar()
        proto = _protocol(horizon_sessions=3, positive_threshold_bps=50, negative_threshold_bps=-50)
        pred = _prediction(proto, cal, direction="positive")
        rcpt = _receipt(pred)
        sids = ["sse_2026_11_11", "sse_2026_11_12", "sse_2026_11_13"]
        t_snap = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "target", session_ids=sids,
            bar_overrides={
                sids[0]: {"open": "10", "close": "11"},      # +1/10 = 0.1
                sids[1]: {"open": "99", "close": "11.55"},   # +0.55/11 = +1/20 = 0.05 (open ignored!)
                sids[2]: {"open": "50", "close": "11.2035"}, # -0.3465/11.55 = -3/100 = -0.03
            },
        ))
        b_snap = build_review_market_snapshot(_snapshot_spec(
            proto, cal, "benchmark", session_ids=sids,
            bar_overrides={
                sids[0]: {"open": "100", "close": "102"},    # +0.02
                sids[1]: {"open": "100", "close": "103.02"}, # +0.01
                sids[2]: {"open": "100", "close": "104.0502"}, # +0.01
            },
        ))
        res3 = calculate_review_result(
            pred, rcpt, proto, cal, t_snap, b_snap,
            as_of="2026-11-13T07:00:00Z", review_result_id="res_h3", calculated_at="2026-11-13T07:00:00Z",
        )
        # target_sum = 0.1 + 0.05 - 0.03 = 0.12; bench_sum = 0.02 + 0.01 + 0.01 = 0.04; car = 0.08
        self.assertEqual(res3["target_return"], "0.12000000")
        self.assertEqual(res3["benchmark_return"], "0.04000000")
        self.assertEqual(res3["car"], "0.08000000")
        self.assertIs(res3["direction_hit"], True)
        self.assertEqual([seg["basis"] for seg in res3["segments"]],
                         ["open_to_close", "close_to_close", "close_to_close"])

        # 6b. Hand-calculated H=5 close-close benchmark_relative (6 sessions required!)
        proto5 = _protocol(horizon_sessions=5, start_rule=_CLOSE_RULE)
        pred5 = _prediction(proto5, cal, direction="negative")
        rcpt5 = _receipt(pred5, committed_at="2026-11-10T01:29:59Z")  # before Nov 10 open -> starts Nov 10!
        all_sids = [s["session_id"] for s in cal["sessions"]]  # 6 sessions
        t_closes = ["100", "98", "98", "96.04", "96.04", "95.0796"]  # -0.02, 0, -0.02, 0, -0.01 => sum -0.05
        b_closes = ["100", "100", "101", "101", "102.01", "102.01"]  # 0, +0.01, 0, +0.01, 0 => sum +0.02
        t5 = build_review_market_snapshot(_snapshot_spec(
            proto5, cal, "target", session_ids=all_sids,
            bar_overrides={sid: {"open": None, "close": c} for sid, c in zip(all_sids, t_closes)},
        ))
        b5 = build_review_market_snapshot(_snapshot_spec(
            proto5, cal, "benchmark", session_ids=all_sids,
            bar_overrides={sid: {"open": None, "close": c} for sid, c in zip(all_sids, b_closes)},
        ))
        res5 = calculate_review_result(
            pred5, rcpt5, proto5, cal, t5, b5,
            as_of="2026-11-17T07:00:00Z", review_result_id="res_h5", calculated_at="2026-11-17T07:00:00Z",
        )
        self.assertEqual(len(res5["segments"]), 5)
        self.assertTrue(all(seg["basis"] == "close_to_close" for seg in res5["segments"]))
        self.assertEqual(res5["target_return"], "-0.05000000")
        self.assertEqual(res5["benchmark_return"], "0.02000000")
        self.assertEqual(res5["car"], "-0.07000000")
        self.assertIs(res5["direction_hit"], True)

        # 6c. Sum-before-rounding divergence (3 segments each +1/3 * 10^-8 rounds each to 0, sum = 10^-8!)
        proto_abs3 = _protocol(horizon_sessions=3, direction_basis="absolute_return",
                               positive_threshold_bps=0, negative_threshold_bps=0)
        pred_abs3 = _prediction(proto_abs3, cal, direction="positive")
        rcpt_abs3 = _receipt(pred_abs3)
        # r1 = 1/300000000, r2 = 1/300000001, r3 = 1/300000002 -> each rounds to 0.00000000, sum ~ 1.0e-8 -> 0.00000001
        t_div = build_review_market_snapshot(_snapshot_spec(
            proto_abs3, cal, "target", session_ids=sids,
            bar_overrides={
                sids[0]: {"open": "300000000", "close": "300000001"},
                sids[1]: {"open": "100", "close": "300000002"},
                sids[2]: {"open": "100", "close": "300000003"},
            },
        ))
        res_div = calculate_review_result(
            pred_abs3, rcpt_abs3, proto_abs3, cal, t_div, None,
            as_of="2026-11-13T07:00:00Z", review_result_id="res_div", calculated_at="2026-11-13T07:00:00Z",
        )
        self.assertEqual([seg["abnormal_return"] for seg in res_div["segments"]],
                         ["0.00000000", "0.00000000", "0.00000000"])
        self.assertEqual(res_div["car"], "0.00000001")
        self.assertIs(res_div["direction_hit"], True)

        # 6d. Banker's rounding half-to-even (including negative -0.5e-8 -> "0.00000000", NEVER "-0.00000000")
        # and IEEE 754 float64 precision killer ("100000000" -> "100000000.00000001" == +1e-16!)
        proto_abs1 = _protocol(horizon_sessions=1, direction_basis="absolute_return",
                               positive_threshold_bps=0, negative_threshold_bps=0)
        for open_p, close_p, direction, pos_bps, neg_bps, expected_car, expected_hit in (
            # IEEE 754 float64 collapses 100000000.00000001 to 100000000.0; Fraction preserves +1e-16 > 0!
            ("100000000", "100000000.00000001", "positive", 0, 0, "0.00000000", True),
            ("100000000.00000001", "100000000", "negative", 0, 0, "0.00000000", True),
            # Exact zero under 0 bps -> False for both positive and negative
            ("100", "100", "positive", 0, 0, "0.00000000", False),
            ("100", "100", "negative", 0, 0, "0.00000000", False),
            # Banker's rounding ties: 0.5e-8 -> 0, 1.5e-8 -> 2e-8, 2.5e-8 -> 2e-8, -0.5e-8 -> 0.00000000
            ("200000000", "200000001", "positive", 0, 0, "0.00000000", True),
            ("200000000", "200000003", "positive", 0, 0, "0.00000002", True),
            ("200000000", "200000005", "positive", 0, 0, "0.00000002", True),
            ("200000000", "199999999", "negative", 0, 0, "0.00000000", True),
            ("200000000", "199999995", "negative", 0, 0, "-0.00000002", True),
            # Non-zero bps exact boundary (+50 bps = 0.0050, -50 bps = -0.0050) vs 1e-12 inside deadband
            ("1000000", "1005000", "positive", 50, -50, "0.00500000", True),
            ("1000000", "1004999.999999", "positive", 50, -50, "0.00500000", False),
            ("1000000", "995000", "negative", 50, -50, "-0.00500000", True),
            ("1000000", "995000.000001", "negative", 50, -50, "-0.00500000", False),
        ):
            with self.subTest(open_p=open_p, close_p=close_p, direction=direction, bps=(pos_bps, neg_bps)):
                p_i = _protocol(horizon_sessions=1, direction_basis="absolute_return",
                                positive_threshold_bps=pos_bps, negative_threshold_bps=neg_bps)
                pr_i = _prediction(p_i, cal, direction=direction)
                sn_i = build_review_market_snapshot(_snapshot_spec(
                    p_i, cal, "target", session_ids=[sids[0]],
                    bar_overrides={sids[0]: {"open": open_p, "close": close_p}},
                ))
                r_i = calculate_review_result(
                    pr_i, _receipt(pr_i), p_i, cal, sn_i, None,
                    as_of="2026-11-11T07:00:00Z", review_result_id="res_bps", calculated_at="2026-11-11T07:00:00Z",
                )
                self.assertEqual(r_i["car"], expected_car)
                self.assertNotEqual(r_i["car"], "-0.00000000")
                self.assertIs(r_i["direction_hit"], expected_hit)

        # 6e. Non-directional directions keep exact returns with direction_hit=None
        for direction, bucket in (("neutral", "neutral_or_mixed"), ("mixed", "neutral_or_mixed"),
                                  ("uncertain", "abstained")):
            pr_n = _prediction(proto_abs1, cal, direction=direction)
            sn_n = build_review_market_snapshot(_snapshot_spec(
                proto_abs1, cal, "target", session_ids=[sids[0]],
                bar_overrides={sids[0]: {"open": "100", "close": "115"}},
            ))
            r_n = calculate_review_result(
                pr_n, _receipt(pr_n), proto_abs1, cal, sn_n, None,
                as_of="2026-11-11T07:00:00Z", review_result_id="res_nd", calculated_at="2026-11-11T07:00:00Z",
            )
            self.assertEqual((r_n["scoring_bucket"], r_n["car"], r_n["target_return"]),
                             (bucket, "0.15000000", "0.15000000"))
            self.assertEqual(len(r_n["segments"]), 1)
            self.assertIsNone(r_n["direction_hit"])

        # 6f. Flat-bar suspended -> excluded, segments==[], all returns & hit None (NO zero-fill!)
        pr_s = _prediction(proto_abs1, cal, direction="positive")
        sn_s = build_review_market_snapshot(_snapshot_spec(
            proto_abs1, cal, "target", session_ids=[sids[0]],
            bar_overrides={sids[0]: {"_keep_bar": True, "open": "100", "high": "100", "low": "100", "close": "100"}},
            issues={sids[0]: ("suspended",)},
        ))
        r_s = calculate_review_result(
            pr_s, _receipt(pr_s), proto_abs1, cal, sn_s, None,
            as_of="2026-11-11T07:00:00Z", review_result_id="res_susp", calculated_at="2026-11-11T07:00:00Z",
        )
        self.assertEqual((r_s["state"], r_s["reason_codes"], r_s["segments"]),
                         ("excluded", ["target_suspended"], []))
        for field in ("target_return", "benchmark_return", "car", "direction_hit"):
            self.assertIsNone(r_s[field])

    # ------------------------------------------------------------------
    # 7. Pre-Tx1 validation, dynamic clock attacks, and zero dirty DB creation
    # ------------------------------------------------------------------
    def test_07_pre_tx1_validation_dynamic_clock_and_zero_dirty_db(self):
        with TemporaryDirectory() as tmp:
            review = Path(tmp) / "review"
            results_db = review / RESULTS_LEDGER_FILENAME
            cal = _calendar()
            proto = _protocol(horizon_sessions=2)
            pred = _prediction(proto, cal)
            commit_frozen_prediction(review, pred, proto, cal, committed_at=_SEAL)
            # Also commit one unsealed prediction
            unsealed = _prediction(proto, cal, prediction_id="pred_unsealed", prediction_family_id="fam_u")
            with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
                commit_frozen_prediction(review, unsealed, proto, cal, clock=lambda: "BAD")

            t_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "target"))
            b_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark"))
            as_of = "2026-11-12T08:00:00Z"
            early = "2026-11-12T06:59:59.999999Z"
            pred_db_before = _file_sig(review / LEDGER_FILENAME)

            # Every failure below MUST NOT create review-results.db!
            error_cases = [
                ("bad_calc_str", dict(as_of=as_of, calculated_at="GARBAGE"), "review_clock_invalid"),
                ("bad_calc_offset", dict(as_of=as_of, calculated_at="2026-11-12T16:00:00+08:00"), "review_clock_invalid"),
                ("bad_calc_sub", dict(as_of=as_of, calculated_at=_StrSub("2026-11-12T08:00:01Z")), "review_clock_invalid"),
                ("bad_calc_int", dict(as_of=as_of, calculated_at=12345), "review_clock_invalid"),
                ("regressed_calc", dict(as_of=as_of, calculated_at="2026-11-12T07:59:59.999999Z"), "review_clock_regressed"),
                ("bad_calc_on_pending", dict(as_of=early, calculated_at="GARBAGE", target_snapshot=None, benchmark_snapshot=None), "review_clock_invalid"),
                ("regressed_calc_on_pending", dict(as_of=early, calculated_at="2026-11-12T06:00:00Z", target_snapshot=None, benchmark_snapshot=None), "review_clock_regressed"),
                ("as_of_before_commit", dict(as_of="2026-11-10T01:30:59Z", calculated_at=as_of), "review_as_of_before_commit"),
                ("missing_pred", dict(prediction_id="no_such_pred", as_of=as_of, calculated_at=as_of), "review_prediction_not_found"),
                ("unsealed_pred", dict(prediction_id="pred_unsealed", as_of=as_of, calculated_at=as_of), "review_prediction_not_found"),
                ("rev_no_db", dict(as_of=as_of, calculated_at=as_of, evaluation_kind="revision_recalculation", supersedes_review_result_id="r0"), "review_predecessor_invalid"),
                ("clock_not_callable", dict(as_of=as_of, clock="not_callable"), "review_clock_invalid"),
                ("both_clock_and_calc", dict(as_of=as_of, calculated_at=as_of, clock=lambda: as_of), "review_clock_invalid"),
                ("clock_raises", dict(as_of=as_of, clock=lambda: (_ for _ in ()).throw(RuntimeError("boom"))), "review_clock_invalid"),
                ("clock_naive_dt", dict(as_of=as_of, clock=lambda: datetime(2026, 11, 12, 8, 0, 5)), "review_clock_invalid"),
                ("clock_non_utc_dt", dict(as_of=as_of, clock=lambda: datetime(2026, 11, 12, 16, 0, 5, tzinfo=timezone(timedelta(hours=8)))), "review_clock_invalid"),
                ("clock_bad_str", dict(as_of=as_of, clock=lambda: "not_utc"), "review_clock_invalid"),
                ("clock_str_sub", dict(as_of=as_of, clock=lambda: _StrSub("2026-11-12T08:00:05Z")), "review_clock_invalid"),
                ("clock_regressed_dt", dict(as_of=as_of, clock=lambda: datetime(2026, 11, 12, 7, 59, 59, tzinfo=timezone.utc)), "review_clock_regressed"),
            ]
            for label, kwargs, expected_err in error_cases:
                pid = kwargs.pop("prediction_id", pred["prediction_id"])
                opts = {"target_snapshot": t_snap, "benchmark_snapshot": b_snap}
                opts.update(kwargs)
                with self.subTest(case=label), self.assertRaisesRegex(ValueError, f"^{expected_err}$"):
                    evaluate_and_record_prediction(review, pid, review_result_id="res_fail", **opts)
                self.assertFalse(results_db.exists(), f"{label} created dirty review-results.db!")

            # Pending (window_not_closed and provider_delayed) MUST return pending_not_recorded with zero DB creation
            t_delayed = build_review_market_snapshot(_snapshot_spec(
                proto, cal, "target", issues={"sse_2026_11_12": ("provider_delayed",)},
            ))
            for label, opts in (
                ("window_not_closed", dict(as_of=early, target_snapshot=None, benchmark_snapshot=None)),
                ("provider_delayed", dict(as_of=as_of, target_snapshot=t_delayed, benchmark_snapshot=b_snap)),
            ):
                out = evaluate_and_record_prediction(review, pred["prediction_id"], review_result_id="res_pend", **opts)
                validate_review_evaluation_outcome(out)
                self.assertEqual((out["status"], out["persisted"], out["idempotent_replay"], out["review_result"]),
                                 ("pending_not_recorded", False, False, None))
                self.assertFalse(results_db.exists(), f"{label} created review-results.db!")

            # Hostile clock creating a -wal sidecar mid-call must be caught by post-clock preflight
            wal_sidecar = review / (RESULTS_LEDGER_FILENAME + "-wal")
            def _hostile_clock():
                wal_sidecar.write_bytes(b"trap")
                return datetime(2026, 11, 12, 8, 0, 5, tzinfo=timezone.utc)
            try:
                with self.assertRaisesRegex(ValueError, "^review_evaluation_invalid$"):
                    evaluate_and_record_prediction(
                        review, pred["prediction_id"], as_of=as_of, review_result_id="res_trap",
                        target_snapshot=t_snap, benchmark_snapshot=b_snap, clock=_hostile_clock,
                    )
                self.assertFalse(results_db.exists())
            finally:
                if wal_sidecar.exists():
                    wal_sidecar.unlink()

            # Valid UTC datetime clock creates ledger cleanly
            ok = evaluate_and_record_prediction(
                review, pred["prediction_id"], as_of=as_of, review_result_id="res_dt_clock",
                target_snapshot=t_snap, benchmark_snapshot=b_snap,
                clock=lambda: datetime(2026, 11, 12, 8, 0, 5, tzinfo=timezone.utc),
            )
            self.assertEqual(ok["review_result"]["calculated_at"], "2026-11-12T08:00:05.000000Z")
            self.assertEqual(_file_sig(review / LEDGER_FILENAME), pred_db_before)

    # ------------------------------------------------------------------
    # 8. R06 Append-only lifecycle, idempotency, conflicts, revisions, R07 & synthetic/real mix
    # ------------------------------------------------------------------
    def test_08_r06_append_only_lifecycle_revisions_conflicts_and_r07_counts(self):
        with TemporaryDirectory() as tmp:
            review = Path(tmp) / "review"
            cal_syn = _calendar(is_synthetic=True, calendar_id="cal_syn")
            cal_real = _calendar(is_synthetic=False, calendar_id="cal_real")
            proto_syn = _protocol(is_synthetic=True, protocol_id="proto_syn")
            proto_real = _protocol(is_synthetic=False, protocol_id="proto_real")

            p_syn = _prediction(proto_syn, cal_syn, prediction_id="p_syn", prediction_family_id="pf_syn", event_family_id="ef_syn")
            p_real1 = _prediction(proto_real, cal_real, prediction_id="p_real1", prediction_family_id="pf_r1", event_family_id="ef_shared")
            p_real2 = _prediction(proto_real, cal_real, prediction_id="p_real2", prediction_family_id="pf_r2", event_family_id="ef_shared")

            commit_frozen_prediction(review, p_syn, proto_syn, cal_syn, committed_at=_SEAL)
            commit_frozen_prediction(review, p_real1, proto_real, cal_real, committed_at=_SEAL)
            commit_frozen_prediction(review, p_real2, proto_real, cal_real, committed_at=_SEAL)

            as_of = "2026-11-12T08:00:00Z"
            t_syn_unavail = build_review_market_snapshot(_snapshot_spec(
                proto_syn, cal_syn, "target", snapshot_id="t_syn_v1", issues={"sse_2026_11_11": ("missing_open",)},
            ))
            t_syn_eval = build_review_market_snapshot(_snapshot_spec(
                proto_syn, cal_syn, "target", snapshot_id="t_syn_v2",
                bar_overrides={"sse_2026_11_11": {"open": "100", "close": "106"}, "sse_2026_11_12": {"close": "110"}},
            ))
            t_syn_excl = build_review_market_snapshot(_snapshot_spec(
                proto_syn, cal_syn, "target", snapshot_id="t_syn_v3", issues={"sse_2026_11_12": ("suspended",)},
            ))
            b_syn = build_review_market_snapshot(_snapshot_spec(proto_syn, cal_syn, "benchmark", snapshot_id="b_syn_v1"))

            # v1 (unavailable) -> idempotent replay -> conflict checks -> v2 (evaluated) -> v3 (excluded)
            o1 = evaluate_and_record_prediction(
                review, "p_syn", as_of=as_of, review_result_id="r_syn_1",
                target_snapshot=t_syn_unavail, benchmark_snapshot=b_syn, calculated_at="2026-11-12T08:00:10Z",
            )
            self.assertEqual((o1["persisted"], o1["idempotent_replay"], o1["review_result"]["state"]),
                             (True, False, "unavailable"))
            sig1 = _file_sig(review / RESULTS_LEDGER_FILENAME)

            # Replay with later as_of & calculated_at preserves original as_of & calculated_at, 0 writes
            o1_rep = evaluate_and_record_prediction(
                review, "p_syn", as_of="2026-11-12T09:00:00Z", review_result_id="r_syn_1",
                target_snapshot=t_syn_unavail, benchmark_snapshot=b_syn, calculated_at="2026-11-12T09:00:05Z",
            )
            self.assertIs(o1_rep["idempotent_replay"], True)
            self.assertEqual(o1_rep["review_result"], o1["review_result"])
            self.assertEqual(_file_sig(review / RESULTS_LEDGER_FILENAME), sig1)

            # Same prices/issues but different snapshot_id with same result_id -> review_result_id_conflict
            t_syn_unavail_alt = build_review_market_snapshot(_snapshot_spec(
                proto_syn, cal_syn, "target", snapshot_id="t_syn_v1_renamed",
                issues={"sse_2026_11_11": ("missing_open",)},
            ))
            with self.assertRaisesRegex(ValueError, "^review_result_id_conflict$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_1",
                    target_snapshot=t_syn_unavail_alt, benchmark_snapshot=b_syn, calculated_at="2026-11-12T08:00:11Z",
                )

            # Same input manifest with new result_id -> review_input_already_evaluated
            with self.assertRaisesRegex(ValueError, "^review_input_already_evaluated$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_dup_manifest",
                    target_snapshot=t_syn_unavail, benchmark_snapshot=b_syn, calculated_at="2026-11-12T08:00:11Z",
                )

            # Second first_evaluation for same prediction -> review_first_evaluation_exists
            with self.assertRaisesRegex(ValueError, "^review_first_evaluation_exists$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_second_root",
                    target_snapshot=t_syn_eval, benchmark_snapshot=b_syn, calculated_at="2026-11-12T08:00:11Z",
                )

            # Revision with calculated_at < predecessor.calculated_at -> review_clock_regressed
            with self.assertRaisesRegex(ValueError, "^review_clock_regressed$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_2",
                    target_snapshot=t_syn_eval, benchmark_snapshot=b_syn,
                    evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_1",
                    calculated_at="2026-11-12T08:00:09.999999Z",
                )

            # Valid v2 (unavailable -> evaluated)
            o2 = evaluate_and_record_prediction(
                review, "p_syn", as_of=as_of, review_result_id="r_syn_2",
                target_snapshot=t_syn_eval, benchmark_snapshot=b_syn,
                evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_1",
                calculated_at="2026-11-12T08:00:20Z",
            )
            self.assertEqual(o2["review_result"]["state"], "evaluated")

            # Revision replay with explicit calculated_at < parent.calculated_at -> review_clock_regressed
            with self.assertRaisesRegex(ValueError, "^review_clock_regressed$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_2",
                    target_snapshot=t_syn_eval, benchmark_snapshot=b_syn,
                    evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_1",
                    calculated_at="2026-11-12T08:00:09Z",
                )

            # Fork attempt on r_syn_1 -> review_predecessor_invalid
            with self.assertRaisesRegex(ValueError, "^review_predecessor_invalid$"):
                evaluate_and_record_prediction(
                    review, "p_syn", as_of=as_of, review_result_id="r_syn_fork",
                    target_snapshot=t_syn_excl, benchmark_snapshot=b_syn,
                    evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_1",
                    calculated_at="2026-11-12T08:00:30Z",
                )

            # Valid v3 (evaluated -> excluded)
            o3 = evaluate_and_record_prediction(
                review, "p_syn", as_of=as_of, review_result_id="r_syn_3",
                target_snapshot=t_syn_excl, benchmark_snapshot=b_syn,
                evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_2",
                calculated_at="2026-11-12T08:00:30Z",
            )
            self.assertEqual(o3["review_result"]["state"], "excluded")

            # Evaluate the two real predictions sharing ef_shared + shared real snapshots
            t_real = build_review_market_snapshot(_snapshot_spec(proto_real, cal_real, "target", snapshot_id="t_real_v1"))
            b_real = build_review_market_snapshot(_snapshot_spec(proto_real, cal_real, "benchmark", snapshot_id="b_real_v1"))
            # Cross-prediction revision attempt (p_real1 trying to supersede p_syn's r_syn_3) -> review_predecessor_invalid
            with self.assertRaisesRegex(ValueError, "^review_predecessor_invalid$"):
                evaluate_and_record_prediction(
                    review, "p_real1", as_of=as_of, review_result_id="r_cross",
                    target_snapshot=t_real, benchmark_snapshot=b_real,
                    evaluation_kind="revision_recalculation", supersedes_review_result_id="r_syn_3",
                    calculated_at="2026-11-12T08:00:40Z",
                )
            evaluate_and_record_prediction(
                review, "p_real1", as_of=as_of, review_result_id="r_real_1",
                target_snapshot=t_real, benchmark_snapshot=b_real, calculated_at="2026-11-12T08:00:40Z",
            )
            evaluate_and_record_prediction(
                review, "p_real2", as_of=as_of, review_result_id="r_real_2",
                target_snapshot=t_real, benchmark_snapshot=b_real, calculated_at="2026-11-12T08:00:41Z",
            )

            # Verify ledger counts (R07 distinct_event_families_count=2 < distinct_predictions_count=3)
            with patch("os.environ", _StrictNoEnv()):
                verif = verify_review_results_ledger(review)
                chain = list_prediction_review_chain(review, "p_syn")
                self.assertEqual(read_review_result(review, "r_syn_2"), o2["review_result"])
                self.assertIsNone(read_review_result(review, "nonexistent_id"))
                self.assertEqual(list_prediction_review_chain(review, "nonexistent_pred"), [])
            self.assertEqual(chain, [o1["review_result"], o2["review_result"], o3["review_result"]])
            self.assertEqual(verif["snapshots_count"], 6)  # 4 syn + 2 real (deduplicated!)
            self.assertEqual(verif["results_count"], 5)
            self.assertEqual(verif["first_evaluations_count"], 3)
            self.assertEqual(verif["revision_recalculations_count"], 2)
            self.assertEqual(verif["evaluated_count"], 3)
            self.assertEqual(verif["unavailable_count"], 1)
            self.assertEqual(verif["excluded_count"], 1)
            self.assertEqual(verif["synthetic_count"], 3)
            self.assertEqual(verif["real_count"], 2)
            self.assertEqual(verif["distinct_predictions_count"], 3)
            self.assertEqual(verif["distinct_event_families_count"], 2)

            # Invalid identifier rejected before I/O
            with self.assertRaises(ContractError):
                read_review_result(review, _StrSub("r_syn_1"))
            with self.assertRaises(ContractError):
                list_prediction_review_chain(review, "../bad")

    # ------------------------------------------------------------------
    # 9. SQLite triggers: recursive_triggers=OFF + ALL 12 LOCKED_REVISION_CONTEXT_FIELDS
    # ------------------------------------------------------------------
    def test_09_sqlite_triggers_all_12_locked_fields_and_recursive_triggers_off(self):
        with TemporaryDirectory() as tmp:
            review = Path(tmp) / "review"
            cal = _calendar()
            proto = _protocol()
            pred = _prediction(proto, cal)
            commit_frozen_prediction(review, pred, proto, cal, committed_at=_SEAL)
            t1 = build_review_market_snapshot(_snapshot_spec(proto, cal, "target", snapshot_id="t1"))
            t2 = build_review_market_snapshot(_snapshot_spec(
                proto, cal, "target", snapshot_id="t2", bar_overrides={"sse_2026_11_12": {"close": "108"}},
            ))
            b1 = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark", snapshot_id="b1"))
            r1 = evaluate_and_record_prediction(
                review, pred["prediction_id"], as_of="2026-11-12T08:00:00Z",
                review_result_id="r1", target_snapshot=t1, benchmark_snapshot=b1,
                calculated_at="2026-11-12T08:00:01Z",
            )["review_result"]
            # Insert t2 cleanly via valid revision on a second test? No, insert t2 directly for trigger tests
            db_path = review / RESULTS_LEDGER_FILENAME
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("PRAGMA recursive_triggers=OFF")
                db.execute("PRAGMA foreign_keys=ON")

                # 9a. UPDATE, DELETE, INSERT OR REPLACE blocked on both tables
                for tbl, col in (("review_market_snapshots", "manifest_sha256"), ("review_results", "id")):
                    for sql in (
                        f"UPDATE {tbl} SET {col}={col}",
                        f"DELETE FROM {tbl}",
                        f"INSERT OR REPLACE INTO {tbl} SELECT * FROM {tbl}",
                    ):
                        with self.subTest(tbl=tbl, sql=sql[:20]), self.assertRaises(sqlite3.IntegrityError):
                            db.execute(sql)

                # 9b. Invalid JSON, non-object JSON, column-vs-JSON mismatch on snapshots
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO review_market_snapshots VALUES ('a','b','c','d','{bad')")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO review_market_snapshots VALUES ('a','b','c','d','[]')")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(
                        "INSERT INTO review_market_snapshots VALUES (?,?,?,?,?)",
                        ("0" * 64, t2["market_snapshot_id"], t2["instrument_id"],
                         t2["calendar_snapshot_sha256"], canonical_json(t2)),
                    )

                # Insert valid t2 snapshot so revision attempts pass FK check
                db.execute(
                    "INSERT INTO review_market_snapshots VALUES (?,?,?,?,?)",
                    (t2["manifest_sha256"], t2["market_snapshot_id"], t2["instrument_id"],
                     t2["calendar_snapshot_sha256"], canonical_json(t2)),
                )

                def _insert_raw_result(res):
                    cols = (
                        res["review_result_id"], res["prediction_id"], res["evaluation_protocol_id"],
                        res["algorithm_version"], res["target_market_snapshot_sha256"],
                        res["benchmark_market_snapshot_sha256"], res["input_manifest_sha256"],
                        res["evaluation_kind"], res["supersedes_review_result_id"],
                        res["calculated_at"], payload_sha256(res), canonical_json(res),
                    )
                    db.execute("INSERT INTO review_results VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", cols)

                # Build a valid revision base object
                base_rev = {
                    **r1,
                    "review_result_id": "r_mut",
                    "target_market_snapshot_id": t2["market_snapshot_id"],
                    "target_market_snapshot_sha256": t2["manifest_sha256"],
                    "evaluation_kind": "revision_recalculation",
                    "supersedes_review_result_id": "r1",
                    "calculated_at": "2026-11-12T08:00:05Z",
                }
                base_rev["input_manifest_sha256"] = compute_review_input_manifest_sha256(base_rev)

                # 9c. Test ALL 12 LOCKED_REVISION_CONTEXT_FIELDS individually against trigger!
                mutations = {
                    "prediction_id": "different_pred",
                    "prediction_family_id": "different_pfam",
                    "event_family_id": "different_efam",
                    "prediction_content_sha256": "b" * 64,
                    "committed_at": "2026-11-10T01:32:00Z",
                    "evaluation_protocol_id": "different_proto",
                    "evaluation_protocol_sha256": "c" * 64,
                    "calendar_snapshot_id": "different_cal",
                    "calendar_snapshot_sha256": "d" * 64,
                    "algorithm_version": "other-algo/0.2",
                    "scoring_formula_version": _CLOSE_FORMULA,
                    "is_synthetic": False,
                }
                self.assertEqual(set(mutations), set(LOCKED_REVISION_CONTEXT_FIELDS))
                for field, bad_val in mutations.items():
                    tampered = deepcopy(base_rev)
                    tampered[field] = bad_val
                    # Recompute manifest hash if field is part of manifest so only context trigger blocks it
                    if field != "algorithm_version":
                        tampered["input_manifest_sha256"] = compute_review_input_manifest_sha256(tampered)
                    else:
                        tampered["input_manifest_sha256"] = "e" * 64
                    with self.subTest(locked_field=field), self.assertRaises(sqlite3.IntegrityError):
                        _insert_raw_result(tampered)

                # Also test JSON type confusion on is_synthetic (1 instead of true)
                tampered_type = deepcopy(base_rev)
                tampered_type["is_synthetic"] = 1
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_raw_result(tampered_type)

                # 9d. Structural trigger guards: duplicate root, kind mismatch, self-ref, missing FK
                dup_root = {
                    **base_rev, "review_result_id": "r_dup_root",
                    "evaluation_kind": "first_evaluation", "supersedes_review_result_id": None,
                }
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_raw_result(dup_root)

                kind_mismatch = {**base_rev, "evaluation_kind": "first_evaluation"}
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_raw_result(kind_mismatch)

                self_ref = {**base_rev, "review_result_id": "r_self", "supersedes_review_result_id": "r_self"}
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_raw_result(self_ref)

                # Insert valid r2, then verify fork on r1 is blocked by trigger
                _insert_raw_result(base_rev)
                fork = {
                    **base_rev, "review_result_id": "r_fork", "input_manifest_sha256": "9" * 64,
                }
                with self.assertRaises(sqlite3.IntegrityError):
                    _insert_raw_result(fork)
                db.rollback()

            # Ledger remains clean and verified
            self.assertEqual(verify_review_results_ledger(review)["results_count"], 1)

    # ------------------------------------------------------------------
    # 10. Read-only verifier: recomputation tamper detection, DDL, WAL, sidecars, empty/0-byte/schema-0
    # ------------------------------------------------------------------
    def test_10_readonly_verifier_recomputation_tamper_ddl_wal_and_sidecars(self):
        with TemporaryDirectory() as tmp:
            review = Path(tmp) / "review"
            cal = _calendar()
            proto = _protocol()
            pred = _prediction(proto, cal)
            commit_frozen_prediction(review, pred, proto, cal, committed_at=_SEAL)
            t1 = build_review_market_snapshot(_snapshot_spec(proto, cal, "target", snapshot_id="t1"))
            t2 = build_review_market_snapshot(_snapshot_spec(
                proto, cal, "target", snapshot_id="t2", bar_overrides={"sse_2026_11_12": {"close": "109"}},
            ))
            b1 = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark", snapshot_id="b1"))

            r1 = evaluate_and_record_prediction(
                review, pred["prediction_id"], as_of="2026-11-12T08:00:00Z",
                review_result_id="r1", target_snapshot=t1, benchmark_snapshot=b1,
                calculated_at="2026-11-12T08:00:05Z",
            )["review_result"]
            r2 = evaluate_and_record_prediction(
                review, pred["prediction_id"], as_of="2026-11-12T08:00:00Z",
                review_result_id="r2", target_snapshot=t2, benchmark_snapshot=b1,
                evaluation_kind="revision_recalculation", supersedes_review_result_id="r1",
                calculated_at="2026-11-12T08:00:10Z",
            )["review_result"]

            res_db = review / RESULTS_LEDGER_FILENAME
            pred_db = review / LEDGER_FILENAME
            clean_res_bytes = res_db.read_bytes()
            clean_pred_bytes = pred_db.read_bytes()

            def _tamper_row(result_id, new_obj, *, raw_payload=None):
                with closing(sqlite3.connect(res_db)) as db, db:
                    (name, ddl), = db.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
                        "AND tbl_name='review_results' AND name='review_results_no_update'"
                    )
                    db.execute(f'DROP TRIGGER "{name}"')
                    payload_text = canonical_json(new_obj) if raw_payload is None else raw_payload
                    db.execute(
                        "UPDATE review_results SET calculated_at=?, payload=?, result_sha256=? WHERE id=?",
                        (new_obj["calculated_at"], payload_text, payload_sha256(new_obj), result_id),
                    )
                    db.execute(ddl)

            # 10a. Independent recomputation catches every tampered value EVEN WITH REHASHED result_sha256
            tamper_cases = [
                ("car", r1 | {"car": "0.99999999"}),
                ("direction_hit", r1 | {"direction_hit": not r1["direction_hit"]}),
                ("target_return", r1 | {"target_return": "0.12345678"}),
                ("segment_ar", {**r1, "segments": [{**r1["segments"][0], "abnormal_return": "0.12345678"}, r1["segments"][1]]}),
                ("overlap_ids", r1 | {"overlap_event_family_ids": sorted([r1["event_family_id"], "extra_ev"])}),
                ("as_of_early", r1 | {"as_of": "2026-11-11T00:00:00Z"}),
            ]
            for label, tampered in tamper_cases:
                res_db.write_bytes(clean_res_bytes)
                validate_review_result(tampered)
                _tamper_row("r1", tampered)
                before_r, before_p = _file_sig(res_db), _file_sig(pred_db)
                with self.subTest(tamper=label), patch("os.environ", _StrictNoEnv()):
                    with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                        verify_review_results_ledger(review)
                self.assertEqual((_file_sig(res_db), _file_sig(pred_db)), (before_r, before_p))

            # 10b. Non-canonical JSON (pretty-printed) rejected
            res_db.write_bytes(clean_res_bytes)
            _tamper_row("r1", r1, raw_payload=json.dumps(r1, indent=2, sort_keys=True))
            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                verify_review_results_ledger(review)

            # 10c. Monotonic calculated_at violation on revision (r2 < r1) rejected
            res_db.write_bytes(clean_res_bytes)
            _tamper_row("r2", r2 | {"calculated_at": "2026-11-12T08:00:04Z"})
            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                verify_review_results_ledger(review)

            # 10d. DDL tampering: dropped trigger, extra index, extra table, schema-0
            for label, sql in (
                ("drop_trigger", "DROP TRIGGER review_results_no_delete"),
                ("extra_index", "CREATE INDEX rogue_idx ON review_results(calculated_at)"),
                ("extra_table", "CREATE TABLE rogue(x TEXT)"),
                ("user_version_0", "PRAGMA user_version=0"),
            ):
                res_db.write_bytes(clean_res_bytes)
                with closing(sqlite3.connect(res_db)) as db, db:
                    db.execute(sql)
                with self.subTest(ddl=label), self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                    verify_review_results_ledger(review)

            # 10e. WAL header \x02\x02, 0-byte DB, sidecar files rejected BEFORE sqlite3.connect
            for label, mutate in (
                ("wal_header", lambda: res_db.write_bytes(clean_res_bytes[:18] + b"\x02\x02" + clean_res_bytes[20:])),
                ("zero_byte", lambda: res_db.write_bytes(b"")),
            ):
                mutate()
                with self.subTest(preflight=label), patch("market_intel.review.calculate.sqlite3.connect") as conn:
                    with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                        verify_review_results_ledger(review)
                    conn.assert_not_called()

            res_db.write_bytes(clean_res_bytes)
            for suffix in ("-wal", "-shm", "-journal"):
                sc = res_db.with_name(res_db.name + suffix)
                sc.write_bytes(b"sidecar")
                try:
                    with patch("market_intel.review.calculate.sqlite3.connect") as conn:
                        with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                            verify_review_results_ledger(review)
                        conn.assert_not_called()
                finally:
                    sc.unlink()

            # 10f. Missing review-predictions.db rejected; appending prediction correction preserves verification
            pred_db.unlink()
            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                verify_review_results_ledger(review)
            pred_db.write_bytes(clean_pred_bytes)
            res_db.write_bytes(clean_res_bytes)

            # Orphan corrupted snapshot row in review_market_snapshots must be caught
            with closing(sqlite3.connect(res_db)) as db, db:
                bad_snap = deepcopy(t1)
                bad_snap["market_snapshot_id"] = "corrupt_orphan"
                bad_snap["bars"][0]["close"] = "999"  # bar_sha256 & manifest_sha256 now invalid!
                db.execute(
                    "INSERT INTO review_market_snapshots VALUES (?,?,?,?,?)",
                    ("f" * 64, "corrupt_orphan", bad_snap["instrument_id"],
                     bad_snap["calendar_snapshot_sha256"],
                     canonical_json(bad_snap | {"manifest_sha256": "f" * 64})),
                )
            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                verify_review_results_ledger(review)
            res_db.write_bytes(clean_res_bytes)

            # Appending a correction prediction p_v2 in review-predictions.db does NOT break historical results
            pred_corr = _prediction(
                proto, cal, prediction_id="pred_b55_01_v2", supersedes_prediction_id=pred["prediction_id"],
            )
            commit_frozen_prediction(review, pred_corr, proto, cal, committed_at="2026-11-12T08:05:00Z")
            self.assertEqual(verify_review_results_ledger(review)["results_count"], 2)

            # 10g. Empty schema-1 review-results.db is valid (results_count == 0)
            empty_dir = Path(tmp) / "empty_review"
            commit_frozen_prediction(empty_dir, pred, proto, cal, committed_at=_SEAL)
            empty_res = empty_dir / RESULTS_LEDGER_FILENAME
            with closing(sqlite3.connect(empty_res)) as db, db:
                calc_mod._create_schema(db)
            rep = verify_review_results_ledger(empty_dir)
            self.assertEqual((rep["results_count"], rep["snapshots_count"], rep["distinct_event_families_count"]),
                             (0, 0, 0))

    # ------------------------------------------------------------------
    # 11. Windows path security: UNC, real & dangling NTFS junctions (mklink /J), URI chars, overlap
    # ------------------------------------------------------------------
    def test_11_windows_path_security_unc_real_and_dangling_ntfs_junctions_and_uri_chars(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Special URI characters (#, %20, spaces, Unicode) in review_dir
            special_dir = root / "dir #1 %20 市场"
            cal = _calendar()
            proto = _protocol()
            pred = _prediction(proto, cal)
            commit_frozen_prediction(special_dir, pred, proto, cal, committed_at=_SEAL)
            t_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "target"))
            b_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark"))
            as_of = "2026-11-12T08:00:00Z"

            q = build_maturity_queue(special_dir, as_of=as_of, snapshots=[t_snap, b_snap])
            self.assertEqual(q["eligible_count"], 1)
            out = evaluate_and_record_prediction(
                special_dir, pred["prediction_id"], as_of=as_of, review_result_id="res_uri",
                target_snapshot=t_snap, benchmark_snapshot=b_snap, calculated_at="2026-11-12T08:00:01Z",
            )
            self.assertEqual(out["status"], "recorded")
            self.assertEqual(verify_review_results_ledger(special_dir)["results_count"], 1)
            self.assertEqual(read_review_result(special_dir, "res_uri")["review_result_id"], "res_uri")
            self.assertEqual(len(list_prediction_review_chain(special_dir, pred["prediction_id"])), 1)

            # UNC paths rejected across all APIs & CLI
            for unc in (r"\\server\share\review", "//server/share/review"):
                with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                    build_maturity_queue(unc, as_of=as_of)
                with self.assertRaisesRegex(ValueError, "^review_evaluation_invalid$"):
                    evaluate_and_record_prediction(
                        unc, pred["prediction_id"], as_of=as_of, review_result_id="r_unc",
                        target_snapshot=t_snap, benchmark_snapshot=b_snap, calculated_at=as_of,
                    )
                with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                    verify_review_results_ledger(unc)

            # Windows real & dangling NTFS directory junctions via mklink /J
            if os.name == "nt":
                real_dir = root / "real_review"
                commit_frozen_prediction(real_dir, pred, proto, cal, committed_at=_SEAL)
                evaluate_and_record_prediction(
                    real_dir, pred["prediction_id"], as_of=as_of, review_result_id="r_j",
                    target_snapshot=t_snap, benchmark_snapshot=b_snap, calculated_at=as_of,
                )

                # 11a. review_dir itself is a real junction, then dangling junction
                j_review = root / "junction_review"
                _mk_junction(j_review, real_dir)
                try:
                    with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                        build_maturity_queue(j_review, as_of=as_of)
                    with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                        verify_review_results_ledger(j_review)
                    with self.assertRaisesRegex(ValueError, "^review_evaluation_invalid$"):
                        evaluate_and_record_prediction(
                            j_review, pred["prediction_id"], as_of=as_of, review_result_id="r_j2",
                            target_snapshot=t_snap, benchmark_snapshot=b_snap, calculated_at=as_of,
                        )
                finally:
                    j_review.rmdir()

                # Dangling review_dir junction
                dangling_target = root / "dangling_target"
                dangling_target.mkdir()
                j_dangling = root / "junction_dangling"
                _mk_junction(j_dangling, dangling_target)
                dangling_target.rmdir()
                try:
                    self.assertFalse(j_dangling.exists())
                    with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                        build_maturity_queue(j_dangling, as_of=as_of)
                    with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                        verify_review_results_ledger(j_dangling)
                finally:
                    j_dangling.rmdir()

                # 11b. Sidecar (-wal, -shm, -journal) as real & dangling junctions on review-results.db
                for suffix in ("-wal", "-shm", "-journal"):
                    jt = root / f"jt_{suffix.strip('-')}"
                    jt.mkdir()
                    sc = real_dir / (RESULTS_LEDGER_FILENAME + suffix)
                    _mk_junction(sc, jt)
                    try:
                        with patch("market_intel.review.calculate.sqlite3.connect") as conn:
                            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                                verify_review_results_ledger(real_dir)
                            conn.assert_not_called()
                        jt.rmdir()
                        self.assertFalse(sc.exists())
                        with patch("market_intel.review.calculate.sqlite3.connect") as conn:
                            with self.assertRaisesRegex(ValueError, "^review_results_ledger_invalid$"):
                                verify_review_results_ledger(real_dir)
                            conn.assert_not_called()
                    finally:
                        sc.rmdir()

                # 11c. CLI JSON input behind real & dangling NTFS junction
                in_dir = root / "json_real"
                in_dir.mkdir()
                (in_dir / "snap.json").write_text(canonical_json(t_snap), encoding="utf-8")
                j_in = root / "json_junction"
                _mk_junction(j_in, in_dir)
                try:
                    code, _, err = self._run_cli(["freeze-market-snapshot", "--input", str(j_in / "snap.json")])
                    self.assertEqual((code, json.loads(err)["reason"]), (1, "review_market_snapshot_invalid"))
                    (in_dir / "snap.json").unlink()
                    in_dir.rmdir()
                    code, _, err = self._run_cli(["freeze-market-snapshot", "--input", str(j_in / "snap.json")])
                    self.assertEqual((code, json.loads(err)["reason"]), (1, "review_market_snapshot_invalid"))
                finally:
                    j_in.rmdir()

    # ------------------------------------------------------------------
    # 12. Pure-Python Zero-Env CLI: limits (1 MiB / 2 MiB), BOM, JSON bombs, flags, exit 0/2/1, subprocess
    # ------------------------------------------------------------------
    def test_12_cli_pure_python_zero_env_exit_codes_limits_and_subprocess(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            review = root / "review"
            cal = _calendar()
            proto = _protocol()
            pred = _prediction(proto, cal)
            commit_frozen_prediction(review, pred, proto, cal, committed_at=_SEAL)
            t_spec = _snapshot_spec(proto, cal, "target")
            t_snap = build_review_market_snapshot(t_spec)
            b_snap = build_review_market_snapshot(_snapshot_spec(proto, cal, "benchmark"))
            as_of = "2026-11-12T08:00:00Z"
            early = "2026-11-12T06:59:59Z"

            # 12a. Exact 1 MiB (accepted) vs 1 MiB + 1 (rejected) for --input and --target-snapshot
            t_bytes = canonical_json(t_snap).encode("utf-8")
            exact_1m = root / "exact_1m.json"
            over_1m = root / "over_1m.json"
            exact_1m.write_bytes(t_bytes + b" " * (1024 * 1024 - len(t_bytes)))
            over_1m.write_bytes(t_bytes + b" " * (1024 * 1024 - len(t_bytes) + 1))
            self.assertEqual(exact_1m.stat().st_size, 1024 * 1024)
            self.assertEqual(over_1m.stat().st_size, 1024 * 1024 + 1)

            code, out, err = self._run_cli(["freeze-market-snapshot", "--input", str(exact_1m)])
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out), t_snap)
            code, out, err = self._run_cli(["freeze-market-snapshot", "--input", str(over_1m)])
            self.assertEqual((code, out, json.loads(err)["reason"]), (1, "", "review_market_snapshot_invalid"))

            # Exact 2 MiB (accepted) vs 2 MiB + 1 (rejected) for --snapshots
            snaps_bytes = canonical_json([t_snap, b_snap]).encode("utf-8")
            exact_2m = root / "exact_2m.json"
            over_2m = root / "over_2m.json"
            exact_2m.write_bytes(snaps_bytes + b" " * (2 * 1024 * 1024 - len(snaps_bytes)))
            over_2m.write_bytes(snaps_bytes + b" " * (2 * 1024 * 1024 - len(snaps_bytes) + 1))
            code, out, err = self._run_cli([
                "build-maturity-queue", "--review-dir", str(review), "--as-of", as_of,
                "--snapshots", str(exact_2m),
            ])
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["eligible_count"], 1)
            code, out, err = self._run_cli([
                "build-maturity-queue", "--review-dir", str(review), "--as-of", as_of,
                "--snapshots", str(over_2m),
            ])
            self.assertEqual((code, out, json.loads(err)["reason"]), (1, "", "maturity_queue_invalid"))

            # 12b. JSON bombs & malformed inputs: BOM, invalid UTF-8, duplicate keys, NaN/-Infinity, recursion bomb, wrong root type
            bomb = root / "bomb.json"
            for payload in (
                b"\xef\xbb\xbf" + t_bytes,
                b"\xff\xfe",
                b'{"a":1,"a":2}',
                b'{"x":NaN}',
                b'{"x":Infinity}',
                b'{"x":-Infinity}',
                b"[" * 2500 + b"]" * 2500,
                b"[]",
            ):
                bomb.write_bytes(payload)
                code, out, err = self._run_cli(["freeze-market-snapshot", "--input", str(bomb)])
                self.assertEqual((code, out, json.loads(err)["reason"]), (1, "", "review_market_snapshot_invalid"))

            # Wrong top-level type for --snapshots ({}) and --target-snapshot ([])
            bomb.write_bytes(b"{}")
            code, _, err = self._run_cli([
                "build-maturity-queue", "--review-dir", str(review), "--as-of", as_of, "--snapshots", str(bomb),
            ])
            self.assertEqual((code, json.loads(err)["reason"]), (1, "maturity_queue_invalid"))
            bomb.write_bytes(b"[]")
            code, _, err = self._run_cli([
                "evaluate-prediction", "--review-dir", str(review), "--prediction-id", pred["prediction_id"],
                "--as-of", as_of, "--review-result-id", "r_bad", "--target-snapshot", str(bomb),
            ])
            self.assertEqual((code, json.loads(err)["reason"]), (1, "review_evaluation_invalid"))
            self.assertFalse((review / RESULTS_LEDGER_FILENAME).exists())

            # 12c. Adversarial CLI flags: --flag=value, empty value, duplicate flag, --flag --help, --help --unknown, extra positional, canary
            t_file = root / "target.json"
            b_file = root / "bench.json"
            t_file.write_text(canonical_json(t_snap), encoding="utf-8")
            b_file.write_text(canonical_json(b_snap), encoding="utf-8")

            # Valid --flag=value syntax
            code, out, err = self._run_cli([f"freeze-market-snapshot", f"--input={t_file}"])
            self.assertEqual((code, err), (0, ""))

            bad_cli_invocations = [
                (["freeze-market-snapshot", "--input="], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", "--input"], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", "--input", "--help"], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", "--help", f"--{_CANARY}"], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", f"--{_CANARY}", "--help"], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", "--input", str(t_file), "--input", str(t_file)], "review_market_snapshot_invalid"),
                (["freeze-market-snapshot", "--input", str(t_file), _CANARY], "review_market_snapshot_invalid"),
                (["build-maturity-queue", "--review-dir", str(review), "--as-of", as_of, "-x"], "maturity_queue_invalid"),
                (["evaluate-prediction", "--review-dir", str(review), "--prediction-id", _CANARY,
                  "--as-of", as_of, "--review-result-id", "r1", "--unknown", "1"], "review_evaluation_invalid"),
                (["verify-review-results-ledger", "--review-dir", str(review), "--extra", _CANARY], "review_results_ledger_invalid"),
            ]
            for argv, expected_reason in bad_cli_invocations:
                code, out, err = self._run_cli(argv)
                self.assertEqual((code, out), (1, ""), f"argv={argv}")
                self.assertEqual(json.loads(err), {
                    "status": "failed", "error_type": "ValueError", "reason": expected_reason,
                })
                self.assertNotIn(_CANARY, err)

            # 12d. Real subprocess verification of all 4 commands and exit codes 0, 2, 1
            env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            def _subproc(args):
                return subprocess.run(
                    [sys.executable, "-X", "utf8", "-m", "market_intel", *args],
                    capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                )

            p_freeze = _subproc(["freeze-market-snapshot", "--input", str(t_file)])
            self.assertEqual((p_freeze.returncode, p_freeze.stderr), (0, ""))

            p_queue = _subproc(["build-maturity-queue", "--review-dir", str(review), "--as-of", as_of])
            self.assertEqual((p_queue.returncode, p_queue.stderr), (0, ""))
            self.assertEqual(json.loads(p_queue.stdout)["eligible_count"], 1)

            # Exit code 2 (pending_not_recorded) with ZERO DB created
            p_pend = _subproc([
                "evaluate-prediction", "--review-dir", str(review),
                "--prediction-id", pred["prediction_id"], "--as-of", early,
                "--review-result-id", "r_sub_1",
            ])
            self.assertEqual((p_pend.returncode, p_pend.stderr), (2, ""))
            self.assertEqual(json.loads(p_pend.stdout)["status"], "pending_not_recorded")
            self.assertFalse((review / RESULTS_LEDGER_FILENAME).exists())

            # Exit code 0 (recorded)
            p_rec = _subproc([
                "evaluate-prediction", "--review-dir", str(review),
                "--prediction-id", pred["prediction_id"], "--as-of", as_of,
                "--review-result-id", "r_sub_1",
                "--target-snapshot", str(t_file), "--benchmark-snapshot", str(b_file),
                "--calculated-at", "2026-11-12T08:00:05Z",
            ])
            self.assertEqual((p_rec.returncode, p_rec.stderr), (0, ""))
            self.assertEqual(json.loads(p_rec.stdout)["status"], "recorded")

            # Exit code 0 (revision_recalculation via --flag=value syntax)
            t2_snap = build_review_market_snapshot(_snapshot_spec(
                proto, cal, "target", snapshot_id="target_rev_v2",
                bar_overrides={"sse_2026_11_12": {"close": "112"}},
            ))
            t2_file = root / "target_v2.json"
            t2_file.write_text(canonical_json(t2_snap), encoding="utf-8")
            p_rev = _subproc([
                "evaluate-prediction", f"--review-dir={review}",
                f"--prediction-id={pred['prediction_id']}", f"--as-of={as_of}",
                "--review-result-id=r_sub_2",
                f"--target-snapshot={t2_file}", f"--benchmark-snapshot={b_file}",
                "--evaluation-kind=revision_recalculation", "--supersedes=r_sub_1",
                "--calculated-at=2026-11-12T08:00:10Z",
            ])
            self.assertEqual((p_rev.returncode, p_rev.stderr), (0, ""))
            self.assertEqual(json.loads(p_rev.stdout)["review_result"]["supersedes_review_result_id"], "r_sub_1")

            # Exit code 0 (verify)
            p_ver = _subproc(["verify-review-results-ledger", "--review-dir", str(review)])
            self.assertEqual((p_ver.returncode, p_ver.stderr), (0, ""))
            self.assertEqual(json.loads(p_ver.stdout)["results_count"], 2)

            # Exit code 1 (invalid)
            p_err = _subproc(["verify-review-results-ledger", "--review-dir", str(root / "missing")])
            self.assertEqual((p_err.returncode, p_err.stdout), (1, ""))
            self.assertEqual(json.loads(p_err.stderr)["reason"], "review_results_ledger_invalid")


if __name__ == "__main__":
    unittest.main()
