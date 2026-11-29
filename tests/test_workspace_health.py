from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.scheduled_sessions import compile_scheduled_sessions
from market_intel.contracts.workspace_health import validate_workspace_health_report
from market_intel.llm.binding import ensure_workspace_ledger
from market_intel.offline import ingest_fixture, render
from market_intel.ops.scheduler import acquire_run_lock, record_ops_run
from market_intel.ops.workspace_health import audit_workspace_health, render_workspace_health_markdown
from market_intel.report.session_brief import render_session_brief
from market_intel.store import connect
from test_ops_scheduler import _sample_run
from test_session_brief import _make_bundle


NOW = "2026-11-23T09:00:00Z"
CUTOFF = "2026-11-23T00:30:00Z"
SESSION = "2026-11-23"
PRIVATE = "workspace-audit-private-canary"


class WorkspaceHealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "real" / (PRIVATE + " # workspace")
        self.database = self.workspace / "market.db"
        connect(self.database).close()

    def audit(self, **kwargs):
        return audit_workspace_health(self.workspace, now_utc=NOW, **kwargs)

    def cli(self, *args, workspace=None):
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([
                "ops-workspace-audit", "--workspace", str(workspace or self.workspace),
                "--now", NOW, *args,
            ])
        return code, stdout.getvalue(), stderr.getvalue()

    def snapshot(self):
        return {
            path.relative_to(self.workspace).as_posix(): (
                path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None,
            )
            for path in (self.workspace, *self.workspace.rglob("*"))
        }

    def add_fixture(self, suffix="first", *, text=None, relation="supports"):
        bundle = _make_bundle(
            suffix=suffix, title=PRIVATE, text=text or f"合成样本文本 {PRIVATE}",
            available_at="2026-11-23T00:06:00Z",
        )
        bundle["evidence"]["relation"] = relation
        with closing(connect(self.database)) as db:
            ingest_fixture(db, bundle, self.workspace)
        return self.workspace / bundle["raw"]["content_ref"]

    def publish_reports(self):
        with closing(connect(self.database)) as db:
            legacy = render(db, self.workspace, CUTOFF, "legacy_report")
            brief = render_session_brief(
                db, self.workspace, report_type="pre_market", market_session_date=SESSION,
                cutoff=CUTOFF, report_id="session_report", default_synthetic=True,
            )
        return legacy, brief

    def assert_findings(self, report, expected, *, severity):
        observed = {
            (finding["component"], finding["code"])
            for finding in report["findings"] if finding["severity"] == severity
        }
        self.assertEqual(observed, set(expected))

    def test_healthy_verifies_both_formats_and_deduplicates_raw_content(self):
        self.assertEqual(self.add_fixture(), self.add_fixture("second"))
        self.publish_reports()
        ledger = ensure_workspace_ledger(self.workspace)
        before = self.snapshot()
        with patch("sqlite3.connect", wraps=sqlite3.connect) as open_database:
            report = self.audit()
        self.assertTrue(any("/market.db?" in call.args[0] for call in open_database.call_args_list))
        self.assertTrue(any("/llm-state.db?" in call.args[0] for call in open_database.call_args_list))
        for call in open_database.call_args_list:
            self.assertIn("mode=ro", call.args[0])
            self.assertIs(call.kwargs["uri"], True)
        self.assertEqual(report["overall_status"], "healthy_offline_degraded")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["counts"], {"critical_findings": 0, "warning_findings": 0})
        self.assertEqual(report["database"], {
            "status": "ok", "schema_version": 5, "integrity_check_ok": True,
            "foreign_key_check_ok": True, "raw_items_count": 2, "event_versions_count": 2,
            "evidence_count": 2, "receipts_count": 0,
        })
        self.assertEqual(report["raw_evidence"], {
            "status": "ok", "checked_files": 1, "missing_files": 0,
            "hash_mismatches": 0, "symlink_violations": 0,
        })
        self.assertEqual(report["reports"]["verified_legacy_reports"], 1)
        self.assertEqual(report["reports"]["verified_session_briefs"], 1)
        self.assertEqual(report["ops"]["lock_state"], "unlocked")
        self.assertEqual(report["ops"]["journal_status"], "empty")
        self.assertEqual(report["llm_ledger"], {"status": "bound_ok", "ledger_id": ledger["ledger_id"]})
        self.assertEqual(set(report["reason_codes"]), {
            "read_only_audit", "offline_audit_only", "all_offline_checks_passed", "llm_ledger_bound_offline",
        })
        self.assertEqual(self.audit(), report)
        markdown = render_workspace_health_markdown(report)
        self.assertEqual(render_workspace_health_markdown(report), markdown)
        for output in (json.dumps(report), markdown):
            self.assertNotIn(PRIVATE, output)
            self.assertNotIn(str(self.workspace), output)
            self.assertNotIn("https://example.com", output)
        self.assertEqual(self.snapshot(), before)

    def test_all_warning_classes_are_aggregated(self):
        self.add_fixture(relation="contradicts")
        self.publish_reports()
        (self.workspace / "reports/.staging-orphan").mkdir()
        acquire_run_lock(
            self.workspace, job_name="pre_market", run_id="run_expired", lock_id="lock_expired",
            ttl_seconds=60, now_utc=CUTOFF,
        )
        ops = self.workspace / "ops"
        # Seed a validated record before introducing the journal guard remnant.
        record_ops_run(self.workspace, _sample_run(
            outcome="failed_network", reason_codes=["network_unreachable"], report_id=None,
        ))
        for name in (".lock-staging-orphan", ".stale-recovery.lock", ".runs-journal.lock"):
            (ops / name).write_text(PRIVATE, encoding="utf-8")
        ensure_workspace_ledger(self.workspace)
        (self.workspace / "llm-binding.json").unlink()

        before = self.snapshot()
        report = self.audit(scheduled_dates=[SESSION])
        self.assertEqual(report["overall_status"], "degraded_warnings")
        self.assert_findings(report, (), severity="critical")
        self.assert_findings(report, (
            ("reports", "orphaned_report_staging_dir"),
            ("reports", "session_brief_contradictions_present"),
            ("ops", "ops_lock_expired"),
            ("ops", "ops_recent_failures_present"),
            ("ops", "leftover_ops_temp_lock"),
            ("recovery", "missed_scheduled_runs"),
            ("llm_ledger", "llm_ledger_unbound"),
        ), severity="warning")
        self.assertEqual(report["reports"]["orphaned_staging_dirs_count"], 1)
        self.assertEqual(report["reports"]["session_brief_direct_contradictions"], 1)
        self.assertEqual(report["reports"]["session_brief_prior_revision_contradictions"], 0)
        self.assertEqual(report["ops"]["leftover_temp_locks_count"], 3)
        self.assertEqual(report["ops"]["counts_by_outcome"]["failed_network"], 1)
        self.assertEqual(report["recovery"], {
            "evaluated": True, "status": "missed_runs_detected", "scheduled_slots_checked": 2,
            "completed_slots": 0, "missed_slots": 2,
        })
        self.assertEqual(self.snapshot(), before)

    def test_multiple_faults_keep_independent_findings_and_safe_targets(self):
        original_raw = self.add_fixture()
        missing_raw = self.add_fixture("missing", text="另一条待删除的合成记录")
        legacy, brief = self.publish_reports()
        (legacy / "brief.html").write_text(PRIVATE, encoding="utf-8")
        (brief / "brief.md").write_text(PRIVATE, encoding="utf-8")
        (self.workspace / "reports" / f"invalid entry {PRIVATE}").mkdir()
        original_raw.write_text(PRIVATE, encoding="utf-8")
        missing_raw.unlink()
        ops = self.workspace / "ops"
        ops.mkdir()
        for name in ("run.lock", "runs.jsonl"):
            (ops / name).write_text(PRIVATE, encoding="utf-8")
        ensure_workspace_ledger(self.workspace)
        (self.workspace / "llm-binding.json").write_text(PRIVATE, encoding="utf-8")

        before = self.snapshot()
        report = self.audit(scheduled_dates=[SESSION])
        self.assertEqual(report["overall_status"], "unhealthy")
        self.assert_findings(report, (
            ("raw_evidence", "raw_evidence_missing"),
            ("raw_evidence", "raw_evidence_hash_mismatch"),
            ("reports", "report_verification_failed"),
            ("reports", "report_directory_invalid"),
            ("ops", "ops_lock_corrupt"),
            ("ops", "ops_run_journal_corrupt"),
            ("llm_ledger", "llm_ledger_binding_error"),
        ), severity="critical")
        self.assertEqual(report["raw_evidence"]["checked_files"], 2)
        self.assertEqual(report["raw_evidence"]["hash_mismatches"], 1)
        self.assertEqual(report["raw_evidence"]["missing_files"], 1)
        self.assertEqual(report["reports"]["failed_report_ids"], ["legacy_report", "session_report"])
        self.assertEqual(report["reports"]["invalid_entries_count"], 1)
        self.assertEqual(report["ops"]["total_runs"], 0)
        self.assertEqual(report["recovery"]["status"], "skipped_journal_corrupt")
        self.assertEqual(report["recovery"]["scheduled_slots_checked"], 0)
        self.assertEqual(report["llm_ledger"], {"status": "binding_error", "ledger_id": None})
        for output in (json.dumps(report), render_workspace_health_markdown(report)):
            self.assertNotIn(PRIVATE, output)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_declared_raw_reference_is_counted_without_opening_target(self):
        self.add_fixture("valid")
        outside = self.root / (PRIVATE + "-raw-reference.txt")
        outside.write_text(PRIVATE, encoding="utf-8")
        unsafe_ref = f"../../{outside.name}"
        with closing(sqlite3.connect(self.database)) as db, db:
            for suffix in ("invalid_first", "invalid_second"):
                raw = _make_bundle(suffix=suffix, text=PRIVATE)["raw"]
                raw["content_ref"] = unsafe_ref
                db.execute("INSERT INTO raw_items VALUES (?, ?)", (raw["raw_item_id"], json.dumps(raw)))
        before = self.snapshot()
        open_file = Path.open

        def reject_target(path, *args, **kwargs):
            self.assertNotEqual(path.resolve(), outside)
            return open_file(path, *args, **kwargs)

        with patch.object(Path, "open", new=reject_target):
            report = self.audit()
        self.assertEqual(report["raw_evidence"]["status"], "corrupt")
        self.assertEqual(report["raw_evidence"]["checked_files"], 2)
        self.assertEqual(report["raw_evidence"]["missing_files"], 0)
        self.assertGreater(report["raw_evidence"]["hash_mismatches"], 0)
        self.assert_findings(report, (
            ("raw_evidence", "raw_evidence_hash_mismatch"),
        ), severity="critical")
        for output in (json.dumps(report), render_workspace_health_markdown(report)):
            self.assertNotIn(PRIVATE, output)
            self.assertNotIn(unsafe_ref, output)
        self.assertEqual(self.snapshot(), before)

    def test_database_missing_skips_evidence_and_reports_but_audits_ops(self):
        self.database.unlink()
        ops = self.workspace / "ops"
        ops.mkdir()
        (ops / "run.lock").write_bytes(b"{")
        before = self.snapshot()
        report = self.audit()
        self.assertEqual(report["database"]["status"], "missing")
        self.assertEqual(report["raw_evidence"]["status"], "skipped_database_unavailable")
        self.assertEqual(report["reports"]["status"], "skipped_database_unavailable")
        self.assert_findings(report, (
            ("database", "database_missing"), ("ops", "ops_lock_corrupt"),
        ), severity="critical")
        self.assertEqual(self.snapshot(), before)

    def test_wal_and_hot_journal_are_blocked_before_connect(self):
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        self.assert_journal_not_opened()

        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                sidecar = self.database.with_name(self.database.name + suffix)
                sidecar.write_bytes(b"offline test sidecar")
                self.assert_journal_not_opened()
                sidecar.unlink()

    def assert_journal_not_opened(self):
        before = self.snapshot()
        with patch("sqlite3.connect") as open_database:
            report = self.audit()
        open_database.assert_not_called()
        self.assertEqual(report["database"]["status"], "unsupported_journal_mode")
        self.assert_findings(report, (
            ("database", "database_unsupported_journal_mode"),
        ), severity="critical")
        self.assertEqual(self.snapshot(), before)

    def test_short_header_is_corrupt_without_connect(self):
        for content in (b"", b"SQLite format 3\x00"):
            with self.subTest(content=content):
                self.database.write_bytes(content)
                before = self.snapshot()
                with patch("sqlite3.connect") as open_database:
                    report = self.audit()
                open_database.assert_not_called()
                self.assertEqual(report["database"]["status"], "corrupt")
                self.assert_findings(report, (("database", "database_corrupt"),), severity="critical")
                self.assertEqual(self.snapshot(), before)

    def test_ledger_journal_is_blocked_without_calling_binding_reader(self):
        ensure_workspace_ledger(self.workspace)
        (self.workspace / "llm-state.db-journal").write_bytes(b"offline test sidecar")
        before = self.snapshot()
        real_connect = sqlite3.connect
        with patch("sqlite3.connect", wraps=real_connect) as open_database:
            report = self.audit()
        self.assertTrue(open_database.call_args_list)
        self.assertTrue(all("llm-state.db" not in str(call.args[0]) for call in open_database.call_args_list))
        self.assertEqual(report["database"]["status"], "ok")
        self.assertEqual(report["llm_ledger"], {"status": "unsupported_journal_mode", "ledger_id": None})
        self.assert_findings(report, (
            ("llm_ledger", "llm_ledger_unsupported_journal_mode"),
        ), severity="critical")
        self.assertEqual(self.snapshot(), before)

    def test_supported_schema_is_not_migrated_and_invalid_schema_is_corrupt(self):
        for version, expected in ((1, "ok"), (6, "corrupt")):
            with self.subTest(version=version):
                with closing(sqlite3.connect(self.database)) as db:
                    db.execute(f"PRAGMA user_version={version}")
                before = self.snapshot()
                status = self.audit()["database"]
                self.assertEqual(status["status"], expected)
                self.assertEqual(status["schema_version"], version if expected == "ok" else None)
                self.assertEqual(self.snapshot(), before)

    def test_foreign_key_violation_marks_database_corrupt(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("INSERT INTO availability_receipts VALUES (?, ?)", ("missing_version", CUTOFF))
        before = self.snapshot()
        report = self.audit()
        self.assertEqual(report["database"]["status"], "corrupt")
        self.assertEqual(report["database"]["receipts_count"], 0)
        self.assertFalse(report["database"]["foreign_key_check_ok"])
        self.assert_findings(report, (("database", "database_corrupt"),), severity="critical")
        self.assertEqual(self.snapshot(), before)

    def test_linked_workspace_ancestors_and_internal_paths_are_not_followed(self):
        outside = self.root / "outside"
        outside.mkdir()
        raw = self.add_fixture()
        raw.unlink()
        raw.parent.rmdir()
        (outside / raw.name).write_text(PRIVATE, encoding="utf-8")
        for link, target in ((self.root / "workspace-parent-link", self.workspace.parent),
                             (raw.parent, outside)):
            if os.name == "nt":
                result = subprocess.run(
                    ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
                    capture_output=True, check=False,
                )
                if result.returncode != 0:
                    self.skipTest("directory junctions unavailable")
                self.addCleanup(link.rmdir)
            else:
                link.symlink_to(target, target_is_directory=True)
                self.addCleanup(link.unlink)
        with self.assertRaises(ValueError):
            audit_workspace_health(self.root / "workspace-parent-link" / self.workspace.name, now_utc=NOW)
        report = self.audit()
        self.assertEqual(report["raw_evidence"]["status"], "corrupt")
        self.assertEqual(report["raw_evidence"]["symlink_violations"], 1)
        self.assert_findings(report, (
            ("raw_evidence", "workspace_symlink_detected"),
        ), severity="critical")
        self.assertEqual((outside / raw.name).read_text(encoding="utf-8"), PRIVATE)

    def test_bad_schedule_arguments_are_rejected_without_journal_access(self):
        ops = self.workspace / "ops"
        ops.mkdir()
        (ops / "runs.jsonl").write_bytes(b"{")
        cases = (
            {"now_utc": "2026-11-23T09:00:00"},
            {"scheduled_dates": ["2026-02-30"]},
            {"scheduled_dates": [SESSION, SESSION]},
            {"scheduled_dates": {"schema_version": PRIVATE, "scheduled_sessions": [SESSION]}},
            {"display_timezone": PRIVATE},
            {"pre_market_local": "24:00"},
            {"post_market_local": "08:00"},
        )
        before = self.snapshot()
        for invalid in cases:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError) as failure:
                    audit_workspace_health(self.workspace, **({"now_utc": NOW} | invalid))
                self.assertNotIn(PRIVATE, str(failure.exception))
        self.assertEqual(self.snapshot(), before)

    def test_validator_rejects_bad_fields_counts_order_and_reasons(self):
        (self.workspace / "reports/.staging-orphan").mkdir(parents=True)
        report = self.audit(scheduled_dates=[SESSION])
        before = deepcopy(report)
        validate_workspace_health_report(report)
        self.assertEqual(report, before)
        mutations = (
            lambda r: r.update(read_only=1),
            lambda r: r.update(overall_status="unhealthy"),
            lambda r: r.update(evaluated_at="2026-11-23T09:00:00+00:00"),
            lambda r: r.update(workspace_sha256="A" * 64),
            lambda r: r["database"].update(schema_version=True),
            lambda r: r["database"].update(integrity_check_ok=False),
            lambda r: r["raw_evidence"].update(missing_files=1),
            lambda r: r["reports"].update(failed_report_ids=["ghost"]),
            lambda r: r["reports"].update(session_brief_prior_revision_contradictions=1),
            lambda r: r["ops"]["counts_by_outcome"].update(succeeded=1),
            lambda r: r["recovery"].update(scheduled_slots_checked=1),
            lambda r: r["llm_ledger"].update(ledger_id="ledger_" + "a" * 32),
            lambda r: r["findings"].reverse(),
            lambda r: r["findings"].append(deepcopy(r["findings"][-1])),
            lambda r: r["findings"][0].update(target_id=f"C:/{PRIVATE}"),
            lambda r: r["counts"].update(warning_findings=1),
            lambda r: r["reason_codes"].remove("recovery_window_checked"),
            lambda r: r["reason_codes"].append("read_only_audit"),
            lambda r: r["llm_ledger"].update(ledger=PRIVATE),
        )
        for mutate in mutations:
            candidate = deepcopy(report)
            mutate(candidate)
            with self.assertRaises(ContractError) as failure:
                validate_workspace_health_report(candidate)
            self.assertNotIn(PRIVATE, str(failure.exception))
            with self.assertRaises(ContractError):
                render_workspace_health_markdown(candidate)

    def test_cli_exit_codes_json_markdown_and_fixed_safe_failure(self):
        before = self.snapshot()
        code, output, error = self.cli()
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output), self.audit())
        self.assertEqual(self.snapshot(), before)

        code, output, error = self.cli("--session-dates", SESSION, "--format", "markdown")
        self.assertEqual((code, error), (2, ""))
        self.assertEqual(output.rstrip("\n"), render_workspace_health_markdown(
            self.audit(scheduled_dates=[SESSION]),
        ).rstrip("\n"))
        self.assertEqual(self.snapshot(), before)

        self.database.unlink()
        code, output, error = self.cli()
        self.assertEqual((code, error), (3, ""))
        self.assertEqual(json.loads(output)["database"]["status"], "missing")

        malformed_calendar = self.root / f"{PRIVATE}.json"
        malformed_calendar.write_text(PRIVATE, encoding="utf-8")
        cases = (
            (self.root / PRIVATE, ()),
            (r"\\server\share\masked", ()),
            (self.workspace, ("--format", PRIVATE)),
            (self.workspace, ("--calendar-file", str(malformed_calendar))),
            (self.workspace, ("--calendar-file", str(malformed_calendar), "--session-dates", SESSION)),
            (self.workspace, ("--now", PRIVATE)),
            (self.workspace, ("--" + PRIVATE,)),
        )
        errors = []
        for workspace, arguments in cases:
            with self.subTest(arguments=arguments):
                code, output, error = self.cli(*arguments, workspace=workspace)
                self.assertEqual((code, output), (1, ""))
                self.assertIsInstance(json.loads(error), dict)
                self.assertNotIn(PRIVATE, error)
                errors.append(error)
        self.assertEqual(len(set(errors)), 1)

    def test_calendar_file_cli_matches_schedule_date_list(self):
        fixture = Path(__file__).resolve().parents[1] / "config/sse-2026-scheduled-days.example.json"
        calendar = compile_scheduled_sessions(json.loads(fixture.read_text(encoding="utf-8")))
        calendar_file = self.root / (PRIVATE + " # calendar.json")
        calendar_file.write_text(json.dumps(calendar), encoding="utf-8")
        before = self.snapshot()
        calendar_before = (calendar_file.read_bytes(), calendar_file.stat().st_mtime_ns)

        code, output, error = self.cli("--calendar-file", str(calendar_file))
        self.assertEqual((code, error), (2, ""))
        report = json.loads(output)
        self.assertEqual(report, self.audit(scheduled_dates=calendar["scheduled_sessions"]))
        due = 2 * sum(day <= SESSION for day in calendar["scheduled_sessions"])
        self.assertEqual(report["recovery"]["missed_slots"], due)
        self.assertNotIn(PRIVATE, output)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((calendar_file.read_bytes(), calendar_file.stat().st_mtime_ns), calendar_before)
