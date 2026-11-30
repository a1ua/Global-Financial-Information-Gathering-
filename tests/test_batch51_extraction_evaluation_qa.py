"""Independent adversarial QA suite for Batch51 (QA-B51)."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.extraction_evaluation import (
    EVAL_SPLITS,
    GATE_BLOCKING_REASONS,
    GATE_STATUSES,
    SUPPORT_VERDICTS,
    validate_extraction_evaluation_report,
    validate_extraction_label_set,
    validate_support_review_input,
    validate_support_review_verification,
)
from market_intel.llm.deepseek import DeepSeekTransport
from market_intel.ops.candidate_snapshot import INPUTS_FILE, MANIFEST_FILE
from market_intel.pipeline.process import evaluation
from test_deepseek import FakeResponse, completion
import test_extraction_runner as extraction_fixtures


_NOTE_CANARY = "QA_B51_PRIVATE_NOTE <script>alert(1)</script> [x](javascript:1)"
_QUOTE_CANARY = "QA_B51_SOURCE_QUOTE_😀_引文"
_RAW_BODY_CANARY = "QA_B51_FULL_RAW_BODY_SECRET"
_CANARY_VALUE = "QA_B51_UNTRUSTED_CANARY_VALUE"
_ENV_KEY_CANARY = "sk-qa-b51-never-read-or-leak-canary-99999"
_IDENTITY = ("index", "event_id", "event_version_id", "raw_item_id", "content_sha256")
_EXECUTED_AT = "2026-11-29T12:00:00Z"
_REVIEWED_AT = "2026-11-29T12:00:00Z"


class _DictSub(dict):
    pass


class _ListSub(list):
    pass


class _StrSub(str):
    pass


class _StrictNoEnv(dict):
    def _boom(self, *_args, **_kwargs):
        raise AssertionError("os.environ access is strictly forbidden")

    __getitem__ = get = __contains__ = __iter__ = keys = items = values = copy = _boom


def _sha(path):
    return sha256(path.read_bytes()).hexdigest()


def _write_json(path, payload):
    path.write_bytes(canonical_json(payload).encode("utf-8"))


def _wire_for(status, *, category="macro", markets=None, relation="reports"):
    if status == "model_failed":
        raise TimeoutError("offline fake timeout")
    if status == "abstained":
        return extraction_fixtures._wire(
            "", abstain=True, abstain_reason="missing evidence",
            title="", fact_summary="", markets=[],
        )
    return extraction_fixtures._wire(
        "nonexistent quote" if status == "quarantined" else _QUOTE_CANARY,
        category=category,
        markets=["A", "US"] if markets is None else markets,
        relation=relation,
    )


def _make_junction(link, target):
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(f"mklink /J failed: {proc.stderr}")
        return lambda: link.rmdir() if link.exists() or link.is_symlink() or _is_reparse(link) else None
    link.symlink_to(target, target_is_directory=True)
    return lambda: link.unlink(missing_ok=True)


def _is_reparse(path):
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


class Batch51ExtractionEvaluationQATests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(prefix="qa b51 # 评测 ")))
        self.case_index = 0
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("real network call forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def _prepare(
        self,
        statuses=("accepted",),
        *,
        mode="mock",
        synthetic=(),
        split="validation",
        abstain=(),
        expected_markets=None,
        expected_category="macro",
        expected_relation="reports",
        wire_markets=None,
    ):
        self.case_index += 1
        self.root = self.temp / f"case_{self.case_index}"
        self.root.mkdir()
        self.workspace = self.root / "workspace"
        self.source = self.root / "source"
        self.replay = self.root / "replay"
        self.result_file = self.root / "result.json"
        self.labels_file = self.root / "labels.json"
        self.review_file = self.root / "review.json"
        bundles = [
            extraction_fixtures.ExtractionRunnerTests.bundle(
                self,
                f"qa51_{i}",
                text=f"{_RAW_BODY_CANARY} 前缀😀{_QUOTE_CANARY} 编号{i}",
                synthetic=i in synthetic,
            )
            for i in range(1, len(statuses) + 1)
        ]
        extraction_fixtures.ExtractionRunnerTests.make_replay(self, *bundles)
        step_iter = iter(statuses)
        if mode == "live":
            def fake_open(_request, **_kwargs):
                wire = _wire_for(next(step_iter), markets=wire_markets)
                return FakeResponse(completion(choices=[{
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(wire, ensure_ascii=False)},
                }]))
            transport = DeepSeekTransport(
                extraction_fixtures.FAKE_KEY, opener=SimpleNamespace(open=fake_open),
            )
        else:
            def transport(_request, _timeout):
                return extraction_fixtures._response(_wire_for(next(step_iter), markets=wire_markets))

        self.result = extraction_fixtures.ExtractionRunnerTests.run_extract(
            self,
            run_id="qa_run_51",
            mode=mode,
            allow_live=mode == "live",
            allow_synthetic_live=mode == "live" and bool(synthetic),
            transport=transport,
            output_path=self.result_file,
        )
        self.assertEqual(tuple(item["status"] for item in self.result["results"]), statuses)
        self.labels = {
            "schema_version": "extraction-label-set/0.1",
            "label_set_id": "qa_set_51",
            "dataset_version": "qa_ds_51",
            "split": split,
            "annotator_id": "qa_annotator_51",
            "created_at": _REVIEWED_AT,
            "input_manifest_sha256": self.result["input_manifest_sha256"],
            "replay_sha256": self.result["replay_sha256"],
            "labels": [],
        }
        for item in self.result["results"]:
            is_abstain = item["index"] in abstain
            self.labels["labels"].append({
                **{k: item[k] for k in _IDENTITY},
                "expected_abstain": is_abstain,
                "expected_category": None if is_abstain else expected_category,
                "expected_markets": [] if is_abstain else (["US", "A"] if expected_markets is None else list(expected_markets)),
                "expected_relation": None if is_abstain else expected_relation,
            })
        _write_json(self.labels_file, self.labels)

    def _write_review(self, verdicts=None, *, reviewed_at=_REVIEWED_AT, note=_NOTE_CANARY):
        verdicts = {} if verdicts is None else verdicts
        entries = []
        for item in self.result["results"]:
            if item["index"] not in verdicts:
                continue
            proposal = item["proposal"]
            entries.append({
                **{k: item[k] for k in _IDENTITY},
                "locator_start": proposal["locator"]["start"],
                "locator_end": proposal["locator"]["end"],
                "quote_sha256": sha256(proposal["quote"].encode("utf-8")).hexdigest(),
                "verdict": verdicts[item["index"]],
                "review_note": note,
            })
        payload = {
            "schema_version": "extraction-support-review-input/0.1",
            "review_id": "qa_review_51",
            "reviewer_id": "qa_reviewer_51",
            "reviewed_at": reviewed_at,
            "run_id": self.result["run_id"],
            "result_sha256": _sha(self.result_file),
            "reviews": entries,
        }
        _write_json(self.review_file, payload)
        return payload

    def _assert_no_leaks(self, *blobs):
        secrets = (
            str(self.temp), self.temp.name, _NOTE_CANARY, _QUOTE_CANARY,
            _RAW_BODY_CANARY, _CANARY_VALUE, _ENV_KEY_CANARY, extraction_fixtures.FAKE_KEY,
        )
        for blob in blobs:
            for secret in secrets:
                self.assertNotIn(secret, blob)

    def _run_subprocess(self, *args, extra_env=None):
        env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", *map(str, args)],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )

    def test_01_frozen_constants_and_exact_field_counts_across_all_four_validators(self):
        self.assertEqual(EVAL_SPLITS, ("dev", "validation"))
        self.assertEqual(
            SUPPORT_VERDICTS,
            ("supported", "partially_supported", "unsupported", "contradicted_or_hallucinated"),
        )
        self.assertEqual(len(GATE_BLOCKING_REASONS), 8)
        self.assertEqual(len(GATE_STATUSES), 4)

        self._prepare(("accepted", "accepted"))
        review = self._write_review({1: "supported", 2: "partially_supported"})
        verified = evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )

        # Verify exact field counts mandated by frozen contract v0.1
        self.assertEqual(len(self.labels), 9)
        self.assertEqual(len(self.labels["labels"][0]), 9)
        self.assertEqual(len(review), 7)
        self.assertEqual(len(review["reviews"][0]), 10)
        self.assertEqual(len(verified), 19)
        self.assertEqual(len(verified["verdict_counts"]), 4)
        self.assertEqual(len(report), 29)
        self.assertEqual(len(report["support_review"]), 12)
        self.assertEqual(len(report["per_item_diagnostics"][0]), 19)
        self.assertEqual(len(report["gate_assessment"]), 5)

        cases = (
            (validate_extraction_label_set, self.labels, [(), ("labels", 0)]),
            (validate_support_review_input, review, [(), ("reviews", 0)]),
            (validate_support_review_verification, verified, [(), ("verdict_counts",)]),
            (
                validate_extraction_evaluation_report,
                report,
                [
                    (), ("label_counts",), ("outcome_counts",), ("accuracy_counts",),
                    ("rates_bps",), ("support_review",), ("support_review", "verdict_counts"),
                    ("per_item_diagnostics", 0), ("gate_assessment",),
                ],
            ),
        )
        for validator, valid, object_paths in cases:
            # Non-dict top-level & dict subclass rejected
            for bad_top in (None, [], "str", 123, _DictSub(valid)):
                with self.assertRaises(ContractError):
                    validator(bad_top)
            for path in object_paths:
                # Missing each key, adding extra key, dict subclass, str-subclass key
                sample = deepcopy(valid)
                target = sample
                for step in path:
                    target = target[step]
                keys = list(target.keys())
                for key in keys:
                    mutated = deepcopy(valid)
                    obj = mutated
                    for step in path:
                        obj = obj[step]
                    del obj[key]
                    with self.subTest(validator=validator.__name__, path=path, missing=key):
                        with self.assertRaises(ContractError):
                            validator(mutated)
                # Extra key
                extra = deepcopy(valid)
                obj = extra
                for step in path:
                    obj = obj[step]
                obj["unexpected_extra_key"] = 1
                with self.assertRaises(ContractError):
                    validator(extra)
                # Str-subclass key
                subkey = deepcopy(valid)
                obj = subkey
                for step in path:
                    obj = obj[step]
                first_key = keys[0]
                first_val = obj.pop(first_key)
                obj[_StrSub(first_key)] = first_val
                with self.assertRaises(ContractError):
                    validator(subkey)
                # Dict subclass on nested object
                if path:
                    subdict = deepcopy(valid)
                    parent = subdict
                    for step in path[:-1]:
                        parent = parent[step]
                    parent[path[-1]] = _DictSub(parent[path[-1]])
                    with self.assertRaises(ContractError):
                        validator(subdict)

    def test_02_strict_types_timestamps_hashes_surrogates_control_chars_and_zero_mutation(self):
        self._prepare(("accepted", "abstained"), abstain=(2,))
        review = self._write_review({1: "supported"})
        verified = evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )

        bad_timestamps = (
            "٢٠٢٦-11-29T12:00:00Z",
            "2026-11-29T12:00:00+00:00",
            "2026-11-29T12:00:00+08:00",
            "2026-11-29T12:00:00z",
            "2026-11-29 12:00:00Z",
            "2026-11-29T12:00:00Z ",
            "2026-11-29T12:00:00Z\n",
            "2026-02-30T12:00:00Z",
            "2026-11-29T12:00:00.1234567Z",
            _StrSub("2026-11-29T12:00:00Z"),
        )
        for ts in bad_timestamps:
            for validator, base, field in (
                (validate_extraction_label_set, self.labels, ("created_at",)),
                (validate_support_review_input, review, ("reviewed_at",)),
                (validate_support_review_verification, verified, ("reviewed_at",)),
                (validate_extraction_evaluation_report, report, ("executed_at",)),
                (validate_extraction_evaluation_report, report, ("support_review", "reviewed_at")),
            ):
                mutated = deepcopy(base)
                t = mutated
                for k in field[:-1]:
                    t = t[k]
                t[field[-1]] = ts
                with self.assertRaises(ContractError) as ctx:
                    validator(mutated)
                self._assert_no_leaks(str(ctx.exception))

        bad_hashes = ("A" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n", "g" * 64, _StrSub("a" * 64), 123)
        for digest in bad_hashes:
            for validator, base, field in (
                (validate_extraction_label_set, self.labels, ("input_manifest_sha256",)),
                (validate_extraction_label_set, self.labels, ("replay_sha256",)),
                (validate_extraction_label_set, self.labels, ("labels", 0, "content_sha256")),
                (validate_support_review_input, review, ("result_sha256",)),
                (validate_support_review_input, review, ("reviews", 0, "quote_sha256")),
                (validate_support_review_verification, verified, ("support_review_sha256",)),
                (validate_extraction_evaluation_report, report, ("label_set_sha256",)),
            ):
                mutated = deepcopy(base)
                t = mutated
                for k in field[:-1]:
                    t = t[k]
                t[field[-1]] = digest
                with self.assertRaises(ContractError):
                    validator(mutated)

        # Control characters, surrogates, whitespace-only, and length bounds on review_note
        valid_300 = deepcopy(review)
        valid_300["reviews"][0]["review_note"] = "n" * 300
        validate_support_review_input(valid_300)

        for bad_note in (
            "", "   ", "\u3000", "n" * 301,
            _CANARY_VALUE + "\x00", _CANARY_VALUE + "\t", _CANARY_VALUE + "\n",
            _CANARY_VALUE + "\r", _CANARY_VALUE + "\x1f", _CANARY_VALUE + "\x7f",
            "ok\ud800", "ok\udfff", _StrSub("ok"),
        ):
            mutated = deepcopy(review)
            mutated["reviews"][0]["review_note"] = bad_note
            with self.assertRaises(ContractError) as ctx:
                validate_support_review_input(mutated)
            self._assert_no_leaks(str(ctx.exception))

        # Bool masquerading as int on every int field; 0/1 masquerading as bool on every bool field
        bool_as_int_targets = (
            (validate_extraction_label_set, self.labels, ("labels", 0, "index"), True),
            (validate_support_review_input, review, ("reviews", 0, "index"), True),
            (validate_support_review_input, review, ("reviews", 0, "locator_start"), False),
            (validate_support_review_input, review, ("reviews", 0, "locator_end"), True),
            (validate_support_review_verification, verified, ("accepted_count",), True),
            (validate_support_review_verification, verified, ("reviewed_count",), True),
            (validate_support_review_verification, verified, ("unreviewed_count",), False),
            (validate_support_review_verification, verified, ("verdict_counts", "supported"), True),
            (validate_support_review_verification, verified, ("verdict_counts", "unsupported"), False),
            (validate_extraction_evaluation_report, report, ("denominator_total",), True),
            (validate_extraction_evaluation_report, report, ("label_counts", "expected_extract_count"), True),
            (validate_extraction_evaluation_report, report, ("outcome_counts", "accepted"), True),
            (validate_extraction_evaluation_report, report, ("outcome_counts", "quarantined"), False),
            (validate_extraction_evaluation_report, report, ("accuracy_counts", "category_exact_matches"), True),
            (validate_extraction_evaluation_report, report, ("rates_bps", "quarantine_rate_bps"), False),
            (validate_extraction_evaluation_report, report, ("support_review", "unsupported_or_contradicted_count"), False),
        )
        for validator, base, path, bad_val in bool_as_int_targets:
            mutated = deepcopy(base)
            t = mutated
            for k in path[:-1]:
                t = t[k]
            t[path[-1]] = bad_val
            with self.subTest(bool_as_int=path):
                with self.assertRaises(ContractError):
                    validator(mutated)

        int_as_bool_targets = (
            (validate_extraction_label_set, self.labels, ("labels", 0, "expected_abstain"), 0),
            (validate_extraction_label_set, self.labels, ("labels", 1, "expected_abstain"), 1),
            (validate_support_review_verification, verified, ("read_only",), 1),
            (validate_support_review_verification, verified, ("network_called",), 0),
            (validate_support_review_verification, verified, ("model_called",), 0),
            (validate_support_review_verification, verified, ("content_support_reviewed",), 1),
            (validate_extraction_evaluation_report, report, ("read_only",), 1),
            (validate_extraction_evaluation_report, report, ("is_synthetic",), 0),
            (validate_extraction_evaluation_report, report, ("mixed_test_data",), 0),
            (validate_extraction_evaluation_report, report, ("support_review", "provided"), 1),
            (validate_extraction_evaluation_report, report, ("per_item_diagnostics", 0, "abstain_decision_match"), 1),
            (validate_extraction_evaluation_report, report, ("per_item_diagnostics", 0, "category_match"), 1),
            (validate_extraction_evaluation_report, report, ("gate_assessment", "eligible_for_gate_evidence"), 0),
            (validate_extraction_evaluation_report, report, ("gate_assessment", "auto_closes_gate"), 0),
        )
        for validator, base, path, bad_val in int_as_bool_targets:
            mutated = deepcopy(base)
            t = mutated
            for k in path[:-1]:
                t = t[k]
            t[path[-1]] = bad_val
            with self.subTest(int_as_bool=path):
                with self.assertRaises(ContractError):
                    validator(mutated)

        # Zero mutation on valid inputs
        for validator, payload in (
            (validate_extraction_label_set, self.labels),
            (validate_support_review_input, review),
            (validate_support_review_verification, verified),
            (validate_extraction_evaluation_report, report),
        ):
            before = deepcopy(payload)
            validator(payload)
            self.assertEqual(payload, before)

    def test_03_bidirectional_invariants_on_label_set_and_support_review_input(self):
        self._prepare(("accepted", "accepted", "accepted"), abstain=(2,))
        review = self._write_review({1: "supported", 3: "unsupported"})
        # Non-consecutive strictly increasing indices (1, 3) are valid in support review input
        validate_support_review_input(review)

        # Label set bidirectional abstain invariants
        for changes in (
            # expected_abstain=True must have all 3 null/empty
            {"expected_category": "macro"},
            {"expected_markets": ["A"]},
            {"expected_relation": "reports"},
            {"expected_markets": _ListSub([])},
        ):
            mutated = deepcopy(self.labels)
            mutated["labels"][1].update(changes)
            with self.assertRaises(ContractError):
                validate_extraction_label_set(mutated)

        for changes in (
            # expected_abstain=False must have valid category, 1..3 unique markets, valid relation
            {"expected_category": None},
            {"expected_markets": []},
            {"expected_markets": ["A", "A"]},
            {"expected_markets": ["A", "US", "GLOBAL", "A"]},
            {"expected_markets": [_StrSub("A")]},
            {"expected_markets": _ListSub(["A"])},
            {"expected_relation": None},
        ):
            mutated = deepcopy(self.labels)
            mutated["labels"][0].update(changes)
            with self.assertRaises(ContractError):
                validate_extraction_label_set(mutated)

        # Index sequence & duplicate event_id/event_version_id on label set
        for mutate in (
            lambda d: d["labels"][0].update(index=0),
            lambda d: d["labels"][1].update(index=3),
            lambda d: d["labels"].reverse(),
            lambda d: d["labels"][1].update(event_id=d["labels"][0]["event_id"]),
            lambda d: d["labels"][1].update(event_version_id=d["labels"][0]["event_version_id"]),
        ):
            mutated = deepcopy(self.labels)
            mutate(mutated)
            with self.assertRaises(ContractError):
                validate_extraction_label_set(mutated)

        # Locator boundary checks on support review input
        valid_span = deepcopy(review)
        valid_span["reviews"][0].update(locator_start=500, locator_end=1500)
        validate_support_review_input(valid_span)

        for start, end in (
            (-1, 5), (5, 5), (6, 5), (500, 1501), (499, 1500), (0, 1001),
        ):
            mutated = deepcopy(review)
            mutated["reviews"][0].update(locator_start=start, locator_end=end)
            with self.subTest(locator=(start, end)):
                with self.assertRaises(ContractError):
                    validate_support_review_input(mutated)

        # Review index ordering & uniqueness
        for mutate in (
            lambda d: d["reviews"][0].update(index=0),
            lambda d: d["reviews"][1].update(index=11),
            lambda d: d["reviews"][1].update(index=1),
            lambda d: d["reviews"].reverse(),
            lambda d: d["reviews"][1].update(event_id=d["reviews"][0]["event_id"]),
            lambda d: d["reviews"][1].update(event_version_id=d["reviews"][0]["event_version_id"]),
        ):
            mutated = deepcopy(review)
            mutate(mutated)
            with self.assertRaises(ContractError):
                validate_support_review_input(mutated)

    def test_04_bidirectional_invariants_on_support_review_verification(self):
        self._prepare(("accepted", "accepted", "accepted"))
        self._write_review({1: "supported", 2: "partially_supported", 3: "unsupported"})
        verified = evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        self.assertEqual(verified["supported_rate_bps"], 3333)

        # Off-by-1 supported_rate_bps, counts mismatch, content_support_reviewed mismatch
        for changes in (
            {"supported_rate_bps": 3334},
            {"supported_rate_bps": 3332},
            {"supported_rate_bps": None},
            {"reviewed_count": 2},
            {"unreviewed_count": 1},
            {"accepted_count": 4},
            {"content_support_reviewed": False},
            {"status": "unverified"},
            {"read_only": False},
            {"network_called": True},
            {"model_called": True},
        ):
            mutated = deepcopy(verified)
            mutated.update(changes)
            with self.assertRaises(ContractError):
                validate_support_review_verification(mutated)

        # accepted_count == 0 MUST have content_support_reviewed == False and supported_rate_bps == None
        zero_valid = deepcopy(verified)
        zero_valid.update(
            accepted_count=0, reviewed_count=0, unreviewed_count=0,
            content_support_reviewed=False, supported_rate_bps=None,
            verdict_counts=dict.fromkeys(SUPPORT_VERDICTS, 0),
        )
        validate_support_review_verification(zero_valid)
        for bad in ({"content_support_reviewed": True}, {"supported_rate_bps": 0}):
            mutated = deepcopy(zero_valid)
            mutated.update(bad)
            with self.assertRaises(ContractError):
                validate_support_review_verification(mutated)

    def test_05_bidirectional_invariants_on_evaluation_report(self):
        self._prepare(("accepted", "abstained", "quarantined", "model_failed", "not_attempted"), abstain=(2,))
        self._write_review({1: "supported"})
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )

        # 1) real data with full_text_fixture in diagnostics MUST be rejected
        bad_fixture = deepcopy(report)
        bad_fixture["per_item_diagnostics"][0]["storage_policy"] = "full_text_fixture"
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(bad_fixture)

        # 2) mixed data with denominator_total < 2 MUST be rejected
        self._prepare(("accepted",))
        one_item_report = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        bad_mixed = deepcopy(one_item_report)
        bad_mixed.update(data_status="mixed", is_synthetic=False, mixed_test_data=True)
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(bad_mixed)

        # 3) reviewed_at < executed_at by 1 microsecond MUST be rejected in report validator
        bad_time = deepcopy(report)
        bad_time["support_review"]["reviewed_at"] = "2026-11-29T11:59:59.999999Z"
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(bad_time)

        # 4) Sequential stop invariants
        # Two model_failed
        two_fail = deepcopy(report)
        two_fail["per_item_diagnostics"][4].update(actual_status="model_failed", actual_reason_code="timeout")
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(two_fail)
        # not_attempted before model_failed
        early_na = deepcopy(report)
        early_na["per_item_diagnostics"][2].update(
            actual_status="not_attempted", actual_reason_code="stopped_after_prior_model_error",
        )
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(early_na)
        # model_failed with completed run_status
        bad_run_status = deepcopy(report)
        bad_run_status["run_status"] = "completed"
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(bad_run_status)

        # 5) expected_abstain=False & actual_status != "accepted" MUST have False (not None or True)
        for idx in (2, 3, 4):
            for field in ("category_match", "markets_match", "relation_match"):
                for wrong in (None, True):
                    mutated = deepcopy(report)
                    mutated["per_item_diagnostics"][idx][field] = wrong
                    with self.assertRaises(ContractError):
                        validate_extraction_evaluation_report(mutated)

        # 6) expected_abstain=True MUST have None (not False or True)
        for field in ("category_match", "markets_match", "relation_match"):
            for wrong in (False, True):
                mutated = deepcopy(report)
                mutated["per_item_diagnostics"][1][field] = wrong
                with self.assertRaises(ContractError):
                    validate_extraction_evaluation_report(mutated)

        # 7) Wrong reason codes for each status
        for idx, wrong_reason in (
            (0, "quote_not_found"),
            (1, "quote_not_found"),
            (2, "model_abstained_missing_evidence"),
            (3, "INVALID_UPPER"),
            (3, "a" * 81),
            (3, "ok\n"),
            (4, "model_abstained_missing_evidence"),
        ):
            mutated = deepcopy(report)
            mutated["per_item_diagnostics"][idx]["actual_reason_code"] = wrong_reason
            with self.assertRaises(ContractError):
                validate_extraction_evaluation_report(mutated)

        # 8) Tampered gate_assessment (unsorted, duplicate, missing, extra, gate_id, auto_closes_gate)
        reasons = report["gate_assessment"]["blocking_reasons"]
        self.assertGreaterEqual(len(reasons), 2)
        for gate_change in (
            {"gate_id": "G3"},
            {"auto_closes_gate": True},
            {"eligible_for_gate_evidence": True},
            {"gate_status": "needs_remediation"},
            {"blocking_reasons": list(reversed(reasons))},
            {"blocking_reasons": reasons + [reasons[0]]},
            {"blocking_reasons": reasons[:-1]},
            {"blocking_reasons": _ListSub(reasons)},
        ):
            mutated = deepcopy(report)
            mutated["gate_assessment"].update(gate_change)
            with self.assertRaises(ContractError):
                validate_extraction_evaluation_report(mutated)

        # 9) support_review.provided=False with leaked metadata or verdict
        unreviewed = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        for field, val in (
            ("review_id", "r1"), ("reviewer_id", "u1"),
            ("reviewed_at", _REVIEWED_AT), ("support_review_sha256", "a" * 64),
        ):
            mutated = deepcopy(unreviewed)
            mutated["support_review"][field] = val
            with self.assertRaises(ContractError):
                validate_extraction_evaluation_report(mutated)
        mutated = deepcopy(unreviewed)
        mutated["per_item_diagnostics"][0]["support_verdict"] = "supported"
        with self.assertRaises(ContractError):
            validate_extraction_evaluation_report(mutated)

    def test_06_full_denominator_and_zero_expected_extract_denominator_math(self):
        # Case A: expected_extract_count == 0 with denominator_total == 2 (all expected_abstain=True)
        # Contract 1.2 mandates 0-denominator rates MUST be None (null), NEVER 0!
        self._prepare(("abstained", "abstained"), abstain=(1, 2))
        all_abstain = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        self.assertEqual(all_abstain["denominator_total"], 2)
        self.assertEqual(all_abstain["label_counts"], {"expected_extract_count": 0, "expected_abstain_count": 2})
        self.assertEqual(all_abstain["rates_bps"]["abstain_decision_accuracy_bps"], 10000)
        self.assertEqual(all_abstain["rates_bps"]["quarantine_rate_bps"], 0)
        for field in (
            "category_accuracy_bps", "markets_exact_accuracy_bps",
            "relation_accuracy_bps", "full_field_accuracy_bps",
        ):
            with self.subTest(case="expected_extract_count_zero", field=field):
                self.assertIsNone(
                    all_abstain["rates_bps"][field],
                    f"{field} must be None when expected_extract_count == 0 (got {all_abstain['rates_bps'][field]!r})",
                )
                tampered_zero = deepcopy(all_abstain)
                tampered_zero["rates_bps"][field] = 0
                with self.assertRaises(ContractError):
                    validate_extraction_evaluation_report(tampered_zero)

        # Case B: 100% perfect model on 1 extractable (markets order-insensitive ["US","A"]==["A","US"]) + 1 abstain
        self._prepare(("accepted", "abstained"), abstain=(2,), wire_markets=["A", "US"], expected_markets=["US", "A"])
        perfect = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        self.assertEqual(perfect["rates_bps"]["abstain_decision_accuracy_bps"], 10000)
        for field in (
            "category_accuracy_bps", "markets_exact_accuracy_bps",
            "relation_accuracy_bps", "full_field_accuracy_bps",
        ):
            with self.subTest(case="perfect_extract_plus_abstain", field=field):
                self.assertEqual(
                    perfect["rates_bps"][field], 10000,
                    f"100% perfect model must score 10000 bps on {field} (got {perfect['rates_bps'][field]!r})",
                )

        # Case C: Mixed outcomes keeping abstained/quarantined/model_failed/not_attempted in expected_extract denominator
        self._prepare(("accepted", "abstained", "quarantined", "model_failed", "not_attempted"), abstain=(2,))
        mixed = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        self.assertEqual(mixed["rates_bps"]["abstain_decision_accuracy_bps"], 4000)  # 2 / 5
        self.assertEqual(mixed["rates_bps"]["quarantine_rate_bps"], 2000)            # 1 / 5
        for field in (
            "category_accuracy_bps", "markets_exact_accuracy_bps",
            "relation_accuracy_bps", "full_field_accuracy_bps",
        ):
            with self.subTest(case="mixed_full_denominator", field=field):
                self.assertEqual(
                    mixed["rates_bps"][field], 2500,  # 1 / 4 expected_extract_count
                    f"{field} must use expected_extract_count=4 denominator (got {mixed['rates_bps'][field]!r})",
                )

    def test_07_tamper_detection_toctou_and_non_accepted_review_rejection(self):
        self._prepare(("accepted", "abstained", "quarantined", "model_failed", "not_attempted"))
        valid_review = self._write_review({1: "supported"}, reviewed_at=_EXECUTED_AT)
        # Exact equal reviewed_at == executed_at is allowed
        verified = evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        self.assertEqual(verified["reviewed_count"], 1)

        # Review pointing to every non-accepted status + out-of-range index must be rejected
        for bad_idx in (2, 3, 4, 5):
            target = self.result["results"][bad_idx - 1]
            bad = deepcopy(valid_review)
            bad["reviews"][0].update({k: target[k] for k in _IDENTITY})
            _write_json(self.review_file, bad)
            with self.subTest(non_accepted_status=target["status"]):
                with self.assertRaisesRegex(ValueError, "^extraction_support_review_invalid$"):
                    evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
                with self.assertRaisesRegex(ValueError, "^extraction_evaluation_invalid$"):
                    evaluation.evaluate_extraction_run_files(
                        self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
                    )

        # Out-of-range index (6 > len(results)=5)
        oor = deepcopy(valid_review)
        oor["reviews"][0]["index"] = 6
        _write_json(self.review_file, oor)
        with self.assertRaisesRegex(ValueError, "^extraction_support_review_invalid$"):
            evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)

        # Tamper every binding field in support review
        for field, bad_val in (
            ("reviewed_at", "2026-11-29T11:59:59.999999Z"),
            ("run_id", "wrong_run"),
            ("result_sha256", "0" * 64),
        ):
            mutated = deepcopy(valid_review)
            mutated[field] = bad_val
            _write_json(self.review_file, mutated)
            with self.assertRaises(ValueError):
                evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)

        for field, bad_val in (
            ("event_id", "wrong_event"),
            ("event_version_id", "wrong_ev"),
            ("raw_item_id", "wrong_raw"),
            ("content_sha256", "0" * 64),
            ("locator_start", valid_review["reviews"][0]["locator_start"] + 1),
            ("locator_end", valid_review["reviews"][0]["locator_end"] - 1),
            ("quote_sha256", "0" * 64),
        ):
            mutated = deepcopy(valid_review)
            mutated["reviews"][0][field] = bad_val
            _write_json(self.review_file, mutated)
            with self.assertRaises(ValueError):
                evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)

        # Restore valid review; test 1-byte tamper of result and replay
        _write_json(self.review_file, valid_review)
        orig_result = self.result_file.read_bytes()
        self.result_file.write_bytes(orig_result + b" ")
        with self.assertRaises(ValueError):
            evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        with self.assertRaises(ValueError):
            evaluation.evaluate_extraction_run_files(
                self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
            )
        self.result_file.write_bytes(orig_result)

        # TOCTOU double-read protection on verify_support_review_file AND evaluate_extraction_run_files
        real_verify = evaluation.verify_extraction_run_file

        def swap_after_verify(*args):
            res = real_verify(*args)
            self.result_file.write_bytes(orig_result + b"\n")
            return res

        for fn in (
            lambda: evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file),
            lambda: evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file),
        ):
            self.result_file.write_bytes(orig_result)
            with patch.object(evaluation, "verify_extraction_run_file", side_effect=swap_after_verify):
                with self.assertRaises(ValueError):
                    fn()
        self.result_file.write_bytes(orig_result)

        # 1-byte tamper of replay inputs
        replay_inputs = self.replay / INPUTS_FILE
        orig_inputs = replay_inputs.read_bytes()
        replay_inputs.write_bytes(orig_inputs + b"\n")
        with self.assertRaises(ValueError):
            evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        with self.assertRaises(ValueError):
            evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        replay_inputs.write_bytes(orig_inputs)

    def test_08_file_limits_strict_json_unc_and_junctions_on_all_four_paths(self):
        self._prepare(("accepted",))
        self._write_review({1: "supported"})

        # Exact 1 MiB passes, 1 MiB + 1 fails for labels & support-review
        for path, runner in (
            (self.labels_file, lambda: evaluation.evaluate_extraction_run_files(
                self.replay, self.result_file, self.labels_file)),
            (self.review_file, lambda: evaluation.verify_support_review_file(
                self.replay, self.result_file, self.review_file)),
        ):
            orig = path.read_bytes()
            pad = 1024 * 1024 - len(orig)
            path.write_bytes(b" " * pad + orig)
            self.assertEqual(len(path.read_bytes()), 1024 * 1024)
            runner()
            path.write_bytes(b" " * (pad + 1) + orig)
            with self.assertRaises(ValueError):
                runner()
            # Invalid UTF-8, duplicate keys, NaN, -Infinity, non-object JSON, deep nesting
            for bad_bytes in (
                b"\xff\xfe",
                b"null",
                b"[]",
                b"[" * 500 + b"]" * 500,
                orig[:-1] + b',"schema_version":"x"}',
                b'{"a":NaN}',
                b'{"a":-Infinity}',
            ):
                path.write_bytes(bad_bytes)
                with self.assertRaises(ValueError):
                    runner()
            path.write_bytes(orig)

        # > 8 MiB result file fails
        orig_res = self.result_file.read_bytes()
        self.result_file.write_bytes(b" " * (8 * 1024 * 1024) + orig_res)
        with self.assertRaises(ValueError):
            evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        self.result_file.write_bytes(orig_res)

        # UNC paths on ALL 4 inputs
        for unc in (r"\\server\share\file.json", "//server/share/file.json", r"\\?\C:\file.json"):
            with self.assertRaises(ValueError):
                evaluation.verify_support_review_file(unc, self.result_file, self.review_file)
            with self.assertRaises(ValueError):
                evaluation.verify_support_review_file(self.replay, unc, self.review_file)
            with self.assertRaises(ValueError):
                evaluation.verify_support_review_file(self.replay, self.result_file, unc)
            with self.assertRaises(ValueError):
                evaluation.evaluate_extraction_run_files(self.replay, self.result_file, unc)

        # Real & dangling NTFS junctions on ALL 4 input paths
        target = self.root / "jtarget"
        target.mkdir()
        (target / "replay").mkdir()
        for fname in (MANIFEST_FILE, INPUTS_FILE):
            (target / "replay" / fname).write_bytes((self.replay / fname).read_bytes())
        (target / "result.json").write_bytes(self.result_file.read_bytes())
        (target / "labels.json").write_bytes(self.labels_file.read_bytes())
        (target / "review.json").write_bytes(self.review_file.read_bytes())

        junction = self.root / "junction_dir"
        cleanup = _make_junction(junction, target)
        self.addCleanup(cleanup)

        for dangling in (False, True):
            if dangling:
                target.rename(self.root / "jtarget_moved")
            with self.subTest(dangling=dangling):
                with self.assertRaises(ValueError):
                    evaluation.evaluate_extraction_run_files(junction / "replay", self.result_file, self.labels_file)
                with self.assertRaises(ValueError):
                    evaluation.evaluate_extraction_run_files(self.replay, junction / "result.json", self.labels_file)
                with self.assertRaises(ValueError):
                    evaluation.evaluate_extraction_run_files(self.replay, self.result_file, junction / "labels.json")
                with self.assertRaises(ValueError):
                    evaluation.evaluate_extraction_run_files(
                        self.replay, self.result_file, self.labels_file, support_review_path=junction / "review.json",
                    )
                with self.assertRaises(ValueError):
                    evaluation.verify_support_review_file(junction / "replay", self.result_file, self.review_file)
                with self.assertRaises(ValueError):
                    evaluation.verify_support_review_file(self.replay, junction / "result.json", self.review_file)
                with self.assertRaises(ValueError):
                    evaluation.verify_support_review_file(self.replay, self.result_file, junction / "review.json")

    def test_09_all_gate_statuses_and_edge_combinations(self):
        # 1) Eligible live real validation with accepted_count == 0 and empty reviews:[] MUST stay pending_support_review
        self._prepare(("abstained",), mode="live", split="validation", abstain=(1,))
        self._write_review({})
        verified = evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
        self.assertFalse(verified["content_support_reviewed"])
        self.assertIsNone(verified["supported_rate_bps"])
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )
        self.assertTrue(report["gate_assessment"]["eligible_for_gate_evidence"])
        self.assertEqual(report["gate_assessment"]["gate_status"], "pending_support_review")
        self.assertEqual(report["gate_assessment"]["blocking_reasons"], ["support_review_missing_or_incomplete"])
        self.assertFalse(report["gate_assessment"]["auto_closes_gate"])

        # 2) contradicted_or_hallucinated triggers has_unsupported_or_contradicted_proposals -> needs_remediation
        self._prepare(("accepted",), mode="live", split="validation")
        self._write_review({1: "contradicted_or_hallucinated"})
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )
        self.assertEqual(report["gate_assessment"]["gate_status"], "needs_remediation")
        self.assertEqual(
            report["gate_assessment"]["blocking_reasons"],
            ["has_unsupported_or_contradicted_proposals"],
        )

        # 3) partially_supported (with 0 quarantined, 0 unsupported/contradicted) -> candidate_ready_for_human_gate_signoff
        self._prepare(("accepted",), mode="live", split="validation")
        self._write_review({1: "partially_supported"})
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )
        self.assertEqual(report["gate_assessment"]["gate_status"], "candidate_ready_for_human_gate_signoff")
        self.assertEqual(report["gate_assessment"]["blocking_reasons"], [])
        self.assertFalse(report["gate_assessment"]["auto_closes_gate"])

        # 4) quarantined only (100% supported on accepted) -> needs_remediation
        self._prepare(("accepted", "quarantined"), mode="live", split="validation")
        self._write_review({1: "supported"})
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )
        self.assertEqual(report["gate_assessment"]["gate_status"], "needs_remediation")
        self.assertEqual(report["gate_assessment"]["blocking_reasons"], ["has_quarantined_items"])

    def test_10_markdown_renderer_validates_first_zero_io_zero_env_and_sanitized(self):
        self._prepare(("accepted",), mode="live", split="validation")
        self._write_review({1: "supported"})
        report = evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
        )
        snapshot = deepcopy(report)
        with (
            patch.object(os, "environ", _StrictNoEnv()),
            patch("builtins.open", side_effect=AssertionError("renderer I/O forbidden")),
            patch.object(Path, "open", side_effect=AssertionError("renderer I/O forbidden")),
        ):
            md1 = evaluation.render_extraction_evaluation_markdown(report)
            md2 = evaluation.render_extraction_evaluation_markdown(report)
        self.assertEqual(md1, md2)
        self.assertEqual(report, snapshot)
        self.assertIn("candidate_ready_for_human_gate_signoff", md1)
        self._assert_no_leaks(md1)

        # Invalid report MUST be rejected before rendering
        bad = deepcopy(report)
        bad["gate_assessment"]["auto_closes_gate"] = True
        with self.assertRaises(ContractError):
            evaluation.render_extraction_evaluation_markdown(bad)

        # Empty run renders 未定义 for null rates
        self._prepare(())
        empty_report = evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
        empty_md = evaluation.render_extraction_evaluation_markdown(empty_report)
        self.assertGreaterEqual(empty_md.count("未定义"), 7)
        self._assert_no_leaks(empty_md)

    def test_11_strict_read_only_and_zero_os_environ_across_api_and_cli_paths(self):
        self._prepare(("accepted",), mode="live", split="validation")
        self._write_review({1: "supported"})
        before = extraction_fixtures._snapshot(self.root)

        def call_cli(*argv):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(list(argv))
            return code, out.getvalue(), err.getvalue()

        with patch.object(os, "environ", _StrictNoEnv()):
            # Python API
            evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)
            evaluation.evaluate_extraction_run_files(self.replay, self.result_file, self.labels_file)
            evaluation.evaluate_extraction_run_files(
                self.replay, self.result_file, self.labels_file, support_review_path=self.review_file,
            )
            # CLI --help / -h, success (json + markdown + no support-review), and error paths
            for label, argv, expected_code in (
                ("verify_help", ("verify-support-review", "--help"), 0),
                ("verify_h", ("verify-support-review", "-h"), 0),
                ("eval_help", ("evaluate-extraction-run", "--help"), 0),
                ("eval_h", ("evaluate-extraction-run", "-h"), 0),
                ("verify_ok", ("verify-support-review", "--replay", str(self.replay), "--result", str(self.result_file),
                               "--support-review", str(self.review_file)), 0),
                ("eval_ok_no_review", ("evaluate-extraction-run", "--replay", str(self.replay), "--result", str(self.result_file),
                                       "--labels", str(self.labels_file)), 0),
                ("eval_ok_markdown", ("evaluate-extraction-run", "--replay", str(self.replay), "--result", str(self.result_file),
                                      "--labels", str(self.labels_file), "--support-review", str(self.review_file),
                                      "--format", "markdown"), 0),
                ("verify_missing_flag", ("verify-support-review", "--replay", str(self.replay)), 1),
                ("eval_bad_format", ("evaluate-extraction-run", "--replay", str(self.replay), "--result", str(self.result_file),
                                     "--labels", str(self.labels_file), "--format", _CANARY_VALUE), 1),
                ("eval_extra_positional", ("evaluate-extraction-run", "--replay", str(self.replay), "--result", str(self.result_file),
                                           "--labels", str(self.labels_file), "extra"), 1),
                ("verify_unknown_flag", ("verify-support-review", "--unknown", _CANARY_VALUE), 1),
                ("eval_unknown_flag", ("evaluate-extraction-run", "--unknown", _CANARY_VALUE), 1),
                # Pure-Python CLI parser edge cases (zero os.environ across every path)
                ("verify_equals_syntax", ("verify-support-review", f"--replay={self.replay}",
                                          f"--result={self.result_file}", f"--support-review={self.review_file}"), 0),
                ("eval_equals_markdown", ("evaluate-extraction-run", f"--replay={self.replay}",
                                          f"--result={self.result_file}", f"--labels={self.labels_file}",
                                          f"--support-review={self.review_file}", "--format=markdown"), 0),
                ("eval_duplicate_valid_last_wins", ("evaluate-extraction-run", f"--replay={self.replay}",
                                                    f"--result={self.result_file}", f"--labels={self.labels_file}",
                                                    "--format=json", "--format=markdown"), 0),
                ("eval_duplicate_invalid_last_fails", ("evaluate-extraction-run", f"--replay={self.replay}",
                                                       f"--result={self.result_file}", f"--labels={self.labels_file}",
                                                       "--format", "json", "--format", "xml"), 1),
                ("verify_missing_value_at_end", ("verify-support-review", "--replay"), 1),
                ("eval_missing_value_at_end", ("evaluate-extraction-run", "--replay", str(self.replay), "--labels"), 1),
                ("verify_empty_equals", ("verify-support-review", "--replay="), 1),
                ("eval_empty_equals_format", ("evaluate-extraction-run", f"--replay={self.replay}",
                                              f"--result={self.result_file}", f"--labels={self.labels_file}",
                                              "--format="), 1),
                ("verify_empty_value_arg", ("verify-support-review", "--replay", ""), 1),
                ("verify_flag_followed_by_help", ("verify-support-review", "--replay", "--help"), 1),
                ("eval_flag_followed_by_flag", ("evaluate-extraction-run", "--replay", "--result", str(self.result_file),
                                                "--labels", str(self.labels_file)), 1),
                ("verify_help_with_unknown", ("verify-support-review", "--help", "--unknown"), 1),
                ("eval_help_with_extra_pos", ("evaluate-extraction-run", "--help", "extra"), 1),
                ("verify_help_with_equals", ("verify-support-review", "--help=1"), 1),
                ("verify_short_h_with_equals", ("verify-support-review", "-h=1"), 1),
                ("verify_unknown_short_flag", ("verify-support-review", "-x"), 1),
                ("eval_double_dash_only", ("evaluate-extraction-run", "--"), 1),
                ("eval_unknown_equals", ("evaluate-extraction-run", "--unknown=1"), 1),
            ):
                with self.subTest(cli_case=label):
                    code, out, err = call_cli(*argv)
                    self.assertEqual(code, expected_code, f"argv={argv} err={err}")
                    self._assert_no_leaks(out, err)

        self.assertEqual(extraction_fixtures._snapshot(self.root), before)

    def test_12_real_subprocess_cli_handlers_and_error_contracts(self):
        self._prepare(("accepted",), mode="live", split="validation")
        self._write_review({1: "supported"})
        before = extraction_fixtures._snapshot(self.root)
        env_canary = {"DEEPSEEK_API_KEY": _ENV_KEY_CANARY}

        # verify-support-review success
        p1 = self._run_subprocess(
            "verify-support-review",
            "--replay", self.replay, "--result", self.result_file, "--support-review", self.review_file,
            extra_env=env_canary,
        )
        self.assertEqual(p1.returncode, 0)
        self.assertEqual(p1.stderr, "")
        v_obj = json.loads(p1.stdout)
        validate_support_review_verification(v_obj)
        self._assert_no_leaks(p1.stdout, p1.stderr)

        # evaluate-extraction-run JSON (without support review)
        p2 = self._run_subprocess(
            "evaluate-extraction-run",
            "--replay", self.replay, "--result", self.result_file, "--labels", self.labels_file,
            extra_env=env_canary,
        )
        self.assertEqual(p2.returncode, 0)
        self.assertEqual(p2.stderr, "")
        r_obj = json.loads(p2.stdout)
        validate_extraction_evaluation_report(r_obj)
        self.assertFalse(r_obj["support_review"]["provided"])
        self._assert_no_leaks(p2.stdout, p2.stderr)

        # evaluate-extraction-run Markdown (with support review)
        p3 = self._run_subprocess(
            "evaluate-extraction-run",
            "--replay", self.replay, "--result", self.result_file, "--labels", self.labels_file,
            "--support-review", self.review_file, "--format", "markdown",
            extra_env=env_canary,
        )
        self.assertEqual(p3.returncode, 0)
        self.assertEqual(p3.stderr, "")
        self.assertIn("candidate_ready_for_human_gate_signoff", p3.stdout)
        self._assert_no_leaks(p3.stdout, p3.stderr)

        # --help exits 0
        for cmd in ("verify-support-review", "evaluate-extraction-run"):
            ph = self._run_subprocess(cmd, "--help", extra_env=env_canary)
            self.assertEqual(ph.returncode, 0)
            self.assertEqual(ph.stderr, "")
            self.assertIn(cmd, ph.stdout)

        # Error matrix: missing flags, unknown flags, extra positional args, bad format, UNC
        error_cases = (
            (("verify-support-review", "--replay", self.replay, "--result", self.result_file),
             "extraction_support_review_invalid"),
            (("verify-support-review", "--replay", self.replay, "--result", self.result_file,
              "--support-review", self.review_file, "extra_pos"),
             "extraction_support_review_invalid"),
            (("verify-support-review", "--replay", self.replay, "--result", self.result_file,
              "--support-review", self.review_file, "--labels", self.labels_file),
             "extraction_support_review_invalid"),
            (("evaluate-extraction-run", "--replay", self.replay, "--result", self.result_file),
             "extraction_evaluation_invalid"),
            (("evaluate-extraction-run", "--replay", self.replay, "--result", self.result_file,
              "--labels", self.labels_file, "--format", "xml"),
             "extraction_evaluation_invalid"),
            (("evaluate-extraction-run", "--replay", self.replay, "--result", self.result_file,
              "--labels", self.labels_file, "extra_pos"),
             "extraction_evaluation_invalid"),
            (("evaluate-extraction-run", "--replay", r"\\server\share\replay", "--result", self.result_file,
              "--labels", self.labels_file),
             "extraction_evaluation_invalid"),
        )
        for argv, expected_reason in error_cases:
            with self.subTest(argv=argv):
                proc = self._run_subprocess(*argv, extra_env=env_canary)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(
                    json.loads(proc.stderr),
                    {"status": "failed", "error_type": "ValueError", "reason": expected_reason},
                )
                self._assert_no_leaks(proc.stdout, proc.stderr)

        self.assertEqual(extraction_fixtures._snapshot(self.root), before)


if __name__ == "__main__":
    unittest.main()
