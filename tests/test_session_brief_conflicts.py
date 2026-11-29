from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import payload_sha256
from market_intel.contracts.session_brief_conflicts import validate_session_brief_conflicts_report
from market_intel.offline import ingest_bundle
from market_intel.report.conflicts import (
    inspect_session_brief_conflicts,
    render_session_brief_conflicts_markdown,
)
from market_intel.report.session_brief import render_session_brief, verify_session_brief
from market_intel.store import connect
from test_session_brief import _make_bundle


CUTOFF = "2026-11-06T00:30:00Z"
AFTER_CUTOFF = "2026-11-06T00:30:00.000001Z"


class SessionBriefConflictsTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.db = connect(self.workspace / "market.db")
        self.addCleanup(self.db.close)

    def add(self, suffix, *, logical=None, version=1, supersedes=None, relation=None,
            receipt=None, evidence_at=None, **kwargs):
        bundle = _make_bundle(suffix=suffix, **kwargs)
        event, evidence = bundle["event"], bundle["evidence"]
        if logical is not None:
            event["event_id"] = f"event_{logical}"
        event["version"] = version
        event["supersedes_event_version_id"] = supersedes
        if relation is not None:
            evidence["relation"] = relation
        if evidence_at is not None:
            evidence["available_at"] = evidence_at
        with patch("market_intel.offline.record_visibility"):
            ingest_bundle(self.db, bundle, self.workspace)
        if receipt is not None:
            with self.db:
                self.db.execute("INSERT INTO availability_receipts VALUES (?, ?)",
                                (event["event_version_id"], receipt))
        return bundle

    def publish(self, *, reports_root=None):
        return render_session_brief(
            self.db, self.workspace, cutoff=CUTOFF, report_id="pre_conflicts",
            report_type="pre_market", market_session_date="2026-11-06",
            default_synthetic=True, output_root=reports_root,
        )

    def inspect(self, **kwargs):
        return inspect_session_brief_conflicts(self.db, self.workspace, "pre_conflicts", **kwargs)

    def run_cli(self, *args):
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(["inspect-session-brief-conflicts", "--workspace", str(self.workspace),
                         "--report-id", "pre_conflicts", *args])
        return code, output.getvalue(), error.getvalue()

    def snapshot(self):
        return {
            str(path.relative_to(self.workspace)): (
                path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None,
            )
            for path in (self.workspace, *self.workspace.rglob("*"))
        }

    def test_no_conflicts_and_frozen_manifest_binding(self):
        self.add("clean")
        path = self.publish()
        report = self.inspect()
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(report["input_manifest_sha256"], manifest["input_manifest_sha256"])
        self.assertEqual(report["relation_breakdown"], {"supports": 1, "reports": 0, "contradicts": 0})
        self.assertEqual(report["direct_contradictions"], [])
        self.assertEqual(report["revision_chains"], [])
        self.assertIn("no_direct_contradictions", report["reason_codes"])

    def test_empty_report_contains_no_published_events(self):
        self.add("future", available_at=AFTER_CUTOFF)
        self.publish()
        report = self.inspect()
        self.assertEqual(set(report["counts"].values()), {0})
        self.assertEqual(report["reason_codes"],
                         ["read_only_audit", "no_published_events", "no_direct_contradictions", "synthetic_fixture"])

    def test_published_and_prior_contradictions_and_late_versions(self):
        prior = self.add("prior", logical="revision", relation="contradicts")
        self.add("published", logical="revision", version=3, supersedes=prior["event"]["event_version_id"])
        self.add("direct", relation="contradicts", title="PRIVATE-TITLE", text="PRIVATE-TEXT")
        self.publish()
        original = self.inspect()
        self.add("late", logical="revision", version=4, relation="contradicts", available_at=AFTER_CUTOFF)
        self.add("late_evidence", logical="revision", version=2, relation="contradicts", evidence_at=AFTER_CUTOFF)
        self.add("backfilled_higher", logical="revision", version=5, relation="contradicts")
        report = self.inspect()
        self.assertEqual(report, original)
        self.assertEqual(report["counts"]["published_contradictions"], 1)
        self.assertEqual(report["counts"]["prior_revision_contradictions"], 1)
        self.assertEqual([row["scope"] for row in report["direct_contradictions"]],
                         ["published_version", "prior_visible_revision"])
        self.assertEqual(report["direct_contradictions"][1]["bundle_sha256"], payload_sha256(prior))
        chain, = report["revision_chains"]
        self.assertEqual([row["version"] for row in chain["versions"]], [1, 3])
        self.assertEqual(chain["published_event_version_id"], "event_published_v1")
        self.assertIn("superseded_contradiction_preserved", report["reason_codes"])
        for forbidden in ("PRIVATE-TITLE", "PRIVATE-TEXT", '"quote"', '"normalized_text"', '"fact_summary"'):
            self.assertNotIn(forbidden, json.dumps(report))
            self.assertNotIn(forbidden, render_session_brief_conflicts_markdown(report))

    def test_non_synthetic_receipt_gates_every_prior_revision(self):
        real = {"is_synthetic": False, "storage_policy": "metadata_only", "logical": "receipt"}
        self.add("no_receipt", version=1, **real)
        self.add("late_receipt", version=2, receipt=AFTER_CUTOFF, **real)
        self.add("at_cutoff", version=3, receipt=CUTOFF, **real)
        self.add("selected", version=4, receipt=CUTOFF, **real)
        self.publish()
        report = self.inspect()
        self.assertFalse(report["is_synthetic"])
        chain, = report["revision_chains"]
        self.assertEqual([v["event_version_id"] for v in chain["versions"]],
                         ["event_at_cutoff_v1", "event_selected_v1"])
        self.assertEqual(chain["versions"][0]["available_at"], CUTOFF)

    def test_groups_only_use_published_versions_and_preserve_relations(self):
        self.add("a", title="PRIVATE-SAME-TITLE", text="PRIVATE-A", relation="contradicts")
        self.add("b", title="PRIVATE-SAME-TITLE", text="PRIVATE-B")
        self.add("c", title="PRIVATE-EXACT-TITLE", text="PRIVATE-A")
        self.add("late", title="PRIVATE-SAME-TITLE", text="PRIVATE-C", available_at=AFTER_CUTOFF)
        self.publish()
        report = self.inspect()
        title, = report["cross_event_same_title_groups"]
        exact, = report["cross_event_exact_duplicate_groups"]
        self.assertEqual(title["member_event_version_ids"], ["event_a_v1", "event_b_v1"])
        self.assertEqual(title["relation_summary"], {"supports": 1, "reports": 0, "contradicts": 1})
        self.assertEqual(exact["member_event_version_ids"], ["event_a_v1", "event_c_v1"])
        self.assertEqual(exact["content_sha256"], sha256(b"PRIVATE-A").hexdigest())
        self.assertTrue(title["has_contradiction"] and exact["has_contradiction"])
        self.assertNotIn("PRIVATE", json.dumps(report))

    def test_validator_rejects_invalid_statistics_order_types_and_fields(self):
        self.add("a", relation="contradicts")
        self.add("b", relation="contradicts")
        self.publish()
        report = self.inspect()
        before = deepcopy(report)
        validate_session_brief_conflicts_report(report)
        self.assertEqual(report, before)
        mutations = (
            lambda r: r["counts"].update(direct_contradictions=3),
            lambda r: r["counts"].update(published_events=True),
            lambda r: r["direct_contradictions"].reverse(),
            lambda r: r["direct_contradictions"][0].update(available_at=AFTER_CUTOFF),
            lambda r: r["direct_contradictions"][0].update(quote="PRIVATE-SENTINEL"),
            lambda r: r.pop("read_only"),
            lambda r: r.update(read_only=1),
            lambda r: r.update(market_session_date="２０２６-11-06"),
            lambda r: r["reason_codes"].append("no_direct_contradictions"),
            lambda r: r["reason_codes"].append("read_only_audit"),
        )
        for mutate in mutations:
            candidate = deepcopy(report)
            mutate(candidate)
            with self.assertRaises(ContractError) as failure:
                validate_session_brief_conflicts_report(candidate)
            self.assertNotIn("PRIVATE-SENTINEL", str(failure.exception))
            with self.assertRaises(ContractError):
                render_session_brief_conflicts_markdown(candidate)

    def test_cli_formats_and_read_only_database_and_archive(self):
        self.add("clean")
        self.publish()
        expected = self.inspect()
        original = self.snapshot()
        with patch("market_intel.cli.sqlite3.connect", wraps=sqlite3.connect) as open_db:
            code, output, error = self.run_cli("--format", "json")
            self.assertEqual((code, json.loads(output), error), (0, expected, ""))
            self.assertTrue(open_db.call_args.args[0].endswith("?mode=ro"))
            self.assertIs(open_db.call_args.kwargs["uri"], True)
        code, output, error = self.run_cli("--format", "markdown")
        self.assertEqual((code, output, error), (0, render_session_brief_conflicts_markdown(expected) + "\n", ""))
        self.assertIn("## 修订谱系", output)
        self.assertEqual(self.snapshot(), original)
        self.assertFalse(self.db.in_transaction)

    def test_tampered_artifact_and_invalid_cli_arguments_fail_closed(self):
        self.add("clean")
        path = self.publish()
        (path / "brief.md").write_text("PRIVATE-SENTINEL", encoding="utf-8")
        for args in ((), ("--format", "PRIVATE-SENTINEL"), ("--private-option",)):
            code, output, error = self.run_cli(*args)
            self.assertEqual((code, output), (1, ""))
            self.assertEqual(json.loads(error)["reason"], "session_brief_conflicts_invalid")
            self.assertNotIn("PRIVATE-SENTINEL", error)

    def test_existing_transaction_is_rejected_without_rollback(self):
        self.add("clean")
        self.publish()
        self.db.execute("BEGIN")
        with self.assertRaises(ValueError):
            self.inspect()
        self.assertTrue(self.db.in_transaction)
        self.db.rollback()

    def test_alternate_reports_root_and_replaced_manifest(self):
        self.add("clean")
        root = self.workspace / "alternate"
        path = self.publish(reports_root=root) / "manifest.json"
        self.assertEqual(self.inspect(reports_root=root)["counts"]["published_events"], 1)

        def replace_after_verification(*args, **kwargs):
            report = verify_session_brief(*args, **kwargs)
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest["information_cutoff"] = AFTER_CUTOFF
            path.write_text(json.dumps(manifest), encoding="utf-8")
            return report

        with patch("market_intel.report.conflicts.verify_session_brief", side_effect=replace_after_verification):
            with self.assertRaisesRegex(ValueError, "session_brief_conflicts_manifest_changed"):
                self.inspect(reports_root=root)
        self.assertFalse(self.db.in_transaction)

    def test_wal_file_fails_closed_without_creating_sidecars(self):
        self.add("clean")
        self.publish()
        self.assertEqual(self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.db.close()
        original = self.snapshot()
        code, output, error = self.run_cli()
        self.assertEqual((code, output), (1, ""))
        self.assertEqual(json.loads(error)["reason"], "session_brief_conflicts_invalid")
        self.assertEqual(self.snapshot(), original)
