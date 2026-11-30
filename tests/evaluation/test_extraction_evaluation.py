from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.extraction_evaluation import (
    GATE_BLOCKING_REASONS,
    GATE_STATUSES,
    validate_extraction_evaluation_report,
    validate_extraction_label_set,
    validate_support_review_input,
    validate_support_review_verification,
)
from market_intel.llm.deepseek import DeepSeekTransport
from market_intel.pipeline.process import evaluation
from test_deepseek import FakeResponse, completion
import test_extraction_runner as extraction_fixtures


_NOTE = "PRIVATE_REVIEW_NOTE_51 <script> do not show"
_QUOTE = "PRIVATE_SOURCE_QUOTE_51"
_PRIVATE = "PRIVATE_FOREIGN_INPUT_51"
_IDENTITY = ("index", "event_id", "event_version_id", "raw_item_id", "content_sha256")
_REVIEWED_AT = "2026-11-29T12:00:00Z"


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


class _StringSubclass(str):
    pass


def _digest(path):
    return sha256(path.read_bytes()).hexdigest()


def _write(path, value):
    path.write_bytes(canonical_json(value).encode("utf-8"))


def _wire_for(status):
    if status == "model_failed":
        raise TimeoutError("offline fake")
    if status == "abstained":
        return extraction_fixtures._wire(
            "", abstain=True, abstain_reason="no evidence", title="", fact_summary="", markets=[],
        )
    return extraction_fixtures._wire(
        "not present" if status == "quarantined" else _QUOTE,
        category="macro", markets=["A", "US"],
    )


class ExtractionEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(prefix="b51-eval-")))
        self.case_number = 0
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open", side_effect=AssertionError("network forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def prepare(self, statuses=("accepted",), *, mode="mock", synthetic=(), split="validation", abstain=()):
        self.case_number += 1
        self.root = self.temp / f"case-{self.case_number}"
        self.root.mkdir()
        self.workspace = self.root / "workspace"
        self.source = self.root / "source"
        self.replay = self.root / "replay"
        self.result_file = self.root / "extraction.json"
        self.labels_file = self.root / "labels.json"
        self.review_file = self.root / "review.json"
        bundles = [
            extraction_fixtures.ExtractionRunnerTests.bundle(
                self, f"case_{index}", text=f"固定前缀😀{_QUOTE} / {index}", synthetic=index in synthetic,
            )
            for index in range(1, len(statuses) + 1)
        ]
        extraction_fixtures.ExtractionRunnerTests.make_replay(self, *bundles)
        steps = iter(statuses)
        if mode == "live":
            def open_fake(_request, **_kwargs):
                wire = _wire_for(next(steps))
                value = completion(choices=[{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps(wire, ensure_ascii=False),
                }}])
                return FakeResponse(value)
            transport = DeepSeekTransport(
                extraction_fixtures.FAKE_KEY, opener=SimpleNamespace(open=open_fake),
            )
        else:
            def transport(_request, _timeout):
                return extraction_fixtures._response(_wire_for(next(steps)))
        self.result = extraction_fixtures.ExtractionRunnerTests.run_extract(
            self, run_id="eval_run_51", mode=mode, allow_live=mode == "live",
            allow_synthetic_live=mode == "live" and bool(synthetic), transport=transport,
            output_path=self.result_file,
        )
        self.assertEqual(tuple(item["status"] for item in self.result["results"]), statuses)
        self.labels = {
            "schema_version": "extraction-label-set/0.1",
            "label_set_id": "set_51", "dataset_version": "labels_51",
            "split": split, "annotator_id": "annotator_51", "created_at": _REVIEWED_AT,
            "input_manifest_sha256": self.result["input_manifest_sha256"],
            "replay_sha256": self.result["replay_sha256"], "labels": [],
        }
        for item in self.result["results"]:
            expected_abstain = item["index"] in abstain
            self.labels["labels"].append({
                **{key: item[key] for key in _IDENTITY},
                "expected_abstain": expected_abstain,
                "expected_category": None if expected_abstain else "macro",
                "expected_markets": [] if expected_abstain else ["US", "A"],
                "expected_relation": None if expected_abstain else "reports",
            })
        _write(self.labels_file, self.labels)

    def review(self, verdicts=None):
        verdicts = {} if verdicts is None else verdicts
        rows = []
        for item in self.result["results"]:
            if item["index"] not in verdicts:
                continue
            proposal = item["proposal"]
            rows.append({
                **{key: item[key] for key in _IDENTITY},
                "locator_start": proposal["locator"]["start"],
                "locator_end": proposal["locator"]["end"],
                "quote_sha256": sha256(proposal["quote"].encode("utf-8")).hexdigest(),
                "verdict": verdicts[item["index"]], "review_note": _NOTE,
            })
        payload = {
            "schema_version": "extraction-support-review-input/0.1",
            "review_id": "review_51", "reviewer_id": "reviewer_51", "reviewed_at": _REVIEWED_AT,
            "run_id": self.result["run_id"], "result_sha256": _digest(self.result_file), "reviews": rows,
        }
        _write(self.review_file, payload)
        return payload

    def evaluate(self, *, support=False):
        return evaluation.evaluate_extraction_run_files(
            self.replay, self.result_file, self.labels_file,
            support_review_path=self.review_file if support else None,
        )

    def verify_support(self):
        return evaluation.verify_support_review_file(self.replay, self.result_file, self.review_file)

    def cli(self, command, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = main([command, *map(str, arguments)])
        return status, stdout.getvalue(), stderr.getvalue()

    def clean(self, *rendered):
        for content in rendered:
            for private in (str(self.temp), _NOTE, _QUOTE, _PRIVATE, extraction_fixtures.FAKE_KEY):
                self.assertNotIn(private, content)

    def test_full_denominator_keeps_all_outcomes_and_matches_market_sets(self):
        statuses = ("accepted", "abstained", "quarantined", "model_failed", "not_attempted")
        self.prepare(statuses, abstain=(2,))
        self.review({1: "partially_supported"})
        report = self.evaluate(support=True)
        self.assertEqual(report["denominator_total"], 5)
        self.assertEqual(report["label_counts"], {"expected_extract_count": 4, "expected_abstain_count": 1})
        self.assertEqual(report["outcome_counts"], dict.fromkeys(statuses, 1))
        self.assertEqual(report["accuracy_counts"], {
            "abstain_decision_correct": 2, "category_exact_matches": 1, "markets_exact_matches": 1,
            "relation_exact_matches": 1, "full_field_exact_matches": 1,
        })
        self.assertEqual(report["rates_bps"], {
            "abstain_decision_accuracy_bps": 4000, "category_accuracy_bps": 2500,
            "markets_exact_accuracy_bps": 2500, "relation_accuracy_bps": 2500,
            "full_field_accuracy_bps": 2500, "quarantine_rate_bps": 2000,
        })
        self.assertTrue(report["per_item_diagnostics"][0]["markets_match"])
        self.assertIsNone(report["per_item_diagnostics"][1]["category_match"])
        self.assertFalse(report["per_item_diagnostics"][4]["relation_match"])
        self.assertEqual(report["gate_assessment"]["blocking_reasons"], [
            "has_quarantined_items", "mock_mode_not_gate_eligible", "run_stopped_incomplete",
        ])
        self.clean(canonical_json(report))

    def test_wrong_fields_and_unexpected_acceptance_are_counted_separately(self):
        self.prepare(("accepted", "accepted", "accepted"), abstain=(3,))
        self.labels["labels"][0]["expected_category"] = "policy"
        self.labels["labels"][1].update(expected_markets=["GLOBAL"], expected_relation="contradicts")
        _write(self.labels_file, self.labels)
        report = self.evaluate()
        self.assertEqual(report["accuracy_counts"], {
            "abstain_decision_correct": 2, "category_exact_matches": 1, "markets_exact_matches": 1,
            "relation_exact_matches": 1, "full_field_exact_matches": 0,
        })
        self.assertEqual(report["rates_bps"]["abstain_decision_accuracy_bps"], 6666)
        self.assertEqual(report["rates_bps"]["category_accuracy_bps"], 5000)
        self.assertIsNone(report["per_item_diagnostics"][2]["markets_match"])

        for label in self.labels["labels"]:
            label.update(expected_abstain=True, expected_category=None, expected_markets=[], expected_relation=None)
        _write(self.labels_file, self.labels)
        all_abstain = self.evaluate()
        self.assertEqual(all_abstain["label_counts"]["expected_extract_count"], 0)
        self.assertEqual(all_abstain["rates_bps"], {
            "abstain_decision_accuracy_bps": 0, "category_accuracy_bps": None,
            "markets_exact_accuracy_bps": None, "relation_accuracy_bps": None,
            "full_field_accuracy_bps": None, "quarantine_rate_bps": 0,
        })

    def test_empty_run_returns_null_rates_and_cannot_be_reviewed(self):
        self.prepare(())
        self.review()
        verified = self.verify_support()
        self.assertEqual((verified["accepted_count"], verified["reviewed_count"], verified["unreviewed_count"]), (0, 0, 0))
        self.assertFalse(verified["content_support_reviewed"])
        self.assertIsNone(verified["supported_rate_bps"])
        report = self.evaluate(support=True)
        self.assertEqual(report["denominator_total"], 0)
        self.assertEqual(report["per_item_diagnostics"], [])
        self.assertTrue(all(rate is None for rate in report["rates_bps"].values()))
        self.assertEqual(report["gate_assessment"]["blocking_reasons"], [
            "empty_evaluation_set", "mock_mode_not_gate_eligible", "non_real_data_not_gate_eligible",
            "support_review_missing_or_incomplete",
        ])

    def test_support_verified_totals_partial_then_complete_and_floors_basis_points(self):
        self.prepare(("accepted", "accepted", "accepted", "accepted"))
        for verdicts, completed, rate, unsupported in (
            ({2: "supported"}, False, 10000, 0),
            ({1: "supported", 2: "partially_supported", 3: "unsupported"}, False, 3333, 1),
            ({1: "supported", 2: "partially_supported", 3: "unsupported", 4: "contradicted_or_hallucinated"},
             True, 2500, 2),
        ):
            with self.subTest(verdicts=verdicts):
                self.review(verdicts)
                verified = self.verify_support()
                self.assertEqual(verified["reviewed_count"], len(verdicts))
                self.assertEqual(verified["unreviewed_count"], 4 - len(verdicts))
                self.assertIs(verified["content_support_reviewed"], completed)
                self.assertEqual(verified["supported_rate_bps"], rate)
                self.assertEqual(verified["support_review_sha256"], _digest(self.review_file))
                report = self.evaluate(support=True)
                support = report["support_review"]
                self.assertEqual(support["unsupported_or_contradicted_count"], unsupported)
                self.assertEqual(support["supported_rate_bps"], rate)
                self.clean(canonical_json(verified), canonical_json(report))

    def test_gate_statuses_and_all_blockers(self):
        observed_status = set()
        observed_blockers = set()
        cases = (
            (("accepted",), "mock", (), "validation", {1: "supported"},
             "not_eligible", ["mock_mode_not_gate_eligible"]),
            (("accepted",), "live", (), "dev", {1: "supported"},
             "not_eligible", ["dev_split_not_independent_validation"]),
            (("accepted",), "live", (1,), "validation", {1: "supported"},
             "not_eligible", ["non_real_data_not_gate_eligible"]),
            (("accepted", "accepted"), "live", (1,), "validation", {1: "supported", 2: "supported"},
             "not_eligible", ["non_real_data_not_gate_eligible"]),
            ((), "mock", (), "validation", None, "not_eligible",
             ["empty_evaluation_set", "mock_mode_not_gate_eligible", "non_real_data_not_gate_eligible",
              "support_review_missing_or_incomplete"]),
            (("model_failed", "not_attempted"), "live", (), "validation", None, "not_eligible",
             ["run_stopped_incomplete", "support_review_missing_or_incomplete"]),
            (("accepted",), "live", (), "validation", None,
             "pending_support_review", ["support_review_missing_or_incomplete"]),
            (("accepted", "accepted"), "live", (), "validation", {2: "supported"},
             "pending_support_review", ["support_review_missing_or_incomplete"]),
            (("accepted", "quarantined"), "live", (), "validation", {1: "unsupported"},
             "needs_remediation", ["has_quarantined_items", "has_unsupported_or_contradicted_proposals"]),
            (("accepted", "abstained"), "live", (), "validation", {1: "supported"},
             "candidate_ready_for_human_gate_signoff", []),
        )
        for statuses, mode, synthetic, split, verdicts, status, blockers in cases:
            with self.subTest(mode=mode, split=split, status=status, blockers=blockers):
                self.prepare(statuses, mode=mode, synthetic=synthetic, split=split)
                if verdicts is not None:
                    self.review(verdicts)
                gate = self.evaluate(support=verdicts is not None)["gate_assessment"]
                self.assertFalse(gate["auto_closes_gate"])
                self.assertIs(gate["eligible_for_gate_evidence"], status != "not_eligible")
                self.assertEqual(gate["gate_status"], status)
                self.assertEqual(gate["blocking_reasons"], blockers)
                observed_status.add(status)
                observed_blockers.update(blockers)
        self.assertEqual(observed_status, set(GATE_STATUSES))
        self.assertEqual(observed_blockers, set(GATE_BLOCKING_REASONS))

    def test_file_binding_rejects_changed_labels_dates_and_review_coordinates(self):
        self.prepare(("accepted", "abstained"))
        valid = self.review({1: "supported"})
        for change in (
            {"reviewed_at": "2026-11-29T11:59:59.999999Z"},
            {"run_id": "other_run"},
            {"result_sha256": "a" * 64},
            {"reviews": [{**valid["reviews"][0], "quote_sha256": "b" * 64}]},
            {"reviews": [{**valid["reviews"][0], "locator_end": valid["reviews"][0]["locator_end"] + 1}]},
            {"reviews": [{**valid["reviews"][0], **{key: self.result["results"][1][key] for key in _IDENTITY}}]},
        ):
            with self.subTest(review_fields=tuple(change)):
                _write(self.review_file, {**valid, **change})
                with self.assertRaises(ValueError):
                    self.verify_support()
                with self.assertRaises(ValueError):
                    self.evaluate(support=True)
        _write(self.review_file, valid)
        for change in (
            {"input_manifest_sha256": "a" * 64}, {"replay_sha256": "b" * 64},
            {"labels": self.labels["labels"][:1]},
            {"labels": [{**self.labels["labels"][0], "raw_item_id": "other_raw"}, self.labels["labels"][1]]},
        ):
            with self.subTest(label_fields=tuple(change)):
                _write(self.labels_file, {**self.labels, **change})
                with self.assertRaises(ValueError):
                    self.evaluate(support=True)

    def test_review_binds_one_byte_change_and_evaluation_detects_reopened_result(self):
        self.prepare()
        self.review({1: "supported"})
        original = self.result_file.read_bytes()
        self.result_file.write_bytes(original + b"\n")
        with self.assertRaises(ValueError):
            self.verify_support()
        self.result_file.write_bytes(original)
        real_verifier = evaluation.verify_extraction_run_file

        def verify_then_replace(*args):
            result = real_verifier(*args)
            self.result_file.write_bytes(original + b" ")
            return result

        with patch.object(evaluation, "verify_extraction_run_file", side_effect=verify_then_replace):
            with self.assertRaises(ValueError):
                self.evaluate()

    def test_all_validators_reject_inconsistent_aggregates_and_types_without_mutation(self):
        self.prepare(("accepted", "accepted", "model_failed", "not_attempted"))
        review = self.review({1: "supported", 2: "unsupported"})
        verified = self.verify_support()
        report = self.evaluate(support=True)
        inputs = (
            (validate_extraction_label_set, self.labels, (
                (("created_at",), "٢٠٢٦-11-29T12:00:00Z"),
                (("labels", 0, "expected_abstain"), 0),
                (("labels", 0, "expected_markets"), []),
                (("labels",), _ListSubclass(self.labels["labels"])),
                (("labels", 1, "event_id"), self.labels["labels"][0]["event_id"]),
                (("labels", 1, "index"), True),
            )),
            (validate_support_review_input, review, (
                (("reviewed_at",), "2026-11-29T12:00:00Z\n"),
                (("reviews", 0, "locator_start"), True),
                (("reviews", 0, "locator_end"), 1501),
                (("reviews", 0, "review_note"), _PRIVATE + "\n"),
                (("reviews", 0, "review_note"), "\ud800"),
                (("reviews", 0, "verdict"), _StringSubclass("supported")),
                (("reviews", 1, "index"), 1),
            )),
            (validate_support_review_verification, verified, (
                (("read_only",), 1),
                (("reviewed_count",), True),
                (("unreviewed_count",), 1),
                (("content_support_reviewed",), False),
                (("supported_rate_bps",), None),
                (("verdict_counts", "supported"), 2),
                (("verdict_counts",), _DictSubclass(verified["verdict_counts"])),
            )),
            (validate_extraction_evaluation_report, report, (
                (("mode",), "live"),
                (("mixed_test_data",), True),
                (("run_status",), "completed"),
                (("denominator_total",), True),
                (("label_counts", "expected_extract_count"), 3),
                (("outcome_counts", "not_attempted"), 0),
                (("accuracy_counts", "full_field_exact_matches"), 1),
                (("rates_bps", "category_accuracy_bps"), 10000),
                (("support_review", "reviewed_count"), 1),
                (("support_review", "reviewed_at"), "2026-11-29T11:59:59Z"),
                (("support_review", "provided"), False),
                (("per_item_diagnostics", 0, "markets_match"), False),
                (("per_item_diagnostics", 0, "storage_policy"), "full_text_fixture"),
                (("per_item_diagnostics", 2, "actual_category"), "macro"),
                (("per_item_diagnostics", 2, "support_verdict"), "supported"),
                (("per_item_diagnostics", 3, "actual_reason_code"), _PRIVATE),
                (("gate_assessment", "auto_closes_gate"), True),
                (("gate_assessment", "blocking_reasons"), []),
            )),
        )
        for validator, valid, changes in inputs:
            snapshot = deepcopy(valid)
            validator(valid)
            self.assertEqual(valid, snapshot)
            with self.assertRaises(ContractError):
                validator(_DictSubclass(valid))
            for location, value in changes:
                with self.subTest(validator=validator.__name__, location=location):
                    mutated = deepcopy(valid)
                    target = mutated
                    for key in location[:-1]:
                        target = target[key]
                    target[location[-1]] = value
                    with self.assertRaises(ContractError) as error:
                        validator(mutated)
                    self.clean(str(error.exception))

    def test_cli_and_markdown_are_read_only_and_do_not_read_environment(self):
        self.prepare(mode="live")
        self.review({1: "supported"})
        before = extraction_fixtures._snapshot(self.root)
        common = ("--replay", self.replay, "--result", self.result_file, "--support-review", self.review_file)
        equals_common = (f"--replay={self.replay}", f"--result={self.result_file}",
                         f"--support-review={self.review_file}")
        with patch.object(os, "environ", extraction_fixtures.NoEnvironment()):
            support_code, support, support_errors = self.cli("verify-support-review", *common)
            args = (*common, "--labels", self.labels_file)
            code, report, errors = self.cli("evaluate-extraction-run", *args)
            markdown_code, markdown, markdown_errors = self.cli("evaluate-extraction-run", *args, "--format", "markdown")
            self.assertEqual(self.cli("verify-support-review", *equals_common), (support_code, support, support_errors))
            self.assertEqual(self.cli("evaluate-extraction-run", *equals_common, f"--labels={self.labels_file}"),
                             (code, report, errors))
            self.assertEqual(self.cli("evaluate-extraction-run", "--help")[0], 0)
            self.assertEqual(self.cli("verify-support-review", "-h")[0], 0)
            with patch.object(Path, "open", side_effect=AssertionError("renderer performed I/O")):
                self.assertEqual(evaluation.render_extraction_evaluation_markdown(json.loads(report)).rstrip(),
                                 markdown.rstrip())
        self.assertEqual((support_code, code, markdown_code), (0, 0, 0))
        self.assertEqual((support_errors, errors, markdown_errors), ("", "", ""))
        self.assertEqual(json.loads(support)["accepted_count"], 1)
        self.assertEqual(json.loads(report)["label_set_sha256"], _digest(self.labels_file))
        self.assertIn("candidate_ready_for_human_gate_signoff", markdown)
        self.clean(support, report, markdown)
        self.assertEqual(extraction_fixtures._snapshot(self.root), before)

    def test_bad_cli_inputs_return_only_the_frozen_error_codes(self):
        self.prepare()
        self.review({1: "supported"})
        for command, suffix, reason in (
            ("verify-support-review", ("--support-review", "//remote/share/review.json"),
             "extraction_support_review_invalid"),
            ("evaluate-extraction-run", ("--labels", "//remote/share/labels.json"),
             "extraction_evaluation_invalid"),
            ("evaluate-extraction-run", ("--labels", self.labels_file, "--format", _PRIVATE),
             "extraction_evaluation_invalid"),
            ("verify-support-review", ("--support-review",), "extraction_support_review_invalid"),
            ("verify-support-review", ("--support-review", "--help"), "extraction_support_review_invalid"),
            ("verify-support-review", ("--help", "--unknown", _PRIVATE), "extraction_support_review_invalid"),
            ("evaluate-extraction-run", ("--labels=",), "extraction_evaluation_invalid"),
            ("evaluate-extraction-run", ("--labels", self.labels_file, _PRIVATE), "extraction_evaluation_invalid"),
            ("evaluate-extraction-run", ("--unknown=" + _PRIVATE,), "extraction_evaluation_invalid"),
        ):
            with self.subTest(command=command, suffix=suffix), \
                    patch.object(os, "environ", extraction_fixtures.NoEnvironment()):
                code, output, error = self.cli(command, "--replay", self.replay, "--result", self.result_file, *suffix)
                self.assertEqual((code, output), (1, ""))
                self.assertEqual(json.loads(error), {"status": "failed", "error_type": "ValueError", "reason": reason})
                self.clean(error)

    def test_strict_json_and_byte_limits_reject_bad_label_and_review_files(self):
        self.prepare()
        self.review({1: "supported"})
        for path, parse, duplicated, nonfinite in (
            (self.labels_file, self.evaluate, b',"split":"validation"}', b'"labels":NaN'),
            (self.review_file, self.verify_support, b',"review_id":"review_51"}', b'"reviews":Infinity'),
        ):
            original = path.read_bytes()
            replace_key = b'"labels":' if path == self.labels_file else b'"reviews":'
            for data in (
                original[:-1] + duplicated, original.replace(replace_key, nonfinite + b',"extra":'),
                b" " * (1024 * 1024) + original,
            ):
                with self.subTest(file=path.name, size=len(data)):
                    path.write_bytes(data)
                    with self.assertRaises(ValueError):
                        parse()
            path.write_bytes(original)

    def test_directory_links_and_dangling_links_are_rejected(self):
        self.prepare()
        self.review({1: "supported"})
        target = self.root / "path_target"
        target.mkdir()
        (target / "labels.json").write_bytes(self.labels_file.read_bytes())
        link = self.root / "unsafe_link"
        if os.name == "nt":
            process = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], capture_output=True,
            )
            self.assertEqual(process.returncode, 0, "could not create test NTFS junction")
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)
        for dangling in (False, True):
            if dangling:
                target.rename(self.root / "former_target")
            with self.subTest(dangling=dangling), self.assertRaises(ValueError):
                evaluation.evaluate_extraction_run_files(self.replay, self.result_file, link / "labels.json")


if __name__ == "__main__":
    unittest.main()
