"""Developer coverage for versioned market inputs and their review consumers."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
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

from market_intel import cli, market
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.review.calculate import evaluate_and_record_prediction
from market_intel.review.maturity import build_maturity_queue, validate_review_market_snapshot
from market_intel.review.predictions import commit_frozen_prediction
from market_intel.review.protocol import (
    PREDICTION_FREEZE_RULES_VERSION,
    build_evaluation_protocol,
    validate_session_calendar,
)
from market_intel.review.summary import summarize_weekly_review, validate_weekly_review_summary


_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "market"
_US_SPEC = "us-2026-dst-early-close-calendar.synthetic.json"
_SSE_SPEC = "sse-2026-holiday-calendar.synthetic.json"
_SYNCED = "2026-01-09T07:05:00Z"
_AS_OF = "2026-01-09T08:00:00Z"
_CANARY = "CANARY_UNTRUSTED_B59_91cd"
_SCOPE_FIELDS = (
    "instrument_id", "is_synthetic", "provider_id", "instrument_master_version",
    "calendar_snapshot_id", "currency", "price_return_type", "adjustment_method",
)


class _NoEnvironment(dict):
    def _deny(self, *args, **kwargs):
        raise AssertionError("market command read os.environ")

    __getitem__ = __contains__ = __iter__ = __len__ = get = keys = values = items = _deny


def _spec(name=_SSE_SPEC, **overrides):
    return json.loads((_FIXTURES / name).read_text(encoding="utf-8")) | overrides


def _observation(session, *, prefix="observation", **changes):
    return {
        "observation_id": f"{prefix}_{session['session_id']}",
        "supersedes_observation_id": None,
        "session_id": session["session_id"],
        "session_date": session["session_date"],
        "provider_available_at": session["closes_at"],
        "status": "ok",
        "open": "100",
        "high": "120",
        "low": "90",
        "close": "110",
        "corporate_action_flag": "none",
    } | changes


def _absent(session, status, *, prefix="absent"):
    return _observation(
        session, prefix=prefix, status=status, open=None, high=None, low=None, close=None,
        provider_available_at=session["opens_at"],
    )


def _batch(calendar, rows, **changes):
    return {
        "schema_version": market.MARKET_SYNC_BATCH_SCHEMA,
        "sync_batch_id": "b59_batch",
        "instrument_id": "sse_000001",
        "is_synthetic": calendar["is_synthetic"],
        "provider_id": "b59_offline_provider",
        "instrument_master_version": "b59_instruments_v1",
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["evaluation_calendar_sha256"],
        "currency": "CNY",
        "price_return_type": "price_return",
        "adjustment_method": "unadjusted",
        "synced_at": _SYNCED,
        "source_response_sha256": "a" * 64,
        "observations": rows,
    } | changes


def _request(batch, sessions, **changes):
    return {
        "schema_version": market.MARKET_SNAPSHOT_REQUEST_SCHEMA,
        "market_snapshot_id": "b59_snapshot",
        **{key: batch[key] for key in _SCOPE_FIELDS},
        "as_of": _AS_OF,
        "requested_session_ids": [session["session_id"] for session in sessions],
    } | changes


def _rehash(payload, field, **changes):
    body = {key: value for key, value in payload.items() if key != field} | changes
    return body | {field: payload_sha256(body)}


def _signature(path):
    return path.read_bytes(), path.stat().st_mtime_ns


class MarketSyncTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="test-b59-"))).resolve()
        self.market_dir = self.root / "market"
        self.database = self.market_dir / market.MARKET_LEDGER_FILENAME
        self.calendar = market.build_market_calendar_version(_spec())
        self.sessions = self.calendar["sessions"]

    def _write_json(self, name, value):
        path = self.root / name
        path.write_text(canonical_json(value), encoding="utf-8")
        return path

    def _cli(self, *argv):
        out, err = StringIO(), StringIO()
        with (
            patch.object(os, "environ", _NoEnvironment()),
            patch.object(cli.argparse, "ArgumentParser", side_effect=AssertionError("argparse used")),
            patch.object(cli.getopt, "getopt", side_effect=AssertionError("getopt used")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = cli.main([str(arg) for arg in argv])
        return code, out.getvalue(), err.getvalue()

    def _cli_payload(self, *argv, code=0):
        actual_code, stdout, stderr = self._cli(*argv)
        self.assertEqual((actual_code, stderr), (code, ""))
        return json.loads(stdout)

    def _assert_cli_error(self, reason, *argv):
        code, stdout, stderr = self._cli(*argv)
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr)["reason"], reason)
        self.assertNotIn(str(self.root), stderr)
        self.assertNotIn(_CANARY, stderr)

    def _junction(self, link, target):
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                check=False, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)
        return link

    def test_synthetic_sse_holidays_and_evaluation_calendar_binding(self):
        spec = _spec()
        original = deepcopy(spec)
        market.validate_market_calendar_spec(spec)
        self.assertEqual(spec, original)
        self.assertTrue(self.calendar["is_synthetic"])
        self.assertEqual(
            [item["session_date"] for item in self.sessions],
            [f"2026-01-{day:02d}" for day in range(5, 10)],
        )
        self.assertEqual(self.sessions[0]["opens_at"], "2026-01-05T01:30:00Z")
        self.assertEqual(self.sessions[0]["closes_at"], "2026-01-05T07:00:00Z")
        self.assertEqual(self.calendar["dst_transitions_count"], 0)
        self.assertEqual(len(self.calendar), 17)
        exported = market.export_evaluation_session_calendar(self.calendar)
        validate_session_calendar(exported)
        self.assertEqual(len(exported), 7)
        self.assertEqual(exported["calendar_snapshot_sha256"], self.calendar["evaluation_calendar_sha256"])
        self.assertEqual(exported["sessions"][0]["session_id"], "sse_2026-01-05")

    def test_us_dst_offsets_and_early_close(self):
        us = market.build_market_calendar_version(_spec(_US_SPEC))
        by_date = {session["session_date"]: session for session in us["sessions"]}
        self.assertTrue(us["is_synthetic"])
        self.assertEqual(us["dst_transitions_count"], 2)
        self.assertEqual(us["early_closes_count"], 1)
        for day, offset, opens in (
            ("2026-03-06", -300, "14:30:00Z"),
            ("2026-03-09", -240, "13:30:00Z"),
            ("2026-10-30", -240, "13:30:00Z"),
            ("2026-11-02", -300, "14:30:00Z"),
        ):
            with self.subTest(day=day):
                self.assertEqual(by_date[day]["opens_at"], f"{day}T{opens}")
                self.assertEqual(by_date[day]["open_utc_offset_minutes"], offset)
                self.assertEqual(by_date[day]["close_utc_offset_minutes"], offset)
        early = by_date["2026-11-27"]
        self.assertTrue(early["is_early_close"])
        self.assertEqual(early["closes_at"], "2026-11-27T18:00:00Z")
        self.assertTrue(early["early_close_reason"])

    def test_calendar_rejects_dst_gap_and_fold_on_trading_weekdays(self):
        for zone, day in (("Pacific/Apia", "2011-12-30"), ("Pacific/Kwajalein", "1969-09-30")):
            spec = _spec(
                timezone=zone, start_date=day, end_date=day, holidays=[], early_closes=[],
                regular_open_local="10:00:00", regular_close_local="15:00:00",
            )
            with self.subTest(zone=zone), self.assertRaises(ValueError):
                market.build_market_calendar_version(spec)

    def test_calendar_and_reports_reject_rehashed_inconsistent_projections(self):
        for changes in (
            {"is_synthetic": 1},
            {"dst_transitions_count": 1},
            {"evaluation_calendar_sha256": "a" * 64},
            {"sessions": self.sessions[1:]},
            {"sessions": [self.sessions[0] | {"open_utc_offset_minutes": 0}, *self.sessions[1:]]},
        ):
            with self.subTest(changes=tuple(changes)), self.assertRaises(ValueError):
                market.validate_market_calendar_version(_rehash(self.calendar, "version_sha256", **changes))
        batch = _batch(self.calendar, [_observation(self.sessions[0])])
        report = market.audit_market_sync_batch(self.calendar, batch)
        for changes in ({"commit_eligible": False}, {"flagged_count": 1}, {"overall_status": "rejected"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                market.validate_market_quality_report(_rehash(report, "report_sha256", **changes))
        request = _request(batch, self.sessions[:1])
        with self.assertRaises(ValueError):
            market.validate_market_snapshot_request(request | {"requested_session_ids": request["requested_session_ids"] * 2})
        with self.assertRaises(ValueError):
            market.validate_market_sync_batch_envelope(batch | {"observations": batch["observations"] * 2})
        with self.assertRaisesRegex(ValueError, "^market_calendar_binding_mismatch$"):
            market.audit_market_sync_batch(self.calendar, batch | {"is_synthetic": False})

    def test_all_hard_quality_errors_are_quarantined(self):
        expected = {
            "non_trading_session": {"session_id": "not_in_calendar"},
            "premature_availability": {"provider_available_at": "2026-01-09T07:06:00Z"},
            "missing_required_price": {"high": None},
            "unexpected_price_on_absent_status": {"status": "suspended"},
            "invalid_price_format": {"open": "1e2"},
            "non_positive_price": {"open": "-1"},
            "ohlc_range_violation": {"open": "121"},
        }
        self.assertEqual(set(expected), market.HARD_QUALITY_ERRORS)
        for error, changes in expected.items():
            with self.subTest(error=error):
                batch = _batch(self.calendar, [_observation(self.sessions[0], **changes)])
                before = deepcopy(batch)
                report = market.audit_market_sync_batch(self.calendar, batch)
                self.assertEqual(batch, before)
                self.assertEqual(report["overall_status"], "rejected")
                self.assertFalse(report["commit_eligible"])
                self.assertEqual(report["observation_results"][0]["hard_errors"], [error])
                self.assertEqual(report["observation_results"][0]["warnings"], [])
                self.assertIsNone(report["observation_results"][0]["daily_move_bps"])
                market.validate_market_quality_report(report)

    def test_quality_flags_and_exact_fraction_threshold_boundary(self):
        rows = [
            _absent(self.sessions[0], "provider_delayed"),
            _absent(self.sessions[1], "permanently_missing"),
            _absent(self.sessions[2], "suspended"),
            _observation(self.sessions[3], open=None, corporate_action_flag="split", close="100.49999"),
            _observation(self.sessions[4], close="100.505", corporate_action_flag="dividend"),
        ]
        batch = _batch(self.calendar, list(reversed(rows)))
        prior = {row["session_id"]: "100" for row in rows[3:]}
        report = market.audit_market_sync_batch(self.calendar, batch, max_daily_move_bps=50, prior_close_by_session=prior)
        self.assertTrue(report["commit_eligible"])
        self.assertEqual(report["flagged_count"], 5)
        outputs = report["observation_results"]
        self.assertEqual([row["session_issue_codes"] for row in outputs], [
            ["provider_delayed"], ["permanently_missing"], ["suspended"],
            ["missing_open", "unadjusted_corporate_action"], ["unadjusted_corporate_action"],
        ])
        self.assertEqual([row["daily_move_bps"] for row in outputs[3:]], [50, 50])
        self.assertEqual([row["warnings"] for row in outputs[3:]], [[], ["price_jump_warning"]])
        adjusted = market.audit_market_sync_batch(
            self.calendar, batch | {"adjustment_method": "forward_adjusted"},
            max_daily_move_bps=None, prior_close_by_session=prior,
        )
        self.assertEqual(adjusted["observation_results"][3]["session_issue_codes"], ["missing_open"])
        self.assertEqual(adjusted["observation_results"][4]["warnings"], ["adjusted_corporate_action"])
        self.assertEqual(adjusted["observation_results"][4]["daily_move_bps"], 50)

    def test_tushare_offline_bridge_retains_date_and_exact_price_tokens(self):
        raw = b'''{"code":0,"msg":null,"data":{"fields":["ts_code","trade_date","open","high","low","close"],"items":[
            ["000001.SH","20260105",100.0000,120.00,90.0,110.00],
            ["000001.SH","20260103",100,110,90,100]
        ]}}'''
        kwargs = {
            "expected_symbol": "000001.SH", "sync_batch_id": "tushare_fixture_b59",
            "instrument_id": "sse_000001", "provider_id": "tushare_fixture",
            "instrument_master_version": "b59_instruments_v1", "currency": "CNY",
            "price_return_type": "price_return", "adjustment_method": "unadjusted",
            "synced_at": _SYNCED, "provider_available_at": "2026-01-09T07:00:00Z",
            "observation_id_prefix": "tushare_fixture",
        }
        with patch.object(os, "environ", _NoEnvironment()):
            batch = market.build_sync_batch_from_tushare_sample(raw, self.calendar, **kwargs)
        self.assertTrue(batch["is_synthetic"])
        self.assertEqual(batch["source_response_sha256"], sha256(raw).hexdigest())
        observations = {row["session_date"]: row for row in batch["observations"]}
        self.assertEqual(observations["2026-01-05"]["open"], "100.0000")
        self.assertEqual(observations["2026-01-05"]["session_id"], self.sessions[0]["session_id"])
        report = market.audit_market_sync_batch(self.calendar, batch)
        self.assertEqual(report["observation_results"][0]["hard_errors"], ["non_trading_session"])
        self.assertEqual(report["observation_results"][1]["outcome"], "clean")

    def test_pre_transaction_rejections_and_calendar_correction_chain(self):
        bad = self.calendar | {"version_sha256": "0" * 64}
        with self.assertRaises(ValueError):
            market.commit_market_calendar(self.market_dir, bad)
        self.assertFalse(self.market_dir.exists())
        revision = market.build_market_calendar_version(_spec(
            calendar_snapshot_id="sse_b59_v2",
            supersedes_calendar_snapshot_id=self.calendar["calendar_snapshot_id"],
        ))
        with self.assertRaisesRegex(ValueError, "^market_calendar_predecessor_invalid$"):
            market.commit_market_calendar(self.market_dir, revision)
        batch = _batch(self.calendar, [_observation(self.sessions[0])])
        with self.assertRaisesRegex(ValueError, "^market_calendar_missing$"):
            market.commit_market_sync_batch(self.market_dir, batch)
        self.assertFalse(self.market_dir.exists())

        record = market.commit_market_calendar(self.market_dir, self.calendar)
        market.validate_market_calendar_record(record)
        self.assertFalse(record["idempotent_replay"])
        before = _signature(self.database)
        self.assertTrue(market.commit_market_calendar(self.market_dir, self.calendar)["idempotent_replay"])
        self.assertEqual(_signature(self.database), before)
        rejected = batch | {"observations": [_observation(self.sessions[0], close="0")]}
        with self.assertRaisesRegex(ValueError, "^market_quality_rejected$"):
            market.commit_market_sync_batch(self.market_dir, rejected)
        with self.assertRaisesRegex(ValueError, "^market_calendar_binding_mismatch$"):
            market.commit_market_sync_batch(self.market_dir, batch | {"calendar_snapshot_sha256": "f" * 64})
        self.assertEqual(_signature(self.database), before)

        market.commit_market_calendar(self.market_dir, revision)
        another_successor = market.build_market_calendar_version(_spec(
            calendar_snapshot_id="sse_b59_v3",
            supersedes_calendar_snapshot_id=self.calendar["calendar_snapshot_id"],
        ))
        before = _signature(self.database)
        with self.assertRaisesRegex(ValueError, "^market_calendar_predecessor_invalid$"):
            market.commit_market_calendar(self.market_dir, another_successor)
        self.assertEqual(market.read_market_calendar(self.market_dir, revision["calendar_snapshot_id"]), revision)
        self.assertEqual(
            market.list_market_calendar_chain(self.market_dir, self.calendar["calendar_snapshot_id"]),
            [self.calendar, revision],
        )
        self.assertEqual(
            market.export_calendar_from_ledger(self.market_dir, revision["calendar_snapshot_id"]),
            market.export_evaluation_session_calendar(revision),
        )
        self.assertEqual(_signature(self.database), before)

    def test_frozen_snapshot_replay_correction_and_backdated_injection(self):
        market.commit_market_calendar(self.market_dir, self.calendar)
        first, second, *_ = self.sessions
        original = _observation(first, provider_available_at="2026-01-05T07:02:00Z")
        root_batch = _batch(self.calendar, [original])
        receipt = market.commit_market_sync_batch(self.market_dir, root_batch)
        market.validate_market_sync_record(receipt)
        self.assertEqual(receipt["revisions_count"], 0)
        self.assertTrue(market.commit_market_sync_batch(self.market_dir, root_batch)["idempotent_replay"])

        request = _request(root_batch, [first, second])
        pre_sync = market.build_market_snapshot_from_ledger(
            self.market_dir, request | {"as_of": "2026-01-08T07:05:00Z"},
        )
        self.assertEqual(pre_sync["bars"], [])
        self.assertEqual(
            [issue["issue_code"] for issue in pre_sync["session_issues"]],
            ["provider_delayed", "provider_delayed"],
        )
        frozen = market.freeze_market_snapshot_from_ledger(self.market_dir, request)
        market.validate_market_snapshot_record(frozen)
        before = _signature(self.database)
        self.assertEqual(frozen["snapshot"]["bars"][0]["bar_version_id"], original["observation_id"])
        self.assertEqual(frozen["snapshot"]["bars"][0]["available_at"], root_batch["synced_at"])
        self.assertEqual(frozen["snapshot"]["session_issues"], [
            {"session_id": second["session_id"], "issue_code": "provider_delayed"},
        ])

        late = _observation(second, prefix="injection")
        with self.assertRaisesRegex(ValueError, "^market_sync_clock_regressed$"):
            market.commit_market_sync_batch(
                self.market_dir, root_batch | {"sync_batch_id": "backdated", "observations": [late], "synced_at": _AS_OF},
            )
        with self.assertRaisesRegex(ValueError, "^market_revision_predecessor_required$"):
            market.commit_market_sync_batch(
                self.market_dir, root_batch | {
                    "sync_batch_id": "double_root", "observations": [_observation(first, prefix="double_root")],
                    "synced_at": "2026-01-09T09:00:00Z",
                },
            )
        corrected = _observation(
            first, prefix="revision", supersedes_observation_id=original["observation_id"], close="115",
        )
        revision_batch = root_batch | {
            "sync_batch_id": "correction",
            "observations": [corrected],
            "synced_at": "2026-01-09T09:00:00Z",
        }
        with self.assertRaisesRegex(ValueError, "^market_sync_clock_regressed$"):
            market.commit_market_sync_batch(self.market_dir, revision_batch)
        self.assertEqual(_signature(self.database), before)

        corrected["provider_available_at"] = original["provider_available_at"]
        self.assertEqual(market.commit_market_sync_batch(self.market_dir, revision_batch)["revisions_count"], 1)
        new = market.build_market_snapshot_from_ledger(self.market_dir, request | {"as_of": revision_batch["synced_at"]})
        self.assertEqual(new["bars"][0]["close"], "115")
        self.assertEqual(market.build_market_snapshot_from_ledger(self.market_dir, request), frozen["snapshot"])
        with self.assertRaisesRegex(ValueError, "^market_snapshot_id_conflict$"):
            market.freeze_market_snapshot_from_ledger(self.market_dir, request | {"as_of": revision_batch["synced_at"]})
        self.assertEqual(market.read_frozen_market_snapshot(self.market_dir, request["market_snapshot_id"]), frozen["snapshot"])
        self.assertTrue(market.freeze_market_snapshot_from_ledger(self.market_dir, request)["idempotent_replay"])
        chain = market.list_observation_revisions(
            self.market_dir, session_id=first["session_id"], **{key: request[key] for key in _SCOPE_FIELDS},
        )
        self.assertEqual([item["observation_id"] for item in chain], [original["observation_id"], corrected["observation_id"]])
        verification = market.verify_market_ledger(self.market_dir)
        market.validate_market_ledger_verification(verification)
        self.assertEqual(verification["observation_revisions_count"], 1)
        self.assertEqual(verification["frozen_snapshots_count"], 1)

    def test_all_four_tables_enforce_append_only_on_external_connections(self):
        market.commit_market_calendar(self.market_dir, self.calendar)
        batch = _batch(self.calendar, [_observation(self.sessions[0])])
        market.commit_market_sync_batch(self.market_dir, batch)
        market.freeze_market_snapshot_from_ledger(self.market_dir, _request(batch, self.sessions[:1]))
        original = _signature(self.database)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("PRAGMA recursive_triggers=OFF")
            for table, identity in (
                ("market_calendars", "calendar_snapshot_id"),
                ("market_sync_batches", "sync_batch_id"),
                ("market_observations", "observation_id"),
                ("frozen_market_snapshots", "market_snapshot_id"),
            ):
                ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone()[0]
                self.assertIn("WITHOUT ROWID", ddl.upper())
                for statement in (
                    f"UPDATE {table} SET {identity}={identity}",
                    f"DELETE FROM {table}",
                    f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
                ):
                    with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                        db.execute(statement)
                    db.rollback()
        self.assertEqual(_signature(self.database), original)
        self.assertEqual(market.verify_market_ledger(self.market_dir)["observations_count"], 1)

    def test_ledger_read_only_preflight_rejects_bad_header_sidecars_and_links(self):
        market.commit_market_calendar(self.market_dir, self.calendar)
        original, mtime = _signature(self.database)
        self.assertEqual(original[18:20], b"\x01\x01")
        self.assertEqual(market.verify_market_ledger(self.market_dir)["calendars_count"], 1)
        self.assertEqual(_signature(self.database), (original, mtime))

        def reject(path):
            with patch("sqlite3.connect", side_effect=AssertionError("connected before guards")) as connect:
                with self.assertRaises(ValueError):
                    market.verify_market_ledger(path)
                connect.assert_not_called()

        self.database.write_bytes(original[:99])
        reject(self.market_dir)
        self.database.write_bytes(original[:18] + b"\x02\x02" + original[20:])
        reject(self.market_dir)
        self.database.write_bytes(original)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.database.with_name(self.database.name + suffix)
            sidecar.touch()
            with self.subTest(suffix=suffix):
                reject(self.market_dir)
            sidecar.unlink()

        reject(r"\\server\share\b59")
        reject(self._junction(self.root / "existing-link", self.market_dir))
        reject(self._junction(self.root / "dangling-link", self.root / "absent"))
        self._junction(self.database.with_name(self.database.name + "-wal"), self.root / "absent")
        reject(self.market_dir)

    def test_seven_pure_python_cli_commands_and_strict_input(self):
        source = self._write_json("spec.json", _spec())
        compiled = self._cli_payload("build-market-calendar", "--spec", source)
        self.assertEqual(compiled, self.calendar)
        calendar_file = self._write_json("calendar.json", compiled)
        self.assertEqual(
            self._cli_payload("commit-market-calendar", "--market-dir", self.market_dir, "--calendar", calendar_file)["calendar"],
            compiled,
        )
        exported = self._cli_payload(
            "build-market-calendar", "--market-dir", self.market_dir, "--calendar-snapshot-id",
            compiled["calendar_snapshot_id"], "--export-evaluation-calendar",
        )
        validate_session_calendar(exported)
        batch = _batch(compiled, [_observation(self.sessions[0])])
        batch_file = self._write_json("batch.json", batch)
        audited = self._cli_payload("audit-market-sync-batch", "--calendar", calendar_file, "--batch", batch_file)
        self.assertTrue(audited["commit_eligible"])
        rejected_file = self._write_json("rejected.json", batch | {
            "observations": [_observation(self.sessions[0], open="invalid")],
        })
        audited = self._cli_payload(
            "audit-market-sync-batch", "--calendar", calendar_file, "--batch", rejected_file, code=2,
        )
        self.assertEqual(audited["overall_status"], "rejected")
        self.assertEqual(
            self._cli_payload("commit-market-sync-batch", "--market-dir", self.market_dir, "--batch", batch_file)["sync_batch_id"],
            batch["sync_batch_id"],
        )
        request = _request(batch, self.sessions[:2])
        request_file = self._write_json("request.json", request)
        stamp = _signature(self.database)
        export = self._cli_payload("export-market-snapshot", "--market-dir", self.market_dir, "--request", request_file)
        self.assertEqual(_signature(self.database), stamp)
        freeze = self._cli_payload("freeze-market-sync-snapshot", "--market-dir", self.market_dir, "--request", request_file)
        self.assertEqual(freeze["snapshot"], export)
        stamp = _signature(self.database)
        self.assertEqual(
            self._cli_payload("export-market-snapshot", "--market-dir", self.market_dir, "--snapshot-id", request["market_snapshot_id"]),
            export,
        )
        self.assertTrue(self._cli_payload("verify-market-ledger", "--market-dir", self.market_dir)["read_only"])
        self.assertEqual(_signature(self.database), stamp)

        for invalid in (
            b'\xef\xbb\xbf{}', b'{"a":1,"a":1}', b'{"a":NaN}', b'{"a":Infinity}', b" " * (2 * 1024 * 1024 + 1),
        ):
            bad_input = self.root / f"{_CANARY}.json"
            bad_input.write_bytes(invalid)
            with self.subTest(input_length=len(invalid)):
                self._assert_cli_error("market_calendar_invalid", "build-market-calendar", "--spec", bad_input)
        overlap = self.market_dir / f"{_CANARY}.json"
        overlap.write_text(canonical_json(request), encoding="utf-8")
        self._assert_cli_error(
            "market_snapshot_export_invalid", "export-market-snapshot", "--market-dir", self.market_dir, "--request", overlap,
        )
        self._assert_cli_error("market_ledger_invalid", "verify-market-ledger", "--market-dir", r"\\server\share\b59")
        self._assert_cli_error(
            "market_quality_audit_invalid", "audit-market-sync-batch", "--calendar", calendar_file,
            "--batch", batch_file, "--max-daily-move-bps", "50.5",
        )
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", "verify-market-ledger", "--market-dir", str(self.market_dir)],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout)["frozen_snapshots_count"], 1)

    def test_market_snapshot_flows_from_rev01_through_rev03(self):
        review_dir = self.root / "review"
        market.commit_market_calendar(self.market_dir, self.calendar)
        calendar = market.export_calendar_from_ledger(self.market_dir, self.calendar["calendar_snapshot_id"])
        protocol = build_evaluation_protocol({
            "schema_version": "evaluation-protocol/0.1",
            "protocol_id": "b59_open_close",
            "protocol_version": "v1",
            "is_synthetic": True,
            "created_at": "2026-01-05T00:00:00Z",
            "start_rule": "next_session_open_strictly_after_committed_at",
            "horizon_sessions": 1,
            "direction_basis": "absolute_return",
            "target_instrument_id": "sse_000001",
            "benchmark_instrument_id": None,
            "currency": "CNY",
            "price_return_type": "price_return",
            "adjustment_method": "unadjusted",
            "positive_threshold_bps": 100,
            "negative_threshold_bps": -100,
            "missing_data_policy": "mark_unavailable_no_zero_fill",
            "corporate_action_policy": "exclude_unadjusted_split_or_dividend",
            "overlap_policy": "count_independent_event_family_once",
            "scoring_formula_version": "ar-car-open-close/0.1",
        })
        created_at = "2026-01-06T01:29:00Z"
        prediction = {
            "schema_version": "frozen-prediction/0.1",
            "prediction_id": "b59_prediction",
            "prediction_family_id": "b59_prediction_family",
            "event_family_id": "b59_event_family",
            "event_version_ids": ["b59_event_v1"],
            "evidence_ids": ["b59_evidence_v1"],
            "cluster_version_id": None,
            "model_call_id": None,
            "created_at": created_at,
            "evidence_cutoff": created_at,
            "target_instrument_id": protocol["target_instrument_id"],
            "benchmark_instrument_id": None,
            "direction": "positive",
            "direction_basis": protocol["direction_basis"],
            "judgment_confidence": "medium",
            "reasoning": "Synthetic versioned market handoff.",
            "counter_evidence": [],
            "abstention_reason": None,
            "evaluation_protocol_id": protocol["protocol_id"],
            "evaluation_protocol_sha256": protocol["protocol_sha256"],
            "calendar_snapshot_id": calendar["calendar_snapshot_id"],
            "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
            "rules_version": PREDICTION_FREEZE_RULES_VERSION,
            "input_manifest_sha256": "d" * 64,
            "supersedes_prediction_id": None,
            "is_synthetic": True,
        }
        commit_frozen_prediction(review_dir, prediction, protocol, calendar, committed_at="2026-01-06T01:31:00Z")
        expected_session = next(session for session in self.sessions if session["session_date"] == "2026-01-07")
        observation = _observation(expected_session)
        batch = _batch(self.calendar, [observation])
        market.commit_market_sync_batch(self.market_dir, batch)
        snapshot = market.freeze_market_snapshot_from_ledger(
            self.market_dir, _request(batch, [expected_session]),
        )["snapshot"]
        validate_review_market_snapshot(snapshot)
        self.assertEqual(snapshot["calendar_snapshot_sha256"], prediction["calendar_snapshot_sha256"])
        queue = build_maturity_queue(review_dir, as_of=_AS_OF, snapshots=[snapshot])
        entry, = queue["entries"]
        self.assertEqual((entry["state"], entry["required_session_ids"]), ("eligible", [expected_session["session_id"]]))
        outcome = evaluate_and_record_prediction(
            review_dir, prediction["prediction_id"], as_of=_AS_OF, review_result_id="b59_result",
            target_snapshot=snapshot, calculated_at=_AS_OF,
        )
        self.assertEqual(outcome["review_result"]["state"], "evaluated")
        weekly = summarize_weekly_review(review_dir, week_monday="2026-01-05", as_of=_AS_OF)
        validate_weekly_review_summary(weekly)
        self.assertEqual((weekly["complete_predictions"], weekly["synthetic_predictions_count"]), (1, 1))
        self.assertEqual(weekly["independent_event_family_ids"], [prediction["event_family_id"]])


if __name__ == "__main__":
    unittest.main()
