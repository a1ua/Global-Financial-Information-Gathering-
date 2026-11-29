import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from market_intel.cli import main as cli_main
from market_intel.offline import ingest_fixture
from market_intel.store import connect
from test_session_brief import _make_bundle


SESSION = "2026-11-06"
PRE_CUTOFF = f"{SESSION}T00:30:00Z"
AFTER_PRE_CUTOFF = f"{SESSION}T00:30:00.000001Z"
POST_CUTOFF = f"{SESSION}T08:30:00Z"
AFTER_CLOSE = f"{SESSION}T09:00:00Z"


def _snapshot(workspace):
    return {
        path.relative_to(workspace): (path.stat().st_mtime_ns,
                                      path.read_bytes() if path.is_file() else None)
        for path in (workspace, *workspace.rglob("*"))
    }


class OfflineE2EFaultMatrixTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "synthetic workspace"
        self.workspace.mkdir()

    def cli(self, command, *args, expected=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = cli_main([command, *map(str, args)])
        self.assertEqual(code, expected, f"{command}: {output.getvalue()} {error.getvalue()}")
        self.assertEqual(error.getvalue(), "")
        return json.loads(output.getvalue())

    def ingest(self, suffix, *, available_at=f"{SESSION}T00:06:00Z", previous=None,
               relation="supports"):
        bundle = _make_bundle(suffix=suffix, available_at=available_at,
                              title=f"Synthetic fixture {suffix}", text=f"Fixture evidence {suffix}.")
        raw = bundle["raw"]
        day = available_at[:10]
        for field in ("source_time_text", "source_published_at", "source_published_date",
                      "first_seen_at", "fetched_at"):
            raw[field] = raw[field].replace(SESSION, day, 1)
        if previous is not None:
            bundle["event"].update(
                event_id=previous["event_id"], version=previous["version"] + 1,
                supersedes_event_version_id=previous["event_version_id"],
            )
        bundle["evidence"]["relation"] = relation
        with closing(connect(self.workspace / "market.db")) as db:
            ingest_fixture(db, bundle, self.workspace)
        return bundle

    def publish(self, report_id, *, report_type="pre_market", now=f"{SESSION}T00:31:00Z",
                expected=0, extra=()):
        cutoff = PRE_CUTOFF if report_type == "pre_market" else POST_CUTOFF
        return self.cli(
            "ops-run-session-brief", "--workspace", self.workspace, "--report-type", report_type,
            "--session-date", SESSION, "--cutoff", cutoff, "--scheduled-for", cutoff,
            "--now", now, "--run-id", f"run_{report_id}", "--report-id", report_id, *extra,
            expected=expected,
        )

    def audit(self, *, expected=0, workspace=None, now=AFTER_CLOSE, extra=()):
        workspace = self.workspace if workspace is None else workspace
        before = _snapshot(workspace)
        result = self.cli("ops-workspace-audit", "--workspace", workspace,
                          "--now", now, *extra, expected=expected)
        self.assertEqual(_snapshot(workspace), before)
        self.assertTrue(result["read_only"])
        return result

    def conflicts(self, report_id):
        return self.cli("inspect-session-brief-conflicts", "--workspace", self.workspace,
                        "--report-id", report_id)

    def manifest(self, report_id):
        path = self.workspace / "reports" / report_id / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_multi_day_publication_and_supplement_preserve_the_cutoff(self):
        prior = self.ingest("early", available_at="2026-11-05T00:20:00Z",
                            relation="contradicts")["event"]
        separate = self.ingest("separate")["event"]
        self.assertTrue(self.publish("pre_original")["verified"])
        original = self.conflicts("pre_original")

        current = self.ingest("at_cutoff", available_at=PRE_CUTOFF, previous=prior)["event"]
        late = self.ingest("one_microsecond_late", available_at=AFTER_PRE_CUTOFF,
                           previous=current, relation="contradicts")["event"]
        self.assertTrue(self.publish("pre_supplement", now=f"{SESSION}T00:35:00Z",
                                     extra=("--supersedes", "pre_original"))["verified"])
        self.assertTrue(self.publish("post_original", report_type="post_market", now=AFTER_CLOSE)["verified"])

        self.assertEqual(self.conflicts("pre_original"), original)
        supplement = self.manifest("pre_supplement")
        self.assertEqual(supplement["supersedes_report_id"], "pre_original")
        self.assertEqual(supplement["input_manifest"]["event_version_ids"],
                         sorted([current["event_version_id"], separate["event_version_id"]]))
        self.assertEqual(self.manifest("post_original")["input_manifest"]["event_version_ids"],
                         sorted([late["event_version_id"], separate["event_version_id"]]))
        pre_conflicts = self.conflicts("pre_supplement")
        prior_result, = pre_conflicts["direct_contradictions"]
        self.assertEqual(prior_result["scope"], "prior_visible_revision")
        self.assertEqual(prior_result["event_version_id"], prior["event_version_id"])
        self.assertEqual(pre_conflicts["counts"]["published_contradictions"], 0)
        self.assertEqual(self.conflicts("post_original")["counts"]["published_contradictions"], 1)

        result = self.audit(expected=2)
        self.assertEqual(result["reports"]["verified_session_briefs"], 3)
        self.assertEqual(result["reports"]["session_brief_direct_contradictions"], 4)
        self.assertEqual(result["reports"]["session_brief_prior_revision_contradictions"], 2)
        self.assertEqual({finding["code"] for finding in result["findings"]},
                         {"session_brief_contradictions_present"})

    def test_lock_contention_stale_recovery_and_missed_slot_catchup(self):
        self.ingest("contention")
        # Keep the holder's lease live while the competing runner attempts publication.
        acquired = self.cli("ops-lock-acquire", "--workspace", self.workspace, "--job", "pre_market",
                            "--run-id", "other_runner", "--lock-id", "other_lock", "--ttl-seconds", 120,
                            "--now", PRE_CUTOFF)
        self.assertTrue(acquired["acquired"])
        lock_path = self.workspace / "ops" / "run.lock"
        held_lock = lock_path.read_bytes()
        skipped = self.publish("pre_blocked", expected=2)
        self.assertEqual(skipped["status"], "skipped_locked")
        self.assertTrue(skipped["recorded_run"])
        self.assertEqual(lock_path.read_bytes(), held_lock)
        self.assertFalse((self.workspace / "reports" / "pre_blocked").exists())

        planning_now = f"{SESSION}T01:00:00Z"
        plan_args = ("--session-dates", SESSION)
        plan = self.cli("ops-plan-recovery", "--workspace", self.workspace, "--now", planning_now,
                        *plan_args)
        self.assertEqual((plan["scheduled_slots_checked"], plan["missed_slots"]), (1, 1))
        action, = plan["pending_recovery_actions"]
        self.assertEqual(action["last_failed_run_id"], "run_pre_blocked")
        self.assertEqual(action["miss_reason"], "previous_lock_conflict")
        waiting = self.audit(expected=2, now=planning_now, extra=plan_args)
        self.assertEqual({finding["code"] for finding in waiting["findings"]},
                         {"missed_scheduled_runs", "ops_lock_expired"})

        caught_up = self.publish("pre_catchup", now=f"{SESSION}T01:01:00Z",
                                 extra=("--retrospective-catchup",))
        self.assertTrue(caught_up["stale_lock_recovered"])
        self.assertEqual(caught_up["recovered_stale_lock_id"], "other_lock")
        self.assertEqual((self.workspace / caught_up["archived_stale_lock"]).read_bytes(), held_lock)
        self.assertIn("retrospective_catchup", caught_up["run_record"]["reason_codes"])
        self.assertTrue(caught_up["lock_released"])
        self.assertFalse(lock_path.exists())
        self.assertTrue(self.publish("post_on_time", report_type="post_market", now=POST_CUTOFF)["verified"])

        historical = self.audit(expected=2, now=planning_now, extra=plan_args)
        self.assertEqual(historical["recovery"]["missed_slots"], 1)
        result = self.audit(extra=plan_args)
        self.assertEqual(result["recovery"], {"evaluated": True, "status": "ok",
                         "scheduled_slots_checked": 2, "completed_slots": 2, "missed_slots": 0})
        self.assertEqual(result["ops"]["stale_locks_archived_count"], 1)
        self.assertEqual(result["ops"]["counts_by_outcome"]["skipped_locked"], 1)
        self.assertEqual(result["ops"]["counts_by_outcome"]["degraded"], 2)

    def test_backup_restore_replay_and_audit_the_restored_workspace(self):
        self.assertTrue(self.cli("demo", "--workspace", self.workspace)["synthetic"])
        published = self.publish("pre_for_backup")
        backup, restored, replay = (self.root / name for name in ("backup", "restored", "replay"))

        backed_up = self.cli("backup", "--workspace", self.workspace, "--destination", backup)
        self.assertEqual(backed_up["status"], "backed_up")
        self.assertEqual(self.cli("verify-backup", "--backup", backup)["status"], "verified")
        self.assertEqual(self.cli("restore", "--backup", backup, "--destination", restored)["status"], "restored")
        replayed = self.cli("replay-session-brief", "--workspace", restored,
                            "--report-id", "pre_for_backup", "--destination", replay)
        self.assertEqual(replayed["status"], "replayed")
        for name in ("brief.html", "brief.md"):
            original_file = self.workspace / "reports" / "pre_for_backup" / name
            replayed_file = replay / "pre_for_backup" / name
            replayed_bytes = replayed_file.read_bytes()
            self.assertEqual(replayed_bytes, original_file.read_bytes())
            self.assertEqual(hashlib.sha256(replayed_bytes).hexdigest(), published["artifact_sha256"][name])

        result = self.audit(workspace=restored)
        self.assertEqual(result["overall_status"], "healthy_offline_degraded")
        self.assertEqual(result["reports"]["verified_legacy_reports"], 1)
        self.assertEqual(result["reports"]["verified_session_briefs"], 1)

    def test_fault_matrix_localizes_corruption_without_writing(self):
        bundle = self.ingest("integrity")
        self.assertTrue(self.publish("pre_integrity")["verified"])
        brief = self.workspace / "reports" / "pre_integrity" / "brief.md"
        raw = self.workspace / bundle["raw"]["content_ref"]
        for path, component, code in (
            (brief, "reports", "report_verification_failed"),
            (raw, "raw_evidence", "raw_evidence_hash_mismatch"),
        ):
            with self.subTest(component=component):
                original = path.read_bytes()
                path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
                try:
                    result = self.audit(expected=3)
                finally:
                    path.write_bytes(original)
                matches = [finding for finding in result["findings"] if finding["code"] == code]
                self.assertEqual(len(matches), 1)
                self.assertEqual((matches[0]["severity"], matches[0]["component"]), ("critical", component))
                self.assertEqual(result["reports"]["failed_report_ids"], ["pre_integrity"])

        (self.workspace / "reports" / ".staging-interrupted").mkdir()
        (self.workspace / "ops" / "run.lock").write_bytes(b"{broken")
        result = self.audit(expected=3)
        self.assertEqual({finding["code"] for finding in result["findings"]},
                         {"orphaned_report_staging_dir", "ops_lock_corrupt"})
        self.assertEqual(result["reports"]["verified_session_briefs"], 1)
        self.assertEqual(result["reports"]["orphaned_staging_dirs_count"], 1)
        self.assertEqual(result["ops"]["lock_state"], "corrupt")

        with closing(sqlite3.connect(self.workspace / "market.db")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        result = self.audit(expected=3)
        self.assertEqual(result["database"]["status"], "unsupported_journal_mode")
        self.assertEqual(result["raw_evidence"]["status"], "skipped_database_unavailable")
        self.assertEqual({finding["code"] for finding in result["findings"]}, {
            "database_unsupported_journal_mode", "orphaned_report_staging_dir", "ops_lock_corrupt",
        })


if __name__ == "__main__":
    unittest.main()
