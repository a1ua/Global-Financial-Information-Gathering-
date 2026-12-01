"""Independent adversarial QA suite for Batch56 (B56-REV03-WEEKLY-SUMMARY)."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from fractions import Fraction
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
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.review import summary as summary_mod
from market_intel.review.calculate import RESULTS_LEDGER_FILENAME, evaluate_and_record_prediction
from market_intel.review.maturity import build_review_market_snapshot
from market_intel.review.predictions import LEDGER_FILENAME, commit_frozen_prediction
from market_intel.review.protocol import (
    EVALUATION_PROTOCOL_SCHEMA,
    FROZEN_PREDICTION_SCHEMA,
    PREDICTION_FREEZE_RULES_VERSION,
    SESSION_CALENDAR_SCHEMA,
    build_evaluation_protocol,
    build_session_calendar,
)
from market_intel.review.summary import (
    EFFECTIVE_STATES,
    PENDING_SUMMARY_REASONS,
    REVISION_POLICIES,
    WEEKLY_RENDERER_VERSION,
    WEEKLY_REVIEW_MANIFEST_SCHEMA,
    WEEKLY_REVIEW_SUMMARY_SCHEMA,
    WEEKLY_REVIEW_VERIFICATION_SCHEMA,
    WEEKLY_SUMMARY_VERSION,
    publish_weekly_review,
    render_weekly_review_html,
    render_weekly_review_markdown,
    summarize_weekly_review,
    validate_weekly_review_manifest,
    validate_weekly_review_summary,
    validate_weekly_review_verification,
    verify_weekly_review_archive,
)


_OPEN_RULE = "next_session_open_strictly_after_committed_at"
_CLOSE_RULE = "next_session_close_strictly_after_committed_at"
_OPEN_FORMULA = "ar-car-open-close/0.1"
_CLOSE_FORMULA = "ar-car-close-close/0.1"
_CANARY = "CANARY_SECRET_B56_9917zz"
_WEEK = "2026-11-09"
_AS_OF = "2026-11-13T08:00:00Z"
_SEAL = "2026-11-10T01:31:00Z"
_CREATED = "2026-11-10T01:29:00Z"
_REPO_ROOT = Path(__file__).resolve().parents[1]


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
        raise RuntimeError(f"mklink /J failed: {proc.stderr or proc.stdout}")


def _rehash(payload, digest_field, **updates):
    updated = {**payload, **updates}
    body = {k: v for k, v in updated.items() if k != digest_field}
    updated[digest_field] = payload_sha256(body)
    return updated


def _make_protocol(**overrides):
    spec = {
        "schema_version": EVALUATION_PROTOCOL_SCHEMA,
        "protocol_id": "qa_proto_1",
        "protocol_version": "v1",
        "is_synthetic": True,
        "created_at": "2026-11-01T00:00:00Z",
        "start_rule": _OPEN_RULE,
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
        "scoring_formula_version": _OPEN_FORMULA,
    }
    spec.update(overrides)
    return build_evaluation_protocol(spec)


def _make_calendar(*, is_synthetic=True, days=(10, 11, 12, 13, 16), month=11,
                   calendar_id="qa_cal_1", exchange="SSE", tz="Asia/Shanghai",
                   open_utc="01:30:00Z", close_utc="07:00:00Z"):
    sessions = []
    for day in days:
        ds = f"2026-{month:02d}-{day:02d}"
        sessions.append({
            "session_id": f"sess_{month:02d}_{day:02d}",
            "session_date": ds,
            "opens_at": f"{ds}T{open_utc}",
            "closes_at": f"{ds}T{close_utc}",
        })
    return build_session_calendar({
        "schema_version": SESSION_CALENDAR_SCHEMA,
        "calendar_snapshot_id": calendar_id,
        "exchange": exchange,
        "timezone": tz,
        "is_synthetic": is_synthetic,
        "sessions": sessions,
    })


def _make_prediction(protocol, calendar, prediction_id, **overrides):
    pred = {
        "schema_version": FROZEN_PREDICTION_SCHEMA,
        "prediction_id": prediction_id,
        "prediction_family_id": f"fam_{prediction_id}",
        "event_family_id": "ev_shared",
        "event_version_ids": ["ev_v1"],
        "evidence_ids": ["evi_1"],
        "cluster_version_id": None,
        "model_call_id": None,
        "created_at": _CREATED,
        "evidence_cutoff": _CREATED,
        "target_instrument_id": protocol["target_instrument_id"],
        "benchmark_instrument_id": protocol["benchmark_instrument_id"],
        "direction": "positive",
        "direction_basis": protocol["direction_basis"],
        "judgment_confidence": "medium",
        "reasoning": "Offline adversarial QA synthetic test prediction.",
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
    return pred


def _make_snapshot(protocol, calendar, leg, prices, *, days=(11,), month=11,
                   issues=(), suffix="1", available_at="2026-11-13T07:30:00Z"):
    instrument = protocol["target_instrument_id"] if leg == "target" else protocol["benchmark_instrument_id"]
    requested = [f"sess_{month:02d}_{d:02d}" for d in days]
    bars = []
    issue_list = list(issues)
    for d, (open_p, close_p) in zip(days, prices, strict=True):
        sid = f"sess_{month:02d}_{d:02d}"
        ds = f"2026-{month:02d}-{d:02d}"
        if close_p is None:
            continue
        if open_p is None:
            issue_list.append((sid, "missing_open"))
            low_p = high_p = close_p
        else:
            f_open, f_close = Fraction(open_p), Fraction(close_p)
            low_p = open_p if f_open <= f_close else close_p
            high_p = close_p if f_close >= f_open else open_p
        bars.append({
            "bar_version_id": f"bar_{leg}_{suffix}_{d}",
            "session_id": sid,
            "session_date": ds,
            "available_at": f"{ds}T07:05:00Z",
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "corporate_action_flag": "none",
        })
    order = {sid: i for i, sid in enumerate(requested)}
    sorted_issues = [
        {"session_id": sid, "issue_code": code}
        for sid, code in sorted(set(issue_list), key=lambda pair: (order[pair[0]], pair[1]))
    ]
    return build_review_market_snapshot({
        "schema_version": "review-market-snapshot/0.1",
        "market_snapshot_id": f"snap_{leg}_{suffix}",
        "instrument_id": instrument,
        "is_synthetic": protocol["is_synthetic"],
        "available_at": available_at,
        "provider_id": "qa_offline_provider",
        "instrument_master_version": "im_v1",
        "calendar_snapshot_id": calendar["calendar_snapshot_id"],
        "calendar_snapshot_sha256": calendar["calendar_snapshot_sha256"],
        "currency": protocol["currency"],
        "price_return_type": protocol["price_return_type"],
        "adjustment_method": protocol["adjustment_method"],
        "requested_session_ids": requested,
        "bars": bars,
        "session_issues": sorted_issues,
    })


def _seed_commit(review_dir, protocol, calendar, pid, *, committed_at=_SEAL, **overrides):
    pred = _make_prediction(protocol, calendar, pid, **overrides)
    commit_frozen_prediction(review_dir, pred, protocol, calendar, committed_at=committed_at)
    return pred


def _seed_eval(review_dir, protocol, calendar, pid, *, open_p="100", close_p="110",
               days=None, ordinal=1, as_of=_AS_OF, calculated_at=_AS_OF,
               bench_prices=None, issues=(), **overrides):
    if days is None:
        n = protocol["horizon_sessions"] + (protocol["scoring_formula_version"] == _CLOSE_FORMULA)
        days = tuple(range(11, 11 + n))
    prices = [(open_p, close_p)] + [(close_p, close_p)] * (len(days) - 1)
    target = _make_snapshot(protocol, calendar, "target", prices, days=days,
                            issues=issues, suffix=f"{pid}_{ordinal}", available_at=as_of)
    benchmark = None
    if protocol["direction_basis"] == "benchmark_relative":
        bp = bench_prices if bench_prices is not None else [("100", "100")] * len(days)
        benchmark = _make_snapshot(protocol, calendar, "benchmark", bp, days=days,
                                   suffix=f"{pid}_{ordinal}", available_at=as_of)
    kwargs = {
        "as_of": as_of,
        "review_result_id": f"res_{pid}_{ordinal}",
        "target_snapshot": target,
        "benchmark_snapshot": benchmark,
        "calculated_at": calculated_at,
    }
    if ordinal > 1:
        kwargs.update(
            evaluation_kind="revision_recalculation",
            supersedes_review_result_id=f"res_{pid}_{ordinal - 1}",
        )
    kwargs.update(overrides)
    return evaluate_and_record_prediction(review_dir, pid, **kwargs)["review_result"]


class Batch56Rev03AdversarialQATests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.review = self.root / "review"
        self.archive = self.root / "archive"

    # ------------------------------------------------------------------
    # 1. Exported symbols, exact field counts, strict typing & no canary echo
    # ------------------------------------------------------------------
    def test_01_exported_symbols_exact_field_counts_strict_types_and_no_canary(self):
        expected_constants = {
            "WEEKLY_REVIEW_SUMMARY_SCHEMA": "weekly-review-summary/0.1",
            "WEEKLY_REVIEW_MANIFEST_SCHEMA": "weekly-review-manifest/0.1",
            "WEEKLY_REVIEW_VERIFICATION_SCHEMA": "weekly-review-verification/0.1",
            "WEEKLY_SUMMARY_VERSION": "rev03-weekly-summary/0.1",
            "WEEKLY_RENDERER_VERSION": "rev03-weekly-renderer/0.1",
            "REVISION_POLICIES": frozenset({"latest_as_of", "first_evaluation_only"}),
            "EFFECTIVE_STATES": frozenset({"evaluated", "unavailable", "excluded", "pending"}),
            "PENDING_SUMMARY_REASONS": frozenset({
                "window_calendar_incomplete", "close_exit_calendar_incomplete",
                "window_not_closed", "awaiting_evaluation",
            }),
        }
        for name, value in expected_constants.items():
            self.assertEqual(getattr(summary_mod, name), value, name)
        for fn in (
            "validate_weekly_review_summary", "validate_weekly_review_manifest",
            "validate_weekly_review_verification", "summarize_weekly_review",
            "render_weekly_review_markdown", "render_weekly_review_html",
            "publish_weekly_review", "verify_weekly_review_archive",
        ):
            self.assertTrue(callable(getattr(summary_mod, fn)), fn)

        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p1")
        _seed_eval(self.review, proto, cal, "p1", close_p="105")
        summary = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
        manifest = publish_weekly_review(self.review, self.archive, "qa_rep_1",
                                         week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        verif = verify_weekly_review_archive(self.archive, "qa_rep_1", review_dir=self.review)

        # Exact field counts per frozen contract §3.1, §3.2, §3.3
        self.assertEqual(len(summary), 35)
        self.assertEqual(len(summary["disclosures"]), 5)
        self.assertEqual(len(summary["buckets"][0]), 36)
        self.assertEqual(len(summary["buckets"][0]["confidence_counts"]), 3)
        self.assertEqual(len(summary["buckets"][0]["car_distribution"]), 7)
        self.assertEqual(len(summary["trace_records"][0]), 25)
        self.assertEqual(len(manifest), 17)
        self.assertEqual(len(manifest["artifacts"]), 3)
        for art in manifest["artifacts"].values():
            self.assertEqual(len(art), 3)
        self.assertEqual(len(verif), 12)

        # Pure validators: zero os.environ reads & zero input mutation
        s_copy, m_copy, v_copy = deepcopy(summary), deepcopy(manifest), deepcopy(verif)
        with patch.object(os, "environ", _StrictNoEnv()):
            validate_weekly_review_summary(summary)
            validate_weekly_review_manifest(manifest)
            validate_weekly_review_verification(verif)
        self.assertEqual((summary, manifest, verif), (s_copy, m_copy, v_copy))

        # Every key dropped or extra key added must fail on all 3 schemas
        for key in list(summary):
            dropped = {k: v for k, v in summary.items() if k != key}
            with self.subTest(drop_summary=key), self.assertRaises(ValueError):
                validate_weekly_review_summary(dropped)
        with self.assertRaises(ValueError):
            validate_weekly_review_summary({**summary, "extra_field": 1})

        for key in list(manifest):
            dropped = {k: v for k, v in manifest.items() if k != key}
            with self.subTest(drop_manifest=key), self.assertRaises(ValueError):
                validate_weekly_review_manifest(dropped)
        with self.assertRaises(ValueError):
            validate_weekly_review_manifest({**manifest, "extra_field": 1})

        for key in list(verif):
            dropped = {k: v for k, v in verif.items() if k != key}
            with self.subTest(drop_verif=key), self.assertRaises(ValueError):
                validate_weekly_review_verification(dropped)
        with self.assertRaises(ValueError):
            validate_weekly_review_verification({**verif, "extra_field": 1})

        # Subclasses, bool-as-int, int-as-bool, non-ASCII, non-Monday, mismatched Sunday,
        # invalid/padded/traversal timezone, -0.00000000, lone surrogate, control chars, canary non-echo
        b0 = summary["buckets"][0]
        t0 = summary["trace_records"][0]
        bad_summaries = [
            _DictSub(summary),
            {_StrSub(k) if k == "as_of" else k: v for k, v in summary.items()},
            _rehash(summary, "summary_sha256", total_predictions=True),
            _rehash(summary, "summary_sha256", total_predictions=_IntSub(1)),
            _rehash(summary, "summary_sha256", read_only=1),
            _rehash(summary, "summary_sha256", network_called=0),
            _rehash(summary, "summary_sha256", model_called=0),
            _rehash(summary, "summary_sha256", results_ledger_present=1),
            _rehash(summary, "summary_sha256", week_monday="2026-11-10", week_sunday="2026-11-16"),
            _rehash(summary, "summary_sha256", week_monday="9999-12-27", week_sunday="9999-12-31"),
            _rehash(summary, "summary_sha256", week_sunday="2026-11-16"),
            _rehash(summary, "summary_sha256", week_monday="２０２６-11-09"),
            _rehash(summary, "summary_sha256", as_of="２０２６-11-13T08:00:00Z"),
            _rehash(summary, "summary_sha256", display_timezone=" Asia/Shanghai"),
            _rehash(summary, "summary_sha256", display_timezone="Asia/Shanghai "),
            _rehash(summary, "summary_sha256", display_timezone="Asia/../UTC"),
            _rehash(summary, "summary_sha256", display_timezone="./UTC"),
            _rehash(summary, "summary_sha256", display_timezone=f"Mars/{_CANARY}"),
            _rehash(summary, "summary_sha256", revision_policy=_CANARY),
            _rehash(summary, "summary_sha256", buckets=_ListSub(summary["buckets"])),
            _rehash(summary, "summary_sha256", buckets=[_DictSub(b0)]),
            _rehash(summary, "summary_sha256", buckets=[{**b0, "confidence_counts": _DictSub(b0["confidence_counts"])}]),
            _rehash(summary, "summary_sha256", buckets=[{**b0, "confidence_counts": {**b0["confidence_counts"], "medium": True}}]),
            _rehash(summary, "summary_sha256", buckets=[{**b0, "car_distribution": _DictSub(b0["car_distribution"])}]),
            _rehash(summary, "summary_sha256", buckets=[{**b0, "car_distribution": {**b0["car_distribution"], "mean_car": "-0.00000000"}}]),
            _rehash(summary, "summary_sha256", trace_records=_ListSub(summary["trace_records"])),
            _rehash(summary, "summary_sha256", trace_records=[_DictSub(t0)]),
            _rehash(summary, "summary_sha256", trace_records=[{**t0, "car": "-0.00000000"}]),
            _rehash(summary, "summary_sha256", trace_records=[{**t0, "car": "０.05000000"}]),
            _rehash(summary, "summary_sha256", trace_records=[{**t0, "prediction_id": _StrSub("p1")}]),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": _ListSub(summary["disclosures"]["non_claims"])}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], "bad\x07bell"]}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], "bad\x7fdel"]}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], "a" * 501]}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], "   "]}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], _StrSub("extra")]}),
            _rehash(summary, "summary_sha256", disclosures={**summary["disclosures"], "non_claims": [f"n{i}" for i in range(21)]}),
        ]
        # Lone surrogate tested without canonical_json hashing (directly set on disclosures)
        surrogate_summary = deepcopy(summary)
        surrogate_summary["disclosures"]["non_claims"].append("bad\ud800surrogate")
        bad_summaries.append(surrogate_summary)

        for idx, cand in enumerate(bad_summaries):
            with self.subTest(bad_summary=idx):
                with self.assertRaises(ValueError) as ctx:
                    validate_weekly_review_summary(cand)
                self.assertNotIn(_CANARY, str(ctx.exception))

        # Windows reserved device names on manifest & verification validators
        reserved = [
            "CON", "con", "PRN", "AUX", "NUL", "con.txt", "nul.json",
            *(f"COM{n}" for n in range(1, 10)), *(f"com{n}.log" for n in range(1, 10)),
            *(f"LPT{n}" for n in range(1, 10)), *(f"Lpt{n}.dat" for n in range(1, 10)),
        ]
        for dev in reserved:
            with self.subTest(reserved_manifest=dev), self.assertRaises(ValueError):
                validate_weekly_review_manifest(_rehash(manifest, "manifest_sha256", report_id=dev))
            with self.subTest(reserved_verif=dev), self.assertRaises(ValueError):
                validate_weekly_review_verification({**verif, "report_id": dev})

        # Subclass & canary rejection on manifest and verification
        with self.assertRaises(ValueError) as mctx:
            validate_weekly_review_manifest(_rehash(manifest, "manifest_sha256", report_id=f"bad/{_CANARY}"))
        self.assertNotIn(_CANARY, str(mctx.exception))
        with self.assertRaises(ValueError):
            validate_weekly_review_manifest(_DictSub(manifest))
        with self.assertRaises(ValueError):
            validate_weekly_review_manifest(_rehash(manifest, "manifest_sha256", total_predictions=_IntSub(1)))
        with self.assertRaises(ValueError):
            validate_weekly_review_manifest({**manifest, "manifest_sha256": "0" * 64})
        with self.assertRaises(ValueError) as vctx:
            validate_weekly_review_verification({**verif, "status": _CANARY})
        self.assertNotIn(_CANARY, str(vctx.exception))
        with self.assertRaises(ValueError):
            validate_weekly_review_verification(_DictSub(verif))
        with self.assertRaises(ValueError):
            validate_weekly_review_verification({**verif, "total_predictions": _IntSub(1)})

    # ------------------------------------------------------------------
    # 2. Bidirectional cross-field invariants on all 3 validators
    # ------------------------------------------------------------------
    def test_02_bidirectional_cross_field_invariants(self):
        p1_proto = _make_protocol(protocol_id="proto_a", horizon_sessions=1)
        p2_proto = _make_protocol(protocol_id="proto_b", horizon_sessions=2)
        cal = _make_calendar()
        _seed_commit(self.review, p1_proto, cal, "p1", event_family_id="ev_1")
        _seed_commit(self.review, p2_proto, cal, "p2", event_family_id="ev_2")
        _seed_eval(self.review, p1_proto, cal, "p1", close_p="110",
                   as_of="2026-11-12T08:00:00Z", calculated_at="2026-11-12T08:01:00Z")
        _seed_eval(self.review, p1_proto, cal, "p1", close_p="108", ordinal=2,
                   as_of="2026-11-12T08:00:00Z", calculated_at="2026-11-12T08:02:00Z")
        _seed_eval(self.review, p2_proto, cal, "p2", close_p="105",
                   as_of="2026-11-12T08:00:00Z", calculated_at="2026-11-12T08:03:00Z")

        base = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF, revision_policy="latest_as_of")
        validate_weekly_review_summary(base)
        self.assertEqual(base["revision_recalculations_applied_count"], 1)

        b0, b1 = base["buckets"]
        t0, t1 = base["trace_records"]

        # Exhaustive invariant tampering (all rehashed to bypass simple hash check!)
        tamper_cases = [
            # revision_policy=first_evaluation_only with revision_recalculation row
            {"revision_policy": "first_evaluation_only"},
            # results_ledger_present=False with evaluated rows
            {"results_ledger_present": False},
            # Missing bucket for trace record
            {"buckets": [b0]},
            # Duplicate bucket digest / orphan bucket
            {"buckets": [b0, b0, b1]},
            # Bucket wrong start_rule vs scoring_formula_version
            {"buckets": [{**b0, "scoring_formula_version": _CLOSE_FORMULA}, b1]},
            # Bucket wrong car_distribution
            {"buckets": [{**b0, "car_distribution": {**b0["car_distribution"], "p25_car": "0.09000000"}}, b1]},
            # Bucket wrong directional_hit_rate_bps
            {"buckets": [{**b0, "directional_hit_rate_bps": 5000}, b1]},
            # Bucket wrong confidence_counts
            {"buckets": [{**b0, "confidence_counts": {"low": 1, "medium": 0, "high": 0}}, b1]},
            # Bucket independent_event_family_ids mismatch
            {"buckets": [{**b0, "independent_event_family_ids": ["ev_2"]}, b1]},
            # Top-level independent_event_family_ids missing one family
            {"independent_event_families": 1, "independent_event_family_ids": ["ev_1"]},
            # Superseded overlaps active prediction_id
            {"superseded_predictions_excluded_count": 1, "superseded_prediction_ids": ["p1"]},
            # Superseded count != len(superseded_prediction_ids)
            {"superseded_predictions_excluded_count": 1, "superseded_prediction_ids": []},
            # Duplicate prediction_family_id in active trace_records
            {"trace_records": [t0, {**t1, "prediction_family_id": t0["prediction_family_id"]}]},
            # Trace record committed_at > as_of
            {"as_of": "2026-11-10T01:30:59Z"},
            # Trace record evaluated with non-empty reason_codes
            {"trace_records": [{**t0, "reason_codes": ["target_missing_open"]}, t1]},
            # Trace record first_evaluation_id == review_result_id when revision_recalculation
            {"trace_records": [{**t0, "first_evaluation_id": t0["review_result_id"]}, t1]},
            # Trace record first_evaluation_id != review_result_id when first_evaluation
            {"trace_records": [t0, {**t1, "first_evaluation_id": "other_res"}]},
            # Disclosures fixed flags flipped
            {"disclosures": {**base["disclosures"], "descriptive_only": False}},
            {"disclosures": {**base["disclosures"], "proves_causality": True}},
            {"disclosures": {**base["disclosures"], "proves_research_validity": True}},
            {"disclosures": {**base["disclosures"], "confidence_is_calibrated_probability": True}},
            # Disclosures missing required fixed or conditional non-claim
            {"disclosures": {**base["disclosures"], "non_claims": base["disclosures"]["non_claims"][1:]}},
            {"disclosures": {**base["disclosures"], "non_claims": base["disclosures"]["non_claims"][:-1]}},
        ]
        for idx, patch_fields in enumerate(tamper_cases):
            with self.subTest(tamper=idx), self.assertRaises(ValueError):
                validate_weekly_review_summary(_rehash(base, "summary_sha256", **patch_fields))

        # Empty week manifest bidirectional checks (0 predictions <=> 0 families, both flags False)
        empty_summary = summarize_weekly_review(self.review, week_monday="2026-11-16", as_of="2026-11-20T00:00:00Z")
        validate_weekly_review_summary(empty_summary)
        self.assertEqual(empty_summary["total_predictions"], 0)
        self.assertEqual(empty_summary["buckets"], [])
        self.assertEqual(len(empty_summary["disclosures"]["non_claims"]), 2)
        empty_manifest = publish_weekly_review(self.review, self.archive, "empty_wk",
                                               week_monday="2026-11-16", as_of="2026-11-20T00:00:00Z",
                                               generated_at="2026-11-20T00:00:00Z")
        validate_weekly_review_manifest(empty_manifest)
        self.assertIs(empty_manifest["has_synthetic"], False)
        self.assertIs(empty_manifest["has_real"], False)
        for bad_empty in (
            {"has_synthetic": True},
            {"has_real": True},
            {"independent_event_families": 1},
        ):
            with self.subTest(bad_empty=bad_empty), self.assertRaises(ValueError):
                validate_weekly_review_manifest(_rehash(empty_manifest, "manifest_sha256", **bad_empty))

    # ------------------------------------------------------------------
    # 3. R07 union deduplication & strict protocol/currency/return/formula/synthetic isolation
    # ------------------------------------------------------------------
    def test_03_r07_union_deduplication_and_zero_cross_protocol_mixing(self):
        cal = _make_calendar()
        # 5 targets x 2 horizons = 10 predictions under 1 shared event_family_id
        for t in range(5):
            for h in (1, 2):
                proto = _make_protocol(
                    protocol_id=f"r07_h{h}",
                    horizon_sessions=h,
                    target_instrument_id=f"stock_{t}",
                )
                pid = f"pred_t{t}_h{h}"
                _seed_commit(self.review, proto, cal, pid, event_family_id="ev_r07_single")
                _seed_eval(self.review, proto, cal, pid, close_p=str(102 + t))

        summary = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
        validate_weekly_review_summary(summary)
        self.assertEqual(summary["total_predictions"], 10)
        self.assertEqual(summary["complete_predictions"], 10)
        self.assertEqual(summary["independent_event_families"], 1)
        self.assertEqual(summary["independent_event_family_ids"], ["ev_r07_single"])
        self.assertEqual(len(summary["trace_records"]), 10)
        self.assertEqual(len(summary["buckets"]), 10)
        self.assertEqual(sum(b["independent_event_families"] for b in summary["buckets"]), 10)
        self.assertTrue(any("R07" in nc for nc in summary["disclosures"]["non_claims"]))
        self.assertNotIn("car_distribution", summary)
        self.assertNotIn("directional_hit_rate_bps", summary)

        # Multi-protocol isolation in a fresh review dir: CNY vs USD, price vs total return,
        # open-close vs close-close, benchmark_relative vs absolute_return, synthetic vs real
        iso_dir = self.root / "review_iso"
        cal_syn = _make_calendar(is_synthetic=True, calendar_id="cal_syn")
        cal_real = _make_calendar(is_synthetic=False, calendar_id="cal_real")
        combos = [
            (_make_protocol(protocol_id="p_cny", currency="CNY"), cal_syn, "102"),
            (_make_protocol(protocol_id="p_usd", currency="USD"), cal_syn, "104"),
            (_make_protocol(protocol_id="p_tot", price_return_type="total_return"), cal_syn, "106"),
            (_make_protocol(protocol_id="p_cc", start_rule=_CLOSE_RULE, scoring_formula_version=_CLOSE_FORMULA), cal_syn, "108"),
            (_make_protocol(protocol_id="p_rel", direction_basis="benchmark_relative", benchmark_instrument_id="csi_300"), cal_syn, "110"),
            (_make_protocol(protocol_id="p_real", is_synthetic=False), cal_real, "112"),
        ]
        for idx, (proto, c, close_p) in enumerate(combos):
            pid = f"iso_{idx}"
            _seed_commit(iso_dir, proto, c, pid, event_family_id=f"ev_{idx}")
            if proto["scoring_formula_version"] == _CLOSE_FORMULA:
                # Close-close needs 2 sessions (S1 close -> S2 close)
                days = (11, 12)
                t_snap = _make_snapshot(proto, c, "target", [("100", "100"), ("100", close_p)],
                                        days=days, suffix=f"{pid}_1", available_at=_AS_OF)
                evaluate_and_record_prediction(
                    iso_dir, pid, as_of=_AS_OF, review_result_id=f"res_{pid}_1",
                    target_snapshot=t_snap, calculated_at=_AS_OF,
                )
            else:
                _seed_eval(iso_dir, proto, c, pid, close_p=close_p)

        iso = summarize_weekly_review(iso_dir, week_monday=_WEEK, as_of=_AS_OF)
        validate_weekly_review_summary(iso)
        self.assertEqual(len(iso["buckets"]), 6)
        self.assertEqual(iso["synthetic_predictions_count"], 5)
        self.assertEqual(iso["real_predictions_count"], 1)
        by_sha = {b["evaluation_protocol_sha256"]: b for b in iso["buckets"]}
        for (proto, _, close_p) in combos:
            b = by_sha[proto["protocol_sha256"]]
            expected_car = f"{(int(close_p) - 100) / 100:.8f}"
            self.assertEqual(b["car_distribution"]["mean_car"], expected_car)
            self.assertEqual(b["car_distribution"]["sample_count"], 1)
            self.assertEqual(b["currency"], proto["currency"])
            self.assertEqual(b["price_return_type"], proto["price_return_type"])
            self.assertEqual(b["scoring_formula_version"], proto["scoring_formula_version"])
            self.assertEqual(b["is_synthetic"], proto["is_synthetic"])

    # ------------------------------------------------------------------
    # 4. Exact Fraction R-7 quantiles (n=0..6), banker's rounding bps & zero denominators
    # ------------------------------------------------------------------
    def test_04_exact_fraction_r7_quantiles_bankers_rounding_and_zero_denominators(self):
        # Verify R-7 formula directly via summarize_weekly_review for n = 0, 1, 2, 3, 4, 5, 6
        # Include negative values that test half-to-even rounding and zero-sign (-0.00000000 forbidden)
        close_sequences = {
            0: [],
            1: ["99.999999"],  # car = -0.00000001
            2: ["99.999999", "100"],  # cars = [-1e-8, 0]: median/mean = -0.5e-8 -> banker's even "0.00000000"!
            3: ["99.999997", "100", "100.000001"],  # [-3e-8, 0, 1e-8]: p25=-1.5e-8->-2e-8, p75=0.5e-8->0, mean=-2/3e-8->-1e-8
            4: ["100", "101", "102", "104"],  # [0, 0.01, 0.02, 0.04]: idx25=0.75->0.0075, idx50=1.5->0.015, idx75=2.25->0.025
            5: ["98", "99", "100", "103", "110"],  # [-0.02, -0.01, 0, 0.03, 0.10]: exact indices 1,2,3
            6: ["100", "101", "102", "103", "104", "106"],  # idx25=1.25->0.0125, idx50=2.5->0.025, idx75=3.75->0.0375, mean=16/600=0.02666667
        }
        expected_dists = {
            0: {"sample_count": 0, "min_car": None, "p25_car": None, "median_car": None,
                "p75_car": None, "max_car": None, "mean_car": None},
            1: {"sample_count": 1, "min_car": "-0.00000001", "p25_car": "-0.00000001", "median_car": "-0.00000001",
                "p75_car": "-0.00000001", "max_car": "-0.00000001", "mean_car": "-0.00000001"},
            2: {"sample_count": 2, "min_car": "-0.00000001", "p25_car": "-0.00000001", "median_car": "0.00000000",
                "p75_car": "0.00000000", "max_car": "0.00000000", "mean_car": "0.00000000"},
            3: {"sample_count": 3, "min_car": "-0.00000003", "p25_car": "-0.00000002", "median_car": "0.00000000",
                "p75_car": "0.00000000", "max_car": "0.00000001", "mean_car": "-0.00000001"},
            4: {"sample_count": 4, "min_car": "0.00000000", "p25_car": "0.00750000", "median_car": "0.01500000",
                "p75_car": "0.02500000", "max_car": "0.04000000", "mean_car": "0.01750000"},
            5: {"sample_count": 5, "min_car": "-0.02000000", "p25_car": "-0.01000000", "median_car": "0.00000000",
                "p75_car": "0.03000000", "max_car": "0.10000000", "mean_car": "0.02000000"},
            6: {"sample_count": 6, "min_car": "0.00000000", "p25_car": "0.01250000", "median_car": "0.02500000",
                "p75_car": "0.03750000", "max_car": "0.06000000", "mean_car": "0.02666667"},
        }
        cal = _make_calendar()
        for n, closes in close_sequences.items():
            with self.subTest(n=n):
                rdir = self.root / f"rev_n{n}"
                proto = _make_protocol(protocol_id=f"proto_n{n}", positive_threshold_bps=0, negative_threshold_bps=0)
                if n == 0:
                    _seed_commit(rdir, proto, cal, "p_pending_only")
                else:
                    for idx, cprice in enumerate(closes):
                        pid = f"p_{n}_{idx}"
                        _seed_commit(rdir, proto, cal, pid)
                        _seed_eval(rdir, proto, cal, pid, close_p=cprice)
                res = summarize_weekly_review(rdir, week_monday=_WEEK, as_of=_AS_OF)
                validate_weekly_review_summary(res)
                self.assertEqual(res["buckets"][0]["car_distribution"], expected_dists[n])

        # Exact integer bps rounding (1/8=1250, 1/3=3333, 2/3=6667, and half-to-even ties 1/20000->0, 3/20000->2)
        self.assertEqual(summary_mod._rate_bps(1, 8), 1250)
        self.assertEqual(summary_mod._rate_bps(1, 3), 3333)
        self.assertEqual(summary_mod._rate_bps(2, 3), 6667)
        self.assertEqual(summary_mod._rate_bps(1, 20000), 0)
        self.assertEqual(summary_mod._rate_bps(3, 20000), 2)
        self.assertEqual(summary_mod._rate_bps(5, 20000), 2)
        self.assertIsNone(summary_mod._rate_bps(0, 0))

        # End-to-end 1/8, 1/3, 2/3 bps and zero-denominator None via real ledgers
        bps_dir = self.root / "rev_bps"
        proto8 = _make_protocol(protocol_id="proto_8", positive_threshold_bps=0, negative_threshold_bps=0)
        for i in range(8):
            pid = f"b8_{i}"
            _seed_commit(bps_dir, proto8, cal, pid, direction="uncertain" if i == 0 else "positive",
                         abstention_reason="uncertain" if i == 0 else None)
            if i < 3:
                _seed_eval(bps_dir, proto8, cal, pid, close_p="105" if i == 1 else "95")
        # In proto8: total=8, abstained=1 (1/8=1250 bps), complete=3 (3/8=3750 bps),
        # directional_complete=2 (i=1 hit, i=2 miss => 5000 bps)
        # Also test 2/3 hit rate in separate bucket
        proto3 = _make_protocol(protocol_id="proto_3", horizon_sessions=2, positive_threshold_bps=0, negative_threshold_bps=0)
        for i in range(3):
            pid = f"b3_{i}"
            _seed_commit(bps_dir, proto3, cal, pid, direction="positive")
            _seed_eval(bps_dir, proto3, cal, pid, close_p="105" if i < 2 else "95")
        s_bps = summarize_weekly_review(bps_dir, week_monday=_WEEK, as_of=_AS_OF)
        by_id = {b["evaluation_protocol_id"]: b for b in s_bps["buckets"]}
        self.assertEqual(by_id["proto_8"]["abstention_rate_bps"], 1250)
        self.assertEqual(by_id["proto_8"]["completion_rate_bps"], 3750)
        self.assertEqual(by_id["proto_8"]["directional_hit_rate_bps"], 5000)
        self.assertEqual(by_id["proto_3"]["directional_hit_rate_bps"], 6667)

    # ------------------------------------------------------------------
    # 5. Anti-lookahead, 3-hop family superseding, cross-week correction, R06 & DST timezones
    # ------------------------------------------------------------------
    def test_05_anti_lookahead_family_chains_r06_revisions_and_dst_timezones(self):
        proto = _make_protocol()
        cal = _make_calendar()

        # 3-hop family chain v1 -> v2 -> v3 in same week
        t1, t2, t3 = "2026-11-10T01:31:00Z", "2026-11-11T01:31:00Z", "2026-11-12T01:31:00Z"
        _seed_commit(self.review, proto, cal, "fam_v1", prediction_family_id="fam_chain", committed_at=t1)
        _seed_commit(self.review, proto, cal, "fam_v2", prediction_family_id="fam_chain",
                     supersedes_prediction_id="fam_v1", committed_at=t2)
        _seed_commit(self.review, proto, cal, "fam_v3", prediction_family_id="fam_chain",
                     supersedes_prediction_id="fam_v2", committed_at=t3)

        # Cross-week correction: prev_v1 on Sunday prev week -> curr_v2 on Monday this week
        prev_cal = _make_calendar(days=(8, 9, 10, 11, 12, 13), calendar_id="cal_cross")
        _seed_commit(self.review, proto, prev_cal, "cross_prev", prediction_family_id="fam_cross",
                     created_at="2026-11-08T10:00:00Z", evidence_cutoff="2026-11-08T10:00:00Z",
                     committed_at="2026-11-08T15:00:00Z")  # 23:00 Asia/Shanghai Sunday Nov 8
        _seed_commit(self.review, proto, prev_cal, "cross_curr", prediction_family_id="fam_cross",
                     supersedes_prediction_id="cross_prev",
                     created_at="2026-11-08T16:00:00Z", evidence_cutoff="2026-11-08T16:00:00Z",
                     committed_at="2026-11-08T16:00:00Z")  # 00:00 Asia/Shanghai Monday Nov 9

        # Future commit after as_of
        _seed_commit(self.review, proto, cal, "future_p", committed_at="2026-11-14T01:00:00Z")

        # Unsealed prediction (clock fails after Tx1)
        with self.assertRaisesRegex(ValueError, "^prediction_clock_invalid$"):
            commit_frozen_prediction(
                self.review,
                _make_prediction(proto, cal, "unsealed_p"),
                proto, cal, clock=lambda: "not-a-timestamp",
            )

        # At cutoff between t1 and t2: fam_v1 is active, fam_v2/v3/future_p are post_as_of
        s1 = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-11T01:30:59.999999Z")
        self.assertEqual([r["prediction_id"] for r in s1["trace_records"]], ["cross_curr", "fam_v1"])
        self.assertEqual(s1["superseded_prediction_ids"], [])
        self.assertEqual(s1["post_as_of_predictions_excluded_count"], 3)
        self.assertEqual(s1["unsealed_predictions_excluded_count"], 1)
        self.assertNotIn("fam_v2", canonical_json(s1))

        # At cutoff between t2 and t3: fam_v2 is active, fam_v1 superseded, fam_v3 still hidden
        s2 = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-12T01:30:59.999999Z")
        self.assertEqual([r["prediction_id"] for r in s2["trace_records"]], ["cross_curr", "fam_v2"])
        self.assertEqual(s2["superseded_prediction_ids"], ["fam_v1"])
        self.assertEqual(s2["post_as_of_predictions_excluded_count"], 2)
        self.assertNotIn("fam_v3", canonical_json(s2))

        # At cutoff >= t3 (before future_p): fam_v3 active, fam_v1 & fam_v2 superseded (no double counting)
        s3 = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-13T08:00:00Z")
        self.assertEqual([r["prediction_id"] for r in s3["trace_records"]], ["cross_curr", "fam_v3"])
        self.assertEqual(s3["superseded_prediction_ids"], ["fam_v1", "fam_v2"])
        self.assertEqual(s3["superseded_predictions_excluded_count"], 2)
        self.assertEqual(s3["post_as_of_predictions_excluded_count"], 1)

        # R06 revision chain anti-lookahead & revision_policy
        _seed_eval(self.review, proto, cal, "fam_v3", close_p="105", days=(13,),
                   as_of="2026-11-13T08:00:00Z", calculated_at="2026-11-13T08:10:00Z")
        _seed_eval(self.review, proto, cal, "fam_v3", close_p="92", days=(13,), ordinal=2,
                   as_of="2026-11-13T08:00:00Z", calculated_at="2026-11-13T08:20:00Z")

        # Between T1 (08:10) and T2 (08:20): latest_as_of MUST select first_evaluation (0.05) and NOT leak T2
        mid = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-13T08:19:59.999999Z")
        fam_row = next(r for r in mid["trace_records"] if r["prediction_id"] == "fam_v3")
        self.assertEqual(fam_row["car"], "0.05000000")
        self.assertEqual(fam_row["evaluation_kind"], "first_evaluation")
        self.assertEqual(mid["revision_recalculations_applied_count"], 0)

        # At T2 (08:20): latest_as_of picks revision (-0.08), first_evaluation_only picks first (0.05)
        at_t2_latest = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-13T08:20:00Z",
                                               revision_policy="latest_as_of")
        at_t2_first = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-13T08:20:00Z",
                                              revision_policy="first_evaluation_only")
        row_latest = next(r for r in at_t2_latest["trace_records"] if r["prediction_id"] == "fam_v3")
        row_first = next(r for r in at_t2_first["trace_records"] if r["prediction_id"] == "fam_v3")
        self.assertEqual((row_latest["car"], row_latest["evaluation_kind"], at_t2_latest["revision_recalculations_applied_count"]),
                         ("-0.08000000", "revision_recalculation", 1))
        self.assertEqual((row_first["car"], row_first["evaluation_kind"], at_t2_first["revision_recalculations_applied_count"]),
                         ("0.05000000", "first_evaluation", 0))

        # DST transition test in America/New_York: week 2026-10-26 (EDT -04) .. 2026-11-01 (EST -05 after 06:00Z fallback)
        dst_dir = self.root / "rev_dst"
        dst_proto = _make_protocol(protocol_id="dst_proto", created_at="2026-10-20T00:00:00Z")
        dst_cal = _make_calendar(month=11, days=(3, 4), calendar_id="dst_cal", exchange="US",
                                 tz="America/New_York", open_utc="14:30:00Z", close_utc="21:00:00Z")
        stamps = (
            ("before_mon_edt", "2026-10-26T03:59:59.999999Z"),  # Sun Oct 25 23:59:59 EDT -> OUT
            ("at_mon_edt", "2026-10-26T04:00:00Z"),              # Mon Oct 26 00:00:00 EDT -> IN
            ("sun_late_est", "2026-11-02T04:59:59.999999Z"),    # Sun Nov 01 23:59:59 EST -> IN (DST fallback!)
            ("next_mon_est", "2026-11-02T05:00:00Z"),            # Mon Nov 02 00:00:00 EST -> OUT
        )
        for pid, ts in stamps:
            _seed_commit(dst_dir, dst_proto, dst_cal, pid, created_at="2026-10-25T00:00:00Z",
                         evidence_cutoff="2026-10-25T00:00:00Z", committed_at=ts)
        ny = summarize_weekly_review(dst_dir, week_monday="2026-10-26", as_of="2026-11-05T00:00:00Z",
                                     display_timezone="America/New_York")
        self.assertEqual([(r["prediction_id"], r["committed_local_date"]) for r in ny["trace_records"]],
                         [("at_mon_edt", "2026-10-26"), ("sun_late_est", "2026-11-01")])
        utc_s = summarize_weekly_review(dst_dir, week_monday="2026-10-26", as_of="2026-11-05T00:00:00Z",
                                        display_timezone="UTC")
        self.assertEqual([r["prediction_id"] for r in utc_s["trace_records"]], ["before_mon_edt", "at_mon_edt"])

    # ------------------------------------------------------------------
    # 6. Dual-ledger read-only safety: no results DB, corrupt/WAL/sidecar/dangling junction
    # ------------------------------------------------------------------
    def test_06_dual_ledger_readonly_safety_and_corrupt_sidecar_junction_rejection(self):
        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p_pend")
        pred_db = self.review / LEDGER_FILENAME
        sig_pred = _file_sig(pred_db)

        # No review-results.db yet -> results_ledger_present=False, zero env reads, bytes/mtime untouched
        with patch.object(os, "environ", _StrictNoEnv()):
            unmatured = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-11T06:59:59.999999Z")
            matured = summarize_weekly_review(self.review, week_monday=_WEEK, as_of="2026-11-11T07:00:00Z")
        self.assertEqual(_file_sig(pred_db), sig_pred)
        self.assertFalse((self.review / RESULTS_LEDGER_FILENAME).exists())
        self.assertIs(unmatured["results_ledger_present"], False)
        self.assertEqual((unmatured["pending_predictions"], unmatured["matured_pending_predictions"]), (1, 0))
        self.assertEqual(unmatured["trace_records"][0]["pending_reason"], "window_not_closed")
        self.assertEqual((matured["pending_predictions"], matured["matured_pending_predictions"]), (1, 1))
        self.assertEqual(matured["trace_records"][0]["pending_reason"], "awaiting_evaluation")

        # Sidecars (-wal, -shm, -journal) on missing review-results.db rejected before sqlite3.connect
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.review / (RESULTS_LEDGER_FILENAME + suffix)
            sidecar.write_bytes(b"sidecar")
            try:
                with patch("sqlite3.connect") as conn, self.assertRaisesRegex(ValueError, "^weekly_review_invalid$"):
                    summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
                conn.assert_not_called()
            finally:
                sidecar.unlink()

        # Dangling NTFS junction named review-results.db or review-results.db-wal rejected before sqlite3.connect
        if os.name == "nt":
            for name in (RESULTS_LEDGER_FILENAME, RESULTS_LEDGER_FILENAME + "-wal"):
                junc = self.review / name
                _mk_junction(junc, self.root / "nonexistent_target")
                try:
                    with patch("sqlite3.connect") as conn, self.assertRaisesRegex(ValueError, "^weekly_review_invalid$"):
                        summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
                    conn.assert_not_called()
                finally:
                    junc.rmdir()

        # Now create valid review-results.db, verify read-only & corrupt DB rejection without mutating bytes
        _seed_eval(self.review, proto, cal, "p_pend")
        res_db = self.review / RESULTS_LEDGER_FILENAME
        sig_pred = _file_sig(pred_db)
        sig_res = _file_sig(res_db)
        with patch.object(os, "environ", _StrictNoEnv()):
            ok = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
        self.assertIs(ok["results_ledger_present"], True)
        self.assertEqual(_file_sig(pred_db), sig_pred)
        self.assertEqual(_file_sig(res_db), sig_res)

        # Corrupt review-results.db bytes
        orig_res = res_db.read_bytes()
        res_db.write_bytes(b"NOT_A_VALID_SQLITE_DB")
        bad_sig = _file_sig(res_db)
        with self.assertRaisesRegex(ValueError, "^weekly_review_invalid$"):
            summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)
        self.assertEqual(_file_sig(res_db), bad_sig)
        res_db.write_bytes(orig_res)

    # ------------------------------------------------------------------
    # 7. Sanitized dual renderers: XSS/Markdown/bidi injection, secret redaction & no confidence %
    # ------------------------------------------------------------------
    def test_07_renderers_sanitize_injection_redact_secrets_and_never_render_confidence_pct(self):
        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p_hi", judgment_confidence="high")
        _seed_commit(self.review, proto, cal, "p_lo", judgment_confidence="low")
        _seed_eval(self.review, proto, cal, "p_hi", close_p="105")
        summary = summarize_weekly_review(self.review, week_monday=_WEEK, as_of=_AS_OF)

        hostile_claims = [
            '<script>alert(1)</script><img src=x onerror=alert(2)>',
            '[click](javascript:evil) | col2 | # heading **bold**',
            f'bidi\u202eoverride\u0085nel sk-{_CANARY}123456 Bearer {_CANARY}ABCDEF',
            f'api_key={_CANARY} https://user:{_CANARY}@example.com/p C:\\Users\\{_CANARY}\\k /etc/{_CANARY}',
        ]
        injected = _rehash(
            summary, "summary_sha256",
            disclosures={**summary["disclosures"], "non_claims": [*summary["disclosures"]["non_claims"], *hostile_claims]},
        )
        before = deepcopy(injected)
        with patch.object(os, "environ", _StrictNoEnv()):
            md = render_weekly_review_markdown(injected)
            html = render_weekly_review_html(injected)
        self.assertEqual(injected, before)

        for rendered in (md, html):
            self.assertNotIn("\r", rendered)
            self.assertTrue(rendered.endswith("\n"))
            self.assertNotIn("<script>", rendered)
            self.assertNotIn("<img ", rendered)
            self.assertNotIn("\u202e", rendered)
            self.assertNotIn("\u0085", rendered)
            self.assertNotIn(_CANARY, rendered)
            # Confidence counts present, NEVER rendered as win-rate percentage
            self.assertIn("confidence_low_count", rendered)
            self.assertIn("confidence_medium_count", rendered)
            self.assertIn("confidence_high_count", rendered)
            self.assertNotIn("%", rendered)
            # Mandatory non-causality / non-validity / uncalibrated confidence disclosures
            self.assertIn("causality", rendered)
            self.assertIn("uncalibrated", rendered)
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("[click](javascript:", md)
        self.assertIn("凭证已隐藏", md)
        self.assertIn("凭证已隐藏", html)
        self.assertIn("本地路径已隐藏", html)

    # ------------------------------------------------------------------
    # 8. publish_weekly_review: pre-write, clock, reserved devices, non-overwrite & staging cleanup
    # ------------------------------------------------------------------
    def test_08_publish_prewrite_clock_non_overwrite_and_staging_cleanup(self):
        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p1")
        _seed_eval(self.review, proto, cal, "p1")

        # Invalid clock / generated_at combinations -> exact error code, zero archive_dir creation
        clock_cases = [
            ({"generated_at": "bad_ts"}, "weekly_review_clock_invalid"),
            ({"generated_at": "2026-11-13T08:00:00+00:00"}, "weekly_review_clock_invalid"),
            ({"generated_at": _StrSub(_AS_OF)}, "weekly_review_clock_invalid"),
            ({"generated_at": "2026-11-13T07:59:59.999999Z"}, "weekly_review_clock_regressed"),
            ({"clock": "not_callable"}, "weekly_review_clock_invalid"),
            ({"clock": lambda: _AS_OF, "generated_at": _AS_OF}, "weekly_review_clock_invalid"),
            ({"clock": lambda: datetime(2026, 11, 13, 8, 0, 0)}, "weekly_review_clock_invalid"),  # naive
            ({"clock": lambda: datetime(2026, 11, 13, 16, 0, 0, tzinfo=timezone(timedelta(hours=8)))},
             "weekly_review_clock_invalid"),  # non-UTC
            ({"clock": lambda: _StrSub(_AS_OF)}, "weekly_review_clock_invalid"),
            ({"clock": lambda: (_ for _ in ()).throw(RuntimeError(_CANARY))}, "weekly_review_clock_invalid"),
            ({"clock": lambda: datetime(2026, 11, 13, 7, 59, 59, tzinfo=timezone.utc)},
             "weekly_review_clock_regressed"),
        ]
        for kwargs, code in clock_cases:
            with self.subTest(clock_case=code, kwargs=str(kwargs)):
                with self.assertRaisesRegex(ValueError, f"^{code}$") as ctx:
                    publish_weekly_review(self.review, self.archive, "rep_clock",
                                          week_monday=_WEEK, as_of=_AS_OF, **kwargs)
                self.assertNotIn(_CANARY, str(ctx.exception))
                self.assertFalse(self.archive.exists())

        # Reserved device names, trailing dot on Windows, overlap paths, UNC
        bad_targets = [
            (self.archive, "CON"), (self.archive, "NUL"), (self.archive, "COM1"),
            (self.archive, "LPT9"), (self.archive, "con.txt"),
            (self.review, "rep_overlap"), (self.review / "sub", "rep_sub"),
            (self.root, "rep_parent"), (r"\\server\share", "rep_unc"), ("//server/share", "rep_unc2"),
        ]
        if os.name == "nt":
            bad_targets.append((self.archive, "rep_dot."))
        for arch, rid in bad_targets:
            with self.subTest(arch=str(arch), rid=rid):
                with self.assertRaisesRegex(ValueError, "^weekly_review_publish_invalid$"):
                    publish_weekly_review(self.review, arch, rid, week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        self.assertFalse(self.archive.exists())

        # Dynamic UTC datetime clock succeeds
        manifest = publish_weekly_review(
            self.review, self.archive, "rep_dt_clock",
            week_monday=_WEEK, as_of=_AS_OF,
            clock=lambda: datetime(2026, 11, 13, 8, 5, 0, tzinfo=timezone.utc),
        )
        validate_weekly_review_manifest(manifest)
        self.assertEqual(manifest["generated_at"], "2026-11-13T08:05:00.000000Z")

        # Existing target (dir, regular file, real & dangling NTFS junction) -> weekly_review_report_exists, zero mutation
        rep_dir = self.archive / "rep_dt_clock"
        before_sigs = {p.name: _file_sig(p) for p in rep_dir.iterdir()}
        with self.assertRaisesRegex(ValueError, "^weekly_review_report_exists$"):
            publish_weekly_review(self.review, self.archive, "rep_dt_clock",
                                  week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        self.assertEqual({p.name: _file_sig(p) for p in rep_dir.iterdir()}, before_sigs)

        blocking_file = self.archive / "rep_file_exists"
        blocking_file.write_bytes(b"immutable")
        sig_bf = _file_sig(blocking_file)
        with self.assertRaisesRegex(ValueError, "^weekly_review_report_exists$"):
            publish_weekly_review(self.review, self.archive, "rep_file_exists",
                                  week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        self.assertEqual(_file_sig(blocking_file), sig_bf)

        if os.name == "nt":
            for label, target in (("live_junc", rep_dir), ("dangling_junc", self.root / "missing_j")):
                jpath = self.archive / label
                _mk_junction(jpath, target)
                try:
                    with self.assertRaisesRegex(ValueError, "^weekly_review_report_exists$"):
                        publish_weekly_review(self.review, self.archive, label,
                                              week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
                finally:
                    jpath.rmdir()

        # Staging failure cleans up .staging-* completely
        with patch("market_intel.review.summary._weekly_rename_noreplace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "^weekly_review_publish_invalid$"):
                publish_weekly_review(self.review, self.archive, "rep_fail_rename",
                                      week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        self.assertFalse((self.archive / "rep_fail_rename").exists())
        self.assertEqual(list(self.archive.glob(".staging-*")), [])

    # ------------------------------------------------------------------
    # 9. Read-only verifier: rerender tamper, extra/missing files, junctions, JSON bombs & ledger drift
    # ------------------------------------------------------------------
    def test_09_verify_archive_readonly_tamper_junctions_and_ledger_drift(self):
        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p1")
        _seed_commit(self.review, proto, cal, "p2")
        _seed_eval(self.review, proto, cal, "p1", close_p="105",
                   as_of="2026-11-13T07:45:00Z", calculated_at="2026-11-13T07:50:00Z")

        manifest = publish_weekly_review(self.review, self.archive, "rep_v",
                                         week_monday=_WEEK, as_of=_AS_OF, generated_at=_AS_OF)
        rep_dir = self.archive / "rep_v"
        arch_sigs = {p.name: _file_sig(p) for p in rep_dir.iterdir()}
        db_sigs = {
            LEDGER_FILENAME: _file_sig(self.review / LEDGER_FILENAME),
            RESULTS_LEDGER_FILENAME: _file_sig(self.review / RESULTS_LEDGER_FILENAME),
        }

        # Strictly read-only, zero os.environ reads
        with patch.object(os, "environ", _StrictNoEnv()):
            v_with = verify_weekly_review_archive(self.archive, "rep_v", review_dir=self.review)
            v_without = verify_weekly_review_archive(self.archive, "rep_v")
        validate_weekly_review_verification(v_with)
        validate_weekly_review_verification(v_without)
        self.assertIs(v_with["ledger_recomputed"], True)
        self.assertIs(v_without["ledger_recomputed"], False)
        self.assertEqual({p.name: _file_sig(p) for p in rep_dir.iterdir()}, arch_sigs)
        self.assertEqual({k: _file_sig(self.review / k) for k in db_sigs}, db_sigs)

        # Appending a future R06 revision (calculated_at > as_of) does NOT break historical point-in-time replay
        _seed_eval(self.review, proto, cal, "p1", close_p="90", ordinal=2,
                   as_of=_AS_OF, calculated_at="2026-11-13T09:00:00Z")
        v_after_future_rev = verify_weekly_review_archive(self.archive, "rep_v", review_dir=self.review)
        self.assertIs(v_after_future_rev["ledger_recomputed"], True)

        # Ledger drift: recording an evaluation for p2 at calculated_at <= as_of changes historical summary -> rejected!
        _seed_eval(self.review, proto, cal, "p2", close_p="108",
                   as_of="2026-11-13T07:45:00Z", calculated_at="2026-11-13T07:55:00Z")
        with self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
            verify_weekly_review_archive(self.archive, "rep_v", review_dir=self.review)
        # Archive alone without review_dir still passes
        self.assertIs(verify_weekly_review_archive(self.archive, "rep_v")["ledger_recomputed"], False)

        # Tamper report.html AND recompute manifest hashes -> caught by deterministic rerender parity!
        orig_files = {p.name: p.read_bytes() for p in rep_dir.iterdir()}
        for target_key, fname in (("report_html", "report.html"), ("report_md", "report.md")):
            tampered = orig_files[fname] + b"<!-- tampered -->\n"
            (rep_dir / fname).write_bytes(tampered)
            new_m = _rehash(
                manifest, "manifest_sha256",
                artifacts={
                    **manifest["artifacts"],
                    target_key: {"filename": fname, "sha256": sha256(tampered).hexdigest(), "size_bytes": len(tampered)},
                },
            )
            (rep_dir / "manifest.json").write_bytes(canonical_json(new_m).encode("utf-8"))
            with self.subTest(rerender_tamper=fname), self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
                verify_weekly_review_archive(self.archive, "rep_v")
            for k, v in orig_files.items():
                (rep_dir / k).write_bytes(v)

        # Non-canonical JSON (pretty-printed summary.json or manifest.json) rejected
        (rep_dir / "manifest.json").write_bytes(json.dumps(manifest, indent=2).encode("utf-8"))
        with self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
            verify_weekly_review_archive(self.archive, "rep_v")
        (rep_dir / "manifest.json").write_bytes(orig_files["manifest.json"])

        # Corrupt JSON inputs: BOM, duplicate key, NaN, -Infinity, recursion bomb, invalid UTF-8, 0 bytes, 8MiB+1
        bad_payloads = [
            b"\xef\xbb\xbf" + orig_files["manifest.json"],
            b'{"a":1,"a":2}',
            b'{"a":NaN}',
            b'{"a":-Infinity}',
            b"[" * 2500 + b"]" * 2500,
            b"\xff\xfe",
            b"",
            b" " * (8 * 1024 * 1024 + 1),
        ]
        for idx, blob in enumerate(bad_payloads):
            (rep_dir / "summary.json").write_bytes(blob)
            with self.subTest(bad_json=idx), self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
                verify_weekly_review_archive(self.archive, "rep_v")
        (rep_dir / "summary.json").write_bytes(orig_files["summary.json"])

        # NTFS junction attacks: report_dir itself, artifact replaced by junction, extra junction, review_dir junction
        if os.name == "nt":
            for label, target in (("live", rep_dir), ("dangling", self.root / "no_such_dir")):
                j_rep = self.archive / f"jrep_{label}"
                _mk_junction(j_rep, target)
                try:
                    with self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
                        verify_weekly_review_archive(self.archive, f"jrep_{label}")
                finally:
                    j_rep.rmdir()

            # Replace report.md with a junction
            (rep_dir / "report.md").unlink()
            _mk_junction(rep_dir / "report.md", self.root / "no_such_file")
            try:
                with self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
                    verify_weekly_review_archive(self.archive, "rep_v")
            finally:
                (rep_dir / "report.md").rmdir()
                (rep_dir / "report.md").write_bytes(orig_files["report.md"])

            # Junction as review_dir
            j_rev = self.root / "j_review"
            _mk_junction(j_rev, self.review)
            try:
                with self.assertRaisesRegex(ValueError, "^weekly_review_verification_invalid$"):
                    verify_weekly_review_archive(self.archive, "rep_v", review_dir=j_rev)
            finally:
                j_rev.rmdir()

    # ------------------------------------------------------------------
    # 10. Independent verification of checked-in docs/review-samples/synthetic-weekly-review-demo
    # ------------------------------------------------------------------
    def test_10_checked_in_synthetic_weekly_review_demo_independent_audit(self):
        samples_root = _REPO_ROOT / "docs" / "review-samples"
        demo_dir = samples_root / "synthetic-weekly-review-demo"
        self.assertEqual(
            {p.name for p in demo_dir.iterdir()},
            {"manifest.json", "summary.json", "report.md", "report.html"},
        )
        before_sigs = {p.name: _file_sig(p) for p in demo_dir.iterdir()}
        with patch.object(os, "environ", _StrictNoEnv()):
            verif = verify_weekly_review_archive(samples_root, "synthetic-weekly-review-demo")
        validate_weekly_review_verification(verif)
        self.assertEqual({p.name: _file_sig(p) for p in demo_dir.iterdir()}, before_sigs)
        self.assertIs(verif["rerender_parity_verified"], True)
        self.assertIs(verif["ledger_recomputed"], False)
        self.assertEqual(verif["total_predictions"], 3)
        self.assertEqual(verif["independent_event_families"], 1)

        manifest = json.loads((demo_dir / "manifest.json").read_text(encoding="utf-8"))
        summary = json.loads((demo_dir / "summary.json").read_text(encoding="utf-8"))
        md = (demo_dir / "report.md").read_text(encoding="utf-8")
        html = (demo_dir / "report.html").read_text(encoding="utf-8")
        self.assertIs(manifest["has_synthetic"], True)
        self.assertIs(manifest["has_real"], False)
        self.assertEqual(summary["synthetic_predictions_count"], 3)
        self.assertEqual(summary["real_predictions_count"], 0)
        for text in (md, html):
            self.assertNotIn("\r", text)
            self.assertIn("is_synthetic=true", text.replace("\\", ""))
            self.assertIn("causality", text)
            self.assertIn("uncalibrated", text)
            self.assertNotIn("%", text)

    # ------------------------------------------------------------------
    # 11. Zero-env pure-Python CLI (all 3 commands, malformed flags, real subprocess)
    # ------------------------------------------------------------------
    def test_11_cli_zero_env_pure_python_and_real_subprocess(self):
        proto = _make_protocol()
        cal = _make_calendar()
        _seed_commit(self.review, proto, cal, "p1")
        _seed_eval(self.review, proto, cal, "p1", close_p="105",
                   as_of="2026-11-12T08:00:00Z", calculated_at="2026-11-12T08:01:00Z")
        _seed_eval(self.review, proto, cal, "p1", close_p="109", ordinal=2,
                   as_of="2026-11-12T08:00:00Z", calculated_at="2026-11-12T08:02:00Z")

        def invoke(argv):
            out, err = StringIO(), StringIO()
            with (
                patch.object(os, "environ", _StrictNoEnv()),
                patch("argparse.ArgumentParser", side_effect=AssertionError("argparse forbidden")),
                patch("getopt.getopt", side_effect=AssertionError("getopt forbidden")),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli.main(argv)
            return code, out.getvalue(), err.getvalue()

        # Publish via CLI with = syntax and revision policy
        pub_argv = [
            "publish-weekly-review",
            f"--review-dir={self.review}",
            "--archive-dir", str(self.archive),
            "--report-id", "cli_rep_1",
            "--week-monday", _WEEK,
            "--as-of", _AS_OF,
            "--display-timezone", "UTC",
            "--revision-policy", "first_evaluation_only",
            "--generated-at", _AS_OF,
        ]
        code, out, err = invoke(pub_argv)
        self.assertEqual((code, err), (0, ""))
        manifest = json.loads(out)
        validate_weekly_review_manifest(manifest)
        self.assertEqual(manifest["revision_policy"], "first_evaluation_only")
        self.assertEqual(manifest["display_timezone"], "UTC")

        # Summarize in json/markdown/html -> byte parity with published archive artifacts
        base_sum = [
            "summarize-weekly-review",
            "--review-dir", str(self.review),
            "--week-monday", _WEEK,
            "--as-of", _AS_OF,
            "--display-timezone", "UTC",
            "--revision-policy", "first_evaluation_only",
        ]
        for fmt, fname in (("json", "summary.json"), ("markdown", "report.md"), ("html", "report.html")):
            code, out, err = invoke([*base_sum, "--format", fmt])
            self.assertEqual((code, err), (0, ""))
            archived = (self.archive / "cli_rep_1" / fname).read_text(encoding="utf-8")
            if fmt == "json":
                self.assertEqual(out.rstrip("\n"), archived)
                self.assertEqual(json.loads(out)["revision_recalculations_applied_count"], 0)
            else:
                self.assertEqual(out, archived)

        # Verify with and without --review-dir
        for extra_args, expected_recomp in (([], False), (["--review-dir", str(self.review)], True)):
            code, out, err = invoke([
                "verify-weekly-review", "--archive-dir", str(self.archive),
                "--report-id", "cli_rep_1", *extra_args,
            ])
            self.assertEqual((code, err), (0, ""))
            verif = json.loads(out)
            validate_weekly_review_verification(verif)
            self.assertIs(verif["ledger_recomputed"], expected_recomp)

        # Help flags (--help / -h) on all 3 commands
        for cmd in ("summarize-weekly-review", "publish-weekly-review", "verify-weekly-review"):
            for hflag in ("--help", "-h"):
                code, out, err = invoke([cmd, hflag])
                self.assertEqual((code, err), (0, ""))
                self.assertIn(cmd, out)

        # Malformed CLI inputs -> exit 1, safe JSON stderr, zero canary / path echo
        bad_invocations = [
            ([*base_sum, "--as-of", _AS_OF], "weekly_review_invalid"),  # duplicate flag
            ([*base_sum, "--format=json", "--format", "html"], "weekly_review_invalid"),  # mixed dup
            ([*base_sum, "--format", _CANARY], "weekly_review_invalid"),
            ([*base_sum, f"--{_CANARY}", "1"], "weekly_review_invalid"),
            ([*base_sum, "--format"], "weekly_review_invalid"),  # missing value
            ([*base_sum, "--format="], "weekly_review_invalid"),  # empty value
            ([*base_sum, "--format", "--help"], "weekly_review_invalid"),
            (["summarize-weekly-review", "--help", f"--{_CANARY}"], "weekly_review_invalid"),
            (["summarize-weekly-review", "--help", "-h"], "weekly_review_invalid"),
            ([*base_sum, "extra_positional"], "weekly_review_invalid"),
            (["summarize-weekly-review", _StrSub("--help")], "weekly_review_invalid"),
            (["summarize-weekly-review", 123], "weekly_review_invalid"),
            (pub_argv, "weekly_review_publish_invalid"),  # duplicate publish -> exists
            (["publish-weekly-review", "--review-dir", str(self.review), "--archive-dir", str(self.archive),
              "--report-id", "rep_reg", "--week-monday", _WEEK, "--as-of", _AS_OF,
              "--generated-at", "2026-11-13T07:59:59Z"], "weekly_review_publish_invalid"),
            (["verify-weekly-review", "--archive-dir", str(self.archive), "--report-id", "CON"],
             "weekly_review_verification_invalid"),
            (["verify-weekly-review", "--archive-dir", str(self.archive)],
             "weekly_review_verification_invalid"),  # missing required --report-id
            (["verify-weekly-review", "--archive-dir", str(self.archive), "--report-id", "cli_rep_1", "pos"],
             "weekly_review_verification_invalid"),
        ]
        for idx, (argv, reason) in enumerate(bad_invocations):
            with self.subTest(bad_cli=idx):
                code, out, err = invoke(argv)
                self.assertEqual((code, out), (1, ""))
                payload = json.loads(err)
                self.assertEqual(payload, {"status": "failed", "error_type": "ValueError", "reason": reason})
                self.assertNotIn(_CANARY, err)
                self.assertNotIn(str(self.root), err)

        # Real subprocess tests (exit 0 & exit 1) with DEEPSEEK_API_KEY stripped
        env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        env["PYTHONPATH"] = str(_REPO_ROOT / "src")
        for argv, expected_rc in (
            ([*base_sum, "--format", "json"], 0),
            (["publish-weekly-review", "--review-dir", str(self.review), "--archive-dir", str(self.archive),
              "--report-id", "subproc_rep", "--week-monday", _WEEK, "--as-of", _AS_OF, "--generated-at", _AS_OF], 0),
            (["verify-weekly-review", "--archive-dir", str(self.archive), "--report-id", "subproc_rep",
              "--review-dir", str(self.review)], 0),
            (["verify-weekly-review", "--archive-dir", str(self.archive), "--report-id", "nonexistent_rep"], 1),
        ):
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "market_intel", *argv],
                capture_output=True, encoding="utf-8", env=env, check=False,
            )
            self.assertEqual(proc.returncode, expected_rc, proc.stderr or proc.stdout)
            if expected_rc == 0:
                self.assertEqual(proc.stderr, "")
                self.assertIsInstance(json.loads(proc.stdout), dict)
            else:
                self.assertEqual(proc.stdout, "")
                self.assertEqual(json.loads(proc.stderr)["reason"], "weekly_review_verification_invalid")


if __name__ == "__main__":
    unittest.main()
