"""Developer regressions for the frozen REV-03 weekly summary and archive."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.review.calculate import RESULTS_LEDGER_FILENAME, evaluate_and_record_prediction
from market_intel.review.predictions import commit_frozen_prediction
from market_intel.review.summary import (
    publish_weekly_review,
    render_weekly_review_html,
    render_weekly_review_markdown,
    summarize_weekly_review,
    validate_weekly_review_manifest,
    validate_weekly_review_summary,
    validate_weekly_review_verification,
    verify_weekly_review_archive,
)

from .test_calculate import _snapshot
from .test_protocol import (
    _CLOSE_RULE,
    _DictSubclass,
    _ListSubclass,
    _NoEnvironment,
    _SEAL,
    _StrSubclass,
    _calendar,
    _file_snapshot,
    _prediction,
    _protocol,
    _rehash,
)


_WEEK = "2026-11-09"
_AS_OF = "2026-11-12T08:00:00Z"
_REPORT = "week_2026_11_09"
_FILES = {"manifest.json", "report.html", "report.md", "summary.json"}
_INVALID = "^weekly_review_invalid$"
_BAD_ARCHIVE = "^weekly_review_verification_invalid$"


def _scope(*, synthetic=True, horizon=1, **changes):
    protocol = _protocol(
        is_synthetic=synthetic, horizon_sessions=horizon, direction_basis="absolute_return",
        benchmark_instrument_id=None, **changes,
    )
    return protocol, _calendar(is_synthetic=synthetic)


def _commit(review_dir, scope, prediction_id, *, committed_at=_SEAL, event_id="event_shared", **overrides):
    protocol, calendar = scope
    prediction = _prediction(
        protocol, calendar, **({
            "prediction_id": prediction_id,
            "prediction_family_id": "family_" + prediction_id,
            "event_family_id": event_id,
        } | overrides),
    )
    commit_frozen_prediction(review_dir, prediction, protocol, calendar, committed_at=committed_at)
    return prediction


def _evaluate(review_dir, scope, prediction_id, *, close="110", ordinal=1, calculated_at=_AS_OF,
              opening="100", issues=(), **overrides):
    protocol, calendar = scope
    days = tuple(range(11, 11 + protocol["horizon_sessions"]))
    prices = [(opening, close)] + [(close, close)] * (len(days) - 1)
    target = _snapshot(protocol, calendar, "target", prices, days=days,
                       issues=issues, id_suffix=f"{prediction_id}_{ordinal}")
    options = {
        "as_of": _AS_OF,
        "review_result_id": f"result_{prediction_id}_{ordinal}",
        "target_snapshot": target,
        "calculated_at": calculated_at,
    }
    if ordinal > 1:
        options.update(evaluation_kind="revision_recalculation",
                       supersedes_review_result_id=f"result_{prediction_id}_{ordinal - 1}")
    return evaluate_and_record_prediction(review_dir, prediction_id, **(options | overrides))["review_result"]


def _seed_demo(review_dir):
    """Create deterministic synthetic ledgers for the checked-in archive example."""
    one = _scope()
    two = _scope(horizon=2, protocol_id="synthetic_daily_2")
    _commit(review_dir, one, "demo_positive", judgment_confidence="high")
    _commit(review_dir, one, "demo_pending", judgment_confidence="low")
    _commit(review_dir, two, "demo_neutral", direction="neutral")
    _evaluate(review_dir, one, "demo_positive")
    _evaluate(review_dir, two, "demo_neutral", close="103")


class WeeklySummaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.review = self.root / "review"

    def summarize(self, **overrides):
        return summarize_weekly_review(self.review, **({"week_monday": _WEEK, "as_of": _AS_OF} | overrides))

    def test_r07_five_instruments_two_windows_count_one_event_in_the_union(self):
        cases = [(target, horizon) for target in range(5) for horizon in (1, 2)]
        for target, horizon in cases:
            scope = _scope(horizon=horizon, target_instrument_id=f"synthetic_{target}",
                           protocol_id=f"synthetic_horizon_{horizon}")
            identity = f"p_{target}_{horizon}"
            _commit(self.review, scope, identity)
            _evaluate(self.review, scope, identity)
        report = self.summarize()
        validate_weekly_review_summary(report)
        self.assertEqual(report["total_predictions"], 10)
        self.assertEqual(report["complete_predictions"], 10)
        self.assertEqual(report["independent_event_families"], 1)
        self.assertEqual(report["independent_event_family_ids"], ["event_shared"])
        # Each protocol hash binds its target as well as its horizon.
        self.assertEqual(len(report["buckets"]), 10)
        self.assertTrue(all(bucket["independent_event_families"] == 1 for bucket in report["buckets"]))
        self.assertEqual({row["prediction_id"] for row in report["trace_records"]},
                         {f"p_{target}_{horizon}" for target, horizon in cases})
        self.assertNotIn("car_distribution", report)
        self.assertNotIn("directional_hit_rate_bps", report)

    def test_exact_car_r7_half_even_bps_and_confidence_counts(self):
        scope = _scope(positive_threshold_bps=0, negative_threshold_bps=0)
        for name, close, direction, confidence in (
            ("zero", "100", "positive", "low"),
            ("one", "100.000001", "positive", "medium"),
            ("four", "100.000004", "negative", "high"),
            ("pending_neutral", None, "neutral", "high"),
            ("pending_uncertain", None, "uncertain", "medium"),
        ):
            _commit(self.review, scope, name, direction=direction, judgment_confidence=confidence,
                    abstention_reason="insufficient evidence" if direction == "uncertain" else None)
            if close is not None:
                _evaluate(self.review, scope, name, close=close)
        report = self.summarize()
        bucket, = report["buckets"]
        self.assertEqual(bucket["car_distribution"], {
            "sample_count": 3, "min_car": "0.00000000", "p25_car": "0.00000000",
            "median_car": "0.00000001", "p75_car": "0.00000002",
            "max_car": "0.00000004", "mean_car": "0.00000002",
        })
        self.assertEqual(bucket["completion_rate_bps"], 6000)
        self.assertEqual(bucket["matured_completion_rate_bps"], 6000)
        self.assertEqual(bucket["abstention_rate_bps"], 2000)
        self.assertEqual(bucket["directional_complete_predictions"], 3)
        self.assertEqual(bucket["directional_hit_count"], 1)
        self.assertEqual(bucket["directional_miss_count"], 2)
        self.assertEqual(bucket["directional_hit_rate_bps"], 3333)
        self.assertEqual(bucket["confidence_counts"], {"low": 1, "medium": 2, "high": 2})
        self.assertEqual(report["matured_pending_predictions"], 2)

    def test_protocol_hash_isolates_currency_returns_adjustment_formula_and_synthetic_flag(self):
        scopes = [
            _scope(),
            _scope(currency="USD"),
            _scope(price_return_type="total_return"),
            _scope(adjustment_method="forward_adjusted", corporate_action_policy="use_adjusted_series"),
            _scope(synthetic=False),
            _scope(protocol_id="close_only", start_rule=_CLOSE_RULE, scoring_formula_version="ar-car-close-close/0.1"),
        ]
        for index, scope in enumerate(scopes):
            identity = f"isolated_{index}"
            _commit(self.review, scope, identity)
            if index != 5:
                _evaluate(self.review, scope, identity, close=str(101 + index))
        report = self.summarize()
        buckets = {row["evaluation_protocol_sha256"]: row for row in report["buckets"]}
        self.assertEqual(set(buckets), {protocol["protocol_sha256"] for protocol, _ in scopes})
        expected = ["0.01000000", "0.02000000", "0.03000000", "0.04000000", "0.05000000", None]
        for (protocol, _), mean in zip(scopes, expected, strict=True):
            bucket = buckets[protocol["protocol_sha256"]]
            fields = ("currency", "price_return_type", "adjustment_method", "is_synthetic", "start_rule")
            self.assertEqual({field: bucket[field] for field in fields}, {field: protocol[field] for field in fields})
            self.assertEqual(bucket["car_distribution"]["mean_car"], mean)
        self.assertEqual((report["synthetic_predictions_count"], report["real_predictions_count"]), (5, 1))

    def test_revision_policy_is_cut_off_using_calculated_at_and_includes_equality(self):
        scope = _scope()
        _commit(self.review, scope, "revision")
        first = _evaluate(self.review, scope, "revision", calculated_at="2026-11-12T08:01:00Z")
        revised = _evaluate(self.review, scope, "revision", ordinal=2, close="95",
                            calculated_at="2026-11-12T08:02:00Z")
        for later, policy, selected in (
            (_AS_OF, "latest_as_of", None),
            ("2026-11-12T08:01:00Z", "latest_as_of", first),
            ("2026-11-12T08:01:59.999999Z", "latest_as_of", first),
            ("2026-11-12T08:02:00Z", "latest_as_of", revised),
            ("2026-11-12T08:02:00Z", "first_evaluation_only", first),
        ):
            with self.subTest(later=later, policy=policy):
                report = self.summarize(as_of=later, revision_policy=policy)
                trace, = report["trace_records"]
                self.assertTrue(trace["matured"])
                if selected is None:
                    self.assertEqual(trace["pending_reason"], "awaiting_evaluation")
                    self.assertIsNone(trace["first_evaluation_id"])
                    self.assertIsNone(trace["review_result_id"])
                else:
                    self.assertEqual(trace["first_evaluation_id"], first["review_result_id"])
                    fields = ("car", "evaluation_kind", "review_result_id", "input_manifest_sha256", "direction_hit")
                    self.assertEqual({field: trace[field] for field in fields}, {field: selected[field] for field in fields})
                self.assertEqual(report["revision_recalculations_applied_count"], int(selected is revised))


    def test_future_correction_unsealed_row_and_cross_week_successor(self):
        scope = _scope()
        original = _commit(self.review, scope, "original")
        correction = "2026-11-16T01:00:00Z"
        _commit(self.review, scope, "corrected", committed_at=correction,
                prediction_family_id=original["prediction_family_id"], supersedes_prediction_id="original")
        protocol, calendar = scope
        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
            commit_frozen_prediction(
                self.review, _prediction(protocol, calendar, prediction_id="unsealed",
                                         prediction_family_id="family_unsealed"),
                protocol, calendar, clock=lambda: "invalid",
            )
        before = _file_snapshot(self.review / "review-predictions.db")
        with patch.object(os, "environ", _NoEnvironment()):
            before_correction = self.summarize(as_of="2026-11-16T00:59:59.999999Z")
            at_correction = self.summarize(as_of=correction)
        self.assertEqual(_file_snapshot(self.review / "review-predictions.db"), before)
        self.assertEqual([row["prediction_id"] for row in before_correction["trace_records"]], ["original"])
        self.assertEqual(before_correction["superseded_prediction_ids"], [])
        self.assertEqual(before_correction["post_as_of_predictions_excluded_count"], 1)
        self.assertEqual(at_correction["superseded_prediction_ids"], ["original"])
        self.assertEqual(at_correction["superseded_predictions_excluded_count"], 1)
        self.assertEqual(at_correction["post_as_of_predictions_excluded_count"], 0)
        for report in (before_correction, at_correction):
            self.assertEqual(report["unsealed_predictions_excluded_count"], 1)
            self.assertNotIn('"corrected"', canonical_json(report))
        self.assertEqual(at_correction["total_predictions"], 0)

    def test_calendar_pending_absent_result_ledger_and_zero_denominators(self):
        scope = _scope()
        _commit(self.review, scope, "pending")
        missing_window = _scope(horizon=3, protocol_id="short_calendar")
        _commit(self.review, missing_window, "calendar_gap")
        missing_exit = _scope(horizon=2, protocol_id="close_gap", start_rule=_CLOSE_RULE,
                              scoring_formula_version="ar-car-close-close/0.1")
        _commit(self.review, missing_exit, "exit_gap")
        database = self.review / RESULTS_LEDGER_FILENAME
        self.assertFalse(database.exists())
        for cutoff, normal_reason, matured_count in (
            ("2026-11-11T06:59:59.999999Z", "window_not_closed", 0),
            ("2026-11-11T07:00:00Z", "awaiting_evaluation", 1),
        ):
            report = self.summarize(as_of=cutoff)
            indexed = {row["prediction_id"]: row for row in report["trace_records"]}
            self.assertEqual(report["pending_predictions"], 3)
            self.assertEqual(report["matured_pending_predictions"], matured_count)
            self.assertIs(report["results_ledger_present"], False)
            self.assertEqual(indexed["calendar_gap"]["pending_reason"], "window_calendar_incomplete")
            self.assertEqual(indexed["exit_gap"]["pending_reason"], "close_exit_calendar_incomplete")
            self.assertEqual(indexed["pending"]["pending_reason"], normal_reason)
            for bucket in report["buckets"]:
                self.assertIsNone(bucket["directional_hit_rate_bps"])
                rate = 0 if bucket["matured_predictions"] else None
                self.assertEqual(bucket["matured_completion_rate_bps"], rate)
                distribution = bucket["car_distribution"]
                self.assertEqual(distribution["sample_count"], 0)
                self.assertTrue(all(value is None for key, value in distribution.items() if key != "sample_count"))
        self.assertFalse(database.exists())

    def test_missing_and_excluded_rows_are_not_scored(self):
        scope = _scope()
        _commit(self.review, scope, "missing")
        _commit(self.review, scope, "suspended")
        _evaluate(self.review, scope, "missing", opening=None)
        _evaluate(self.review, scope, "suspended", close=None, issues=(("sse_nov_11", "suspended"),))
        report = self.summarize()
        bucket, = report["buckets"]
        self.assertEqual((report["matured_predictions"], report["complete_predictions"]), (2, 0))
        self.assertEqual((report["unavailable_predictions"], report["excluded_predictions"]), (1, 1))
        self.assertEqual(bucket["directional_complete_predictions"], 0)
        self.assertIsNone(bucket["directional_hit_rate_bps"])
        for trace, reason in zip(report["trace_records"], ("target_missing_open", "target_suspended"), strict=True):
            self.assertTrue(trace["matured"])
            self.assertEqual(trace["reason_codes"], [reason])
            self.assertIsNone(trace["direction_hit"])
            self.assertIsNone(trace["car"])

    def test_commits_are_selected_by_local_calendar_week(self):
        scope = _scope(created_at="2026-11-08T00:00:00Z")
        for identity, stamp in (
            ("before", "2026-11-08T15:59:59.999999Z"),
            ("monday", "2026-11-08T16:00:00Z"),
            ("sunday", "2026-11-15T15:59:59.999999Z"),
            ("after", "2026-11-15T16:00:00Z"),
        ):
            _commit(self.review, scope, identity, committed_at=stamp,
                    created_at="2026-11-08T12:00:00Z", evidence_cutoff="2026-11-08T12:00:00Z")
        cutoff = "2026-11-16T00:00:00Z"
        shanghai = self.summarize(as_of=cutoff)
        self.assertEqual(shanghai["week_sunday"], "2026-11-15")
        self.assertEqual(
            [(row["prediction_id"], row["committed_local_date"]) for row in shanghai["trace_records"]],
            [("monday", "2026-11-09"), ("sunday", "2026-11-15")],
        )
        utc = self.summarize(as_of=cutoff, display_timezone="UTC")
        self.assertEqual([row["prediction_id"] for row in utc["trace_records"]], ["sunday", "after"])
        for options in (
            {"week_monday": "2026-11-10"}, {"week_monday": "２０２６-11-09"},
            {"display_timezone": "../UTC"}, {"as_of": "2026-11-12T08:00:00+00:00"},
            {"revision_policy": "CANARY_POLICY"},
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, _INVALID):
                self.summarize(**options)

    def test_summary_validation_recomputes_bucket_totals_rates_distribution_and_trace_links(self):
        _seed_demo(self.review)
        original = self.summarize()
        original_copy = deepcopy(original)
        with patch.object(os, "environ", _NoEnvironment()):
            validate_weekly_review_summary(original)
        self.assertEqual(original, original_copy)

        def invalid_aggregate(candidate):
            validate_weekly_review_summary(_rehash(candidate, "summary_sha256"))

        buckets = original["buckets"]
        first = buckets[0]
        trace = original["trace_records"]
        changes = (
            {"network_called": 0},
            {"total_predictions": True},
            {"synthetic_predictions_count": original["synthetic_predictions_count"] - 1},
            {"results_ledger_present": False},
            {"independent_event_families": 2},
            {"independent_event_family_ids": ["different_event"]},
            {"superseded_predictions_excluded_count": 1, "superseded_prediction_ids": [trace[0]["prediction_id"]]},
            {"trace_records": trace[::-1]},
            {"trace_records": _ListSubclass(trace)},
            {"trace_records": [{**trace[0], "committed_local_date": "2026-11-11"}, *trace[1:]]},
            {"trace_records": [{**trace[0], "evaluation_protocol_sha256": "1" * 64}, *trace[1:]]},
            {"trace_records": [trace[0], {**trace[1], "target_instrument_id": "other_target"}, trace[2]]},
            {"trace_records": [*trace[:2], {**trace[2], "review_result_id": trace[0]["review_result_id"],
                                          "first_evaluation_id": trace[0]["first_evaluation_id"]}]},
            {"trace_records": [{**trace[0], "effective_state": "evaluated", "pending_reason": "awaiting_evaluation"},
                               *trace[1:]]},
            {"buckets": buckets[::-1]},
            {"buckets": [{**first, "completion_rate_bps": False}, *buckets[1:]]},
            {"buckets": [{**first, "car_distribution": {**first["car_distribution"], "mean_car": "1.50000000"}},
                         *buckets[1:]]},
            {"buckets": [{**first, "prediction_ids": ["not_a_prediction"]}, *buckets[1:]]},
            {"buckets": [{**first, "directional_miss_count": first["directional_miss_count"] + 1}, *buckets[1:]]},
            {"disclosures": {**original["disclosures"], "confidence_is_calibrated_probability": True}},
            {"disclosures": {**original["disclosures"], "non_claims": []}},
            {"disclosures": {**original["disclosures"], "non_claims": ["unsafe\u0000text"]}},
        )
        for index, fields in enumerate(changes):
            with self.subTest(index=index), self.assertRaises(ValueError):
                invalid_aggregate(original | fields)
        for candidate in (
            _DictSubclass(original), {**original, "extra": "value"}, {**original, "summary_sha256": "a" * 64},
            {_StrSubclass(key) if key == "week_monday" else key: value for key, value in original.items()},
        ):
            with self.assertRaises(ValueError):
                validate_weekly_review_summary(candidate)

    def test_wal_headers_and_orphan_results_sidecars_are_rejected_before_connect(self):
        scope = _scope()
        _commit(self.review, scope, "test_wal")
        orphan = self.review / (RESULTS_LEDGER_FILENAME + "-journal")
        orphan.touch()
        with patch("sqlite3.connect") as connect, self.assertRaisesRegex(ValueError, _INVALID):
            self.summarize()
        connect.assert_not_called()
        orphan.unlink()
        prediction_db = self.review / "review-predictions.db"
        prediction_data = prediction_db.read_bytes()
        prediction_db.write_bytes(prediction_data[:18] + b"\x02\x02" + prediction_data[20:])
        with patch("sqlite3.connect") as connect, self.assertRaisesRegex(ValueError, _INVALID):
            self.summarize()
        connect.assert_not_called()
        prediction_db.write_bytes(prediction_data)
        _evaluate(self.review, scope, "test_wal")
        result_db = self.review / RESULTS_LEDGER_FILENAME
        result_data = result_db.read_bytes()
        result_db.write_bytes(result_data[:18] + b"\x02\x02" + result_data[20:])
        with patch("sqlite3.connect") as connect, self.assertRaisesRegex(ValueError, _INVALID):
            self.summarize()
        connect.assert_not_called()
        with self.assertRaisesRegex(ValueError, _INVALID):
            summarize_weekly_review(r"\\server\share", week_monday=_WEEK, as_of=_AS_OF)




class WeeklyArchiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.review = self.root / "review"
        self.archive = self.root / "archive"
        self.report_dir = self.archive / _REPORT
        _seed_demo(self.review)

    def publish(self, **overrides):
        options = {"week_monday": _WEEK, "as_of": _AS_OF, "generated_at": _AS_OF}
        return publish_weekly_review(self.review, self.archive, _REPORT, **(options | overrides))

    def verify(self, **overrides):
        return verify_weekly_review_archive(self.archive, _REPORT, **overrides)

    def snapshot(self):
        paths = [self.report_dir / name for name in sorted(_FILES)]
        paths.extend(self.review / name for name in ("review-predictions.db", RESULTS_LEDGER_FILENAME))
        return {path: _file_snapshot(path) for path in paths}

    def test_rendering_discloses_limits_escapes_markup_and_redacts_credentials(self):
        report = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
        disclosures = report["disclosures"]
        self.assertIs(disclosures["descriptive_only"], True)
        for field in ("proves_causality", "proves_research_validity", "confidence_is_calibrated_probability"):
            self.assertIs(disclosures[field], False)
        hostile = '<script>alert("x")</script> [click](javascript:alert(1)) api_key=CANARY_REDACT_ME | **'
        report = _rehash(
            report, "summary_sha256",
            disclosures={**disclosures, "non_claims": [*disclosures["non_claims"], hostile]},
        )
        original = deepcopy(report)
        with patch.object(os, "environ", _NoEnvironment()):
            html = render_weekly_review_html(report)
            markdown = render_weekly_review_markdown(report)
        self.assertEqual(report, original)
        for output in (html, markdown):
            for unsafe in ("<script>", "CANARY_REDACT_ME", "\r"):
                self.assertNotIn(unsafe, output)
            for field in ("demo_positive", "demo_pending", "demo_neutral", "event_shared", "result_demo_positive_1"):
                self.assertIn(field, output.replace("\\", ""))
            self.assertTrue(output.endswith("\n"))
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn('href="javascript:', html)
        self.assertNotIn("[click](javascript:", markdown)
        self.assertEqual(html, render_weekly_review_html(report))
        self.assertEqual(markdown, render_weekly_review_markdown(report))

    def test_publishes_exact_artifacts_and_verifies_readonly_parity_and_ledger_replay(self):
        before = {name: _file_snapshot(self.review / name) for name in
                  ("review-predictions.db", RESULTS_LEDGER_FILENAME)}
        with patch.object(os, "environ", _NoEnvironment()):
            manifest = self.publish()
            verification = self.verify(review_dir=self.review)
        self.assertEqual(set(os.listdir(self.archive)), {_REPORT})
        self.assertEqual({file.name for file in self.report_dir.iterdir()}, _FILES)
        validate_weekly_review_manifest(manifest)
        validate_weekly_review_verification(verification)
        self.assertIs(verification["ledger_recomputed"], True)
        self.assertIs(verification["rerender_parity_verified"], True)
        self.assertIs(self.verify()["ledger_recomputed"], False)
        self.assertEqual(verification["summary_sha256"], manifest["summary_sha256"])
        self.assertEqual(verification["manifest_sha256"], manifest["manifest_sha256"])
        self.assertEqual(verification["total_predictions"], 3)
        self.assertEqual(verification["independent_event_families"], 1)
        self.assertIs(manifest["has_synthetic"], True)
        self.assertIs(manifest["has_real"], False)
        self.assertEqual(before, {name: _file_snapshot(self.review / name) for name in before})
        for artifact in manifest["artifacts"].values():
            data = (self.report_dir / artifact["filename"]).read_bytes()
            self.assertEqual(artifact["sha256"], sha256(data).hexdigest())
            self.assertEqual(artifact["size_bytes"], len(data))
            self.assertNotIn(b"\r", data)

        snapshot = self.snapshot()
        with self.assertRaisesRegex(ValueError, "^weekly_review_report_exists$"):
            self.publish()
        self.assertEqual(self.snapshot(), snapshot)

    def test_archive_validator_shapes_booleans_hashes_and_bidirectional_counts(self):
        manifest = self.publish()
        verification = self.verify()
        for changes in (
            {"generated_at": "2026-11-12T07:59:59.999999Z"},
            {"report_id": "COM1"},
            {"has_synthetic": False, "has_real": False},
            {"has_real": 0},
            {"independent_event_families": 0},
            {"total_predictions": True},
            {"assets": []},
            {"artifacts": {**manifest["artifacts"], "report_md": {
                **manifest["artifacts"]["report_md"], "filename": "../report.md",
            }}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_weekly_review_manifest(_rehash(manifest, "manifest_sha256", **changes))
        for changes in (
            {"read_only": 1}, {"network_called": True}, {"ledger_recomputed": 0},
            {"rerender_parity_verified": False}, {"status": "invalid"}, {"manifest_sha256": "A" * 64},
            {"independent_event_families": 4}, {"total_predictions": 0},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_weekly_review_verification(verification | changes)

    def test_prewrite_argument_failures_create_no_archive(self):
        for changes, reason in (
            ({"generated_at": "secret_timestamp"}, "weekly_review_clock_invalid"),
            ({"generated_at": "2026-11-12T07:59:59.999999Z"}, "weekly_review_clock_regressed"),
            ({"week_monday": "2026-11-10"}, "weekly_review_publish_invalid"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                self.publish(**changes)
            self.assertFalse(self.archive.exists())
        for archive, report_id in ((self.archive, "NUL"), (self.review / "child", _REPORT),
                                   (self.root, _REPORT), (r"\\some\share", _REPORT)):
            with self.subTest(archive=archive, report_id=report_id), self.assertRaisesRegex(
                ValueError, "^weekly_review_publish_invalid$",
            ):
                publish_weekly_review(self.review, archive, report_id, week_monday=_WEEK,
                                      as_of=_AS_OF, generated_at=_AS_OF)
        self.assertFalse(self.archive.exists())
        self.assertFalse((self.review / "child").exists())

    def test_staging_extra_file_aborts_publish_and_removes_partial_archive(self):
        fsync = os.fsync

        def add_unexpected_artifact(fd):
            fsync(fd)
            staging = next(self.archive.glob(".staging-*"))
            (staging / "unlisted.txt").write_text("unexpected", encoding="utf-8")

        with patch("market_intel.review.summary.os.fsync", side_effect=add_unexpected_artifact):
            with self.assertRaisesRegex(ValueError, "^weekly_review_publish_invalid$"):
                self.publish()
        self.assertFalse(self.report_dir.exists())
        self.assertEqual(list(self.archive.iterdir()), [])

    def test_tampering_is_rejected_even_with_updated_artifact_and_manifest_hashes(self):
        manifest = self.publish()
        artifact = self.report_dir / "report.md"
        artifact.write_bytes(artifact.read_bytes() + b"\nInjected content.\n")
        content = artifact.read_bytes()
        artifact_entry = {**manifest["artifacts"]["report_md"], "sha256": sha256(content).hexdigest(),
                          "size_bytes": len(content)}
        updated = _rehash(manifest, "manifest_sha256",
                          artifacts={**manifest["artifacts"], "report_md": artifact_entry})
        (self.report_dir / "manifest.json").write_bytes(canonical_json(updated).encode("utf-8"))
        with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
            self.verify()

    def test_archive_preflight_rejects_extras_bad_json_and_oversized_files(self):
        self.publish()
        extra_file = self.report_dir / "extra.txt"
        extra_file.touch()
        with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
            self.verify()
        extra_file.unlink()
        extra_dir = self.report_dir / "extra"
        extra_dir.mkdir()
        with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
            self.verify()
        extra_dir.rmdir()
        for data in (b'\xef\xbb\xbf{}', b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b" " * (8 * 1024 * 1024 + 1)):
            (self.report_dir / "manifest.json").write_bytes(data)
            with self.subTest(prefix=data[:20]), self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
                self.verify()
        with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
            verify_weekly_review_archive(r"\\some\share", _REPORT)
        with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
            self.verify(review_dir=self.report_dir)

    def test_verifier_refuses_real_and_dangling_ntfs_junctions(self):
        self.publish()
        if os.name != "nt":
            return
        for label, target in (("live", self.archive), ("dangling", self.root / "absent")):
            with self.subTest(label=label):
                junction = self.root / ("junction_" + label)
                process = subprocess.run(
                    ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(target)],
                    capture_output=True, check=False,
                )
                self.assertEqual(process.returncode, 0, process.stderr)
                try:
                    with self.assertRaisesRegex(ValueError, _BAD_ARCHIVE):
                        verify_weekly_review_archive(junction, _REPORT)
                finally:
                    junction.rmdir()

    def run_cli(self, argv):
        stdout, stderr = StringIO(), StringIO()
        with (patch.object(os, "environ", _NoEnvironment()),
              patch("argparse.ArgumentParser", side_effect=AssertionError("argparse read")),
              patch("getopt.getopt", side_effect=AssertionError("getopt read")),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            exit_code = cli.main(argv)
        return exit_code, stdout.getvalue(), stderr.getvalue()

    def test_cli_early_commands_cover_all_success_help_and_safe_errors(self):
        scope = ["--review-dir", str(self.review), "--week-monday", _WEEK, "--as-of", _AS_OF]
        destination = ["--archive-dir", str(self.archive), "--report-id", _REPORT]
        summarize = ["summarize-weekly-review", *scope]
        for output_format in ("json", "markdown", "html"):
            exit_code, output, error = self.run_cli([*summarize, "--format", output_format])
            self.assertEqual((exit_code, error), (0, ""))
            if output_format == "json":
                validate_weekly_review_summary(json.loads(output))
            else:
                self.assertIn("event_shared", output.replace("\\", ""))
        publish = ["publish-weekly-review", *scope, *destination, "--generated-at", _AS_OF]
        exit_code, output, error = self.run_cli(publish)
        self.assertEqual((exit_code, error), (0, ""))
        validate_weekly_review_manifest(json.loads(output))
        verify = ["verify-weekly-review", *destination, "--review-dir", str(self.review)]
        exit_code, output, error = self.run_cli(verify)
        self.assertEqual((exit_code, error), (0, ""))
        validate_weekly_review_verification(json.loads(output))
        for argv, reason in (
            ([*summarize, "--format", "CANARY_FORMAT"], "weekly_review_invalid"),
            ([*summarize, "--as-of", _AS_OF], "weekly_review_invalid"),
            ([*summarize, "--as-of", "--help"], "weekly_review_invalid"),
            (publish, "weekly_review_publish_invalid"),
            ([*verify, "--CANARY_FLAG", "x"], "weekly_review_verification_invalid"),
        ):
            with self.subTest(argv=argv):
                exit_code, output, error = self.run_cli(argv)
                self.assertEqual((exit_code, output), (1, ""))
                self.assertEqual(json.loads(error)["reason"], reason)
                self.assertNotIn("CANARY", error)
                self.assertNotIn(str(self.root), error)
        for command in ("summarize-weekly-review", "publish-weekly-review", "verify-weekly-review"):
            for flag in ("--help", "-h"):
                exit_code, output, error = self.run_cli([command, flag])
                self.assertEqual((exit_code, error), (0, ""))
                self.assertIn(command, output)
        process = subprocess.run([sys.executable, "-X", "utf8", "-m", "market_intel", *verify],
                                 capture_output=True, encoding="utf-8", check=False)
        self.assertEqual((process.returncode, process.stderr), (0, ""))
        self.assertIs(json.loads(process.stdout)["ledger_recomputed"], True)

    def test_checked_in_demo_is_all_synthetic_and_replays_the_fixture(self):
        sample = Path(__file__).resolve().parents[2] / "docs" / "review-samples"
        name = "synthetic-weekly-review-demo"
        verified = verify_weekly_review_archive(sample, name, review_dir=self.review)
        self.assertIs(verified["ledger_recomputed"], True)
        manifest = json.loads((sample / name / "manifest.json").read_bytes())
        summary = json.loads((sample / name / "summary.json").read_bytes())
        self.assertIs(manifest["has_synthetic"], True)
        self.assertIs(manifest["has_real"], False)
        self.assertGreater(summary["synthetic_predictions_count"], 0)
        for row in [*summary["trace_records"], *summary["buckets"]]:
            self.assertIs(row["is_synthetic"], True)

