"""Independent adversarial QA tests for Batch59 MKT-02 versioned market sync."""

from copy import deepcopy
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from market_intel import cli
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.market import (
    HARD_QUALITY_ERRORS,
    MARKET_CALENDAR_RECORD_SCHEMA,
    MARKET_CALENDAR_SPEC_SCHEMA,
    MARKET_CALENDAR_VERSION_SCHEMA,
    MARKET_LEDGER_FILENAME,
    MARKET_LEDGER_VERIFICATION_SCHEMA,
    MARKET_QUALITY_REPORT_SCHEMA,
    MARKET_SNAPSHOT_RECORD_SCHEMA,
    MARKET_SNAPSHOT_REQUEST_SCHEMA,
    MARKET_SYNC_BATCH_SCHEMA,
    MARKET_SYNC_RECORD_SCHEMA,
    MARKET_SYNC_RULES_VERSION,
    QUALITY_WARNING_CODES,
    assemble_review_market_snapshot,
    audit_market_sync_batch,
    build_market_calendar_version,
    build_market_snapshot_from_ledger,
    build_sync_batch_from_tushare_sample,
    commit_market_calendar,
    commit_market_sync_batch,
    export_calendar_from_ledger,
    export_evaluation_session_calendar,
    freeze_market_snapshot_from_ledger,
    list_market_calendar_chain,
    list_observation_revisions,
    read_frozen_market_snapshot,
    read_market_calendar,
    validate_market_calendar_record,
    validate_market_calendar_spec,
    validate_market_calendar_version,
    validate_market_ledger_verification,
    validate_market_quality_report,
    validate_market_snapshot_record,
    validate_market_snapshot_request,
    validate_market_sync_batch_envelope,
    validate_market_sync_record,
    verify_market_ledger,
)
from market_intel.market.calendar import _unique_utc
from market_intel.review.calculate import evaluate_and_record_prediction, verify_review_results_ledger
from market_intel.review.maturity import (
    SESSION_ISSUE_CODES,
    build_maturity_queue,
    validate_review_market_snapshot,
)
from market_intel.review.predictions import commit_frozen_prediction, verify_prediction_ledger
from market_intel.review.protocol import build_evaluation_protocol, validate_session_calendar
from market_intel.review.summary import (
    publish_weekly_review,
    summarize_weekly_review,
    verify_weekly_review_archive,
)


class _StrSub(str):
    pass


class _IntSub(int):
    pass


class _DictSub(dict):
    pass


class _ListSub(list):
    pass


class _ForbiddenEnv:
    def __getitem__(self, key):
        raise AssertionError(f"forbidden os.environ[{key!r}]")

    def get(self, key, default=None):
        raise AssertionError(f"forbidden os.environ.get({key!r})")

    def __contains__(self, key):
        raise AssertionError(f"forbidden {key!r} in os.environ")

    def __iter__(self):
        raise AssertionError("forbidden iter(os.environ)")

    def keys(self):
        raise AssertionError("forbidden os.environ.keys()")

    def items(self):
        raise AssertionError("forbidden os.environ.items()")

    def copy(self):
        raise AssertionError("forbidden os.environ.copy()")


def _us_2026_spec(*, cal_id="us_2026_v1", supersedes=None, is_synthetic=True):
    return {
        "schema_version": MARKET_CALENDAR_SPEC_SCHEMA,
        "calendar_snapshot_id": cal_id,
        "supersedes_calendar_snapshot_id": supersedes,
        "exchange": "US",
        "timezone": "America/New_York",
        "is_synthetic": is_synthetic,
        "start_date": "2026-03-06",
        "end_date": "2026-11-30",
        "regular_open_local": "09:30:00",
        "regular_close_local": "16:00:00",
        "holidays": [{"date": "2026-11-26", "reason": "Thanksgiving Day"}],
        "early_closes": [
            {
                "date": "2026-11-27",
                "open_local": "09:30:00",
                "close_local": "13:00:00",
                "reason": "Day after Thanksgiving",
            }
        ],
    }


def _sse_week_spec(*, cal_id="sse_2026_w48", supersedes=None, is_synthetic=True):
    return {
        "schema_version": MARKET_CALENDAR_SPEC_SCHEMA,
        "calendar_snapshot_id": cal_id,
        "supersedes_calendar_snapshot_id": supersedes,
        "exchange": "SSE",
        "timezone": "Asia/Shanghai",
        "is_synthetic": is_synthetic,
        "start_date": "2026-11-23",
        "end_date": "2026-11-27",
        "regular_open_local": "09:30:00",
        "regular_close_local": "15:00:00",
        "holidays": [],
        "early_closes": [],
    }


def _make_batch(calendar, observations, *, batch_id="batch_01", instrument_id="000001.SH",
                provider_id="prov_sim", master="im_v1", currency="CNY",
                return_type="price_return", adjustment="unadjusted",
                synced_at="2026-11-27T12:00:00Z", source_sha=None):
    return {
        "schema_version": MARKET_SYNC_BATCH_SCHEMA,
        "sync_batch_id": batch_id,
        "instrument_id": instrument_id,
        "is_synthetic": calendar["is_synthetic"],
        "provider_id": provider_id,
        "instrument_master_version": master,
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["evaluation_calendar_sha256"],
        "currency": currency,
        "price_return_type": return_type,
        "adjustment_method": adjustment,
        "synced_at": synced_at,
        "source_response_sha256": source_sha or ("a" * 64),
        "observations": observations,
    }


def _make_request(calendar, session_ids, *, snapshot_id="msnap_v1", instrument_id="000001.SH",
                  provider_id="prov_sim", master="im_v1", currency="CNY",
                  return_type="price_return", adjustment="unadjusted",
                  as_of="2026-11-27T12:00:00Z"):
    return {
        "schema_version": MARKET_SNAPSHOT_REQUEST_SCHEMA,
        "market_snapshot_id": snapshot_id,
        "instrument_id": instrument_id,
        "is_synthetic": calendar["is_synthetic"],
        "provider_id": provider_id,
        "instrument_master_version": master,
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "currency": currency,
        "price_return_type": return_type,
        "adjustment_method": adjustment,
        "as_of": as_of,
        "requested_session_ids": list(session_ids),
    }


def _mk_ntfs_junction(link_path, target_path):
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        raise unittest.SkipTest("NTFS junction creation unavailable")


def _run_cli(argv, *, forbid_env=True):
    out, err = io.StringIO(), io.StringIO()
    if forbid_env:
        with mock.patch.object(os, "environ", _ForbiddenEnv()):
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(argv)
    else:
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class TestMkt02CalendarQA(unittest.TestCase):
    def test_us_2026_dst_thanksgiving_early_close_and_export(self):
        spec = _us_2026_spec()
        snapshot_before = deepcopy(spec)
        validate_market_calendar_spec(spec)
        cal = build_market_calendar_version(spec)
        self.assertEqual(spec, snapshot_before)
        self.assertEqual(len(spec), 12)
        self.assertEqual(len(cal), 17)
        self.assertEqual(cal["rules_version"], MARKET_SYNC_RULES_VERSION)
        self.assertEqual(cal["early_closes_count"], 1)
        self.assertEqual(cal["dst_transitions_count"], 2)
        validate_market_calendar_version(cal)

        by_date = {s["session_date"]: s for s in cal["sessions"]}
        for s in cal["sessions"]:
            self.assertEqual(len(s), 10)
        # Spring forward 2026-03-08: Fri 03-06 (-300) -> Mon 03-09 (-240)
        self.assertEqual(by_date["2026-03-06"]["open_utc_offset_minutes"], -300)
        self.assertEqual(by_date["2026-03-09"]["open_utc_offset_minutes"], -240)
        # Fall back 2026-11-01: Fri 10-30 (-240) -> Mon 11-02 (-300)
        self.assertEqual(by_date["2026-10-30"]["close_utc_offset_minutes"], -240)
        self.assertEqual(by_date["2026-11-02"]["open_utc_offset_minutes"], -300)
        # Thanksgiving holiday excluded; Day after Thanksgiving early close 09:30-13:00
        self.assertNotIn("2026-11-26", by_date)
        early = by_date["2026-11-27"]
        self.assertTrue(early["is_early_close"])
        self.assertEqual(early["open_local"], "09:30:00")
        self.assertEqual(early["close_local"], "13:00:00")
        self.assertEqual(early["opens_at"], "2026-11-27T14:30:00Z")
        self.assertEqual(early["closes_at"], "2026-11-27T18:00:00Z")
        self.assertEqual(early["early_close_reason"], "Day after Thanksgiving")

        exported = export_evaluation_session_calendar(cal)
        self.assertEqual(len(exported), 7)
        validate_session_calendar(exported)
        self.assertEqual(exported["calendar_snapshot_sha256"], cal["evaluation_calendar_sha256"])

    def test_dst_gap_and_fold_fail_closed_and_intraday_dst(self):
        ny = ZoneInfo("America/New_York")
        with self.assertRaises(ValueError):
            _unique_utc(date(2026, 3, 8), "02:30:00", ny)
        with self.assertRaises(ValueError):
            _unique_utc(date(2026, 11, 1), "01:30:00", ny)

        # Weekday DST spring-forward gap: Africa/Cairo Fri 2026-04-24 00:30:00
        gap_spec = {**_sse_week_spec(cal_id="cairo_gap"), "exchange": "GLOBAL", "timezone": "Africa/Cairo",
                    "start_date": "2026-04-24", "end_date": "2026-04-24",
                    "regular_open_local": "00:30:00", "regular_close_local": "09:00:00"}
        with self.assertRaisesRegex(ValueError, "market_calendar_invalid"):
            validate_market_calendar_spec(gap_spec)
        with self.assertRaisesRegex(ValueError, "market_calendar_invalid"):
            build_market_calendar_version(gap_spec)

        # Weekday DST fall-back fold: Africa/Cairo Thu 2026-10-29 23:30:00
        fold_spec = {**_sse_week_spec(cal_id="cairo_fold"), "exchange": "GLOBAL", "timezone": "Africa/Cairo",
                     "start_date": "2026-10-29", "end_date": "2026-10-29",
                     "regular_open_local": "21:00:00", "regular_close_local": "23:30:00"}
        with self.assertRaisesRegex(ValueError, "market_calendar_invalid"):
            build_market_calendar_version(fold_spec)

        # Intraday DST transition (Asia/Jerusalem Fri 2026-03-27 01:00 -> 04:00)
        il_spec = {**_sse_week_spec(cal_id="il_dst"), "exchange": "GLOBAL", "timezone": "Asia/Jerusalem",
                   "start_date": "2026-03-26", "end_date": "2026-03-27",
                   "regular_open_local": "01:00:00", "regular_close_local": "04:00:00"}
        il_cal = build_market_calendar_version(il_spec)
        self.assertEqual(il_cal["dst_transitions_count"], 1)
        validate_market_calendar_version(il_cal)

    def test_calendar_strict_types_early_close_bounds_and_tamper_detection(self):
        base = _sse_week_spec()
        bad_specs = [
            _DictSub(base),
            {**base, "extra": 1},
            {k: v for k, v in base.items() if k != "holidays"},
            {**base, "calendar_snapshot_id": "cal_\uff11"},
            {**base, "supersedes_calendar_snapshot_id": base["calendar_snapshot_id"]},
            {**base, "timezone": "America/../New_York"},
            {**base, "timezone": "Mars/Olympus"},
            {**base, "timezone": _StrSub("Asia/Shanghai")},
            {**base, "start_date": "\uff12\uff10\uff12\uff16-11-23"},
            {**base, "regular_open_local": "\uff10\uff19:30:00"},
            {**base, "holidays": [{"date": "2026-11-24", "reason": "bad\x07ctrl"}]},
            {**base, "holidays": [{"date": "2026-11-24", "reason": "   "}]},
            {**base, "holidays": _ListSub([])},
            {**base, "early_closes": [{"date": "2026-11-22", "open_local": "09:30:00",
                                       "close_local": "12:00:00", "reason": "weekend"}]},
            {**base, "holidays": [{"date": "2026-11-25", "reason": "Holiday"}],
             "early_closes": [{"date": "2026-11-25", "open_local": "09:30:00",
                               "close_local": "12:00:00", "reason": "on holiday"}]},
            {**base, "early_closes": [{"date": "2026-11-25", "open_local": "09:30:00",
                                       "close_local": "15:00:00", "reason": "not early"}]},
        ]
        for bad in bad_specs:
            with self.assertRaisesRegex(ValueError, "market_calendar_invalid"):
                validate_market_calendar_spec(bad)

        cal = build_market_calendar_version(_us_2026_spec())
        for mutated in (
            _DictSub(cal),
            {**cal, "early_closes_count": _IntSub(cal["early_closes_count"])},
            {**cal, "early_closes_count": True},
            {**cal, "early_closes_count": 2},
            {**cal, "dst_transitions_count": 1},
            {**cal, "sessions": cal["sessions"][:-1]},
            {**cal, "sessions": [*cal["sessions"], {**cal["sessions"][-1], "session_date": "2026-12-01"}]},
            {**cal, "evaluation_calendar_sha256": "0" * 64},
            {**cal, "version_sha256": "0" * 64},
        ):
            with self.assertRaisesRegex(ValueError, "market_calendar_invalid"):
                validate_market_calendar_version(mutated)


class TestMkt02QualityQA(unittest.TestCase):
    def setUp(self):
        self.cal = build_market_calendar_version(_sse_week_spec())
        self.s = self.cal["sessions"]

    def _obs(self, idx, obs_id, *, status="ok", o="100", h="105", l="95", c="100",
             ca="none", avail=None, pred=None, sid=None, sdate=None):
        sess = self.s[idx]
        return {
            "observation_id": obs_id,
            "supersedes_observation_id": pred,
            "session_id": sid or sess["session_id"],
            "session_date": sdate or sess["session_date"],
            "provider_available_at": avail or sess["closes_at"],
            "status": status,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "corporate_action_flag": ca,
        }

    def test_all_hard_errors_quarantine_and_all_issues_warnings(self):
        self.assertEqual(len(HARD_QUALITY_ERRORS), 7)
        self.assertEqual(len(SESSION_ISSUE_CODES), 5)
        self.assertEqual(QUALITY_WARNING_CODES, frozenset({"adjusted_corporate_action", "price_jump_warning"}))

        cases = [
            ("non_trading_session", self._obs(0, "o1", sid="sse_2026-11-22", sdate="2026-11-22",
                                              avail="2026-11-22T07:00:00Z")),
            ("non_trading_session", self._obs(0, "o1b", sdate="2026-11-24")),
            ("premature_availability", self._obs(0, "o2", avail="2026-11-23T06:59:59Z")),
            ("premature_availability", self._obs(0, "o2b", status="suspended", o=None, h=None, l=None, c=None,
                                                 avail="2026-11-23T01:29:59Z")),
            ("missing_required_price", self._obs(0, "o3", c=None)),
            ("unexpected_price_on_absent_status", self._obs(0, "o4", status="suspended", o=None, h=None, l=None, c="100")),
            ("unexpected_price_on_absent_status", self._obs(0, "o4b", status="provider_delayed",
                                                            o=None, h=None, l=None, c=None, ca="dividend")),
            ("invalid_price_format", self._obs(0, "o5", o="1e2")),
            ("invalid_price_format", self._obs(0, "o5b", c="\uff11\uff10\uff10")),
            ("non_positive_price", self._obs(0, "o6", l="0", c="100")),
            ("non_positive_price", self._obs(0, "o6b", o="-1")),
            ("ohlc_range_violation", self._obs(0, "o7", o="106", h="105", l="95", c="100")),
            ("ohlc_range_violation", self._obs(0, "o7b", o="100", h="105", l="101", c="100")),
        ]
        for expected_err, obs in cases:
            batch = _make_batch(self.cal, [obs])
            validate_market_sync_batch_envelope(batch)
            rep = audit_market_sync_batch(self.cal, batch)
            validate_market_quality_report(rep)
            self.assertEqual(len(rep), 16)
            self.assertEqual(rep["overall_status"], "rejected")
            self.assertFalse(rep["commit_eligible"])
            row = rep["observation_results"][0]
            self.assertEqual(len(row), 8)
            self.assertIn(expected_err, row["hard_errors"])
            self.assertEqual(row["outcome"], "quarantined")
            self.assertEqual(row["session_issue_codes"], [])
            self.assertEqual(row["warnings"], [])
            self.assertIsNone(row["daily_move_bps"])

        # All 5 session_issue_codes + adjusted_corporate_action + price_jump_warning
        unadj_obs = [
            self._obs(0, "u0", status="provider_delayed", o=None, h=None, l=None, c=None, avail=self.s[0]["opens_at"]),
            self._obs(1, "u1", status="permanently_missing", o=None, h=None, l=None, c=None, avail=self.s[1]["opens_at"]),
            self._obs(2, "u2", status="suspended", o=None, h=None, l=None, c=None, avail=self.s[2]["opens_at"]),
            self._obs(3, "u3", o=None, h="105", l="95", c="100", ca="split"),
        ]
        rep_u = audit_market_sync_batch(self.cal, _make_batch(self.cal, unadj_obs, adjustment="unadjusted"))
        validate_market_quality_report(rep_u)
        self.assertTrue(rep_u["commit_eligible"])
        self.assertEqual(rep_u["overall_status"], "flagged")
        self.assertEqual(
            [r["session_issue_codes"] for r in rep_u["observation_results"]],
            [["provider_delayed"], ["permanently_missing"], ["suspended"],
             ["missing_open", "unadjusted_corporate_action"]],
        )
        rep_adj = audit_market_sync_batch(
            self.cal,
            _make_batch(self.cal, [self._obs(0, "a0", ca="dividend")], adjustment="forward_adjusted"),
        )
        self.assertEqual(rep_adj["observation_results"][0]["warnings"], ["adjusted_corporate_action"])

    def test_exact_unrounded_fraction_threshold_and_tushare_bridge(self):
        # 4999.6 bps rounds to 5000 but MUST NOT trigger price_jump_warning at limit=5000
        # 4999.5 bps also banker-rounds to 5000 but MUST NOT trigger price_jump_warning
        # Exact 5000.0 bps MUST trigger price_jump_warning
        obs = [
            self._obs(0, "f0", o="10000", h="10000", l="10000", c="10000"),
            self._obs(1, "f1", o="10000", h="15000", l="10000", c="14999.6"),
            self._obs(2, "f2", o="10000", h="15000", l="10000", c="14999.5"),
            self._obs(3, "f3", o="10000", h="15000", l="10000", c="15000"),
        ]
        prior = {self.s[2]["session_id"]: Fraction(10000), self.s[3]["session_id"]: "10000"}
        batch = _make_batch(self.cal, obs)
        before = deepcopy(batch)
        rep = audit_market_sync_batch(self.cal, batch, max_daily_move_bps=5000, prior_close_by_session=prior)
        self.assertEqual(batch, before)
        validate_market_quality_report(rep)
        r1, r2, r3 = rep["observation_results"][1:4]
        self.assertEqual((r1["daily_move_bps"], r1["warnings"]), (5000, []))
        self.assertEqual((r2["daily_move_bps"], r2["warnings"]), (5000, []))
        self.assertEqual((r3["daily_move_bps"], r3["warnings"]), (5000, ["price_jump_warning"]))

        rep_none = audit_market_sync_batch(self.cal, batch, max_daily_move_bps=None, prior_close_by_session=prior)
        validate_market_quality_report(rep_none)
        self.assertEqual(rep_none["observation_results"][3]["warnings"], [])

        # Tampered report with price_jump_warning when max_daily_move_bps is None fails
        bad_rep = deepcopy(rep_none)
        bad_rep["observation_results"][3]["warnings"] = ["price_jump_warning"]
        bad_rep["observation_results"][3]["outcome"] = "flagged"
        bad_rep["clean_count"] -= 1
        bad_rep["flagged_count"] += 1
        bad_rep["overall_status"] = "flagged"
        bad_rep["report_sha256"] = payload_sha256({k: v for k, v in bad_rep.items() if k != "report_sha256"})
        with self.assertRaisesRegex(ValueError, "market_quality_audit_invalid"):
            validate_market_quality_report(bad_rep)

        # Tushare sample bridge including a non-trading weekend row -> quarantined on audit
        raw_tushare = json.dumps({
            "code": 0, "msg": "",
            "data": {
                "fields": ["ts_code", "trade_date", "open", "high", "low", "close"],
                "items": [
                    ["000001.SH", "20261123", 3200.1, 3220.5, 3190.0, 3210.25],
                    ["000001.SH", "20261122", 3190.0, 3200.0, 3180.0, 3195.0],
                ],
            },
        }).encode("utf-8")
        ts_batch = build_sync_batch_from_tushare_sample(
            raw_tushare, self.cal, expected_symbol="000001.SH", sync_batch_id="ts_b1",
            instrument_id="000001.SH", provider_id="tushare_offline", instrument_master_version="im_v1",
            currency="CNY", price_return_type="price_return", adjustment_method="unadjusted",
            synced_at="2026-11-27T12:00:00Z", provider_available_at="2026-11-23T08:00:00Z",
            observation_id_prefix="ts_obs",
        )
        ts_rep = audit_market_sync_batch(self.cal, ts_batch)
        self.assertFalse(ts_rep["commit_eligible"])
        self.assertEqual(ts_rep["observation_results"][0]["hard_errors"], ["non_trading_session"])
        self.assertEqual(ts_rep["observation_results"][1]["outcome"], "clean")


class TestMkt02LedgerQA(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qa_b59_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cal = build_market_calendar_version(_sse_week_spec())
        self.s = self.cal["sessions"]

    def _obs(self, idx, obs_id, *, close="100", avail=None, pred=None):
        sess = self.s[idx]
        return {
            "observation_id": obs_id, "supersedes_observation_id": pred,
            "session_id": sess["session_id"], "session_date": sess["session_date"],
            "provider_available_at": avail or sess["closes_at"], "status": "ok",
            "open": "99", "high": str(max(105, int(float(close)))),
            "low": "95", "close": close, "corporate_action_flag": "none",
        }

    def test_pre_tx1_zero_dirty_checks(self):
        missing_dir = self.root / "never_created"
        cal_child = build_market_calendar_version(_sse_week_spec(cal_id="sse_v2", supersedes="sse_missing"))
        with self.assertRaisesRegex(ValueError, "market_calendar_predecessor_invalid"):
            commit_market_calendar(missing_dir, cal_child)
        self.assertFalse(missing_dir.exists())

        batch = _make_batch(self.cal, [self._obs(0, "obs_1")])
        with self.assertRaisesRegex(ValueError, "market_calendar_missing"):
            commit_market_sync_batch(missing_dir, batch)
        self.assertFalse(missing_dir.exists())

        req = _make_request(self.cal, [self.s[0]["session_id"]])
        with self.assertRaisesRegex(ValueError, "market_ledger_missing"):
            freeze_market_snapshot_from_ledger(missing_dir, req)
        self.assertFalse(missing_dir.exists())

        mdir = self.root / "ledger_q"
        commit_market_calendar(mdir, self.cal)
        db_path = mdir / MARKET_LEDGER_FILENAME
        before_bytes, before_mtime = db_path.read_bytes(), db_path.stat().st_mtime_ns
        bad_batch = _make_batch(self.cal, [{**self._obs(0, "obs_bad"), "close": "-5"}])
        with self.assertRaisesRegex(ValueError, "market_quality_rejected"):
            commit_market_sync_batch(mdir, bad_batch)
        self.assertEqual(db_path.read_bytes(), before_bytes)
        self.assertEqual(db_path.stat().st_mtime_ns, before_mtime)

    def test_revisions_point_in_time_anti_retroactive_and_readonly_bytes(self):
        mdir = self.root / "ledger_rev"
        rec_c = commit_market_calendar(mdir, self.cal)
        validate_market_calendar_record(rec_c)
        self.assertFalse(rec_c["idempotent_replay"])
        self.assertTrue(commit_market_calendar(mdir, self.cal)["idempotent_replay"])

        t1, t2 = "2026-11-23T08:00:00.5Z", "2026-11-23T09:00:00Z"
        b1 = _make_batch(self.cal, [self._obs(0, "obs_1", close="100")], batch_id="b1", synced_at=t1)
        rec_b1 = commit_market_sync_batch(mdir, b1)
        validate_market_sync_record(rec_b1)
        # Missing session s[1] MUST emit provider_delayed (no zero-fill)
        req1 = _make_request(self.cal, [self.s[0]["session_id"], self.s[1]["session_id"]],
                             snapshot_id="msnap_v1", as_of=t1)
        validate_market_snapshot_request(req1)
        self.assertEqual(len(req1), 12)
        f1 = freeze_market_snapshot_from_ledger(mdir, req1)
        validate_market_snapshot_record(f1)
        self.assertEqual(len(f1["snapshot"]["bars"]), 1)
        self.assertEqual(f1["snapshot"]["bars"][0]["bar_version_id"], "obs_1")
        self.assertEqual(f1["snapshot"]["session_issues"],
                         [{"session_id": self.s[1]["session_id"], "issue_code": "provider_delayed"}])

        # Anti-retroactive guard: synced_at <= frozen.available_at (including equal fractional instant!)
        for retro_t, obs_id, pred in [
            ("2026-11-23T08:00:00.500000Z", "obs_retro_eq", "obs_1"),
            ("2026-11-23T08:00:00.1Z", "obs_retro_new_root", None),
        ]:
            idx = 0 if pred else 1
            avail = self.s[idx]["closes_at"] if idx == 0 else "2026-11-23T08:00:00Z"
            if idx == 1:
                retro_obs = {**self._obs(1, obs_id), "status": "provider_delayed",
                             "open": None, "high": None, "low": None, "close": None,
                             "provider_available_at": "2026-11-23T08:00:00Z"}
                # Use session 0 for anti-retroactive test with equal/earlier synced_at
                continue
            retro_b = _make_batch(self.cal, [self._obs(0, obs_id, close="101", pred=pred)],
                                  batch_id=f"b_{obs_id}", synced_at=retro_t)
            with self.assertRaisesRegex(ValueError, "market_sync_clock_regressed"):
                commit_market_sync_batch(mdir, retro_b)

        # Anti-retroactive guard on uncovered-bar session s[1] covered by msnap_v1
        t1_s1 = "2026-11-24T08:00:00Z"
        req_s1 = _make_request(self.cal, [self.s[1]["session_id"]], snapshot_id="msnap_s1_empty", as_of=t1_s1)
        freeze_market_snapshot_from_ledger(mdir, req_s1)
        retro_s1 = _make_batch(self.cal, [self._obs(1, "obs_s1_retro", close="102")],
                               batch_id="b_s1_retro", synced_at=t1_s1)
        with self.assertRaisesRegex(ValueError, "market_sync_clock_regressed"):
            commit_market_sync_batch(mdir, retro_s1)

        # Valid revision at T2 > T1: T1 frozen view & as_of=T1 unchanged, as_of=T2 sees obs_2
        b2 = _make_batch(self.cal, [self._obs(0, "obs_2", close="105", pred="obs_1")], batch_id="b2", synced_at=t2)
        commit_market_sync_batch(mdir, b2)
        self.assertEqual(read_frozen_market_snapshot(mdir, "msnap_v1")["bars"][0]["bar_version_id"], "obs_1")
        self.assertEqual(build_market_snapshot_from_ledger(mdir, req1)["bars"][0]["bar_version_id"], "obs_1")
        req2 = _make_request(self.cal, [self.s[0]["session_id"]], snapshot_id="msnap_v2", as_of=t2)
        self.assertEqual(build_market_snapshot_from_ledger(mdir, req2)["bars"][0]["bar_version_id"], "obs_2")
        revs = list_observation_revisions(
            mdir, instrument_id="000001.SH", is_synthetic=True, provider_id="prov_sim",
            instrument_master_version="im_v1", calendar_snapshot_id=self.cal["calendar_snapshot_id"],
            currency="CNY", price_return_type="price_return", adjustment_method="unadjusted",
            session_id=self.s[0]["session_id"],
        )
        self.assertEqual([r["observation_id"] for r in revs], ["obs_1", "obs_2"])

        # Strict read-only: zero byte/mtime_ns changes & zero sidecars
        db_path = mdir / MARKET_LEDGER_FILENAME
        raw_before, mtime_before = db_path.read_bytes(), db_path.stat().st_mtime_ns
        ver = verify_market_ledger(mdir)
        validate_market_ledger_verification(ver)
        self.assertEqual(len(ver), 14)
        self.assertEqual(ver["observations_count"], 2)
        self.assertEqual(ver["observation_revisions_count"], 1)
        self.assertEqual(read_market_calendar(mdir, self.cal["calendar_snapshot_id"]), self.cal)
        self.assertEqual(len(list_market_calendar_chain(mdir, self.cal["calendar_snapshot_id"])), 1)
        self.assertEqual(export_calendar_from_ledger(mdir, self.cal["calendar_snapshot_id"])["calendar_snapshot_sha256"],
                         self.cal["evaluation_calendar_sha256"])
        self.assertEqual(db_path.read_bytes(), raw_before)
        self.assertEqual(db_path.stat().st_mtime_ns, mtime_before)
        for suf in ("-wal", "-shm", "-journal"):
            self.assertFalse(db_path.with_name(db_path.name + suf).exists())

    def test_sql_triggers_and_readonly_preflight_wal_junctions_unc(self):
        mdir = self.root / "ledger_sql"
        commit_market_calendar(mdir, self.cal)
        b1 = _make_batch(self.cal, [self._obs(0, "obs_1", close="100")], batch_id="b1",
                         synced_at="2026-11-23T08:00:00Z")
        commit_market_sync_batch(mdir, b1)
        freeze_market_snapshot_from_ledger(
            mdir, _make_request(self.cal, [self.s[0]["session_id"]], snapshot_id="msnap_1",
                                as_of="2026-11-23T08:00:00Z"),
        )
        db_path = mdir / MARKET_LEDGER_FILENAME
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA recursive_triggers=OFF")
            for table, col in [
                ("market_calendars", "exchange"), ("market_sync_batches", "currency"),
                ("market_observations", "status"), ("frozen_market_snapshots", "available_at"),
            ]:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "append_only"):
                    con.execute(f"UPDATE {table} SET {col}={col}")
                with self.assertRaisesRegex(sqlite3.IntegrityError, "append_only"):
                    con.execute(f"DELETE FROM {table}")
                row = con.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
                qs = ",".join("?" for _ in row)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "market_ledger_insert_invalid"):
                    con.execute(f"INSERT OR REPLACE INTO {table} VALUES ({qs})", row)

            # Raw SQL: commit_eligible=0 quality report, duplicate root, cross-scope pred, forking chains
            b_row = list(con.execute("SELECT * FROM market_sync_batches LIMIT 1").fetchone())
            bad_rep = json.loads(b_row[-1])
            bad_rep["commit_eligible"] = False
            b_row[0] = "b_bad_elig"
            b_row[-2] = canonical_json({**json.loads(b_row[-2]), "sync_batch_id": "b_bad_elig"})
            b_row[-1] = canonical_json({**bad_rep, "sync_batch_id": "b_bad_elig"})
            with self.assertRaisesRegex(sqlite3.IntegrityError, "market_ledger_insert_invalid"):
                con.execute("INSERT INTO market_sync_batches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", b_row)
        finally:
            con.close()

        # Sidecars (real & dangling NTFS junction), WAL header, UNC path
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = db_path.with_name(db_path.name + suffix)
            target = self.root / f"jtarget_{suffix}"
            target.mkdir()
            _mk_ntfs_junction(sidecar, target)
            with self.assertRaisesRegex(ValueError, "market_ledger_invalid"):
                verify_market_ledger(mdir)
            target.rmdir()  # Now dangling NTFS junction!
            with self.assertRaisesRegex(ValueError, "market_ledger_invalid"):
                verify_market_ledger(mdir)
            subprocess.run(["cmd", "/c", "rmdir", str(sidecar)], check=True, capture_output=True)

        with self.assertRaisesRegex(ValueError, "market_ledger_invalid"):
            verify_market_ledger(r"\\127.0.0.1\c$\market_sync_unc_probe")

        wal_dir = self.root / "ledger_wal"
        wal_dir.mkdir()
        wal_db = wal_dir / MARKET_LEDGER_FILENAME
        raw = bytearray(db_path.read_bytes())
        raw[18:20] = b"\x02\x02"
        wal_db.write_bytes(bytes(raw))
        with self.assertRaisesRegex(ValueError, "market_ledger_invalid"):
            verify_market_ledger(wal_dir)

    def test_sql_guard_duplicate_root_cross_scope_and_forks(self):
        mdir = self.root / "ledger_forks"
        commit_market_calendar(mdir, self.cal)
        cal_v2 = build_market_calendar_version(_sse_week_spec(cal_id="sse_2026_w48_v2",
                                                              supersedes=self.cal["calendar_snapshot_id"]))
        commit_market_calendar(mdir, cal_v2)
        cal_fork = build_market_calendar_version(_sse_week_spec(cal_id="sse_2026_w48_fork",
                                                                supersedes=self.cal["calendar_snapshot_id"]))
        with self.assertRaisesRegex(ValueError, "market_calendar_predecessor_invalid"):
            commit_market_calendar(mdir, cal_fork)

        b1 = _make_batch(self.cal, [self._obs(0, "o1", close="100")], batch_id="b1",
                         synced_at="2026-11-23T08:00:00Z")
        b2 = _make_batch(self.cal, [self._obs(0, "o2", close="101", pred="o1")], batch_id="b2",
                         synced_at="2026-11-23T09:00:00Z")
        b_other_scope = _make_batch(self.cal, [self._obs(0, "o_alt", close="100")], batch_id="b_alt",
                                    adjustment="forward_adjusted", synced_at="2026-11-23T08:30:00Z")
        commit_market_sync_batch(mdir, b1)
        commit_market_sync_batch(mdir, b2)
        commit_market_sync_batch(mdir, b_other_scope)

        # Forking observation chain & cross-scope predecessor via API
        b_fork = _make_batch(self.cal, [self._obs(0, "o2_fork", close="102", pred="o1")],
                             batch_id="b_fork", synced_at="2026-11-23T10:00:00Z")
        with self.assertRaisesRegex(ValueError, "market_observation_predecessor_invalid"):
            commit_market_sync_batch(mdir, b_fork)
        b_xscope = _make_batch(self.cal, [self._obs(0, "o_xscope", close="102", pred="o_alt")],
                               batch_id="b_xscope", synced_at="2026-11-23T10:00:00Z")
        with self.assertRaisesRegex(ValueError, "market_observation_predecessor_invalid"):
            commit_market_sync_batch(mdir, b_xscope)

        # Same attacks via raw SQL directly on market-sync.db
        con = sqlite3.connect(str(mdir / MARKET_LEDGER_FILENAME))
        try:
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("PRAGMA recursive_triggers=OFF")
            cal_row = (cal_fork["calendar_snapshot_id"], cal_fork["supersedes_calendar_snapshot_id"],
                       cal_fork["exchange"], 1, cal_fork["evaluation_calendar_sha256"],
                       cal_fork["version_sha256"], canonical_json(cal_fork))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "market_ledger_insert_invalid"):
                con.execute("INSERT INTO market_calendars VALUES (?,?,?,?,?,?,?)", cal_row)

            o1_row = list(con.execute("SELECT * FROM market_observations WHERE observation_id='o1'").fetchone())
            dup_root = list(o1_row)
            dup_root[0] = "o1_dup"
            dup_root[-1] = canonical_json({**json.loads(o1_row[-1]), "observation_id": "o1_dup"})
            with self.assertRaisesRegex(sqlite3.IntegrityError, "market_ledger_insert_invalid"):
                con.execute("INSERT INTO market_observations VALUES (?,?,?,?,?,?,?,?,?,?)", dup_root)
        finally:
            con.close()
        verify_market_ledger(mdir)


class TestMkt02IntegrationAndCliQA(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="qa_b59_cli_")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_end_to_end_mkt02_to_rev01_rev02_rev03(self):
        mdir, rdir, adir = self.root / "mkt", self.root / "rev", self.root / "arc"
        cal = build_market_calendar_version(_sse_week_spec(cal_id="sse_e2e_v1"))
        commit_market_calendar(mdir, cal)
        eval_cal = export_calendar_from_ledger(mdir, "sse_e2e_v1")
        validate_session_calendar(eval_cal)
        s = cal["sessions"]

        proto = build_evaluation_protocol({
            "schema_version": "evaluation-protocol/0.1", "protocol_id": "proto_b59",
            "protocol_version": "1", "is_synthetic": True, "created_at": "2026-11-22T00:00:00Z",
            "start_rule": "next_session_open_strictly_after_committed_at", "horizon_sessions": 2,
            "direction_basis": "benchmark_relative", "target_instrument_id": "000001.SH",
            "benchmark_instrument_id": "000300.SH", "currency": "CNY",
            "price_return_type": "price_return", "adjustment_method": "unadjusted",
            "positive_threshold_bps": 20, "negative_threshold_bps": -20,
            "missing_data_policy": "mark_unavailable_no_zero_fill",
            "corporate_action_policy": "exclude_unadjusted_split_or_dividend",
            "overlap_policy": "count_independent_event_family_once",
            "scoring_formula_version": "ar-car-open-close/0.1",
        })
        pred = {
            "schema_version": "frozen-prediction/0.1", "prediction_id": "pred_b59_1",
            "prediction_family_id": "pfam_b59_1", "event_family_id": "efam_b59_1",
            "event_version_ids": ["evv_1"], "evidence_ids": ["ev_1"],
            "cluster_version_id": "clv_1", "model_call_id": None,
            "created_at": "2026-11-23T01:05:00Z", "evidence_cutoff": "2026-11-23T01:00:00Z",
            "target_instrument_id": "000001.SH", "benchmark_instrument_id": "000300.SH",
            "direction": "positive", "direction_basis": "benchmark_relative",
            "judgment_confidence": "medium", "reasoning": "Synthetic upward bias test",
            "counter_evidence": [], "abstention_reason": None,
            "evaluation_protocol_id": proto["protocol_id"],
            "evaluation_protocol_sha256": proto["protocol_sha256"],
            "calendar_snapshot_id": eval_cal["calendar_snapshot_id"],
            "calendar_snapshot_sha256": eval_cal["calendar_snapshot_sha256"],
            "rules_version": "rev01-prediction-freeze/0.1",
            "input_manifest_sha256": "b" * 64, "supersedes_prediction_id": None,
            "is_synthetic": True,
        }
        commit_frozen_prediction(rdir, pred, proto, eval_cal, committed_at="2026-11-23T01:10:00Z")

        def mk_obs(idx, oid, close, pred_id=None):
            return {"observation_id": oid, "supersedes_observation_id": pred_id,
                    "session_id": s[idx]["session_id"], "session_date": s[idx]["session_date"],
                    "provider_available_at": s[idx]["closes_at"], "status": "ok",
                    "open": "100", "high": "120", "low": "90", "close": close, "corporate_action_flag": "none"}

        t1, t2 = "2026-11-24T08:00:00Z", "2026-11-24T09:00:00Z"
        commit_market_sync_batch(mdir, _make_batch(cal, [mk_obs(0, "t0", "105"), mk_obs(1, "t1", "110")],
                                                   batch_id="bt1", instrument_id="000001.SH", synced_at=t1))
        commit_market_sync_batch(mdir, _make_batch(cal, [mk_obs(0, "b0", "100"), mk_obs(1, "b1", "100")],
                                                   batch_id="bb1", instrument_id="000300.SH", synced_at=t1))
        sids = [s[0]["session_id"], s[1]["session_id"]]
        t_snap1 = freeze_market_snapshot_from_ledger(
            mdir, _make_request(cal, sids, snapshot_id="tsnap_1", instrument_id="000001.SH", as_of=t1),
        )["snapshot"]
        b_snap1 = freeze_market_snapshot_from_ledger(
            mdir, _make_request(cal, sids, snapshot_id="bsnap_1", instrument_id="000300.SH", as_of=t1),
        )["snapshot"]
        validate_review_market_snapshot(t_snap1)
        q = build_maturity_queue(rdir, as_of=t1, snapshots=[t_snap1, b_snap1])
        self.assertEqual(q["eligible_count"], 1)
        ev1 = evaluate_and_record_prediction(
            rdir, "pred_b59_1", as_of=t1, review_result_id="rr_1",
            target_snapshot=t_snap1, benchmark_snapshot=b_snap1, calculated_at="2026-11-24T08:05:00Z",
        )
        self.assertTrue(ev1["review_result"]["direction_hit"])

        # Vendor revision flips target close 110 -> 92 (hit -> miss)
        commit_market_sync_batch(mdir, _make_batch(cal, [mk_obs(1, "t1_v2", "92", pred_id="t1")],
                                                   batch_id="bt2", instrument_id="000001.SH", synced_at=t2))
        self.assertEqual(read_frozen_market_snapshot(mdir, "tsnap_1"), t_snap1)
        t_snap2 = freeze_market_snapshot_from_ledger(
            mdir, _make_request(cal, sids, snapshot_id="tsnap_2", instrument_id="000001.SH", as_of=t2),
        )["snapshot"]
        ev2 = evaluate_and_record_prediction(
            rdir, "pred_b59_1", as_of=t2, review_result_id="rr_2",
            evaluation_kind="revision_recalculation", supersedes_review_result_id="rr_1",
            target_snapshot=t_snap2, benchmark_snapshot=b_snap1, calculated_at="2026-11-24T09:05:00Z",
        )
        self.assertFalse(ev2["review_result"]["direction_hit"])
        sum_latest = summarize_weekly_review(rdir, week_monday="2026-11-23", as_of="2026-11-25T00:00:00Z",
                                             revision_policy="latest_as_of")
        sum_first = summarize_weekly_review(rdir, week_monday="2026-11-23", as_of="2026-11-25T00:00:00Z",
                                            revision_policy="first_evaluation_only")
        b_latest, b_first = sum_latest["buckets"][0], sum_first["buckets"][0]
        self.assertEqual((b_latest["directional_hit_count"], b_latest["directional_miss_count"]), (0, 1))
        self.assertEqual((b_first["directional_hit_count"], b_first["directional_miss_count"]), (1, 0))
        pub = publish_weekly_review(rdir, adir, "wk_b59_1", week_monday="2026-11-23",
                                    as_of="2026-11-25T00:00:00Z", generated_at="2026-11-25T00:10:00Z")
        self.assertEqual(pub["report_id"], "wk_b59_1")
        ver_wk = verify_weekly_review_archive(adir, "wk_b59_1", review_dir=rdir)
        self.assertEqual(ver_wk["status"], "verified")
        verify_market_ledger(mdir)
        verify_prediction_ledger(rdir)
        verify_review_results_ledger(rdir)

    def test_all_seven_clis_zero_env_exit_codes_and_hardening(self):
        commands = {
            "build-market-calendar": "market_calendar_invalid",
            "commit-market-calendar": "market_calendar_commit_invalid",
            "audit-market-sync-batch": "market_quality_audit_invalid",
            "commit-market-sync-batch": "market_sync_commit_invalid",
            "export-market-snapshot": "market_snapshot_export_invalid",
            "freeze-market-sync-snapshot": "market_snapshot_freeze_invalid",
            "verify-market-ledger": "market_ledger_invalid",
        }
        canary = "CANARY_SECRET_TOKEN_B59_999"
        for cmd, reason in commands.items():
            rc, out, err = _run_cli([cmd, "--help"])
            self.assertEqual((rc, err), (0, ""))
            self.assertIn(f"usage: market-intel {cmd}", out)

            rc, out, err = _run_cli([cmd, f"--unknown-{canary}"])
            self.assertEqual((rc, out), (1, ""))
            self.assertNotIn(canary, err)
            self.assertEqual(json.loads(err), {"status": "failed", "error_type": "ValueError", "reason": reason})

        # Valid end-to-end flow across all 7 CLIs with os.environ completely forbidden
        mdir = self.root / "cli_mkt"
        in_dir = self.root / "cli_inputs"
        in_dir.mkdir()
        spec_p = in_dir / "spec.json"
        spec_p.write_text(canonical_json(_sse_week_spec(cal_id="cli_cal_v1")), encoding="utf-8")

        rc, out, err = _run_cli(["build-market-calendar", "--spec", str(spec_p)])
        self.assertEqual((rc, err), (0, ""))
        cal = json.loads(out)
        validate_market_calendar_version(cal)
        cal_p = in_dir / "cal.json"
        cal_p.write_text(out, encoding="utf-8")

        rc, out, err = _run_cli(["commit-market-calendar", "--market-dir", str(mdir), "--calendar", str(cal_p)])
        self.assertEqual((rc, err), (0, ""))
        validate_market_calendar_record(json.loads(out))

        rc, out, err = _run_cli([
            "build-market-calendar", "--market-dir", str(mdir),
            "--calendar-snapshot-id", "cli_cal_v1", "--export-evaluation-calendar",
        ])
        self.assertEqual((rc, err), (0, ""))
        validate_session_calendar(json.loads(out))

        s0 = cal["sessions"][0]
        ok_obs = {"observation_id": "cli_o1", "supersedes_observation_id": None,
                  "session_id": s0["session_id"], "session_date": s0["session_date"],
                  "provider_available_at": s0["closes_at"], "status": "ok",
                  "open": "100", "high": "105", "low": "95", "close": "102", "corporate_action_flag": "none"}
        batch_p = in_dir / "batch.json"
        batch_p.write_text(canonical_json(_make_batch(cal, [ok_obs], batch_id="cli_b1")), encoding="utf-8")
        bad_batch_p = in_dir / "bad_batch.json"
        bad_batch_p.write_text(
            canonical_json(_make_batch(cal, [{**ok_obs, "close": "-1"}], batch_id="cli_b_bad")), encoding="utf-8",
        )

        # audit-market-sync-batch: 0 on clean, 2 on rejected (with valid report on stdout)
        rc, out, err = _run_cli(["audit-market-sync-batch", "--calendar", str(cal_p), "--batch", str(batch_p)])
        self.assertEqual((rc, err), (0, ""))
        validate_market_quality_report(json.loads(out))

        rc, out, err = _run_cli(["audit-market-sync-batch", "--calendar", str(cal_p), "--batch", str(bad_batch_p)])
        self.assertEqual((rc, err), (2, ""))
        rej_rep = json.loads(out)
        validate_market_quality_report(rej_rep)
        self.assertFalse(rej_rep["commit_eligible"])

        rc, out, err = _run_cli(["commit-market-sync-batch", "--market-dir", str(mdir), "--batch", str(batch_p)])
        self.assertEqual((rc, err), (0, ""))
        validate_market_sync_record(json.loads(out))

        req_p = in_dir / "req.json"
        req_p.write_text(canonical_json(_make_request(cal, [s0["session_id"]], snapshot_id="cli_snap_1")),
                         encoding="utf-8")
        rc, out, err = _run_cli(["freeze-market-sync-snapshot", "--market-dir", str(mdir), "--request", str(req_p)])
        self.assertEqual((rc, err), (0, ""))
        validate_market_snapshot_record(json.loads(out))

        rc, out, err = _run_cli(["export-market-snapshot", "--market-dir", str(mdir), "--snapshot-id", "cli_snap_1"])
        self.assertEqual((rc, err), (0, ""))
        validate_review_market_snapshot(json.loads(out))

        rc, out, err = _run_cli(["export-market-snapshot", "--market-dir", str(mdir), "--request", str(req_p)])
        self.assertEqual((rc, err), (0, ""))
        validate_review_market_snapshot(json.loads(out))

        rc, out, err = _run_cli(["verify-market-ledger", "--market-dir", str(mdir)])
        self.assertEqual((rc, err), (0, ""))
        validate_market_ledger_verification(json.loads(out))

        # Hardening: duplicate keys, NaN, UTF-8 BOM, >2 MiB, path overlap, canary non-echo
        dup_p = in_dir / f"dup_{canary}.json"
        dup_p.write_text('{"a": 1, "a": 2}', encoding="utf-8")
        nan_p = in_dir / f"nan_{canary}.json"
        nan_p.write_text('{"a": NaN}', encoding="utf-8")
        bom_p = in_dir / f"bom_{canary}.json"
        bom_p.write_bytes(b"\xef\xbb\xbf" + cal_p.read_bytes())
        big_p = in_dir / f"big_{canary}.json"
        big_p.write_bytes(b" " * (2 * 1024 * 1024 + 1))
        overlap_p = mdir / "inside.json"
        overlap_p.write_text(req_p.read_text(encoding="utf-8"), encoding="utf-8")

        for argv, expected_reason in [
            (["build-market-calendar", "--spec", str(dup_p)], "market_calendar_invalid"),
            (["build-market-calendar", "--spec", str(nan_p)], "market_calendar_invalid"),
            (["commit-market-calendar", "--market-dir", str(mdir), "--calendar", str(bom_p)],
             "market_calendar_commit_invalid"),
            (["build-market-calendar", "--spec", str(big_p)], "market_calendar_invalid"),
            (["export-market-snapshot", "--market-dir", str(mdir), "--request", str(overlap_p)],
             "market_snapshot_export_invalid"),
            (["audit-market-sync-batch", "--calendar", str(cal_p), "--batch", str(cal_p)],
             "market_quality_audit_invalid"),
        ]:
            rc, out, err = _run_cli(argv)
            self.assertEqual((rc, out), (1, ""))
            self.assertNotIn(canary, err)
            self.assertEqual(json.loads(err)["reason"], expected_reason)


if __name__ == "__main__":
    unittest.main()
