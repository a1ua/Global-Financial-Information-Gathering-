from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation import test_extraction_evaluation as evaluation_fixtures
from market_intel.cli import main
from market_intel.contracts import instant
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.report_selection import WATCH_CODE_SEVERITIES, validate_report_selection_draft
from market_intel.report.selection import (
    render_report_selection_markdown,
    select_report_inputs_from_extraction,
    select_report_inputs_from_store,
)
from market_intel.store import connect, insert_immutable
from test_extraction_runner import NoEnvironment, _snapshot
from test_session_brief import _make_bundle


LATE_CUTOFF = "2026-11-30T00:00:00Z"
T0830 = "2026-11-06T00:30:00Z"
T1000 = "2026-11-06T02:00:00Z"


class ReportFixture:
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="b52-报告-")))
        self.workspace = self.root / "market #"
        with closing(connect(self.workspace / "market.db")):
            pass

    def make_bundle(self, name, *, at="2026-11-06T00:10:00Z", synthetic=False, metadata=False,
                    title="指数公告", text="先看到😀指数公告。"):
        bundle = _make_bundle(
            suffix=name, available_at=at, is_synthetic=synthetic, title=title, text=text,
            storage_policy="metadata_only" if metadata else "full_text_fixture" if synthetic else "full_text",
        )
        if metadata:
            bundle["evidence"].update(relation="reports", claim_key="title")
            bundle["event"]["extraction_quality"] = "metadata_only"
        elif not synthetic:
            bundle["event"]["extraction_quality"] = "structurally_valid"
        return bundle

    def insert(self, bundle, *, receipt=None):
        raw = bundle["raw"]
        content = self.workspace / raw["content_ref"]
        content.parent.mkdir(exist_ok=True)
        content.write_bytes(raw["normalized_text"].encode())
        with closing(connect(self.workspace / "market.db")) as db, db:
            for key, table, identity in (("raw", "raw_items", "raw_item_id"),
                                         ("event", "event_versions", "event_version_id"),
                                         ("evidence", "evidence", "evidence_id")):
                insert_immutable(db, table, identity, bundle[key])
            if receipt is not None:
                db.execute("INSERT INTO availability_receipts VALUES (?,?)",
                           (bundle["event"]["event_version_id"], receipt))

    def overlay(self, statuses=("accepted",), *, synthetic=()):
        holder = SimpleNamespace(temp=self.root, case_number=getattr(self, "overlay_count", 0), assertEqual=self.assertEqual)
        evaluation_fixtures.ExtractionEvaluationTests.prepare(holder, statuses, synthetic=synthetic)
        self.overlay_count = holder.case_number
        return holder

    def review(self, fixture, verdicts):
        return evaluation_fixtures.ExtractionEvaluationTests.review(fixture, verdicts)

    def cli(self, command, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(os, "environ", NoEnvironment()):
            code = main([command, *map(str, args)])
        return code, stdout.getvalue(), stderr.getvalue()

    def link_dir(self, link, target):
        if os.name == "nt":
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)


class ReportSelectionTests(ReportFixture, unittest.TestCase):
    def test_r01_only_availability_qualifies_and_both_times_are_reported(self):
        item = self.make_bundle("late", at="2026-11-06T01:01:00Z")
        item["raw"].update(first_seen_at="2026-11-06T01:00:00Z", fetched_at="2026-11-06T01:00:01Z")
        self.insert(item, receipt="2026-11-06T01:01:00Z")
        early = select_report_inputs_from_store(self.workspace, T0830)
        self.assertEqual((early["facts"], early["interpretations"], early["categories_present"]), ([], [], []))
        self.assertTrue(early["empty_topics_omitted"])
        self.assertEqual(early["excluded_counts"]["after_cutoff"], 1)
        self.assertIn("no_eligible_facts_before_cutoff", early["reason_codes"])
        later = select_report_inputs_from_store(self.workspace, T1000)
        fact, = later["facts"]
        self.assertEqual(fact["timestamps"]["source_published_at"], "2026-11-06T00:00:00Z")
        self.assertEqual(fact["timestamps"]["first_seen_at"], "2026-11-06T01:00:00Z")
        self.assertEqual(instant(fact["timestamps"]["effective_available_at"], "effective_available_at"),
                         instant("2026-11-06T01:01:00Z", "expected"))

    def test_r02_r03_select_highest_visible_version_without_rewriting_past_facts(self):
        v1 = self.make_bundle("first", text="版本一。")
        v2 = self.make_bundle("second", at=T1000, text="版本二。")
        v2["event"].update(event_id=v1["event"]["event_id"], version=2,
                           supersedes_event_version_id=v1["event"]["event_version_id"])
        self.insert(v1, receipt="2026-11-06T00:10:00Z")
        original = select_report_inputs_from_store(self.workspace, T0830)
        self.insert(v2, receipt=T1000)
        after = select_report_inputs_from_store(self.workspace, T0830)
        latest = select_report_inputs_from_store(self.workspace, T1000)
        self.assertEqual(original["facts"], after["facts"])
        self.assertEqual(original["input_manifest_sha256"], after["input_manifest_sha256"])
        self.assertEqual(after["excluded_counts"]["after_cutoff"], 1)
        self.assertEqual(latest["facts"][0]["version"], 2)
        self.assertEqual(latest["excluded_counts"]["superseded_older_versions"], 1)

    def test_store_observations_and_receipt_and_synthetic_filters(self):
        real = self.make_bundle("meta", metadata=True)
        synthetic = self.make_bundle("contra", synthetic=True, text="文字冲突。")
        synthetic["evidence"]["relation"] = "contradicts"
        self.insert(real, receipt=T0830)
        self.insert(synthetic)
        self.insert(self.make_bundle("missing", text="缺回执。"))
        self.insert(self.make_bundle("late", at=T1000, text="后到事实。"), receipt=T1000)
        report = select_report_inputs_from_store(self.workspace, T0830, include_synthetic=True)
        self.assertEqual(report["data_status"], "mixed")
        observed = {item["code"]: (item["severity"], item["count"]) for item in report["watch_items"]}
        counts = {"content_support_not_reviewed": 2, "extraction_conflict_or_contradiction": 1,
                  "late_items_excluded_after_cutoff": 1, "missing_receipt_items_excluded": 1,
                  "mixed_test_data": 2, "source_metadata_only": 1}
        self.assertEqual(observed, {code: (WATCH_CODE_SEVERITIES[code], count) for code, count in counts.items()})
        strict = select_report_inputs_from_store(self.workspace, T0830)
        self.assertEqual(strict["excluded_counts"]["excluded_synthetic"], 1)
        self.assertEqual(len(strict["facts"]), 1)
        only_synth = select_report_inputs_from_store(self.workspace, "2026-11-06T00:10:00Z", include_synthetic=True)
        self.assertEqual(only_synth["data_status"], "synthetic")
        self.assertIn("synthetic_fixture_present", only_synth["reason_codes"])

    def test_overlay_late_execution_and_review_and_replay_cutoff(self):
        fixture = self.overlay()
        before = select_report_inputs_from_extraction(fixture.replay, fixture.result_file, "2026-11-29T11:59:59Z")
        self.assertEqual((before["facts"], before["excluded_counts"]["after_cutoff"]), ([], 1))
        self.review(fixture, {1: "supported"})
        with self.assertRaisesRegex(ValueError, "report_selection_review_after_cutoff"):
            select_report_inputs_from_extraction(fixture.replay, fixture.result_file, "2026-11-29T11:59:59Z",
                                                 support_review_path=fixture.review_file)
        fixture.result["executed_at"] = "2026-11-08T00:00:00Z"
        fixture.result_file.write_bytes(canonical_json(fixture.result).encode())
        before_replay = select_report_inputs_from_extraction(fixture.replay, fixture.result_file, "2026-11-09T11:59:59Z")
        self.assertEqual((before_replay["facts"], before_replay["excluded_counts"]["after_cutoff"]), ([], 1))

    def test_overlay_verdicts_filter_and_nonaccepted_outcomes_are_observed(self):
        fixture = self.overlay(("accepted", "accepted", "accepted", "accepted"))
        self.review(fixture, {1: "supported", 2: "partially_supported", 3: "unsupported", 4: "contradicted_or_hallucinated"})
        selected = select_report_inputs_from_extraction(fixture.replay, fixture.result_file, LATE_CUTOFF,
                                                       support_review_path=fixture.review_file)
        self.assertEqual({fact["support_verdict"] for fact in selected["facts"]}, {"supported", "partially_supported"})
        self.assertEqual(selected["content_support_check"], "reviewed_with_rejections")
        self.assertEqual(selected["excluded_counts"]["rejected_by_support_review"], 2)
        self.assertIn("unsupported_or_contradicted_proposal_excluded", selected["reason_codes"])
        self.assertEqual(set(selected["input_manifest"]["extraction_call_ids"]),
                         {item["call_id"] for item in fixture.result["results"][:2]})
        failed = self.overlay(("abstained", "quarantined", "model_failed", "not_attempted"))
        omitted = select_report_inputs_from_extraction(failed.replay, failed.result_file, LATE_CUTOFF)
        self.assertEqual((omitted["facts"], omitted["excluded_counts"]["extraction_not_accepted"]), ([], 4))
        self.assertIn("extraction_not_accepted_items_present", omitted["reason_codes"])

    def test_selection_markdown_supports_three_sections_and_escapes_untrusted_text(self):
        quote = "[link](javascript:alert(1))\n# <tag> | &"
        item = self.make_bundle("markup", title="<script>*title*", text=quote)
        item["event"]["fact_summary"] = "公告摘要"
        self.insert(item, receipt=T0830)
        draft = select_report_inputs_from_store(self.workspace, T0830)
        self.assertEqual(draft["facts"][0]["quote"], quote)
        draft["interpretations"].append({"interpretation_id": "interp_1", "basis_type": "analyst_note",
                                         "fact_ids": [draft["facts"][0]["fact_id"]],
                                         "statement": "<img>**claim**", "uncertainty_note": "风险 [note]"})
        draft["section_counts"]["interpretations_count"] = 1
        with patch.object(os, "environ", NoEnvironment()), patch.object(Path, "open", side_effect=AssertionError):
            markdown = render_report_selection_markdown(draft)
            self.assertEqual(render_report_selection_markdown(draft), markdown)
        for text in ("事实", "解释", "观察事项"):
            self.assertIn(text, markdown)
        for text in ("<script>", "<tag>", "<img>", "[link](javascript:", "**claim**", str(self.workspace)):
            self.assertNotIn(text, markdown)
        self.assertIn(r"> \[link\]\(javascript\:alert\(1\)\) \# &lt;tag&gt; \| &amp;", markdown.splitlines())

    def test_selection_cli_valid_and_invalid_and_store_reads_do_not_change_files(self):
        self.insert(self.make_bundle("real"), receipt=T0830)
        before = _snapshot(self.workspace)
        code, output, error = self.cli("select-report-inputs", f"--workspace={self.workspace}", "--cutoff", T0830)
        self.assertEqual((code, error), (0, ""))
        validate_report_selection_draft(json.loads(output))
        self.assertEqual(_snapshot(self.workspace), before)
        self.assertEqual(self.cli("select-report-inputs", "-h")[0], 0)
        for args in (("--unknown",), ("--workspace",), ("--workspace", "--help"),
                     ("--workspace", self.workspace, "--result=x", "--cutoff", T0830),
                     ("--workspace", "//server/share", "--cutoff", T0830),
                     ("--workspace", self.workspace, "--cutoff", T0830, "--include-synthetic=1")):
            code, output, error = self.cli("select-report-inputs", *args)
            self.assertEqual((code, output), (1, ""))
            self.assertEqual(json.loads(error)["reason"], "report_selection_invalid")

    def test_wal_and_sidecars_are_rejected_before_sqlite_connect(self):
        db_path = self.workspace / "market.db"
        sidecar = db_path.with_name("market.db-journal")
        sidecar.write_bytes(b"sentinel")
        before = _snapshot(self.workspace)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected SQLite open")), self.assertRaises(ValueError):
            select_report_inputs_from_store(self.workspace, T0830)
        self.assertEqual(_snapshot(self.workspace), before)
        sidecar.unlink()
        with closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = _snapshot(self.workspace)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected SQLite open")), self.assertRaises(ValueError):
            select_report_inputs_from_store(self.workspace, T0830)
        self.assertEqual(_snapshot(self.workspace), before)

    def test_real_workspace_junction_and_dangling_sidecar_junction_are_rejected(self):
        alias = self.root / "alias"
        self.link_dir(alias, self.workspace)
        with self.assertRaises(ValueError):
            select_report_inputs_from_store(alias, T0830)
        target = self.root / "transient"
        target.mkdir()
        marker = self.workspace / "market.db-shm"
        self.link_dir(marker, target)
        target.rmdir()
        with patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected SQLite open")), self.assertRaises(ValueError):
            select_report_inputs_from_store(self.workspace, T0830)
