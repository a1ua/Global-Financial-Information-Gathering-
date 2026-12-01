"""Independent adversarial QA suite for Batch54 (B54-REV01-PROTOCOL-PREDICTIONS)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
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
from market_intel.review.predictions import (
    LEDGER_FILENAME,
    _create_schema,
    commit_frozen_prediction,
    list_prediction_family_chain,
    read_frozen_prediction,
    verify_prediction_ledger,
)
from market_intel.review.protocol import (
    CONFIDENCES,
    DIRECTION_BASES,
    DIRECTIONS,
    EVALUATION_PROTOCOL_SCHEMA,
    EVALUATION_WINDOW_PLAN_SCHEMA,
    FROZEN_PREDICTION_RECORD_SCHEMA,
    FROZEN_PREDICTION_SCHEMA,
    LOCKED_CORRECTION_CONTEXT_FIELDS,
    PREDICTION_FREEZE_RULES_VERSION,
    PREDICTION_LEDGER_VERIFICATION_SCHEMA,
    PREDICTION_RECEIPT_SCHEMA,
    SCORING_FORMULAS,
    SESSION_CALENDAR_SCHEMA,
    START_RULES,
    build_evaluation_protocol,
    build_session_calendar,
    plan_evaluation_window,
    validate_evaluation_protocol,
    validate_evaluation_window_plan,
    validate_frozen_prediction,
    validate_frozen_prediction_record,
    validate_prediction_bindings,
    validate_prediction_ledger_verification,
    validate_session_calendar,
)


_OPEN_RULE = "next_session_open_strictly_after_committed_at"
_CLOSE_RULE = "next_session_close_strictly_after_committed_at"
_CANARY = "CANARY_SECRET_TOKEN_9f8e7d"
_CREATED = "2026-11-10T01:29:00Z"  # 09:29 Asia/Shanghai
_SEAL = "2026-11-10T01:31:00Z"     # 09:31 Asia/Shanghai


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


def _protocol_spec(**overrides):
    spec = {
        "schema_version": EVALUATION_PROTOCOL_SCHEMA,
        "protocol_id": "cn_open_close_v1",
        "protocol_version": "v1",
        "is_synthetic": False,
        "created_at": "2026-11-09T00:00:00Z",
        "start_rule": _OPEN_RULE,
        "horizon_sessions": 2,
        "direction_basis": "benchmark_relative",
        "target_instrument_id": "sse_600519",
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
    }
    spec.update(overrides)
    return spec


def _protocol(**overrides):
    return build_evaluation_protocol(_protocol_spec(**overrides))


def _calendar_spec(**overrides):
    spec = {
        "schema_version": SESSION_CALENDAR_SCHEMA,
        "calendar_snapshot_id": "sse_2026_nov",
        "exchange": "SSE",
        "timezone": "Asia/Shanghai",
        "is_synthetic": False,
        "sessions": [
            {
                "session_id": f"sse_202611{day:02d}",
                "session_date": f"2026-11-{day:02d}",
                "opens_at": f"2026-11-{day:02d}T01:30:00Z",
                "closes_at": f"2026-11-{day:02d}T07:00:00Z",
            }
            for day in (10, 11, 12, 13)
        ],
    }
    spec.update(overrides)
    return spec


def _calendar(**overrides):
    return build_session_calendar(_calendar_spec(**overrides))


def _prediction(protocol, calendar, **overrides):
    payload = {
        "schema_version": FROZEN_PREDICTION_SCHEMA,
        "prediction_id": "pred_001",
        "prediction_family_id": "pfam_001",
        "event_family_id": "efam_001",
        "event_version_ids": ["ev_001", "ev_002"],
        "evidence_ids": ["evi_001", "evi_002", "evi_003"],
        "cluster_version_id": "clu_001",
        "model_call_id": "call_" + "0123456789abcdef" * 2,
        "created_at": _CREATED,
        "evidence_cutoff": "2026-11-10T01:28:00Z",
        "target_instrument_id": protocol["target_instrument_id"],
        "benchmark_instrument_id": protocol["benchmark_instrument_id"],
        "direction": "positive",
        "direction_basis": protocol["direction_basis"],
        "judgment_confidence": "high",
        "reasoning": "政策公告支撑短期超额表现，但需跟踪成交量。",
        "counter_evidence": ["evi_002"],
        "abstention_reason": None,
        "evaluation_protocol_id": protocol["protocol_id"],
        "evaluation_protocol_sha256": protocol["protocol_sha256"],
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "rules_version": PREDICTION_FREEZE_RULES_VERSION,
        "input_manifest_sha256": "d" * 64,
        "supersedes_prediction_id": None,
        "is_synthetic": protocol["is_synthetic"],
    }
    payload.update(overrides)
    return payload


def _receipt(prediction, committed_at=_SEAL):
    return {
        "schema_version": PREDICTION_RECEIPT_SCHEMA,
        "prediction_id": prediction["prediction_id"],
        "content_sha256": payload_sha256(prediction),
        "committed_at": committed_at,
    }


def _rehash(payload, digest_field, **overrides):
    body = {k: v for k, v in payload.items() if k != digest_field}
    body.update(overrides)
    return {**body, digest_field: payload_sha256(body)}


def _snapshot(path):
    return path.read_bytes(), path.stat().st_mtime_ns


class Batch54Rev01QATests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory(prefix="qa-b54-"))).resolve()
        self.review_dir = self.tmp / "review-ledger"
        self.protocol = _protocol()
        self.calendar = _calendar()
        self.prediction = _prediction(self.protocol, self.calendar)

    def _make_junction(self, target: Path, link: Path):
        if os.name == "nt":
            res = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"mklink /J failed: {res.stderr!r}")
            self.addCleanup(lambda: link.rmdir() if link.exists() or os.path.lexists(link) else None)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(lambda: link.unlink() if link.is_symlink() else None)

    def _invoke_cli(self, *argv):
        stdout, stderr = StringIO(), StringIO()
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch.object(os, "environ", _StrictNoEnv()),
            patch.object(cli.argparse, "ArgumentParser", side_effect=AssertionError("argparse used")),
            patch.object(cli.getopt, "getopt", side_effect=AssertionError("getopt used")),
        ):
            code = cli.main([str(arg) for arg in argv])
        return code, stdout.getvalue(), stderr.getvalue()

    # ------------------------------------------------------------------
    # 1. Frozen constants & exact field counts
    # ------------------------------------------------------------------
    def test_01_frozen_constants_and_exact_field_counts(self):
        self.assertEqual(EVALUATION_PROTOCOL_SCHEMA, "evaluation-protocol/0.1")
        self.assertEqual(SESSION_CALENDAR_SCHEMA, "evaluation-session-calendar/0.1")
        self.assertEqual(FROZEN_PREDICTION_SCHEMA, "frozen-prediction/0.1")
        self.assertEqual(PREDICTION_RECEIPT_SCHEMA, "prediction-commit-receipt/0.1")
        self.assertEqual(EVALUATION_WINDOW_PLAN_SCHEMA, "evaluation-window-plan/0.1")
        self.assertEqual(PREDICTION_LEDGER_VERIFICATION_SCHEMA, "prediction-ledger-verification/0.1")
        self.assertEqual(FROZEN_PREDICTION_RECORD_SCHEMA, "frozen-prediction-record/0.1")
        self.assertEqual(PREDICTION_FREEZE_RULES_VERSION, "rev01-prediction-freeze/0.1")
        self.assertEqual(START_RULES, frozenset({_OPEN_RULE, _CLOSE_RULE}))
        self.assertEqual(SCORING_FORMULAS, frozenset({"ar-car-open-close/0.1", "ar-car-close-close/0.1"}))
        self.assertEqual(DIRECTIONS, frozenset({"positive", "negative", "neutral", "mixed", "uncertain"}))
        self.assertEqual(DIRECTION_BASES, frozenset({"benchmark_relative", "absolute_return"}))
        self.assertEqual(CONFIDENCES, frozenset({"low", "medium", "high"}))
        self.assertEqual(
            LOCKED_CORRECTION_CONTEXT_FIELDS,
            (
                "prediction_family_id",
                "event_family_id",
                "target_instrument_id",
                "benchmark_instrument_id",
                "direction_basis",
                "evaluation_protocol_id",
                "evaluation_protocol_sha256",
                "calendar_snapshot_id",
                "calendar_snapshot_sha256",
                "is_synthetic",
            ),
        )

        plan = plan_evaluation_window(self.prediction, _receipt(self.prediction), self.protocol, self.calendar)
        verification = {
            "schema_version": PREDICTION_LEDGER_VERIFICATION_SCHEMA,
            "status": "verified",
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "db_schema_version": 1,
            "predictions_count": 1,
            "sealed_receipts_count": 1,
            "prediction_families_count": 1,
            "event_families_count": 1,
            "corrections_count": 0,
            "synthetic_count": 0,
            "real_count": 1,
            "all_sealed": True,
        }
        record = {
            "schema_version": FROZEN_PREDICTION_RECORD_SCHEMA,
            "prediction": self.prediction,
            "receipt": _receipt(self.prediction),
            "window_plan": plan,
            "content_sha256": payload_sha256(self.prediction),
        }

        self.assertEqual(len(self.protocol), 20)
        self.assertEqual(len(self.calendar), 7)
        self.assertTrue(all(len(s) == 4 for s in self.calendar["sessions"]))
        self.assertEqual(len(self.prediction), 26)
        self.assertEqual(len(plan), 17)
        self.assertEqual(len(verification), 14)
        self.assertEqual(len(record), 5)
        self.assertEqual(len(record["receipt"]), 4)

        for name, validator, sample in (
            ("protocol", validate_evaluation_protocol, self.protocol),
            ("calendar", validate_session_calendar, self.calendar),
            ("prediction", validate_frozen_prediction, self.prediction),
            ("plan", validate_evaluation_window_plan, plan),
            ("verification", validate_prediction_ledger_verification, verification),
            ("record", validate_frozen_prediction_record, record),
        ):
            with self.subTest(schema=name, mode="extra_key"):
                with self.assertRaises(ContractError):
                    validator({**sample, "unexpected_extra": 1})
            for key in sample:
                with self.subTest(schema=name, missing=key):
                    trimmed = {k: v for k, v in sample.items() if k != key}
                    with self.assertRaises(ContractError):
                        validator(trimmed)

        # Session missing/extra field check
        for key in ("session_id", "session_date", "opens_at", "closes_at"):
            bad_session = {k: v for k, v in self.calendar["sessions"][0].items() if k != key}
            with self.assertRaises(ContractError):
                validate_session_calendar(_rehash(self.calendar, "calendar_snapshot_sha256", sessions=[bad_session]))
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _rehash(
                    self.calendar,
                    "calendar_snapshot_sha256",
                    sessions=[{**self.calendar["sessions"][0], "extra": 1}],
                )
            )

    # ------------------------------------------------------------------
    # 2. Strict types, subclasses, Unicode, controls, zero mutation & zero canary echo
    # ------------------------------------------------------------------
    def test_02_strict_types_subclasses_unicode_controls_and_zero_canary_echo(self):
        proto_before = deepcopy(self.protocol)
        cal_before = deepcopy(self.calendar)
        pred_before = deepcopy(self.prediction)

        # Protocol strict types & subclasses
        proto_bad = [
            _DictSub(self.protocol),
            {_StrSub("protocol_id"): "cn_open_close_v1", **{k: v for k, v in self.protocol.items() if k != "protocol_id"}},
            {**self.protocol, "protocol_id": _StrSub(self.protocol["protocol_id"])},
            _rehash(self.protocol, "protocol_sha256", horizon_sessions=True),
            _rehash(self.protocol, "protocol_sha256", horizon_sessions=False),
            _rehash(self.protocol, "protocol_sha256", horizon_sessions=_IntSub(2)),
            _rehash(self.protocol, "protocol_sha256", positive_threshold_bps=True),
            _rehash(self.protocol, "protocol_sha256", negative_threshold_bps=False),
            _rehash(self.protocol, "protocol_sha256", is_synthetic=0),
            _rehash(self.protocol, "protocol_sha256", is_synthetic=1),
            _rehash(self.protocol, "protocol_sha256", created_at="٢٠٢٦-11-09T00:00:00Z"),
            _rehash(self.protocol, "protocol_sha256", created_at="2026-11-09T00:00:00+00:00"),
            _rehash(self.protocol, "protocol_sha256", protocol_id=_CANARY + "!bad"),
            _rehash(self.protocol, "protocol_sha256", protocol_id="a" * 129),
            {**self.protocol, "protocol_sha256": self.protocol["protocol_sha256"].upper()},
        ]
        for case in proto_bad:
            with self.assertRaises(ContractError) as cm:
                validate_evaluation_protocol(case)
            self.assertNotIn(_CANARY, str(cm.exception))

        # Build protocol with str subclass key for protocol_sha256
        spec = _protocol_spec()
        with self.assertRaises(ContractError):
            build_evaluation_protocol({**spec, _StrSub("protocol_sha256"): self.protocol["protocol_sha256"]})
        with self.assertRaises(ContractError):
            build_evaluation_protocol({**spec, "protocol_sha256": None})

        # Calendar strict types & bad timezone / date
        cal_bad = [
            _DictSub(self.calendar),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone=" Asia/Shanghai"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="Asia/Shanghai "),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="UTC\n"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="Asia/../Asia/Shanghai"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="/Asia/Shanghai"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="Asia/Shanghai/"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone="Asia//Shanghai"),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone=_StrSub("Asia/Shanghai")),
            _rehash(self.calendar, "calendar_snapshot_sha256", timezone=_CANARY),
            _rehash(self.calendar, "calendar_snapshot_sha256", sessions=_ListSub(self.calendar["sessions"])),
            _rehash(self.calendar, "calendar_snapshot_sha256", is_synthetic=0),
            {**self.calendar, "calendar_snapshot_sha256": self.calendar["calendar_snapshot_sha256"].upper()},
            _rehash(
                self.calendar,
                "calendar_snapshot_sha256",
                sessions=[{**self.calendar["sessions"][0], "session_date": "2026-02-29"}],
            ),
            _rehash(
                self.calendar,
                "calendar_snapshot_sha256",
                sessions=[{**self.calendar["sessions"][0], "session_date": "2026-02-30"}],
            ),
            _rehash(
                self.calendar,
                "calendar_snapshot_sha256",
                sessions=[{**self.calendar["sessions"][0], "session_date": "٢٠٢٦-11-10"}],
            ),
            _rehash(
                self.calendar,
                "calendar_snapshot_sha256",
                sessions=[_DictSub(self.calendar["sessions"][0])],
            ),
        ]
        for case in cal_bad:
            with self.assertRaises(ContractError) as cm:
                validate_session_calendar(case)
            self.assertNotIn(_CANARY, str(cm.exception))

        # Valid leap date 2024-02-29 must pass
        validate_session_calendar(
            _calendar(
                sessions=[
                    {
                        "session_id": "sse_20240229",
                        "session_date": "2024-02-29",
                        "opens_at": "2024-02-29T01:30:00Z",
                        "closes_at": "2024-02-29T07:00:00Z",
                    }
                ]
            )
        )

        # Prediction controls, surrogates, lengths, subclasses, canary
        for ctrl in ("\x00", "\t", "\n", "\r", "\x1f", "\x7f"):
            with self.subTest(control=repr(ctrl)):
                with self.assertRaises(ContractError) as cm:
                    validate_frozen_prediction({**self.prediction, "reasoning": f"{_CANARY}{ctrl}text"})
                self.assertNotIn(_CANARY, str(cm.exception))
                with self.assertRaises(ContractError) as cm:
                    validate_frozen_prediction(
                        {
                            **self.prediction,
                            "direction": "uncertain",
                            "abstention_reason": f"{_CANARY}{ctrl}reason",
                        }
                    )
                self.assertNotIn(_CANARY, str(cm.exception))

        for surrogate in ("\ud800", "\udfff"):
            with self.assertRaises(ContractError) as cm:
                validate_frozen_prediction({**self.prediction, "reasoning": _CANARY + surrogate})
            self.assertNotIn(_CANARY, str(cm.exception))
            with self.assertRaises(ContractError) as cm:
                validate_frozen_prediction(
                    {
                        **self.prediction,
                        "direction": "uncertain",
                        "abstention_reason": _CANARY + surrogate,
                    }
                )
            self.assertNotIn(_CANARY, str(cm.exception))

        # Exact max lengths pass; +1 fails
        validate_frozen_prediction({**self.prediction, "prediction_id": "a" * 128, "reasoning": "x" * 2000})
        validate_frozen_prediction(
            {**self.prediction, "direction": "uncertain", "abstention_reason": "y" * 500}
        )
        for bad_pred in (
            _DictSub(self.prediction),
            {**self.prediction, "prediction_id": "a" * 129},
            {**self.prediction, "reasoning": "x" * 2001},
            {**self.prediction, "reasoning": "   "},
            {**self.prediction, "reasoning": _StrSub("ok")},
            {**self.prediction, "direction": "uncertain", "abstention_reason": "y" * 501},
            {**self.prediction, "direction": "uncertain", "abstention_reason": "\u3000"},
            {**self.prediction, "event_version_ids": _ListSub(["ev_001"])},
            {**self.prediction, "evidence_ids": [_StrSub("evi_001")]},
            {**self.prediction, "counter_evidence": _ListSub([])},
            {**self.prediction, "input_manifest_sha256": "D" * 64},
            {**self.prediction, "is_synthetic": 1},
        ):
            with self.assertRaises(ContractError) as cm:
                validate_frozen_prediction(bad_pred)
            self.assertNotIn(_CANARY, str(cm.exception))

        # Zero input mutation
        self.assertEqual(self.protocol, proto_before)
        self.assertEqual(self.calendar, cal_before)
        self.assertEqual(self.prediction, pred_before)

    # ------------------------------------------------------------------
    # 3. Protocol & Calendar bidirectional invariants + DST & 500-session limit
    # ------------------------------------------------------------------
    def test_03_protocol_and_calendar_bidirectional_invariants_and_dst(self):
        # Valid boundary thresholds & close-close absolute return adjusted protocol
        validate_evaluation_protocol(
            _protocol(
                protocol_id="us_close_abs",
                start_rule=_CLOSE_RULE,
                scoring_formula_version="ar-car-close-close/0.1",
                horizon_sessions=1,
                direction_basis="absolute_return",
                benchmark_instrument_id=None,
                currency="USD",
                price_return_type="total_return",
                adjustment_method="forward_adjusted",
                corporate_action_policy="use_adjusted_series",
                positive_threshold_bps=0,
                negative_threshold_bps=0,
            )
        )
        validate_evaluation_protocol(
            _protocol(
                horizon_sessions=5,
                currency="HKD",
                adjustment_method="backward_adjusted",
                corporate_action_policy="use_adjusted_series",
                positive_threshold_bps=10000,
                negative_threshold_bps=-10000,
            )
        )

        # Bidirectional protocol violations
        for override in (
            {"start_rule": _CLOSE_RULE},
            {"scoring_formula_version": "ar-car-close-close/0.1"},
            {"direction_basis": "absolute_return"},
            {"benchmark_instrument_id": None},
            {"benchmark_instrument_id": self.protocol["target_instrument_id"]},
            {"adjustment_method": "forward_adjusted"},
            {"adjustment_method": "backward_adjusted"},
            {"corporate_action_policy": "use_adjusted_series"},
            {"horizon_sessions": 0},
            {"horizon_sessions": 6},
            {"positive_threshold_bps": -1},
            {"positive_threshold_bps": 10001},
            {"negative_threshold_bps": 1},
            {"negative_threshold_bps": -10001},
            {"currency": "EUR"},
            {"missing_data_policy": "zero_fill"},
            {"overlap_policy": "count_all"},
        ):
            with self.subTest(protocol_override=override), self.assertRaises(ContractError):
                validate_evaluation_protocol(_rehash(self.protocol, "protocol_sha256", **override))

        # Reverse direction: absolute_return with non-null benchmark, close_rule with open formula, adjusted with exclude
        close_abs = _protocol(
            protocol_id="close_abs",
            start_rule=_CLOSE_RULE,
            scoring_formula_version="ar-car-close-close/0.1",
            direction_basis="absolute_return",
            benchmark_instrument_id=None,
            adjustment_method="forward_adjusted",
            corporate_action_policy="use_adjusted_series",
        )
        for override in (
            {"start_rule": _OPEN_RULE},
            {"scoring_formula_version": "ar-car-open-close/0.1"},
            {"benchmark_instrument_id": "sse_000300"},
            {"direction_basis": "benchmark_relative"},
            {"adjustment_method": "unadjusted"},
            {"corporate_action_policy": "exclude_unadjusted_split_or_dividend"},
        ):
            with self.subTest(reverse_override=override), self.assertRaises(ContractError):
                validate_evaluation_protocol(_rehash(close_abs, "protocol_sha256", **override))

        # Calendar: Asia/Shanghai cross-UTC-midnight valid boundary
        validate_session_calendar(
            _calendar(
                sessions=[
                    {
                        "session_id": "s_midnight",
                        "session_date": "2026-11-10",
                        "opens_at": "2026-11-09T16:00:00Z",  # 2026-11-10 00:00:00+08:00
                        "closes_at": "2026-11-10T15:59:59.999999Z",  # 2026-11-10 23:59:59.999999+08:00
                    }
                ]
            )
        )
        # 1us before local midnight -> previous local day -> rejected
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _calendar(
                    sessions=[
                        {
                            "session_id": "s_early",
                            "session_date": "2026-11-10",
                            "opens_at": "2026-11-09T15:59:59.999999Z",
                            "closes_at": "2026-11-10T07:00:00Z",
                        }
                    ]
                )
            )

        # DST America/New_York spring (EDT UTC-4) and fall (EST UTC-5)
        validate_session_calendar(
            _calendar(
                exchange="US",
                timezone="America/New_York",
                sessions=[
                    {
                        "session_id": "us_spring",
                        "session_date": "2026-03-09",
                        "opens_at": "2026-03-09T13:30:00Z",
                        "closes_at": "2026-03-10T03:59:59Z",  # 23:59:59 EDT on 2026-03-09
                    },
                    {
                        "session_id": "us_fall",
                        "session_date": "2026-11-02",
                        "opens_at": "2026-11-02T14:30:00Z",
                        "closes_at": "2026-11-03T04:59:59Z",  # 23:59:59 EST on 2026-11-02
                    },
                ],
            )
        )
        # 1 second past EST midnight -> local date 2026-11-03 != 2026-11-02 -> rejected
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _calendar(
                    exchange="US",
                    timezone="America/New_York",
                    sessions=[
                        {
                            "session_id": "us_fall_late",
                            "session_date": "2026-11-02",
                            "opens_at": "2026-11-02T14:30:00Z",
                            "closes_at": "2026-11-03T05:00:00Z",
                        }
                    ],
                )
            )

        # Year 9999 overflow in astimezone(Asia/Shanghai) -> ContractError, not unhandled OverflowError
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _rehash(
                    self.calendar,
                    "calendar_snapshot_sha256",
                    sessions=[
                        {
                            "session_id": "s_max",
                            "session_date": "9999-12-31",
                            "opens_at": "9999-12-31T01:30:00Z",
                            "closes_at": "9999-12-31T23:59:59Z",
                        }
                    ],
                )
            )

        # Touching sessions (opens_at == prev.closes_at) and same-day sessions rejected
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _rehash(
                    self.calendar,
                    "calendar_snapshot_sha256",
                    timezone="UTC",
                    sessions=[
                        {
                            "session_id": "s1",
                            "session_date": "2026-11-10",
                            "opens_at": "2026-11-10T01:00:00Z",
                            "closes_at": "2026-11-10T05:00:00Z",
                        },
                        {
                            "session_id": "s2",
                            "session_date": "2026-11-10",
                            "opens_at": "2026-11-10T06:00:00Z",
                            "closes_at": "2026-11-10T09:00:00Z",
                        },
                    ],
                )
            )
        with self.assertRaises(ContractError):
            validate_session_calendar(
                _rehash(
                    self.calendar,
                    "calendar_snapshot_sha256",
                    timezone="UTC",
                    sessions=[
                        {
                            "session_id": "s1",
                            "session_date": "2026-11-10",
                            "opens_at": "2026-11-10T01:00:00Z",
                            "closes_at": "2026-11-10T23:59:59Z",
                        },
                        {
                            "session_id": "s2",
                            "session_date": "2026-11-11",
                            "opens_at": "2026-11-10T23:59:59Z",
                            "closes_at": "2026-11-11T09:00:00Z",
                        },
                    ],
                )
            )

        # 500 sessions allowed; 501 sessions rejected
        base_day = datetime(2025, 1, 1, tzinfo=timezone.utc)
        sessions_500 = [
            {
                "session_id": f"s_{idx:03d}",
                "session_date": (base_day + timedelta(days=idx)).date().isoformat(),
                "opens_at": (base_day + timedelta(days=idx, hours=1, minutes=30)).isoformat().replace("+00:00", "Z"),
                "closes_at": (base_day + timedelta(days=idx, hours=7)).isoformat().replace("+00:00", "Z"),
            }
            for idx in range(500)
        ]
        validate_session_calendar(_calendar(sessions=sessions_500))
        sessions_501 = [
            *sessions_500,
            {
                "session_id": "s_500",
                "session_date": (base_day + timedelta(days=500)).date().isoformat(),
                "opens_at": (base_day + timedelta(days=500, hours=1, minutes=30)).isoformat().replace("+00:00", "Z"),
                "closes_at": (base_day + timedelta(days=500, hours=7)).isoformat().replace("+00:00", "Z"),
            },
        ]
        with self.assertRaises(ContractError):
            validate_session_calendar(_rehash(self.calendar, "calendar_snapshot_sha256", sessions=sessions_501))

    # ------------------------------------------------------------------
    # 4. Frozen prediction, window plan, record, and ledger verification invariants
    # ------------------------------------------------------------------
    def test_04_frozen_prediction_window_plan_and_ledger_verification_invariants(self):
        # evidence_cutoff == created_at allowed; +1us rejected
        validate_frozen_prediction({**self.prediction, "evidence_cutoff": _CREATED})
        validate_frozen_prediction({**self.prediction, "evidence_cutoff": "2026-11-10T01:29:00.000000Z"})
        with self.assertRaises(ContractError):
            validate_frozen_prediction({**self.prediction, "evidence_cutoff": "2026-11-10T01:29:00.000001Z"})

        # model_call_id valid null + bad shapes
        validate_frozen_prediction({**self.prediction, "model_call_id": None})
        for bad_call in (
            "call_" + "a" * 31,
            "call_" + "a" * 33,
            "call_" + "g" * 32,
            "call_" + "A" * 32,
            "CALL_" + "a" * 32,
            "call_" + "a" * 32 + "\n",
            "",
            123,
            _StrSub("call_" + "a" * 32),
        ):
            with self.subTest(bad_call=bad_call), self.assertRaises(ContractError):
                validate_frozen_prediction({**self.prediction, "model_call_id": bad_call})

        # 100 IDs allowed; 101 rejected
        ids_100 = [f"id_{i:03d}" for i in range(100)]
        ids_101 = [f"id_{i:03d}" for i in range(101)]
        validate_frozen_prediction(
            {**self.prediction, "event_version_ids": ids_100, "evidence_ids": ids_100, "counter_evidence": []}
        )
        for bad_ids in (
            {"event_version_ids": ids_101},
            {"evidence_ids": ids_101, "counter_evidence": []},
            {"event_version_ids": []},
            {"event_version_ids": ["ev_002", "ev_001"]},
            {"event_version_ids": ["ev_001", "ev_001"]},
            {"counter_evidence": ["evi_003", "evi_001"]},
            {"counter_evidence": ["evi_001", "evi_001"]},
            {"counter_evidence": ["evi_999"]},
        ):
            with self.subTest(bad_ids=bad_ids), self.assertRaises(ContractError):
                validate_frozen_prediction({**self.prediction, **bad_ids})

        # All 5 directions abstention_reason bidirectional rule
        for direction in DIRECTIONS:
            if direction == "uncertain":
                validate_frozen_prediction({**self.prediction, "direction": direction, "abstention_reason": "信息冲突"})
                with self.assertRaises(ContractError):
                    validate_frozen_prediction({**self.prediction, "direction": direction, "abstention_reason": None})
            else:
                validate_frozen_prediction({**self.prediction, "direction": direction, "abstention_reason": None})
                with self.assertRaises(ContractError):
                    validate_frozen_prediction({**self.prediction, "direction": direction, "abstention_reason": "不应填写"})

        # Window plan invariants
        plan = plan_evaluation_window(self.prediction, _receipt(self.prediction), self.protocol, self.calendar)
        validate_evaluation_window_plan(plan)
        for bad_plan in (
            {**plan, "sessions": [self.calendar["sessions"][0], self.calendar["sessions"][1]]},  # opens_at < committed
            {
                **plan,
                "committed_at": "2026-11-11T01:30:00.000000Z",  # equals first plan session opens_at
            },
            {**plan, "status": "pending_insufficient_calendar"},
            {**plan, "sessions": [plan["sessions"][0]]},  # status=planned but len=1 != horizon=2
            {**plan, "scoring_bucket": "invalid_bucket"},
            {**plan, "excluded_pre_commit_sessions_count": -1},
            {**plan, "excluded_pre_commit_sessions_count": True},
            {**plan, "sessions": plan["sessions"][::-1]},
        ):
            with self.assertRaises(ContractError):
                validate_evaluation_window_plan(bad_plan)

        # Frozen prediction record cross-bindings
        record = {
            "schema_version": FROZEN_PREDICTION_RECORD_SCHEMA,
            "prediction": self.prediction,
            "receipt": _receipt(self.prediction),
            "window_plan": plan,
            "content_sha256": payload_sha256(self.prediction),
        }
        validate_frozen_prediction_record(record)
        for bad_rec in (
            {**record, "content_sha256": "e" * 64},
            {**record, "window_plan": {**plan, "scoring_bucket": "abstained"}},
            {**record, "window_plan": {**plan, "is_synthetic": True}},
            {**record, "window_plan": {**plan, "committed_at": "2026-11-10T01:32:00Z"}},
        ):
            with self.assertRaises(ContractError):
                validate_frozen_prediction_record(bad_rec)

        # Ledger verification invariants: empty ledger valid
        empty_v = {
            "schema_version": PREDICTION_LEDGER_VERIFICATION_SCHEMA,
            "status": "verified",
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "db_schema_version": 1,
            "predictions_count": 0,
            "sealed_receipts_count": 0,
            "prediction_families_count": 0,
            "event_families_count": 0,
            "corrections_count": 0,
            "synthetic_count": 0,
            "real_count": 0,
            "all_sealed": True,
        }
        validate_prediction_ledger_verification(empty_v)
        for bad_v in (
            {**empty_v, "all_sealed": False},
            {**empty_v, "event_families_count": 1},
            {**empty_v, "prediction_families_count": 1},
            {**empty_v, "corrections_count": 1},
            {**empty_v, "predictions_count": 1, "sealed_receipts_count": 1, "real_count": 1, "corrections_count": 1, "event_families_count": 1},
            {**empty_v, "predictions_count": 2, "sealed_receipts_count": 3, "real_count": 2, "prediction_families_count": 2, "event_families_count": 1, "all_sealed": False},
            {**empty_v, "predictions_count": 2, "sealed_receipts_count": 1, "real_count": 2, "prediction_families_count": 2, "event_families_count": 1, "all_sealed": True},
            {**empty_v, "predictions_count": 2, "sealed_receipts_count": 2, "real_count": 2, "prediction_families_count": 2, "event_families_count": 3},
            {**empty_v, "read_only": False},
            {**empty_v, "network_called": True},
            {**empty_v, "model_called": True},
            {**empty_v, "db_schema_version": 2},
        ):
            with self.assertRaises(ContractError):
                validate_prediction_ledger_verification(bad_v)

    # ------------------------------------------------------------------
    # 5. R04 window planner exact boundaries & cross-bindings
    # ------------------------------------------------------------------
    def test_05_r04_window_planner_exact_boundaries_and_cross_bindings(self):
        sessions = self.calendar["sessions"]
        # R04 canonical example: created 09:29+08 (01:29Z), committed 09:31+08 (01:31Z), open 09:30+08 (01:30Z)
        plan = plan_evaluation_window(self.prediction, _receipt(self.prediction, _SEAL), self.protocol, self.calendar)
        self.assertEqual(plan["sessions"], sessions[1:3])
        self.assertEqual(plan["excluded_pre_commit_sessions_count"], 1)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["scoring_bucket"], "directional")

        # Exact microsecond boundary around 01:30:00Z
        before_1us = plan_evaluation_window(
            self.prediction, _receipt(self.prediction, "2026-11-10T01:29:59.999999Z"), self.protocol, self.calendar
        )
        self.assertEqual(before_1us["sessions"], sessions[0:2])
        self.assertEqual(before_1us["excluded_pre_commit_sessions_count"], 0)

        for equal_open in ("2026-11-10T01:30:00Z", "2026-11-10T01:30:00.000000Z"):
            at_open = plan_evaluation_window(
                self.prediction, _receipt(self.prediction, equal_open), self.protocol, self.calendar
            )
            self.assertEqual(at_open["sessions"], sessions[1:3])
            self.assertEqual(at_open["excluded_pre_commit_sessions_count"], 1)

        # Insufficient remaining sessions (1 left for horizon=2, and 0 left)
        partial = plan_evaluation_window(
            self.prediction, _receipt(self.prediction, "2026-11-12T01:30:00Z"), self.protocol, self.calendar
        )
        self.assertEqual(partial["status"], "pending_insufficient_calendar")
        self.assertEqual(partial["sessions"], sessions[3:4])
        self.assertEqual(partial["excluded_pre_commit_sessions_count"], 3)

        empty = plan_evaluation_window(
            self.prediction, _receipt(self.prediction, "2026-11-13T01:30:00Z"), self.protocol, self.calendar
        )
        self.assertEqual(empty["status"], "pending_insufficient_calendar")
        self.assertEqual(empty["sessions"], [])
        self.assertEqual(empty["excluded_pre_commit_sessions_count"], 4)

        # Mutating returned plan sessions does not mutate caller calendar
        cal_before = deepcopy(self.calendar)
        plan["sessions"][0]["session_id"] = "mutated_local"
        self.assertEqual(self.calendar, cal_before)

        # Cross-binding failures
        other_proto = _protocol(protocol_id="other_proto")
        abs_proto = _protocol(
            protocol_id="abs_proto", direction_basis="absolute_return", benchmark_instrument_id=None
        )
        future_proto = _protocol(created_at="2026-11-10T01:29:00.000001Z")
        synth_proto = _protocol(is_synthetic=True)
        synth_cal = _calendar(is_synthetic=True)
        other_cal = _calendar(calendar_snapshot_id="other_cal")

        for pred, proto, cal in (
            (self.prediction, other_proto, self.calendar),
            (_prediction(future_proto, self.calendar), future_proto, self.calendar),
            (_prediction(synth_proto, self.calendar), synth_proto, self.calendar),
            (self.prediction, self.protocol, synth_cal),
            (self.prediction, self.protocol, other_cal),
            ({**self.prediction, "target_instrument_id": "szse_000001"}, self.protocol, self.calendar),
            ({**self.prediction, "benchmark_instrument_id": "sse_000016"}, self.protocol, self.calendar),
            ({**self.prediction, "direction_basis": "absolute_return", "benchmark_instrument_id": None}, self.protocol, self.calendar),
            (_prediction(abs_proto, self.calendar, evaluation_protocol_id=self.protocol["protocol_id"], evaluation_protocol_sha256=self.protocol["protocol_sha256"]), self.protocol, self.calendar),
        ):
            with self.assertRaises(ContractError):
                validate_prediction_bindings(pred, proto, cal)

        # committed_at < created_at rejected
        with self.assertRaises(ContractError):
            plan_evaluation_window(
                self.prediction, _receipt(self.prediction, "2026-11-10T01:28:59.999999Z"), self.protocol, self.calendar
            )

    # ------------------------------------------------------------------
    # 6. SQLite triggers & all 10 LOCKED_CORRECTION_CONTEXT_FIELDS
    # ------------------------------------------------------------------
    def test_06_sqlite_triggers_and_all_ten_locked_context_fields(self):
        commit_frozen_prediction(self.review_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        db_path = self.review_dir / LEDGER_FILENAME

        # Test EVERY SINGLE ONE of the 10 LOCKED_CORRECTION_CONTEXT_FIELDS
        alt_proto_id = _protocol(protocol_id="cn_open_close_v2")
        alt_proto_sha = _protocol(protocol_version="v2")  # same protocol_id, different sha256
        alt_target_proto = _protocol(target_instrument_id="sse_601318")
        alt_bench_proto = _protocol(benchmark_instrument_id="sse_000016")
        alt_basis_proto = _protocol(
            protocol_id="cn_abs_v1", direction_basis="absolute_return", benchmark_instrument_id=None
        )
        alt_cal_id = _calendar(calendar_snapshot_id="sse_2026_nov_alt")
        alt_cal_sha = _calendar(
            sessions=[*self.calendar["sessions"][:3]]  # same calendar_snapshot_id, different sha256
        )
        synth_proto = _protocol(is_synthetic=True)
        synth_cal = _calendar(is_synthetic=True)

        locked_mutations = {
            "prediction_family_id": (
                {**self.prediction, "prediction_id": "p_mut_fam", "supersedes_prediction_id": "pred_001", "prediction_family_id": "pfam_other"},
                self.protocol,
                self.calendar,
            ),
            "event_family_id": (
                {**self.prediction, "prediction_id": "p_mut_evt", "supersedes_prediction_id": "pred_001", "event_family_id": "efam_other"},
                self.protocol,
                self.calendar,
            ),
            "target_instrument_id": (
                _prediction(alt_target_proto, self.calendar, prediction_id="p_mut_tgt", supersedes_prediction_id="pred_001"),
                alt_target_proto,
                self.calendar,
            ),
            "benchmark_instrument_id": (
                _prediction(alt_bench_proto, self.calendar, prediction_id="p_mut_bmk", supersedes_prediction_id="pred_001"),
                alt_bench_proto,
                self.calendar,
            ),
            "direction_basis": (
                _prediction(alt_basis_proto, self.calendar, prediction_id="p_mut_bas", supersedes_prediction_id="pred_001"),
                alt_basis_proto,
                self.calendar,
            ),
            "evaluation_protocol_id": (
                _prediction(alt_proto_id, self.calendar, prediction_id="p_mut_pid", supersedes_prediction_id="pred_001"),
                alt_proto_id,
                self.calendar,
            ),
            "evaluation_protocol_sha256": (
                _prediction(alt_proto_sha, self.calendar, prediction_id="p_mut_psha", supersedes_prediction_id="pred_001"),
                alt_proto_sha,
                self.calendar,
            ),
            "calendar_snapshot_id": (
                _prediction(self.protocol, alt_cal_id, prediction_id="p_mut_cid", supersedes_prediction_id="pred_001"),
                self.protocol,
                alt_cal_id,
            ),
            "calendar_snapshot_sha256": (
                _prediction(self.protocol, alt_cal_sha, prediction_id="p_mut_csha", supersedes_prediction_id="pred_001"),
                self.protocol,
                alt_cal_sha,
            ),
            "is_synthetic": (
                _prediction(synth_proto, synth_cal, prediction_id="p_mut_syn", supersedes_prediction_id="pred_001"),
                synth_proto,
                synth_cal,
            ),
        }
        self.assertEqual(set(locked_mutations.keys()), set(LOCKED_CORRECTION_CONTEXT_FIELDS))

        # 1) Python layer must reject all 10 with prediction_predecessor_invalid
        for field, (mut_pred, mut_proto, mut_cal) in locked_mutations.items():
            with self.subTest(layer="python", field=field):
                with self.assertRaisesRegex(ValueError, "^prediction_predecessor_invalid$"):
                    commit_frozen_prediction(
                        self.review_dir, mut_pred, mut_proto, mut_cal, committed_at="2026-11-10T01:32:00Z"
                    )

        # 2) Raw SQLite with PRAGMA recursive_triggers=OFF must ALSO block all 10 + UPDATE/DELETE/REPLACE/R05
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=OFF")

            for table, pk in (
                ("evaluation_protocols", "protocol_sha256"),
                ("evaluation_calendars", "calendar_snapshot_sha256"),
                ("frozen_predictions", "id"),
                ("prediction_commit_receipts", "prediction_id"),
            ):
                for sql in (
                    f"UPDATE {table} SET {pk}={pk}",
                    f"DELETE FROM {table}",
                    f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
                ):
                    with self.subTest(table=table, sql=sql), self.assertRaises(sqlite3.IntegrityError), db:
                        db.execute(sql)

            # Same protocol_id with different start_rule blocked by evaluation_protocols_insert_guard (R05)
            close_same_id = _protocol(
                protocol_id=self.protocol["protocol_id"],
                start_rule=_CLOSE_RULE,
                scoring_formula_version="ar-car-close-close/0.1",
            )
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(
                    "INSERT INTO evaluation_protocols VALUES (?,?,?)",
                    (close_same_id["protocol_sha256"], close_same_id["protocol_id"], canonical_json(close_same_id)),
                )

            # Insert auxiliary protocols/calendars so FK check doesn't mask the trigger test
            for proto in (alt_proto_id, alt_proto_sha, alt_target_proto, alt_bench_proto, alt_basis_proto, synth_proto):
                with db:
                    db.execute(
                        "INSERT INTO evaluation_protocols VALUES (?,?,?)",
                        (proto["protocol_sha256"], proto["protocol_id"], canonical_json(proto)),
                    )
            for cal in (alt_cal_id, alt_cal_sha, synth_cal):
                with db:
                    db.execute(
                        "INSERT INTO evaluation_calendars VALUES (?,?,?)",
                        (cal["calendar_snapshot_sha256"], cal["calendar_snapshot_id"], canonical_json(cal)),
                    )

            for field, (mut_pred, _, _) in locked_mutations.items():
                with self.subTest(layer="sqlite_trigger", field=field), self.assertRaises(sqlite3.IntegrityError), db:
                    db.execute(
                        "INSERT INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)",
                        (
                            mut_pred["prediction_id"],
                            mut_pred["prediction_family_id"],
                            mut_pred["event_family_id"],
                            mut_pred["supersedes_prediction_id"],
                            mut_pred["evaluation_protocol_sha256"],
                            mut_pred["calendar_snapshot_sha256"],
                            payload_sha256(mut_pred),
                            canonical_json(mut_pred),
                        ),
                    )

            # Duplicate family root, self-loop, invalid JSON, non-object JSON
            dup_root = {**self.prediction, "prediction_id": "pred_dup_root", "supersedes_prediction_id": None}
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(
                    "INSERT OR REPLACE INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)",
                    (
                        dup_root["prediction_id"],
                        dup_root["prediction_family_id"],
                        dup_root["event_family_id"],
                        None,
                        dup_root["evaluation_protocol_sha256"],
                        dup_root["calendar_snapshot_sha256"],
                        payload_sha256(dup_root),
                        canonical_json(dup_root),
                    ),
                )
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(
                    "INSERT INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)",
                    (
                        "pred_bad_json",
                        "pfam_x",
                        "efam_x",
                        None,
                        self.protocol["protocol_sha256"],
                        self.calendar["calendar_snapshot_sha256"],
                        "a" * 64,
                        "not-json",
                    ),
                )
            with self.assertRaises(sqlite3.IntegrityError), db:
                db.execute(
                    "INSERT INTO frozen_predictions VALUES (?,?,?,?,?,?,?,?)",
                    (
                        "pred_arr_json",
                        "pfam_x",
                        "efam_x",
                        None,
                        self.protocol["protocol_sha256"],
                        self.calendar["calendar_snapshot_sha256"],
                        "a" * 64,
                        "[]",
                    ),
                )

    # ------------------------------------------------------------------
    # 7. Two-phase commit, crash recovery, idempotency, correction chain & R07
    # ------------------------------------------------------------------
    def test_07_two_phase_commit_crash_recovery_idempotency_and_correction_chain(self):
        # Simulate crash between Tx1 and Tx2 via dynamic clock raising canary error
        def crashing_clock():
            raise RuntimeError(f"boom {_CANARY}")

        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$") as cm:
            commit_frozen_prediction(
                self.review_dir, self.prediction, self.protocol, self.calendar, clock=crashing_clock
            )
        self.assertNotIn(_CANARY, str(cm.exception))

        # Verify unsealed state: 1 prediction, 0 receipts, all_sealed=False, read returns None
        v_unsealed = verify_prediction_ledger(self.review_dir)
        self.assertEqual(
            (v_unsealed["predictions_count"], v_unsealed["sealed_receipts_count"], v_unsealed["all_sealed"]),
            (1, 0, False),
        )
        self.assertIsNone(read_frozen_prediction(self.review_dir, "pred_001"))
        self.assertEqual(list_prediction_family_chain(self.review_dir, "pfam_001"), [])

        # Altered content for same unsealed ID -> prediction_id_conflict
        with self.assertRaisesRegex(ValueError, "^prediction_id_conflict$"):
            commit_frozen_prediction(
                self.review_dir,
                {**self.prediction, "reasoning": "altered while unsealed"},
                self.protocol,
                self.calendar,
                committed_at=_SEAL,
            )

        # Bad clocks: naive datetime, +08:00 datetime, malformed string, str subclass, non-callable, both clock & committed_at
        for bad_kwargs in (
            {"clock": lambda: datetime(2026, 11, 10, 1, 31, 0)},
            {"clock": lambda: datetime(2026, 11, 10, 9, 31, 0, tzinfo=timezone(timedelta(hours=8)))},
            {"clock": lambda: "not-a-utc-timestamp"},
            {"clock": lambda: _StrSub(_SEAL)},
            {"clock": "not_callable"},
            {"clock": lambda: _SEAL, "committed_at": _SEAL},
        ):
            with self.subTest(bad_kwargs=list(bad_kwargs)), self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
                commit_frozen_prediction(self.review_dir, self.prediction, self.protocol, self.calendar, **bad_kwargs)

        # Dynamic clock returning a regressed UTC datetime must raise prediction_clock_regressed
        with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
            commit_frozen_prediction(
                self.review_dir,
                self.prediction,
                self.protocol,
                self.calendar,
                clock=lambda: datetime(2026, 11, 10, 1, 28, 59, tzinfo=timezone.utc),
            )

        # Retry identical prediction seals existing row without duplicating it; clock mutating input does not corrupt
        mutable_pred = deepcopy(self.prediction)

        def mutating_clock():
            mutable_pred["reasoning"] = "caller mutated during clock"
            return datetime(2026, 11, 10, 1, 31, 0, tzinfo=timezone.utc)

        v1 = commit_frozen_prediction(
            self.review_dir, mutable_pred, self.protocol, self.calendar, clock=mutating_clock
        )
        self.assertEqual(v1["prediction"], self.prediction)
        self.assertEqual(v1["receipt"]["committed_at"], "2026-11-10T01:31:00.000000Z")
        validate_frozen_prediction_record(v1)

        # Idempotent retry preserves original committed_at & DB bytes/mtime
        db_path = self.review_dir / LEDGER_FILENAME
        snap = _snapshot(db_path)
        self.assertEqual(
            commit_frozen_prediction(
                self.review_dir, self.prediction, self.protocol, self.calendar, committed_at="2026-11-15T00:00:00Z"
            ),
            v1,
        )
        self.assertEqual(_snapshot(db_path), snap)

        # Altering ANY single mutable field on same ID -> prediction_id_conflict
        for altered in (
            {"reasoning": "slightly changed"},
            {"direction": "negative"},
            {"judgment_confidence": "low"},
            {"counter_evidence": []},
        ):
            with self.assertRaisesRegex(ValueError, "^prediction_id_conflict$"):
                commit_frozen_prediction(
                    self.review_dir, {**self.prediction, **altered}, self.protocol, self.calendar, committed_at=_SEAL
                )

        # Append-only correction chain v1 -> v2 -> v3
        p2 = {
            **self.prediction,
            "prediction_id": "pred_002",
            "supersedes_prediction_id": "pred_001",
            "direction": "neutral",
            "reasoning": "盘后补充口径，调整为中性。",
        }
        v2 = commit_frozen_prediction(
            self.review_dir, p2, self.protocol, self.calendar, committed_at="2026-11-10T01:32:00Z"
        )
        # Fork v2b -> v1 blocked
        p2_fork = {**p2, "prediction_id": "pred_002_fork"}
        with self.assertRaisesRegex(ValueError, "^prediction_predecessor_invalid$"):
            commit_frozen_prediction(
                self.review_dir, p2_fork, self.protocol, self.calendar, committed_at="2026-11-10T01:33:00Z"
            )

        p3 = {
            **self.prediction,
            "prediction_id": "pred_003",
            "supersedes_prediction_id": "pred_002",
            "direction": "uncertain",
            "abstention_reason": "关键口径存在矛盾，主动弃权。",
        }
        v3 = commit_frozen_prediction(
            self.review_dir, p3, self.protocol, self.calendar, committed_at="2026-11-10T01:32:00Z"
        )
        self.assertEqual(read_frozen_prediction(self.review_dir, "pred_001"), v1)
        self.assertEqual(read_frozen_prediction(self.review_dir, "pred_002"), v2)
        self.assertEqual(list_prediction_family_chain(self.review_dir, "pfam_001"), [v1, v2, v3])

        # Second independent prediction family sharing the SAME event_family_id (R07)
        p_other_fam = {
            **self.prediction,
            "prediction_id": "pred_other_001",
            "prediction_family_id": "pfam_002",
            "event_family_id": "efam_001",  # same event family!
            "supersedes_prediction_id": None,
        }
        commit_frozen_prediction(
            self.review_dir, p_other_fam, self.protocol, self.calendar, committed_at="2026-11-10T01:35:00Z"
        )
        summary = verify_prediction_ledger(self.review_dir)
        self.assertEqual(
            (
                summary["predictions_count"],
                summary["sealed_receipts_count"],
                summary["prediction_families_count"],
                summary["event_families_count"],
                summary["corrections_count"],
                summary["all_sealed"],
            ),
            (4, 4, 2, 1, 2, True),
        )

    # ------------------------------------------------------------------
    # 8. Explicit committed_at MUST validate BEFORE Tx1 (DEFECT-B54-01)
    # ------------------------------------------------------------------
    def test_08a_explicit_committed_at_malformed_or_regressed_must_not_create_unsealed_ledger(self):
        # Malformed explicit committed_at on a new review_dir must fail with
        # prediction_clock_invalid and MUST NOT create review_dir or insert an unsealed row.
        for idx, bad_ts in enumerate(("GARBAGE", "2026-11-10T09:31:00+08:00", 12345, _StrSub(_SEAL))):
            fresh_dir = self.tmp / f"fresh-bad-ts-{idx}"
            with self.subTest(case="new_malformed", bad_ts=bad_ts):
                with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
                    commit_frozen_prediction(
                        fresh_dir, self.prediction, self.protocol, self.calendar, committed_at=bad_ts
                    )
                self.assertFalse(fresh_dir.exists(), "invalid explicit committed_at must not create ledger dir/DB")

        # Explicit committed_at < created_at on a new review_dir must fail with
        # prediction_clock_regressed and MUST NOT create an unsealed DB.
        fresh_regressed = self.tmp / "fresh-regressed-ts"
        with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
            commit_frozen_prediction(
                fresh_regressed,
                self.prediction,
                self.protocol,
                self.calendar,
                committed_at="2026-11-10T01:28:59Z",
            )
        self.assertFalse(fresh_regressed.exists(), "regressed explicit committed_at must not create unsealed DB")

    def test_08b_already_sealed_prediction_must_reject_malformed_explicit_committed_at_and_cli(self):
        commit_frozen_prediction(self.review_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
            commit_frozen_prediction(
                self.review_dir, self.prediction, self.protocol, self.calendar, committed_at="GARBAGE"
            )

        # CLI must also reject --committed-at GARBAGE on an already-sealed prediction (exit 1, not 0).
        inputs = self.tmp / "sealed-retry-inputs"
        inputs.mkdir()
        p_file = inputs / "p.json"
        c_file = inputs / "c.json"
        pr_file = inputs / "pr.json"
        p_file.write_text(canonical_json(self.protocol), encoding="utf-8")
        c_file.write_text(canonical_json(self.calendar), encoding="utf-8")
        pr_file.write_text(canonical_json(self.prediction), encoding="utf-8")
        code, stdout, stderr = self._invoke_cli(
            "commit-prediction",
            "--review-dir", self.review_dir,
            "--protocol", p_file,
            "--calendar", c_file,
            "--prediction", pr_file,
            "--committed-at", "GARBAGE",
        )
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(
            json.loads(stderr),
            {"status": "failed", "error_type": "ValueError", "reason": "prediction_commit_invalid"},
        )

    def test_08c_failed_correction_with_bad_explicit_committed_at_must_not_lock_family(self):
        commit_frozen_prediction(self.review_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        bad_corr = {**self.prediction, "prediction_id": "pred_bad_corr", "supersedes_prediction_id": "pred_001"}
        with self.subTest(case="malformed_correction_ts"):
            with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
                commit_frozen_prediction(
                    self.review_dir, bad_corr, self.protocol, self.calendar, committed_at="2026-11-10 09:32:00"
                )
        with self.subTest(case="regressed_correction_ts"):
            with self.assertRaisesRegex(ValueError, "^prediction_clock_regressed$"):
                commit_frozen_prediction(
                    self.review_dir, bad_corr, self.protocol, self.calendar, committed_at="2026-11-10T01:30:59Z"
                )
        state = verify_prediction_ledger(self.review_dir)
        self.assertEqual((state["predictions_count"], state["sealed_receipts_count"], state["all_sealed"]), (1, 1, True))

        # A different valid correction superseding pred_001 must still succeed cleanly.
        alt_corr = {**self.prediction, "prediction_id": "pred_alt_corr", "supersedes_prediction_id": "pred_001"}
        sealed_alt = commit_frozen_prediction(
            self.review_dir, alt_corr, self.protocol, self.calendar, committed_at="2026-11-10T01:32:00Z"
        )
        self.assertEqual(sealed_alt["prediction"]["prediction_id"], "pred_alt_corr")

    # ------------------------------------------------------------------
    # 9. Read-only verifier tamper detection, sidecars & zero env reads
    # ------------------------------------------------------------------
    def test_09_readonly_verifier_tamper_detection_and_sidecar_preflight(self):
        # Empty initialized schema-1 ledger verifies cleanly
        empty_dir = self.tmp / "empty-schema1"
        empty_dir.mkdir()
        with closing(sqlite3.connect(empty_dir / LEDGER_FILENAME)) as db, db:
            _create_schema(db)
        with patch.object(os, "environ", _StrictNoEnv()):
            empty_report = verify_prediction_ledger(empty_dir)
        self.assertEqual((empty_report["predictions_count"], empty_report["all_sealed"]), (0, True))

        # Schema-0 empty DB rejected
        schema0_dir = self.tmp / "schema0"
        schema0_dir.mkdir()
        with closing(sqlite3.connect(schema0_dir / LEDGER_FILENAME)) as db, db:
            db.execute("CREATE TABLE t(x)")
            db.execute("DROP TABLE t")
        with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
            verify_prediction_ledger(schema0_dir)

        # Truncated / garbage DB rejected before sqlite3.connect
        bad_hdr_dir = self.tmp / "bad-hdr"
        bad_hdr_dir.mkdir()
        (bad_hdr_dir / LEDGER_FILENAME).write_bytes(b"not a sqlite file")
        with patch.object(sqlite3, "connect", side_effect=AssertionError("opened bad header")):
            with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                verify_prediction_ledger(bad_hdr_dir)

        # Build valid 2-node chain ledger for tamper tests
        commit_frozen_prediction(self.review_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        p2 = {**self.prediction, "prediction_id": "pred_002", "supersedes_prediction_id": "pred_001", "reasoning": "v2"}
        commit_frozen_prediction(
            self.review_dir, p2, self.protocol, self.calendar, committed_at="2026-11-10T01:32:00Z"
        )
        db_path = self.review_dir / LEDGER_FILENAME

        # Strict read-only & zero os.environ
        before = _snapshot(db_path)
        with patch.object(os, "environ", _StrictNoEnv()):
            self.assertEqual(verify_prediction_ledger(self.review_dir)["predictions_count"], 2)
            self.assertIsNotNone(read_frozen_prediction(self.review_dir, "pred_001"))
            self.assertEqual(len(list_prediction_family_chain(self.review_dir, "pfam_001")), 2)
        self.assertEqual(_snapshot(db_path), before)
        self.assertEqual(list(self.review_dir.iterdir()), [db_path])

        def tamper_copy(name, mutator):
            copy_dir = self.tmp / f"tamper-{name}"
            copy_dir.mkdir()
            target = copy_dir / LEDGER_FILENAME
            target.write_bytes(db_path.read_bytes())
            with closing(sqlite3.connect(target)) as db, db:
                mutator(db)
            with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                verify_prediction_ledger(copy_dir)

        # 1) Altered trigger SQL (same name, no-op body)
        def alter_trigger(db):
            db.execute("DROP TRIGGER frozen_predictions_no_update")
            db.execute("CREATE TRIGGER frozen_predictions_no_update BEFORE UPDATE ON frozen_predictions BEGIN SELECT 1; END")

        tamper_copy("altered-trigger", alter_trigger)

        # 2) Extra table & extra index
        tamper_copy("extra-table", lambda db: db.execute("CREATE TABLE rogue(x INT)"))
        tamper_copy("extra-index", lambda db: db.execute("CREATE INDEX rogue_idx ON frozen_predictions(family_id)"))

        # 3) Receipt committed_at < created_at
        def receipt_before_created(db):
            name, sql = db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND name='prediction_commit_receipts_no_update'"
            ).fetchone()
            db.execute(f'DROP TRIGGER "{name}"')
            db.execute("UPDATE prediction_commit_receipts SET committed_at=? WHERE prediction_id='pred_001'", ("2026-11-10T01:28:00Z",))
            db.execute(sql)

        tamper_copy("receipt-before-created", receipt_before_created)

        # 4) Child committed_at < parent committed_at (while still >= child.created_at)
        def child_before_parent(db):
            name, sql = db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND name='prediction_commit_receipts_no_update'"
            ).fetchone()
            db.execute(f'DROP TRIGGER "{name}"')
            db.execute("UPDATE prediction_commit_receipts SET committed_at=? WHERE prediction_id='pred_002'", ("2026-11-10T01:30:00Z",))
            db.execute(sql)

        tamper_copy("child-before-parent", child_before_parent)

        # 5) Broken receipt content_sha256
        def bad_receipt_hash(db):
            name, sql = db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND name='prediction_commit_receipts_no_update'"
            ).fetchone()
            db.execute(f'DROP TRIGGER "{name}"')
            db.execute("UPDATE prediction_commit_receipts SET content_sha256=? WHERE prediction_id='pred_001'", ("0" * 64,))
            db.execute(sql)

        tamper_copy("bad-receipt-hash", bad_receipt_hash)

        # 6) Non-canonical JSON payload (extra whitespace)
        def non_canonical_payload(db):
            name, sql = db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE type='trigger' AND name='frozen_predictions_no_update'"
            ).fetchone()
            db.execute(f'DROP TRIGGER "{name}"')
            pretty = json.dumps(self.prediction, ensure_ascii=False, indent=2)
            db.execute("UPDATE frozen_predictions SET payload=? WHERE id='pred_001'", (pretty,))
            db.execute(sql)

        tamper_copy("non-canonical-json", non_canonical_payload)

        # 7) WAL mode header (\x02\x02) & sidecars (including dangling junction) rejected before sqlite3.connect
        wal_dir = self.tmp / "wal-ledger"
        wal_dir.mkdir()
        wal_db = wal_dir / LEDGER_FILENAME
        wal_db.write_bytes(db_path.read_bytes())
        with closing(sqlite3.connect(wal_db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        with patch.object(sqlite3, "connect", side_effect=AssertionError("WAL DB opened")):
            with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                verify_prediction_ledger(wal_dir)

        for suffix in ("-wal", "-shm", "-journal"):
            sc_dir = self.tmp / f"sidecar-{suffix[1:]}"
            sc_dir.mkdir()
            sc_db = sc_dir / LEDGER_FILENAME
            sc_db.write_bytes(db_path.read_bytes())
            tgt = self.tmp / f"dangling-target-{suffix[1:]}"
            tgt.mkdir()
            self._make_junction(tgt, sc_db.with_name(sc_db.name + suffix))
            tgt.rmdir()
            with patch.object(sqlite3, "connect", side_effect=AssertionError("dangling sidecar opened")):
                with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                    verify_prediction_ledger(sc_dir)

    # ------------------------------------------------------------------
    # 10. Path security: UNC, NTFS junctions, special URI chars & overlap
    # ------------------------------------------------------------------
    def test_10_path_security_unc_junctions_special_chars_and_overlap(self):
        # Special URI chars in directory name (#, %, spaces) work end-to-end
        special_dir = self.tmp / "review %20 #1"
        sealed = commit_frozen_prediction(
            special_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL
        )
        self.assertEqual(read_frozen_prediction(special_dir, "pred_001"), sealed)
        self.assertEqual(verify_prediction_ledger(special_dir)["predictions_count"], 1)

        # UNC paths rejected
        for unc in (r"\\server\share\review", "//server/share/review", r"\\?\C:\Windows"):
            with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
                verify_prediction_ledger(unc)
            with self.assertRaisesRegex(ValueError, "^prediction_commit_invalid$"):
                commit_frozen_prediction(unc, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)

        # Real & dangling NTFS junctions on review_dir and parent traversal (junction/../safe)
        live_junction = self.tmp / "live-junc"
        self._make_junction(special_dir, live_junction)
        with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
            verify_prediction_ledger(live_junction)
        with self.assertRaisesRegex(ValueError, "^prediction_commit_invalid$"):
            commit_frozen_prediction(live_junction, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)
        with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
            verify_prediction_ledger(live_junction / ".." / special_dir.name)

        dangling_target = self.tmp / "gone-target"
        dangling_target.mkdir()
        dangling_junction = self.tmp / "dangling-junc"
        self._make_junction(dangling_target, dangling_junction)
        dangling_target.rmdir()
        with self.assertRaisesRegex(ValueError, "^prediction_commit_invalid$"):
            commit_frozen_prediction(
                dangling_junction / "sub", self.prediction, self.protocol, self.calendar, committed_at=_SEAL
            )

        # Junction as review-predictions.db itself
        db_junc_dir = self.tmp / "db-is-junc"
        db_junc_dir.mkdir()
        dummy_dir = self.tmp / "dummy-dir"
        dummy_dir.mkdir()
        self._make_junction(dummy_dir, db_junc_dir / LEDGER_FILENAME)
        with self.assertRaisesRegex(ValueError, "^prediction_ledger_invalid$"):
            verify_prediction_ledger(db_junc_dir)
        with self.assertRaisesRegex(ValueError, "^prediction_commit_invalid$"):
            commit_frozen_prediction(db_junc_dir, self.prediction, self.protocol, self.calendar, committed_at=_SEAL)

        # Input files via junction & overlap with review_dir rejected in CLI
        inputs_dir = self.tmp / "inputs"
        inputs_dir.mkdir()
        p_file = inputs_dir / "protocol.json"
        c_file = inputs_dir / "calendar.json"
        pr_file = inputs_dir / "prediction.json"
        p_file.write_text(canonical_json(self.protocol), encoding="utf-8")
        c_file.write_text(canonical_json(self.calendar), encoding="utf-8")
        pr_file.write_text(canonical_json(self.prediction), encoding="utf-8")

        inputs_junc = self.tmp / "inputs-junc"
        self._make_junction(inputs_dir, inputs_junc)
        code, stdout, stderr = self._invoke_cli(
            "freeze-evaluation-protocol", "--input", inputs_junc / "protocol.json"
        )
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr)["reason"], "evaluation_protocol_invalid")

        # Overlap: input file inside review_dir (subdir of review_dir)
        nested_review = self.tmp / "nested-review"
        nested_sub = nested_review / "sub"
        nested_sub.mkdir(parents=True)
        nested_p = nested_sub / "protocol.json"
        nested_p.write_text(canonical_json(self.protocol), encoding="utf-8")
        code, stdout, stderr = self._invoke_cli(
            "commit-prediction",
            "--review-dir", nested_review,
            "--protocol", nested_p,
            "--calendar", c_file,
            "--prediction", pr_file,
            "--committed-at", _SEAL,
        )
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr)["reason"], "prediction_commit_invalid")
        self.assertFalse((nested_review / LEDGER_FILENAME).exists())

    # ------------------------------------------------------------------
    # 11. Pure-Python CLIs: flags, strict JSON, _StrictNoEnv & real subprocesses
    # ------------------------------------------------------------------
    def test_11_cli_pure_python_adversarial_flags_strict_no_env_and_subprocess(self):
        inputs = self.tmp / "cli-inputs"
        inputs.mkdir()
        proto_no_hash = inputs / "proto_no_hash.json"
        proto_with_hash = inputs / "proto_with_hash.json"
        cal_file = inputs / "calendar.json"
        pred_file = inputs / "prediction.json"
        pred2_file = inputs / "prediction2.json"

        proto_no_hash.write_text(canonical_json(_protocol_spec()), encoding="utf-8")
        proto_with_hash.write_text(canonical_json(self.protocol), encoding="utf-8")
        cal_file.write_text(canonical_json(self.calendar), encoding="utf-8")
        pred_file.write_text(canonical_json(self.prediction), encoding="utf-8")
        pred2 = {**self.prediction, "prediction_id": "pred_002", "supersedes_prediction_id": "pred_001", "reasoning": "v2"}
        pred2_file.write_text(canonical_json(pred2), encoding="utf-8")

        # freeze-evaluation-protocol: without hash, with hash, --flag=value, exact 1 MiB vs 1 MiB + 1, BOM, dup keys, NaN
        code, out, err = self._invoke_cli("freeze-evaluation-protocol", f"--input={proto_no_hash}")
        self.assertEqual((code, err, json.loads(out)), (0, "", self.protocol))
        code, out, err = self._invoke_cli("freeze-evaluation-protocol", "--input", proto_with_hash)
        self.assertEqual((code, err, json.loads(out)), (0, "", self.protocol))

        bad_json_file = inputs / "bad.json"
        raw_ok = canonical_json(self.protocol).encode("utf-8")
        bad_json_file.write_bytes(raw_ok + b" " * (1024 * 1024 - len(raw_ok)))
        code, out, err = self._invoke_cli("freeze-evaluation-protocol", "--input", bad_json_file)
        self.assertEqual((code, err), (0, ""))

        for bad_bytes in (
            raw_ok + b" " * (1024 * 1024 - len(raw_ok) + 1),  # 1 MiB + 1 byte
            b"\xef\xbb\xbf" + raw_ok,  # UTF-8 BOM
            b'{"a":1,"a":2}',
            b'{"a":NaN}',
            b'{"a":Infinity}',
            b'{"a":-Infinity}',
            canonical_json({**self.protocol, "protocol_sha256": "0" * 64}).encode("utf-8"),
        ):
            bad_json_file.write_bytes(bad_bytes)
            code, out, err = self._invoke_cli("freeze-evaluation-protocol", "--input", bad_json_file)
            self.assertEqual((code, out), (1, ""))
            self.assertEqual(json.loads(err), {"status": "failed", "error_type": "ValueError", "reason": "evaluation_protocol_invalid"})

        # commit-prediction: --flag=value, idempotent retry, correction, and without --committed-at (system clock)
        cli_rev = self.tmp / "cli-review"
        code, out1, err = self._invoke_cli(
            "commit-prediction",
            f"--review-dir={cli_rev}",
            f"--protocol={proto_with_hash}",
            f"--calendar={cal_file}",
            f"--prediction={pred_file}",
            f"--committed-at={_SEAL}",
        )
        self.assertEqual((code, err), (0, ""))
        rec1 = json.loads(out1)
        validate_frozen_prediction_record(rec1)

        # Idempotent retry via CLI
        code, out1_retry, err = self._invoke_cli(
            "commit-prediction",
            "--review-dir", cli_rev,
            "--protocol", proto_with_hash,
            "--calendar", cal_file,
            "--prediction", pred_file,
            "--committed-at", "2026-11-14T00:00:00Z",
        )
        self.assertEqual((code, err, json.loads(out1_retry)), (0, "", rec1))

        # Correction via CLI without --committed-at (uses system UTC clock >= 2026-11-10)
        code, out2, err = self._invoke_cli(
            "commit-prediction",
            "--review-dir", cli_rev,
            "--protocol", proto_with_hash,
            "--calendar", cal_file,
            "--prediction", pred2_file,
        )
        self.assertEqual((code, err), (0, ""))
        validate_frozen_prediction_record(json.loads(out2))

        # verify-prediction-ledger via CLI
        code, out_v, err = self._invoke_cli("verify-prediction-ledger", f"--review-dir={cli_rev}")
        self.assertEqual((code, err), (0, ""))
        v_payload = json.loads(out_v)
        self.assertEqual((v_payload["predictions_count"], v_payload["corrections_count"], v_payload["all_sealed"]), (2, 1, True))

        # Help flags exit 0 under _StrictNoEnv
        for cmd in ("freeze-evaluation-protocol", "commit-prediction", "verify-prediction-ledger"):
            for hflag in ("--help", "-h"):
                code, out, err = self._invoke_cli(cmd, hflag)
                self.assertEqual((code, err), (0, ""))
                self.assertIn(cmd, out)

        # Adversarial CLI flag parsing under _StrictNoEnv with zero canary echo
        adversarial_cases = [
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol",)),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--input")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--input=")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--input", "")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--input", "--help")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--help", f"--{_CANARY}")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "-x")),
            ("evaluation_protocol_invalid", ("freeze-evaluation-protocol", "--input", proto_with_hash, "extra_pos")),
            ("prediction_commit_invalid", ("commit-prediction", "--review-dir", cli_rev)),
            ("prediction_commit_invalid", ("commit-prediction", "--review-dir", cli_rev, "--protocol", proto_with_hash, "--calendar", cal_file, "--prediction", pred_file, "--committed-at=")),
            ("prediction_commit_invalid", ("commit-prediction", "--review-dir", cli_rev, "--protocol", proto_with_hash, "--calendar", cal_file, "--prediction", pred_file, "--committed-at", "--help")),
            ("prediction_ledger_invalid", ("verify-prediction-ledger",)),
            ("prediction_ledger_invalid", ("verify-prediction-ledger", "--review-dir")),
            ("prediction_ledger_invalid", ("verify-prediction-ledger", "--review-dir=")),
            ("prediction_ledger_invalid", ("verify-prediction-ledger", "--review-dir", cli_rev, "extra")),
            ("prediction_ledger_invalid", ("verify-prediction-ledger", f"--{_CANARY}=1")),
        ]
        for expected_reason, argv in adversarial_cases:
            with self.subTest(argv=argv):
                code, out, err = self._invoke_cli(*argv)
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(_CANARY, err)
                self.assertEqual(
                    json.loads(err),
                    {"status": "failed", "error_type": "ValueError", "reason": expected_reason},
                )

        # Real subprocess smoke test with DEEPSEEK_API_KEY stripped
        env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        src_dir = str((Path(__file__).resolve().parents[1] / "src"))
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        proc_ok = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", "verify-prediction-ledger", "--review-dir", str(cli_rev)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
        self.assertEqual(json.loads(proc_ok.stdout)["predictions_count"], 2)

        proc_fail = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", "verify-prediction-ledger", "--review-dir", str(self.tmp / "missing")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc_fail.returncode, 1)
        self.assertEqual(proc_fail.stdout, "")
        self.assertEqual(
            json.loads(proc_fail.stderr),
            {"status": "failed", "error_type": "ValueError", "reason": "prediction_ledger_invalid"},
        )


if __name__ == "__main__":
    unittest.main()
