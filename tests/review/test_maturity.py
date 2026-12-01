"""Developer coverage for frozen REV-02 snapshots and the maturity queue."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.review.maturity import (
    REVIEW_MARKET_SNAPSHOT_SCHEMA,
    build_maturity_queue,
    build_review_market_snapshot,
    classify_prediction_maturity,
    validate_maturity_queue,
    validate_maturity_queue_entry,
    validate_review_market_snapshot,
)
from market_intel.review.predictions import commit_frozen_prediction
from tests.review.test_protocol import (
    _CLOSE_RULE, _SEAL, _DictSubclass, _ListSubclass, _NoEnvironment, _StrSubclass,
    _calendar, _file_snapshot, _prediction, _protocol, _receipt, _rehash,
)


_AS_OF = "2026-11-13T07:00:00Z"
_SESSION_IDS = ["sse_nov_11", "sse_nov_12"]


def _synthetic_scope(*, close_only=False, adjustment_method="unadjusted", horizon=2, include_close_exit=True):
    protocol_options = {
        "is_synthetic": True, "horizon_sessions": horizon, "adjustment_method": adjustment_method,
        "corporate_action_policy": (
            "exclude_unadjusted_split_or_dividend" if adjustment_method == "unadjusted" else "use_adjusted_series"
        ),
    }
    if close_only:
        protocol_options.update(start_rule=_CLOSE_RULE, scoring_formula_version="ar-car-close-close/0.1")
    protocol = _protocol(**protocol_options)
    sessions = _calendar(is_synthetic=True)["sessions"]
    if include_close_exit:
        sessions.append({"session_id": "sse_nov_13", "session_date": "2026-11-13",
                         "opens_at": "2026-11-13T01:30:00Z", "closes_at": _AS_OF})
    calendar = _calendar(is_synthetic=True, sessions=sessions)
    prediction = _prediction(protocol, calendar, model_call_id=None)
    return prediction, _receipt(prediction), protocol, calendar


def _snapshot_spec(protocol, calendar, leg, *, sessions=None, issues=None, prices=None):
    sessions = _SESSION_IDS if sessions is None else sessions
    original = {item["session_id"]: item for item in calendar["sessions"]}
    bars, issue_rows = [], []
    issues = {} if issues is None else issues
    prices = {} if prices is None else prices
    for identity in sessions:
        codes = sorted(issues.get(identity, ()))
        issue_rows.extend({"session_id": identity, "issue_code": code} for code in codes)
        if set(codes).intersection({"provider_delayed", "permanently_missing", "suspended"}):
            continue
        session = original[identity]
        bars.append({
            "bar_version_id": f"{leg}_{identity}_v1", "session_id": identity,
            "session_date": session["session_date"], "available_at": session["closes_at"],
            "open": None if "missing_open" in codes else "100",
            "low": "90", "high": "130", "close": "110",
            "corporate_action_flag": "split" if "unadjusted_corporate_action" in codes else "none",
            **prices.get(identity, {}),
        })
    return {
        "schema_version": REVIEW_MARKET_SNAPSHOT_SCHEMA, "market_snapshot_id": f"{leg}_v1",
        "instrument_id": protocol[f"{leg}_instrument_id"], "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"], "provider_id": "synthetic_provider",
        "instrument_master_version": "synthetic_instrument_master_v1", "requested_session_ids": list(sessions),
        "available_at": original[sessions[-1]]["closes_at"],
        **{field: protocol[field] for field in ("currency", "price_return_type", "adjustment_method", "is_synthetic")},
        "bars": bars, "session_issues": issue_rows,
    }


class MarketSnapshotContractTests(unittest.TestCase):
    def setUp(self):
        _, _, protocol, calendar = _synthetic_scope()
        self.spec = _snapshot_spec(protocol, calendar, "target")

    def test_build_freezes_detached_input_and_verifies_supplied_hashes(self):
        before = deepcopy(self.spec)
        frozen = build_review_market_snapshot(self.spec)
        self.assertEqual(self.spec, before)
        self.assertIsNot(frozen["bars"][0], self.spec["bars"][0])
        self.assertIsNot(frozen["requested_session_ids"], self.spec["requested_session_ids"])
        self.assertIsNot(frozen["session_issues"], self.spec["session_issues"])
        self.assertEqual(build_review_market_snapshot(frozen), frozen)
        validate_review_market_snapshot(frozen)
        for field in ("manifest_sha256", "bar_sha256"):
            with self.subTest(field=field), self.assertRaises(ContractError):
                invalid = deepcopy(frozen)
                target = invalid if field == "manifest_sha256" else invalid["bars"][0]
                target[field] = "f" * 64
                build_review_market_snapshot(invalid)

    def test_rejects_noncanonical_values_order_and_shapes(self):
        base = self.spec
        for bad in ("0.00", "+10", "010", "1e2", "１００", "100 ", "1000000000000", "10.000000001", 100, True):
            with self.subTest(price=bad), self.assertRaises(ContractError):
                invalid = deepcopy(base)
                invalid["bars"][0]["open"] = bad
                build_review_market_snapshot(invalid)
        bad_bars = [
            [dict(base["bars"][0], low="111"), base["bars"][1]],
            [dict(base["bars"][0], high="109"), base["bars"][1]],
            [dict(base["bars"][0], session_date="2026-02-29"), base["bars"][1]],
            [dict(base["bars"][0], available_at="2026-11-13T07:00:00Z"), base["bars"][1]],
            list(reversed(base["bars"])),
            [base["bars"][0], dict(base["bars"][1], bar_version_id=base["bars"][0]["bar_version_id"])],
        ]
        for bars in bad_bars:
            with self.subTest(bars=bars), self.assertRaises(ContractError):
                build_review_market_snapshot(dict(base, bars=bars))
        for invalid in (_DictSubclass(base), dict(base, is_synthetic=1), dict(base, is_synthetic="true"),
                        dict(base, provider_id=_StrSubclass("provider")), dict(base, provider_id="\ud800"),
                        dict(base, bars=_ListSubclass(base["bars"])), dict(base, extra=None),
                        dict(base, requested_session_ids=[_SESSION_IDS[0]] * 2)):
            with self.assertRaises(ContractError) as error:
                build_review_market_snapshot(invalid)
            self.assertNotIn("synthetic_provider", str(error.exception))

    def test_session_issues_enforce_both_directions(self):
        _, _, protocol, calendar = _synthetic_scope()
        first, second = _SESSION_IDS
        valid = _snapshot_spec(protocol, calendar, "target", issues={
            first: ("missing_open", "unadjusted_corporate_action"), second: ("provider_delayed", "suspended"),
        })
        build_review_market_snapshot(valid)
        for index in range(len(valid["session_issues"])):
            remaining = valid["session_issues"][:index] + valid["session_issues"][index + 1:]
            if index < 2:
                with self.assertRaises(ContractError):
                    build_review_market_snapshot(dict(valid, session_issues=remaining))
        for issues in (
            valid["session_issues"][:2],
            [*valid["session_issues"], valid["session_issues"][-1]],
            list(reversed(valid["session_issues"])),
            [{"session_id": first, "issue_code": "provider_delayed"}, *valid["session_issues"][2:]],
            [{"session_id": first, "issue_code": "permanently_missing"}, *valid["session_issues"][2:]],
            [{"session_id": second, "issue_code": "missing_open"}, *valid["session_issues"][2:]],
            [{"session_id": second, "issue_code": "unadjusted_corporate_action"}, *valid["session_issues"][2:]],
        ):
            with self.subTest(issues=issues), self.assertRaises(ContractError):
                build_review_market_snapshot(dict(valid, session_issues=issues))
        adjusted = _snapshot_spec(protocol, calendar, "target", issues={first: ("unadjusted_corporate_action",)})
        adjusted["adjustment_method"] = "forward_adjusted"
        with self.assertRaises(ContractError):
            build_review_market_snapshot(adjusted)
        adjusted["session_issues"] = []
        build_review_market_snapshot(adjusted)


class MaturityStateTests(unittest.TestCase):
    def test_calendar_windows_and_closing_boundaries(self):
        for options, cutoff, state, reason, required in (
            ({"horizon": 4}, _AS_OF, "pending", "window_calendar_incomplete", []),
            ({"close_only": True, "include_close_exit": False}, _AS_OF, "pending", "close_exit_calendar_incomplete", []),
            ({}, "2026-11-12T06:59:59.999999Z", "pending", "window_not_closed", _SESSION_IDS),
            ({}, "2026-11-12T07:00:00Z", "eligible", None, _SESSION_IDS),
            ({"close_only": True}, "2026-11-12T07:00:00Z", "pending", "window_not_closed",
             [*_SESSION_IDS, "sse_nov_13"]),
            ({"close_only": True}, _AS_OF, "eligible", None, [*_SESSION_IDS, "sse_nov_13"]),
        ):
            with self.subTest(options=options, cutoff=cutoff):
                entry = classify_prediction_maturity(*_synthetic_scope(**options), as_of=cutoff)
                self.assertEqual(entry["state"], state)
                self.assertEqual(entry["reason_codes"], [reason] if reason else [])
                self.assertEqual(entry["required_session_ids"], required)
                if not required:
                    for field in ("start_session_id", "end_session_id", "window_closes_at"):
                        self.assertIsNone(entry[field])
                validate_maturity_queue_entry(entry)

    def test_r05_issues_and_structural_precedence(self):
        first, second = _SESSION_IDS
        scope = _synthetic_scope()
        _, _, protocol, calendar = scope
        for target_issues, benchmark_issues, state, reasons in (
            ({first: ("provider_delayed",)}, {}, "pending", ["target_provider_delayed"]),
            ({first: ("permanently_missing",)}, {}, "unavailable", ["target_permanently_missing"]),
            ({first: ("missing_open",)}, {}, "unavailable", ["target_missing_open"]),
            ({second: ("missing_open",)}, {}, "eligible", []),
            ({}, {second: ("suspended",)}, "excluded", ["benchmark_suspended"]),
            ({second: ("unadjusted_corporate_action",)}, {}, "excluded", ["target_unadjusted_corporate_action"]),
            ({first: ("provider_delayed",)}, {second: ("permanently_missing",)}, "unavailable",
             ["benchmark_permanently_missing", "target_provider_delayed"]),
            ({first: ("permanently_missing",)}, {second: ("suspended",)}, "excluded",
             ["benchmark_suspended", "target_permanently_missing"]),
        ):
            with self.subTest(reasons=reasons):
                target = build_review_market_snapshot(_snapshot_spec(protocol, calendar, "target", issues=target_issues))
                benchmark = build_review_market_snapshot(
                    _snapshot_spec(protocol, calendar, "benchmark", issues=benchmark_issues)
                )
                result = classify_prediction_maturity(*scope, as_of=_AS_OF, target_snapshot=target,
                                                       benchmark_snapshot=benchmark)
                self.assertEqual((result["state"], result["reason_codes"]), (state, reasons))
        target = build_review_market_snapshot(_snapshot_spec(protocol, calendar, "target", sessions=[first]))
        benchmark = build_review_market_snapshot(
            _snapshot_spec(protocol, calendar, "benchmark", issues={second: ("suspended",)})
        )
        entry = classify_prediction_maturity(*scope, as_of=_AS_OF, target_snapshot=target, benchmark_snapshot=benchmark)
        self.assertEqual((entry["state"], entry["reason_codes"]), ("pending", ["target_snapshot_missing"]))

    def test_close_only_and_adjusted_leg_do_not_require_open_or_exclude_splits(self):
        scope = _synthetic_scope(close_only=True, adjustment_method="forward_adjusted")
        _, _, protocol, calendar = scope
        sessions = [*_SESSION_IDS, "sse_nov_13"]
        first = sessions[0]
        target = build_review_market_snapshot(_snapshot_spec(
            protocol, calendar, "target", sessions=sessions, issues={first: ("missing_open",)},
            prices={first: {"corporate_action_flag": "split"}},
        ))
        benchmark = build_review_market_snapshot(_snapshot_spec(protocol, calendar, "benchmark", sessions=sessions))
        result = classify_prediction_maturity(*scope, as_of=_AS_OF, target_snapshot=target, benchmark_snapshot=benchmark)
        self.assertEqual((result["state"], result["reason_codes"]), ("eligible", []))

    def test_rejects_future_and_preclose_misaligned_supplied_bars(self):
        scope = _synthetic_scope()
        _, _, protocol, calendar = scope
        base = _snapshot_spec(protocol, calendar, "target")
        for changes, bar_change in (
            ({"available_at": "2026-11-14T07:00:00Z"}, {}),
            ({}, {"available_at": "2026-11-11T06:59:59.999999Z"}),
            ({}, {"session_date": "2026-11-10"}),
            ({"calendar_snapshot_id": "different_calendar"}, {}),
            ({"adjustment_method": "forward_adjusted"}, {}),
            ({"is_synthetic": False}, {}),
        ):
            with self.subTest(changes=changes, bar_change=bar_change):
                spec = dict(base, **changes)
                spec["bars"] = [dict(base["bars"][0], **bar_change), base["bars"][1]]
                snapshot = build_review_market_snapshot(spec)
                with self.assertRaises(ContractError):
                    classify_prediction_maturity(*scope, as_of=_AS_OF, target_snapshot=snapshot)
        split_spec = _snapshot_spec(protocol, calendar, "target", sessions=[_SESSION_IDS[0]])
        split_spec["bars"][0]["available_at"] = "2026-11-11T06:59:59Z"
        with self.assertRaises(ContractError):
            classify_prediction_maturity(
                *scope, as_of="2026-11-12T06:59:59Z", target_snapshot=build_review_market_snapshot(split_spec),
            )

    def test_entry_validation_rejects_incoherent_pairs_and_types(self):
        eligible = classify_prediction_maturity(*_synthetic_scope(), as_of=_AS_OF)
        for changes in (
            {"state": "pending"}, {"start_session_id": None},
            {"required_session_ids": list(reversed(_SESSION_IDS))},
            {"horizon_sessions": True}, {"is_synthetic": 1}, {"committed_at": "２０２６-11-10T01:30:00Z"},
            {"superseded_by_prediction_id": eligible["prediction_id"]},
            {"state": "pending", "reason_codes": ["window_calendar_incomplete"]},
            {"state": "pending", "reason_codes": ["target_provider_delayed", "window_not_closed"]},
            {"state": "excluded", "reason_codes": ["benchmark_snapshot_missing", "target_suspended"]},
            {"state": "unavailable", "reason_codes": ["benchmark_permanently_missing"],
             "direction_basis": "absolute_return"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                validate_maturity_queue_entry(dict(eligible, **changes))


class MaturityQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.review = self.root / "review"
        self.ledger = self.review / "review-predictions.db"
        self.prediction, _, self.protocol, self.calendar = _synthetic_scope()
        self.record = self._commit(self.prediction, _SEAL)

    def _commit(self, prediction, committed):
        return commit_frozen_prediction(self.review, prediction, self.protocol, self.calendar, committed_at=committed)

    def test_queue_filters_future_direct_successors_and_unsealed_records(self):
        correction = dict(self.prediction, prediction_id="pred_v2",
                          supersedes_prediction_id=self.prediction["prediction_id"])
        self._commit(correction, "2026-11-12T00:00:00Z")
        pending_seal = dict(self.prediction, prediction_id="unsealed", prediction_family_id="unsealed_family")
        with self.assertRaisesRegex(ValueError, "prediction_clock_invalid"):
            commit_frozen_prediction(self.review, pending_seal, self.protocol, self.calendar, clock=lambda: "invalid")
        before = _file_snapshot(self.ledger)
        with patch("os.environ", _NoEnvironment()):
            early = build_maturity_queue(self.review, as_of="2026-11-11T23:59:59.999999Z")
            late = build_maturity_queue(self.review, as_of=_AS_OF)
        self.assertEqual(_file_snapshot(self.ledger), before)
        self.assertEqual(early["post_as_of_predictions_excluded_count"], 1)
        self.assertEqual(early["unsealed_predictions_excluded_count"], 1)
        self.assertIsNone(early["entries"][0]["superseded_by_prediction_id"])
        self.assertEqual(late["post_as_of_predictions_excluded_count"], 0)
        self.assertEqual(late["entries"][0]["superseded_by_prediction_id"], correction["prediction_id"])
        self.assertEqual(late["entries"][1]["prediction_id"], correction["prediction_id"])
        self.assertEqual(late["total_entries"], 2)

    def test_snapshot_scope_rejects_duplicate_future_and_bar_misalignment(self):
        spec = _snapshot_spec(self.protocol, self.calendar, "target")
        target = build_review_market_snapshot(spec)
        for snapshots in (
            [target, target], [target, _rehash(target, "manifest_sha256", market_snapshot_id="duplicate_scope")],
            [_rehash(target, "manifest_sha256", available_at="2026-11-14T00:00:00Z")],
            [_ListSubclass()], _ListSubclass([target]), [target] * 201,
        ):
            with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                build_maturity_queue(self.review, as_of=_AS_OF, snapshots=snapshots)
        premature = deepcopy(spec)
        premature["bars"][0]["available_at"] = "2026-11-11T06:59:59Z"
        with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
            build_maturity_queue(self.review, as_of=_AS_OF, snapshots=[build_review_market_snapshot(premature)])
        queue = build_maturity_queue(self.review, as_of=_AS_OF, snapshots=[])
        self.assertEqual(queue["entries"][0]["reason_codes"], ["benchmark_snapshot_missing", "target_snapshot_missing"])
        for changes in ({"market_data_checked": False}, {"pending_count": 2}, {"read_only": 1},
                        {"as_of": "2026-11-10T01:30:59Z"}, {"entries": _ListSubclass(queue["entries"])}):
            with self.assertRaises(ContractError):
                validate_maturity_queue(dict(queue, **changes))

    def test_invalid_storage_rejected_before_sqlite_connect(self):
        journal = self.ledger.with_name(self.ledger.name + "-wal")
        journal.touch()
        with patch("market_intel.review.maturity.sqlite3.connect") as connect:
            with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                build_maturity_queue(self.review, as_of=_AS_OF)
            connect.assert_not_called()
        journal.unlink()
        self.ledger.write_bytes(b"")
        with patch("market_intel.review.maturity.sqlite3.connect") as connect:
            with self.assertRaisesRegex(ValueError, "^maturity_queue_invalid$"):
                build_maturity_queue(self.review, as_of=_AS_OF)
            connect.assert_not_called()

    def _cli(self, args):
        output, errors = StringIO(), StringIO()
        with (patch("os.environ", _NoEnvironment()),
              patch("argparse.ArgumentParser", side_effect=AssertionError("argparse read")),
              patch("getopt.getopt", side_effect=AssertionError("getopt read")),
              redirect_stdout(output), redirect_stderr(errors)):
            code = cli.main(args)
        return code, output.getvalue(), errors.getvalue()

    def test_read_only_cli_success_help_and_error_paths(self):
        source = self.root / "input.json"
        spec = _snapshot_spec(self.protocol, self.calendar, "target")
        source.write_text(canonical_json(spec), encoding="utf-8")
        args = ["build-maturity-queue", "--review-dir", str(self.review), "--as-of", _AS_OF]
        before = (_file_snapshot(self.ledger), _file_snapshot(source))
        code, stdout, stderr = self._cli(["freeze-market-snapshot", "--input", str(source)])
        self.assertEqual((code, stderr), (0, ""))
        frozen = json.loads(stdout)
        validate_review_market_snapshot(frozen)
        inputs = self.root / "snapshots.json"
        inputs.write_text(canonical_json([frozen]), encoding="utf-8")
        code, stdout, stderr = self._cli([*args, "--snapshots", str(inputs)])
        self.assertEqual((code, stderr), (0, ""))
        queue = json.loads(stdout)
        self.assertTrue(queue["market_data_checked"])
        self.assertEqual(queue["entries"][0]["reason_codes"], ["benchmark_snapshot_missing"])
        for argv, reason in (
            ([*args, "--snapshots", str(self.review / "unused.json")], "maturity_queue_invalid"),
            (["freeze-market-snapshot", "--input", "CANARY_PATH"], "review_market_snapshot_invalid"),
        ):
            code, stdout, stderr = self._cli(argv)
            self.assertEqual((code, stdout), (1, ""))
            self.assertEqual(json.loads(stderr)["reason"], reason)
            self.assertNotIn("CANARY_PATH", stderr)
        for command in ("freeze-market-snapshot", "build-maturity-queue"):
            for option in ("-h", "--help"):
                code, stdout, stderr = self._cli([command, option])
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn(command, stdout)
        self.assertEqual((_file_snapshot(self.ledger), _file_snapshot(source)), before)

    def test_cli_json_guards_and_real_entrypoint(self):
        source = self.root / "input.json"
        command = ["freeze-market-snapshot", "--input", str(source)]
        invalid_json = (b'{"duplicate":1,"duplicate":2}', b'{"value":NaN}', b'{"value":Infinity}',
                        b'\xef\xbb\xbf{}', b" " * (1024 * 1024 + 1))
        for content in invalid_json:
            source.write_bytes(content)
            code, stdout, stderr = self._cli(command)
            self.assertEqual((code, stdout, json.loads(stderr)["reason"]), (1, "", "review_market_snapshot_invalid"))
        source.write_text(canonical_json(_snapshot_spec(self.protocol, self.calendar, "target")), encoding="utf-8")
        process = subprocess.run([sys.executable, "-X", "utf8", "-m", "market_intel", *command],
                                 capture_output=True, encoding="utf-8", check=False)
        self.assertEqual((process.returncode, process.stderr), (0, ""))
        validate_review_market_snapshot(json.loads(process.stdout))

        source.write_bytes(b" " * (2 * 1024 * 1024 + 1))
        code, stdout, stderr = self._cli([
            "build-maturity-queue", "--review-dir", str(self.review), "--as-of", _AS_OF, "--snapshots", str(source),
        ])
        self.assertEqual((code, stdout, json.loads(stderr)["reason"]), (1, "", "maturity_queue_invalid"))
