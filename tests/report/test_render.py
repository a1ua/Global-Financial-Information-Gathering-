from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.report_render import (
    ALL_MANIFEST_REASON_CODES,
    DEGRADATION_CODES,
    DUAL_REPORT_ARTIFACT_REFS,
    NON_DEGRADATION_AUDIT_CODES,
    validate_dual_report_manifest,
    validate_dual_report_verification,
)
from market_intel.report.render import publish_dual_report, verify_published_dual_report
from market_intel.report.selection import select_report_inputs_from_store
from market_intel.report.templates.html_template import render_dual_report_html
from market_intel.report.templates.markdown_template import render_dual_report_markdown
import test_extraction_runner as extraction_fixtures

from .test_selection import LATE_CUTOFF, T0830, T1000, ReportFixture


_OUTPUT_NAMES = {"manifest.json", "draft.json", "citation-gate.json", "brief.html", "brief.md"}
_METADATA_KEYS = {
    "report_id", "run_id", "report_type", "market_session_date", "display_timezone",
    "information_cutoff", "market_data_as_of", "status", "reason_codes", "source_mode",
    "citation_check", "content_support_check",
}


class DualReportTests(ReportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.archive = self.root / "archive #"

    def insert_fact(self, *, title="指数公告", text="指数为基准。", name="real", **kwargs):
        item = self.make_bundle(name, title=title, text=text, **kwargs)
        if "\n" in text:
            item["event"]["fact_summary"] = "单行摘要"
        self.insert(item, receipt=T0830 if not kwargs.get("synthetic", False) else None)
        return item

    def publish(self, report_id="daily-01", *, source=None, **overrides):
        inputs = {
            "report_id": report_id, "run_id": "run-01", "report_type": "pre_market",
            "market_session_date": "2026-11-06", "cutoff": T0830, "generated_at": T1000,
        }
        inputs.update({"workspace": self.workspace} if source is None else source)
        inputs.update(overrides)
        return publish_dual_report(self.archive, **inputs)

    def cli_publish(self, *extra, report_id="daily-01"):
        return self.cli(
            "publish-dual-report", "--archive", self.archive, f"--report-id={report_id}",
            "--run-id=run-01", "--report-type", "pre_market", "--session-date=2026-11-06",
            "--cutoff", T0830, "--workspace", self.workspace, *extra,
        )

    def overlay_source(self, overlay, *, reviewed=False):
        inputs = {"replay_dir": overlay.replay, "result_path": overlay.result_file}
        if reviewed:
            inputs["support_review_path"] = overlay.review_file
        return inputs

    def read(self, report, name):
        return (self.archive / report / name).read_bytes()

    def test_store_cli_dual_metadata_empty_interpretations_and_read_only_verify(self):
        self.insert_fact()
        source_before = extraction_fixtures._snapshot(self.workspace)
        code, out, error = self.cli_publish("--generated-at", T1000)
        self.assertEqual((code, error), (0, ""))
        manifest = json.loads(out)
        validate_dual_report_manifest(manifest, expected_report_id="daily-01")
        self.assertEqual(set(manifest["reason_codes"]),
                         {"market_data_unavailable", "model_unavailable", "content_support_not_reviewed"})
        self.assertEqual(manifest["status"], "degraded")
        self.assertEqual({p.name for p in (self.archive / "daily-01").iterdir()}, _OUTPUT_NAMES)
        self.assertEqual(manifest["artifact_refs"], DUAL_REPORT_ARTIFACT_REFS)
        for name, expected in manifest["artifact_sha256"].items():
            self.assertEqual(sha256(self.read("daily-01", name)).hexdigest(), expected)
        for name in ("brief.html", "brief.md"):
            display = self.read("daily-01", name).decode("utf-8").replace("\\", "")
            for value in (*_METADATA_KEYS, T0830, "08:30", "不可用（null）", "run-01", "事实",
                          "解释", "观察与风险事项", "指数公告", "model_unavailable"):
                self.assertIn(value, display)
        before = extraction_fixtures._snapshot(self.archive)
        code, out, error = self.cli("verify-dual-report", "--archive", self.archive, "--report-id=daily-01")
        self.assertEqual((code, error), (0, ""))
        receipt = json.loads(out)
        validate_dual_report_verification(receipt)
        self.assertFalse(receipt["source_reverified"])
        self.assertTrue(verify_published_dual_report(self.archive, "daily-01",
                                                     workspace=self.workspace)["source_reverified"])
        self.assertEqual(extraction_fixtures._snapshot(self.archive), before)
        self.assertEqual(extraction_fixtures._snapshot(self.workspace), source_before)

    def test_overlay_status_derivation_with_complete_partial_and_missing_support(self):
        overlay = self.overlay(("accepted", "accepted"))
        self.review(overlay, {1: "supported"})
        partial = self.publish("partial", source=self.overlay_source(overlay, reviewed=True),
                               cutoff=LATE_CUTOFF, market_data_as_of=LATE_CUTOFF)
        self.assertEqual(partial["status"], "degraded")
        self.assertEqual(partial["content_support_check"], "partial_reviewed")
        self.assertEqual(partial["reason_codes"], ["content_support_not_reviewed"])
        missing = self.publish("missing", source=self.overlay_source(overlay),
                               cutoff=LATE_CUTOFF, retrospective=True)
        self.assertEqual(missing["content_support_check"], "not_performed")
        self.assertEqual(set(missing["reason_codes"]),
                         {"content_support_not_reviewed", "market_data_unavailable", "retrospective"})
        self.review(overlay, {1: "supported", 2: "partially_supported"})
        source = self.overlay_source(overlay, reviewed=True)
        complete = self.publish("complete", source=source, cutoff=LATE_CUTOFF,
                                market_data_as_of=LATE_CUTOFF)
        self.assertEqual((complete["status"], complete["reason_codes"]), ("published", []))
        receipt = verify_published_dual_report(self.archive, "complete", **source)
        self.assertTrue(receipt["source_reverified"])
        self.assertEqual(receipt["report_status"], "published")
        self.review(overlay, {1: "supported", 2: "unsupported"})
        rejected = self.publish("rejected", source=source, cutoff=LATE_CUTOFF,
                                market_data_as_of=LATE_CUTOFF)
        self.assertEqual((rejected["status"], rejected["content_support_check"]),
                         ("degraded", "reviewed_with_rejections"))
        self.assertEqual(rejected["reason_codes"], ["unsupported_or_contradicted_proposal_excluded"])

    def test_metadata_only_and_empty_dual_reports_are_honestly_degraded(self):
        source_root = self.root / "metadata-overlay"
        fixture = SimpleNamespace(
            root=source_root, source=source_root / "source", workspace=source_root / "workspace",
            replay=source_root / "replay", result_file=source_root / "result.json",
            review_file=source_root / "review.json",
        )
        runner = extraction_fixtures.ExtractionRunnerTests
        title = "只有标题"
        bundle = runner.bundle(fixture, "title_only", text=title, metadata=True)
        runner.make_replay(fixture, bundle)
        wire = extraction_fixtures._wire(title, title=title, fact_summary=title, claim_key="title")
        fixture.result = runner.run_extract(
            fixture, run_id="metadata-run", mode="mock", output_path=fixture.result_file,
            transport=lambda *_: extraction_fixtures._response(wire),
        )
        self.review(fixture, {1: "supported"})
        meta = self.publish("metadata-only", source=self.overlay_source(fixture, reviewed=True),
                            cutoff=LATE_CUTOFF, market_data_as_of=LATE_CUTOFF)
        self.assertEqual((meta["status"], meta["reason_codes"]), ("degraded", ["source_metadata_only"]))
        empty = self.publish("empty")
        self.assertEqual(empty["section_counts"]["facts_count"], 0)
        self.assertIn("no_eligible_facts_before_cutoff", empty["reason_codes"])
        for name in ("brief.html", "brief.md"):
            display = self.read("empty", name).decode("utf-8")
            self.assertNotIn("指数公告", display)
            self.assertNotRegex(display, r"\b(?:macro|geopolitics|company)\b")
        self.insert_fact(name="fixture", synthetic=True)
        code, out, error = self.cli_publish("--include-synthetic", "--retrospective", report_id="fixture")
        self.assertEqual((code, error), (0, ""))
        fixture_manifest = json.loads(out)
        self.assertEqual(fixture_manifest["data_status"], "synthetic")
        self.assertTrue({"synthetic_fixture_present", "retrospective"} <= set(fixture_manifest["reason_codes"]))

    def test_pretty_draft_binds_canonical_gate_and_dual_templates_sanitize(self):
        host_path = "C:\\Users\\account\\private.txt"
        posix_path = "/srv/private/report.txt"
        dummy_key = "sk-" + "testcredential" * 3
        self.insert_fact(title="<script>标题</script>", text=(
            "第一行证据\n# [链接](javascript:alert(1)) <img> | & " + host_path + " " + posix_path +
            " DEEPSEEK_API_KEY=" + dummy_key + "\u2028第二行\u2029第三行"
        ))
        draft = select_report_inputs_from_store(self.workspace, T0830)
        draft["interpretations"] = [{
            "interpretation_id": "analyst-1", "basis_type": "analyst_note",
            "fact_ids": [draft["facts"][0]["fact_id"]],
            "statement": "<svg>有条件解释", "uncertainty_note": "不确定性 | 备注",
        }]
        draft["section_counts"]["interpretations_count"] = 1
        path = self.root / "provided-draft.json"
        pretty = json.dumps(draft, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        path.write_bytes(pretty)
        manifest = self.publish(draft_or_path=path)
        stored = self.read("daily-01", "draft.json")
        self.assertEqual(stored, canonical_json(draft).encode("utf-8"))
        gate = json.loads(self.read("daily-01", "citation-gate.json"))
        self.assertEqual(gate["draft_sha256"], sha256(stored).hexdigest())
        self.assertNotEqual(gate["draft_sha256"], sha256(pretty).hexdigest())
        self.assertEqual(gate["checked_interpretations_count"], 1)
        with patch.object(os, "environ", extraction_fixtures.NoEnvironment()):
            for name, renderer in (("brief.html", render_dual_report_html),
                                   ("brief.md", render_dual_report_markdown)):
                rendered = renderer(manifest, draft)
                self.assertEqual(rendered.encode("utf-8"), self.read("daily-01", name))
                for unsafe in ("<script>", "<img>", "<svg>", host_path, posix_path, dummy_key, "\u2028", "\u2029"):
                    self.assertNotIn(unsafe, rendered)
                self.assertIn("有条件解释", rendered)
                self.assertIn("不确定性", rendered)
            self.assertNotIn("[链接](javascript:", render_dual_report_markdown(manifest, draft))
        self.assertEqual(path.read_bytes(), pretty)

    def test_gate_block_uses_exit_two_and_never_creates_archive(self):
        self.insert_fact()
        draft = select_report_inputs_from_store(self.workspace, T0830)
        invalid = deepcopy(draft)
        invalid["facts"][0]["quote"] = "伪造文字。"
        path = self.root / "invalid-draft.json"
        path.write_bytes(canonical_json(invalid).encode("utf-8"))
        before = extraction_fixtures._snapshot(self.root)
        with patch.object(Path, "mkdir", side_effect=AssertionError("archive creation before gate")):
            code, out, error = self.cli_publish("--draft", path)
        self.assertEqual((code, error), (2, ""))
        blocked = json.loads(out)
        self.assertEqual(set(blocked), {"schema_version", "status", "published", "report_id", "gate"})
        self.assertEqual((blocked["schema_version"], blocked["status"], blocked["published"]),
                         ("dual-report-publish-blocked/0.1", "blocked_by_citation_gate", False))
        self.assertIn("quote_mismatch", blocked["gate"]["reason_codes"])
        invalid = deepcopy(draft)
        invalid["interpretations"] = [{
            "interpretation_id": "ungrounded", "basis_type": "analyst_note", "fact_ids": ["unknown"],
            "statement": "未绑定", "uncertainty_note": "待查",
        }]
        invalid["section_counts"]["interpretations_count"] = 1
        blocked = self.publish(draft_or_path=invalid)
        self.assertIn("ungrounded_interpretation", blocked["gate"]["reason_codes"])
        self.assertFalse(self.archive.exists())
        self.assertEqual(extraction_fixtures._snapshot(self.root), before)

    def test_existing_and_faulted_publications_preserve_previous_report(self):
        self.insert_fact()
        self.publish()
        current = self.archive / "daily-01"
        before = extraction_fixtures._snapshot(current)
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            self.publish()
        for operation, effects in (("fsync", [None, OSError("failure during write")]),
                                   ("rename", OSError("failure committing archive"))):
            with self.subTest(operation=operation), patch.object(os, operation, side_effect=effects):
                with self.assertRaises(ValueError):
                    self.publish("faulted")
            self.assertEqual({p.name for p in self.archive.iterdir()}, {"daily-01"})
            self.assertEqual(extraction_fixtures._snapshot(current), before)

    def test_supplement_is_independent_and_requires_valid_predecessor(self):
        self.insert_fact()
        self.publish()
        original = self.archive / "daily-01"
        before = extraction_fixtures._snapshot(original)
        supplement = self.publish("daily-02", report_type="post_market", supersedes_report_id="daily-01")
        self.assertEqual(supplement["supersedes_report_id"], "daily-01")
        self.assertIn("supplement_revision", supplement["reason_codes"])
        for name in ("brief.html", "brief.md"):
            self.assertIn("daily-01", self.read("daily-02", name).decode("utf-8").replace("\\", ""))
        self.assertEqual(verify_published_dual_report(self.archive, "daily-02")["supersedes_report_id"], "daily-01")
        self.assertEqual(extraction_fixtures._snapshot(original), before)
        for previous in ("missing", "rejected"):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                self.publish("rejected", supersedes_report_id=previous)
        (original / "brief.md").write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            self.publish("rejected", supersedes_report_id="daily-01")
        self.assertFalse((self.archive / "rejected").exists())

    def test_verify_refuses_any_invalid_file_rehashed_render_and_extra_file(self):
        self.insert_fact()
        self.publish()
        target = self.archive / "daily-01"
        for name in sorted(_OUTPUT_NAMES):
            path = target / name
            good = path.read_bytes()
            path.write_bytes(b"!" + good[1:])
            try:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "daily-01")
            finally:
                path.write_bytes(good)
        manifest_path = target / "manifest.json"
        original_manifest = manifest_path.read_bytes()
        changes = (
            original_manifest + b" ",
            original_manifest.replace(T1000.encode("ascii"), b"2026-11-06T02:00:01Z"),
        )
        for changed in changes:
            self.assertNotEqual(changed, original_manifest)
            manifest_path.write_bytes(changed)
            try:
                with self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "daily-01")
            finally:
                manifest_path.write_bytes(original_manifest)
        for name in ("brief.html", "brief.md"):
            path = target / name
            good = path.read_bytes()
            forged = good + b"\nforged"
            path.write_bytes(forged)
            manifest = json.loads(original_manifest)
            manifest["artifact_sha256"][name] = sha256(forged).hexdigest()
            manifest_path.write_bytes(canonical_json(manifest).encode("utf-8"))
            try:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "daily-01")
            finally:
                path.write_bytes(good)
                manifest_path.write_bytes(original_manifest)
        (target / "extra").write_bytes(b"unexpected")
        with self.assertRaises(ValueError):
            verify_published_dual_report(self.archive, "daily-01")

    def test_optional_source_reverification_fails_if_source_bytes_changed(self):
        item = self.insert_fact()
        self.publish()
        raw = self.workspace / item["raw"]["content_ref"]
        raw.write_bytes(raw.read_bytes() + b"x")
        self.assertFalse(verify_published_dual_report(self.archive, "daily-01")["source_reverified"])
        code, out, error = self.cli("verify-dual-report", "--archive", self.archive, "--report-id", "daily-01",
                                    "--workspace", self.workspace)
        self.assertEqual((code, out, json.loads(error)["reason"]), (1, "", "dual_report_verification_invalid"))

    def test_wal_unc_overlap_junction_and_invalid_cli_paths_are_rejected(self):
        self.insert_fact()
        for args in (
            ("--workspace", self.archive / "overlap"),
            ("--archive", self.workspace / "nested"),
            ("--archive", "//server/share/report"),
            ("--session-date", "2026-02-30"),
            ("--display-timezone", "UTC "),
            ("--market-data-as-of", T1000),
            ("--report-id", "../unsafe"),
            ("--report-id", "报告"),
            ("--generated-at", "٢٠٢٦-11-06T02:00:00Z"),
            ("--replay", self.root / "replay", "--result", self.root / "result.json"),
            ("--include-synthetic=true",),
            ("--unknown", "PRIVATE_CANARY_53"),
            ("--draft", "--help"),
        ):
            with self.subTest(args=args):
                code, out, error = self.cli_publish(*args)
                self.assertEqual((code, out, json.loads(error)),
                                 (1, "", {"status": "failed", "error_type": "ValueError",
                                          "reason": "dual_report_publish_invalid"}))
        self.assertEqual(self.cli("publish-dual-report", "-h")[0], 0)
        self.assertEqual(self.cli("verify-dual-report", "--help")[0], 0)
        self.assertEqual(self.cli("verify-dual-report", "--help", "--retrospective")[0], 1)
        self.assertFalse(self.archive.exists())
        temporary = self.root / "link-target"
        temporary.mkdir()
        alias = self.root / "archive-link"
        self.link_dir(alias, temporary)
        for linked in (True, False):
            if not linked:
                temporary.rmdir()
            self.assertEqual(self.cli_publish("--archive", alias)[0], 1)
        self.archive.mkdir()
        temporary.mkdir()
        self.link_dir(self.archive / "daily-01", temporary)
        temporary.rmdir()
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            self.publish()
        with closing(sqlite3.connect(self.workspace / "market.db")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        with patch.object(sqlite3, "connect", side_effect=AssertionError("WAL before sqlite open")):
            self.assertEqual(self.cli_publish(report_id="wal")[0], 1)
        self.assertFalse((self.archive / "wal").exists())

    def test_contract_validator_rejects_derived_state_and_type_bypasses(self):
        self.insert_fact()
        manifest = self.publish()
        self.assertEqual((len(DEGRADATION_CODES), len(NON_DEGRADATION_AUDIT_CODES),
                          len(ALL_MANIFEST_REASON_CODES)), (10, 4, 14))
        reasons = set(manifest["reason_codes"])
        for update in (
            {"report_id": "报告"},
            {"status": "published"},
            {"retrospective": 0},
            {"retrospective": True},
            {"reason_codes": sorted(reasons | {"retrospective"})},
            {"supersedes_report_id": manifest["report_id"]},
            {"reason_codes": sorted(reasons | {"supplement_revision"})},
            {"market_data_as_of": T1000},
            {"market_data_as_of": T0830},
            {"source_mode": "extraction_overlay"},
            {"data_status": "empty"},
            {"mixed_test_data": True},
            {"is_synthetic": True},
            {"section_counts": {**manifest["section_counts"], "facts_count": True}},
            {"content_support_check": "all_reviewed_supported"},
            {"display_timezone": "UTC "},
            {"generated_at": "٢٠٢٦-11-06T02:00:00Z"},
        ):
            with self.subTest(update=update), self.assertRaises(ContractError):
                validate_dual_report_manifest({**manifest, **update})
        receipt = verify_published_dual_report(self.archive, "daily-01")
        for update in ({"read_only": 1}, {"source_reverified": 0}, {"market_data_as_of": T1000},
                       {"artifact_sha256": {}}, {"supersedes_report_id": receipt["report_id"]}):
            with self.subTest(update=update), self.assertRaises(ContractError):
                validate_dual_report_verification({**receipt, **update})
