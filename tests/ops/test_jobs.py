"""Offline integration and contract regressions for the Batch57 operations layer."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from importlib.resources import files
import io
import json
import os
from pathlib import Path
from shutil import copytree, ignore_patterns
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from market_intel.cli import main
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.offline import ingest_fixture
from market_intel.ops.jobs import (
    export_windows_task_templates,
    run_locked_dual_brief_job,
    validate_ops_dual_job_result,
    validate_windows_template_bundle,
    verify_windows_task_templates,
)
from market_intel.ops.scheduler import (
    acquire_run_lock,
    inspect_run_lock,
    record_ops_run,
    release_run_lock,
)
from market_intel.ops.status import (
    build_ops_status_report,
    render_ops_status_markdown,
    validate_ops_status_report,
)
from market_intel.report.render import verify_published_dual_report
from market_intel.store import connect


_DAY = "2026-11-06"
_CUTOFF = "2026-11-06T08:30:00Z"
_NOW = "2026-11-06T08:35:00Z"
_STALE = "2026-11-06T08:20:00Z"
_CANARY = "PRIVATE_TEST_CANARY"
_REPORT = "post_20261106"
_JOB_MODULE = "market_intel.ops.jobs"
_TEMPLATE_NAMES = {"pre_market.xml", "post_market.xml", "run-job.ps1", "install-tasks.ps1", "manifest.json"}


class _NoEnv(dict):
    def _forbidden(self, *args, **kwargs):
        raise AssertionError("operation must not access os.environ")

    __getitem__ = __setitem__ = get = keys = items = values = __contains__ = __iter__ = copy = _forbidden


class _IntSubclass(int):
    pass


class _StrSubclass(str):
    pass


def _snapshot(root):
    state = {}
    for path in sorted(root.rglob("*")):
        entry = path.lstat()
        regular = path.is_file() and not path.is_symlink() and not getattr(entry, "st_file_attributes", 0) & 0x400
        state[path.relative_to(root).as_posix()] = (entry.st_mtime_ns, path.read_bytes() if regular else None)
    return state


def _with_hash(payload, field):
    payload[field] = payload_sha256({key: value for key, value in payload.items() if key != field})
    return payload


class _OfflineCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="batch57_")))
        self.workspace = self.root / "workspace"
        self.archive = self.root / "archive"
        self.workspace.mkdir()
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("real network call forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def cli(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(os, "environ", _NoEnv()),
            patch("argparse.ArgumentParser", side_effect=AssertionError("argparse")),
            patch("getopt.getopt", side_effect=AssertionError("getopt")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = main([str(argument) for argument in arguments])
        return code, out.getvalue(), err.getvalue()

    def junction(self, label, target):
        link = self.root / label
        if os.name == "nt":
            created = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, check=False,
            )
            self.assertEqual(created.returncode, 0, repr(created.stderr))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(link.unlink)
        return link

    def assert_cli_failure(self, args, reason):
        code, out, err = self.cli(*args)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertNotIn(_CANARY, err)
        self.assertEqual(json.loads(err)["reason"], reason)


class LockedDualBriefTests(_OfflineCase):
    def setUp(self):
        super().setUp()
        db_path = self.workspace / "market.db"
        with closing(connect(db_path)) as db:
            fixture = json.loads(files("market_intel").joinpath("fixtures/demo.json").read_text(encoding="utf-8"))
            ingest_fixture(db, fixture, self.workspace)

    @unittest.skipUnless(os.name == "nt", "Requires Windows PowerShell")
    def test_powershell_file_run_job_resolves_default_root_and_rejects_blank_root(self):
        source = Path(__file__).resolve().parents[2] / "src" / "market_intel"
        copytree(source, self.root / "src" / "market_intel", ignore=ignore_patterns("__pycache__"))
        templates = self.root / "scripts" / "windows"
        export_windows_task_templates(templates, workspace_rel="workspace", archive_rel="archive")
        env = {key: value for key, value in os.environ.items() if key != "DEEPSEEK_API_KEY"}
        env["MARKET_INTEL_PYTHON"] = sys.executable
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        command = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(templates / "run-job.ps1"),
            "-Job", "post_market", "-SessionDate", _DAY, "-Cutoff", _CUTOFF,
            "-RunId", "ps_file_default", "-ReportId", _REPORT, "-IncludeSynthetic",
        ]

        before = _snapshot(self.workspace)
        for blank in ("", "  "):
            with self.subTest(repository_root=blank):
                result = subprocess.run(
                    [*command, "-RepositoryRoot", blank],
                    cwd=self.workspace, env=env, capture_output=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Use a local repository root.", result.stderr)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(_snapshot(self.workspace), before)
                self.assertFalse(self.archive.exists())

        result = subprocess.run(command, cwd=self.workspace, env=env, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        job = json.loads(result.stdout)
        self.assertEqual(job["status"], "degraded")
        self.assertEqual(job["report_id"], _REPORT)
        self.assertIs(job["verified"], True)
        self.assertIs(job["is_synthetic"], True)
        self.assertEqual(verify_published_dual_report(self.archive, _REPORT)["status"], "verified")

    @property
    def journal(self):
        return self.workspace / "ops" / "runs.jsonl"

    def records(self):
        return [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]

    def run_job(self, *, workspace=None, archive=None, **overrides):
        arguments = {
            "job_name": "post_market",
            "market_session_date": _DAY,
            "cutoff": _CUTOFF,
            "scheduled_for": _CUTOFF,
            "now_utc": _NOW,
            "run_id": "run_post",
            "report_id": _REPORT,
            "include_synthetic": True,
        }
        return run_locked_dual_brief_job(
            self.workspace if workspace is None else workspace,
            self.archive if archive is None else archive,
            **(arguments | overrides),
        )

    def job_cli(self, *extra):
        return self.cli(
            "ops-run-dual-brief", "--workspace", self.workspace, "--archive-dir", self.archive,
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _CUTOFF,
            "--run-id", "cli_batch57", "--report-id", "cli_report", "--now", _NOW,
            *extra,
        )

    def assert_unlocked(self):
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_NOW)["state"], "unlocked")
        self.assertFalse((self.workspace / "ops" / "run.lock").exists())

    def hold_lock(self, *, now=_NOW, ttl=600):
        result = acquire_run_lock(
            self.workspace, job_name="post_market", run_id="holder", now_utc=now,
            lock_id="holder_lock", ttl_seconds=ttl,
        )
        self.assertEqual(result["status"], "acquired")

    def test_store_publication_verifies_and_records_degraded_synthetic_result(self):
        with patch.object(os, "environ", _NoEnv()):
            result = self.run_job()
        self.assertEqual(len(result), 21)
        self.assertEqual(result["schema_version"], "ops-dual-job-result/0.1")
        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["reason_code"], "degraded_publication")
        self.assertIs(result["is_synthetic"], True)
        self.assertIs(result["verified"], True)
        self.assertIs(result["network_called"], False)
        self.assertIs(result["lock_released"], True)
        self.assertEqual(result["manifest_status"], "degraded")
        self.assertEqual(self.records(), [result["run_record"]])
        self.assertEqual(verify_published_dual_report(self.archive, _REPORT)["status"], "verified")
        self.assertTrue((self.archive / _REPORT / "brief.md").is_file())
        self.assertTrue((self.archive / _REPORT / "brief.html").is_file())
        self.assert_unlocked()

    def test_active_lock_records_skip_and_preserves_existing_owner(self):
        self.hold_lock()
        lock = self.workspace / "ops" / "run.lock"
        before = (lock.read_bytes(), lock.stat().st_mtime_ns)
        with patch(f"{_JOB_MODULE}.publish_dual_report") as publisher:
            result = self.run_job()
        publisher.assert_not_called()
        self.assertEqual(result["status"], "skipped_locked")
        self.assertEqual(result["reason_code"], "lock_held_active")
        self.assertIsNone(result["lock_id"])
        self.assertIs(result["lock_released"], False)
        self.assertEqual(self.records(), [result["run_record"]])
        self.assertEqual(self.records()[0]["outcome"], "skipped_locked")
        self.assertEqual((lock.read_bytes(), lock.stat().st_mtime_ns), before)
        self.assertFalse(self.archive.exists())

    def test_expired_lock_disabled_records_skip_without_recovery(self):
        self.hold_lock(now=_STALE, ttl=60)
        lock = self.workspace / "ops" / "run.lock"
        before = lock.read_bytes()
        result = self.run_job(recover_expired=False)
        self.assertEqual(result["status"], "skipped_locked")
        self.assertEqual(result["reason_code"], "stale_lock_recovery_disabled")
        self.assertEqual(lock.read_bytes(), before)
        self.assertFalse((self.workspace / "ops" / "stale-locks").exists())
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.records()[0]["outcome"], "skipped_locked")

    def test_stale_lock_archived_and_retrospective_result_stays_degraded(self):
        self.hold_lock(now=_STALE, ttl=60)
        previous = (self.workspace / "ops" / "run.lock").read_bytes()
        result = self.run_job(retrospective_catchup=True)
        self.assertEqual(result["status"], "degraded")
        self.assertIs(result["retrospective_catchup"], True)
        self.assertIs(result["stale_lock_recovered"], True)
        self.assertEqual(result["recovered_stale_lock_id"], "holder_lock")
        self.assertNotEqual(result["lock_id"], "holder_lock")
        self.assertEqual((self.workspace / result["archived_stale_lock"]).read_bytes(), previous)
        reasons = result["run_record"]["reason_codes"]
        self.assertIn("retrospective_catchup", reasons)
        self.assertIn("stale_lock_recovered", reasons)
        self.assert_unlocked()

    def test_corrupt_lock_preserves_workspace_and_leaves_no_journal(self):
        ops = self.workspace / "ops"
        ops.mkdir()
        (ops / "run.lock").write_text("{invalid", encoding="utf-8")
        before = _snapshot(self.root)
        with patch(f"{_JOB_MODULE}.publish_dual_report") as publisher:
            result = self.run_job()
        publisher.assert_not_called()
        self.assertEqual(result["status"], "blocked_corrupt_lock")
        self.assertEqual(result["reason_code"], "lock_corrupt_manual_check_required")
        self.assertIs(result["recorded_run"], False)
        self.assertIsNone(result["run_record"])
        self.assertEqual(_snapshot(self.root), before)

    def test_network_failure_is_recorded_without_publisher_and_releases_lock(self):
        with patch(f"{_JOB_MODULE}.publish_dual_report") as publisher:
            result = self.run_job(simulate_network_failure=True)
        publisher.assert_not_called()
        self.assertEqual(result["status"], "failed_network")
        self.assertEqual(result["reason_code"], "network_unreachable")
        self.assertEqual(self.records(), [result["run_record"]])
        self.assertIn("network_unreachable", self.records()[0]["reason_codes"])
        self.assertIs(result["network_called"], False)
        self.assert_unlocked()
        self.assertFalse(self.archive.exists())

    def test_citation_gate_records_failure_without_verifier_or_archive(self):
        blocked = {"status": "blocked_by_citation_gate", "published": False, "report_id": _REPORT}
        with (
            patch(f"{_JOB_MODULE}.publish_dual_report", return_value=blocked) as publisher,
            patch(f"{_JOB_MODULE}.verify_published_dual_report") as verifier,
        ):
            result = self.run_job()
        publisher.assert_called_once()
        verifier.assert_not_called()
        self.assertEqual(result["status"], "blocked_by_citation_gate")
        self.assertEqual(result["reason_code"], "citation_gate_blocked")
        self.assertEqual(self.records()[0]["outcome"], "failed_runtime")
        self.assertEqual(self.records(), [result["run_record"]])
        self.assert_unlocked()
        self.assertFalse(self.archive.exists())

    def test_publish_and_verify_exceptions_record_runtime_failure_and_release(self):
        valid = {"status": "published", "is_synthetic": False, "reason_codes": [], "report_id": _REPORT}
        for stage in ("publish", "verify"):
            with (
                self.subTest(stage=stage),
                patch(
                    f"{_JOB_MODULE}.publish_dual_report", return_value=valid,
                    side_effect=RuntimeError(_CANARY) if stage == "publish" else None,
                ),
                patch(f"{_JOB_MODULE}.verify_published_dual_report", side_effect=OSError(_CANARY)),
            ):
                result = self.run_job(run_id=f"failed_{stage}")
                self.assertEqual(result["status"], "failed_runtime")
                self.assertEqual(result["reason_code"], "runtime_error")
                self.assertNotIn(_CANARY, json.dumps(result))
                self.assert_unlocked()
        self.assertEqual([row["outcome"] for row in self.records()], ["failed_runtime", "failed_runtime"])

    def test_success_validator_checks_lock_manifest_and_nested_record_bindings(self):
        manifest = {"status": "published", "is_synthetic": False, "reason_codes": [], "report_id": _REPORT}
        verified = {"status": "verified", "report_id": _REPORT, "report_status": "published"}
        with (
            patch(f"{_JOB_MODULE}.publish_dual_report", return_value=manifest),
            patch(f"{_JOB_MODULE}.verify_published_dual_report", return_value=verified),
        ):
            result = self.run_job(include_synthetic=False)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(self.records()[0]["outcome"], "succeeded")
        before = deepcopy(result)
        with patch.object(os, "environ", _NoEnv()):
            validate_ops_dual_job_result(result)
        self.assertEqual(result, before)
        for changes in (
            {"unexpected": "field"}, {"verified": 1}, {"lock_released": False}, {"lock_id": None},
            {"recorded_run": False}, {"network_called": True}, {"is_synthetic": True},
            {"retrospective_catchup": True}, {"manifest_status": "degraded"},
            {"market_session_date": "2026-02-30"}, {"run_id": _StrSubclass("run_post")},
            {"recovered_stale_lock_id": "old_lock"}, {"archived_stale_lock": "ops/stale-locks/../unsafe.json"},
            {"run_record": {**result["run_record"], "run_id": "other_run"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_ops_dual_job_result({**result, **changes})

    def test_invalid_job_inputs_are_rejected_before_lock_without_writes(self):
        cases = (
            {"run_id": f"{_CANARY}/invalid"}, {"market_session_date": "2026-02-30"},
            {"cutoff": "2026-11-06T08:30:00+08:00"}, {"now_utc": "invalid UTC"},
            {"include_synthetic": 1}, {"ttl_seconds": True}, {"ttl_seconds": 29},
            {"retrospective_catchup": 0}, {"archive": self.workspace / "nested"},
            {"archive": self.root}, {"archive": r"\\server\share"},
            {"workspace": self.root / "missing"}, {"report_id": "CON"},
            {"replay_dir": self.root / "missing_overlay"},
        )
        before = _snapshot(self.root)
        with patch(f"{_JOB_MODULE}.acquire_run_lock", wraps=acquire_run_lock) as acquisition:
            for changes in cases:
                with self.subTest(changes=changes), self.assertRaises(ValueError) as error:
                    self.run_job(**changes)
                self.assertNotIn(_CANARY, str(error.exception))
                self.assertEqual(_snapshot(self.root), before)
        acquisition.assert_not_called()

    def test_existing_report_corrupt_journal_and_duplicate_run_are_prelock_failures(self):
        target = self.archive / _REPORT
        target.mkdir(parents=True)
        (target / "sentinel").write_bytes(b"preserve")
        before = _snapshot(self.root)
        with patch(f"{_JOB_MODULE}.acquire_run_lock", wraps=acquire_run_lock) as acquisition:
            with self.assertRaisesRegex(ValueError, "dual_report_already_exists"):
                self.run_job()
            self.assertEqual(_snapshot(self.root), before)
            self.journal.parent.mkdir()
            self.journal.write_text("{}\n", encoding="utf-8")
            before = _snapshot(self.root)
            with self.assertRaises(ValueError):
                self.run_job(report_id="unused")
            self.assertEqual(_snapshot(self.root), before)
        acquisition.assert_not_called()

        self.journal.unlink()
        self.run_job(report_id="unused", simulate_network_failure=True)
        before = _snapshot(self.root)
        with patch(f"{_JOB_MODULE}.acquire_run_lock", wraps=acquire_run_lock) as acquisition:
            with self.assertRaisesRegex(ValueError, "ops_run_id_conflict"):
                self.run_job(report_id="still_unused")
            self.assertEqual(_snapshot(self.root), before)
        acquisition.assert_not_called()

    def test_job_rejects_live_and_dangling_archive_junctions_before_lock(self):
        live = self.root / "archive_target"
        live.mkdir()
        links = (
            self.junction("linked_archive", live),
            self.junction("dangling_archive", self.root / "missing_archive"),
        )
        before = _snapshot(self.root)
        with patch(f"{_JOB_MODULE}.acquire_run_lock", wraps=acquire_run_lock) as acquisition:
            for link in links:
                with self.subTest(link=link.name), self.assertRaises(ValueError):
                    self.run_job(archive=link)
                self.assertEqual(_snapshot(self.root), before)
        acquisition.assert_not_called()

    def test_journal_write_failure_releases_held_lock(self):
        with patch(f"{_JOB_MODULE}.record_ops_run", side_effect=OSError(_CANARY)):
            with self.assertRaises((OSError, ValueError)):
                self.run_job(simulate_network_failure=True)
        self.assert_unlocked()
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.archive.exists())

    def test_job_cli_exit_codes_match_recorded_outcomes_without_env_access(self):
        self.hold_lock()
        code, out, err = self.job_cli()
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["status"], "skipped_locked")
        release_run_lock(self.workspace, lock_id="holder_lock")
        for status, expected_code, extra in (
            ("failed_network", 1, ("--simulate-network-failure",)),
            ("blocked_by_citation_gate", 2, ()),
            ("degraded", 0, ("--include-synthetic",)),
        ):
            # The CLI fixture uses a single run_id. Journal files belong to this test.
            self.journal.unlink()
            kwargs = {"return_value": {"status": "blocked_by_citation_gate"}}
            if status == "blocked_by_citation_gate":
                with patch(f"{_JOB_MODULE}.publish_dual_report", **kwargs):
                    code, out, err = self.job_cli(*extra)
            else:
                code, out, err = self.job_cli(*extra)
            self.assertEqual((code, err), (expected_code, ""))
            self.assertEqual(json.loads(out)["status"], status)
            self.assert_unlocked()


class OpsStatusTests(_OfflineCase):
    def _record(self, identity, job="post_market", outcome="failed_network"):
        reasons = {
            "failed_network": "network_unreachable", "failed_runtime": "runtime_error",
            "skipped_locked": "lock_held_active", "succeeded": "normal_completion",
        }
        return record_ops_run(self.workspace, {
            "schema_version": "ops-run-record/0.1", "run_id": identity, "job_name": job,
            "market_session_date": _DAY, "scheduled_for": _CUTOFF, "started_at": _CUTOFF,
            "finished_at": _NOW, "outcome": outcome, "reason_codes": [reasons[outcome]],
            "report_id": "report_a" if outcome == "succeeded" else None,
            "lock_id": None if outcome == "skipped_locked" else "lock_a",
            "stale_lock_recovered": False, "is_synthetic": False,
        })

    def test_empty_workspace_report_is_read_only_and_validates_all_invariants(self):
        before = _snapshot(self.root)
        with patch.object(os, "environ", _NoEnv()):
            report = build_ops_status_report(self.workspace, now_utc=_NOW)
            validate_ops_status_report(report)
            rendered = render_ops_status_markdown(report)
        self.assertEqual(len(report), 18)
        self.assertEqual(report["lock_state"], "unlocked")
        self.assertEqual(report["overall_status"], "attention_required")
        self.assertEqual(report["attention_codes"], ["no_runs_recorded"])
        self.assertEqual(report["last_run_by_job"], {})
        self.assertIsNone(report["recovery_plan"])
        self.assertNotIn("\r", rendered)
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse((self.workspace / "ops").exists())
        for changes in (
            {"read_only": 1}, {"network_called": 0}, {"total_runs": _IntSubclass(0)},
            {"recent_failure_runs_count": 1}, {"lock_conflict_runs_count": 1},
            {"missed_slots_count": 2}, {"attention_codes": []}, {"overall_status": "ok"},
            {"last_run_by_job": {"unknown": {}}}, {"status_sha256": "0" * 64},
        ):
            case = {**report, **changes}
            if "status_sha256" not in changes:
                _with_hash(case, "status_sha256")
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_ops_status_report(case)

    def test_status_counts_lock_and_recovery_are_derived_read_only(self):
        self._record("network_attempt")
        self._record("runtime_attempt", outcome="failed_runtime")
        self._record("locked_attempt", outcome="skipped_locked")
        self._record("pre_success", job="pre_market", outcome="succeeded")
        acquire_run_lock(
            self.workspace, job_name="post_market", now_utc=_STALE,
            ttl_seconds=60, run_id="stale_run", lock_id="stale",
        )
        before = _snapshot(self.root)
        report = build_ops_status_report(self.workspace, now_utc=_NOW, scheduled_dates=[_DAY])
        self.assertEqual(report["total_runs"], 4)
        self.assertEqual(report["recent_failure_runs_count"], 2)
        self.assertEqual(report["lock_conflict_runs_count"], 1)
        self.assertEqual(report["missed_slots_count"], 1)
        self.assertEqual(report["lock_state"], "expired")
        self.assertEqual(report["attention_codes"], [
            "lock_conflicts_present", "lock_expired", "missed_runs_present",
            "network_failures_present", "runtime_failures_present",
        ])
        self.assertIs(report["recovery_plan"]["auto_execute"], False)
        self.assertEqual(report["last_run_by_job"]["pre_market"]["run_id"], "pre_success")
        self.assertEqual(_snapshot(self.root), before)

    def test_corrupt_lock_takes_precedence_and_markdown_redacts_untrusted_plan_text(self):
        ops = self.workspace / "ops"
        ops.mkdir()
        (ops / "run.lock").write_bytes(b"bad lock")
        report = build_ops_status_report(self.workspace, now_utc=_NOW, scheduled_dates=[_DAY])
        self.assertEqual(report["lock_state"], "corrupt")
        self.assertEqual(report["overall_status"], "blocked_or_corrupt")
        self.assertIn("lock_corrupt", report["attention_codes"])
        report["recovery_plan"]["pending_recovery_actions"][0]["recommended_command"] = (
            f"<script>bad()</script> ` [link](javascript:bad()) ` api_key={_CANARY}"
        )
        _with_hash(report, "status_sha256")
        before = deepcopy(report)
        with patch.object(os, "environ", _NoEnv()):
            markdown = render_ops_status_markdown(report)
        self.assertEqual(report, before)
        self.assertNotIn("<script>", markdown)
        line = next(line for line in markdown.splitlines() if "[link](javascript:" in line)
        tick = chr(96)
        self.assertEqual(line.count(tick), 2)
        self.assertIn("[link](javascript:", line.split(tick)[1])
        self.assertIn("&#96;", line)
        self.assertNotIn(_CANARY, markdown)
        self.assertNotIn("\r", markdown)

    def test_status_cli_strict_calendar_handling_and_markdown(self):
        calendar = self.root / "calendar.json"
        calendar.write_text(canonical_json({
            "schema_version": "scheduled-session-snapshot/0.1", "scheduled_sessions": [_DAY],
        }), encoding="utf-8")
        base = ("ops-status-report", "--workspace", self.workspace, "--now", _NOW)
        before = _snapshot(self.root)
        code, out, err = self.cli(*base, "--calendar-file", calendar)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["missed_slots_count"], 2)
        code, out, err = self.cli(*base, "--session-dates", _DAY, "--format", "markdown")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(_DAY, out)
        self.assertEqual(_snapshot(self.root), before)
        self.assert_cli_failure((*base, "--calendar-file", calendar, "--session-dates", _DAY), "ops_status_invalid")
        for bad in (
            b'\xef\xbb\xbf{}', b'{"scheduled_sessions": [], "scheduled_sessions": []}',
            b'{"scheduled_sessions": NaN}', b'{"scheduled_sessions": Infinity}',
            b" " * (1024 * 1024 + 1),
        ):
            calendar.write_bytes(bad)
            self.assert_cli_failure((*base, "--calendar-file", calendar), "ops_status_invalid")


class WindowsTemplatesTests(_OfflineCase):
    @unittest.skipUnless(os.name == "nt", "Requires Windows PowerShell")
    def test_powershell_file_installer_defaults_to_dry_run_and_rejects_blank_root(self):
        templates = self.root / "scripts" / "windows"
        export_windows_task_templates(templates, workspace_rel="workspace", archive_rel="archive")
        command = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(templates / "install-tasks.ps1"),
        ]
        env = {key: value for key, value in os.environ.items() if key != "DEEPSEEK_API_KEY"}
        before = _snapshot(self.root)
        preview = subprocess.run(command, cwd=self.workspace, env=env, capture_output=True, check=False)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        commands = preview.stdout.splitlines()
        self.assertEqual(len(commands), 2)
        for line, job in zip(commands, (b"pre_market", b"post_market"), strict=True):
            self.assertTrue(line.startswith(b'schtasks.exe /Create /TN "market_intel_' + job + b'"'))
            self.assertTrue(line.endswith(job + b'.xml"'))
        for blank in ("", "  "):
            with self.subTest(repository_root=blank):
                result = subprocess.run(
                    [*command, "-RepositoryRoot", blank],
                    cwd=self.workspace, env=env, capture_output=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"Use a local repository root.", result.stderr)
                self.assertEqual(result.stdout, b"")
        self.assertEqual(_snapshot(self.root), before)

    def test_default_export_matches_repository_and_verifies_read_only(self):
        directory = self.root / "templates"
        manifest = export_windows_task_templates(directory)
        self.assertEqual(set(path.name for path in directory.iterdir()), _TEMPLATE_NAMES)
        self.assertEqual(len(manifest), 12)
        self.assertIs(manifest["installed_to_os"], False)
        self.assertIs(manifest["auto_enabled"], False)
        self.assertIs(manifest["contains_credentials"], False)
        self.assertIs(manifest["read_only_safe_defaults"], True)
        for name in ("pre_market.xml", "post_market.xml"):
            task = ET.fromstring((directory / name).read_bytes())
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            self.assertEqual(task.findtext("t:Settings/t:Enabled", namespaces=ns), "false")
            self.assertEqual(task.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")
            self.assertEqual(task.findtext("t:Settings/t:StartWhenAvailable", namespaces=ns), "true")
            self.assertEqual(task.findtext("t:Actions/t:Exec/t:Command", namespaces=ns), "%MARKET_INTEL_PYTHON%")
        self.assertIn("-DryRun", (directory / "install-tasks.ps1").read_text(encoding="utf-8"))
        self.assertIn("ops-run-dual-brief", (directory / "run-job.ps1").read_text(encoding="utf-8"))
        checked_in = Path(__file__).resolve().parents[2] / "scripts" / "windows"
        before = _snapshot(self.root)
        checked_before = _snapshot(checked_in)
        with patch.object(os, "environ", _NoEnv()):
            validate_windows_template_bundle(manifest)
            self.assertEqual(verify_windows_task_templates(directory), manifest)
            self.assertEqual(verify_windows_task_templates(checked_in), manifest)
        for name in _TEMPLATE_NAMES:
            self.assertEqual((directory / name).read_bytes(), (checked_in / name).read_bytes())
        self.assertEqual(_snapshot(self.root), before)
        self.assertEqual(_snapshot(checked_in), checked_before)

    def test_rehashed_template_tamper_and_extra_files_fail_verification(self):
        destination = self.root / "templates"
        manifest = export_windows_task_templates(destination)
        blob = (destination / "pre_market.xml").read_bytes().replace(b"<Enabled>false", b"<Enabled>true")
        (destination / "pre_market.xml").write_bytes(blob)
        manifest["files"]["pre_market_xml"]["sha256"] = sha256(blob).hexdigest()
        manifest["files"]["pre_market_xml"]["size_bytes"] = len(blob)
        _with_hash(manifest, "bundle_sha256")
        validate_windows_template_bundle(manifest)
        (destination / "manifest.json").write_text(canonical_json(manifest) + "\n", encoding="utf-8")
        before = _snapshot(self.root)
        with self.assertRaises(ValueError):
            verify_windows_task_templates(destination)
        self.assertEqual(_snapshot(self.root), before)

        extra = self.root / "extra"
        export_windows_task_templates(extra)
        (extra / "unlisted.txt").write_bytes(b"unexpected")
        before = _snapshot(self.root)
        with self.assertRaises(ValueError):
            verify_windows_task_templates(extra)
        self.assertEqual(_snapshot(self.root), before)

    def test_template_validator_and_export_reject_unsafe_paths_and_no_overwrite(self):
        output = self.root / "templates"
        manifest = export_windows_task_templates(output)
        before = _snapshot(self.root)
        with self.assertRaisesRegex(ValueError, "ops_template_destination_exists"):
            export_windows_task_templates(output)
        self.assertEqual(_snapshot(self.root), before)
        for changes in (
            {"workspace_rel": "../escape"}, {"archive_rel": "data/live/nested"},
            {"archive_rel": "DATA/LIVE"}, {"pre_market_local": "16:30"}, {"post_market_local": "24:00"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                export_windows_task_templates(self.root / "new", **changes)
            self.assertEqual(_snapshot(self.root), before)
        for changes in (
            {"installed_to_os": True}, {"auto_enabled": 0}, {"contains_credentials": True},
            {"read_only_safe_defaults": 1}, {"bundle_sha256": "0" * 64},
            {"files": {**manifest["files"], "unexpected": {}}},
        ):
            candidate = {**manifest, **changes}
            if "bundle_sha256" not in changes:
                _with_hash(candidate, "bundle_sha256")
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_windows_template_bundle(candidate)

    def test_junction_and_unc_paths_are_rejected_by_template_and_status(self):
        output = self.root / "templates"
        manifest = export_windows_task_templates(output)
        self.assertEqual(verify_windows_task_templates(output), manifest)
        for bad in (r"\\server\share", "//server/share"):
            with self.subTest(path=bad):
                for operation in (verify_windows_task_templates, export_windows_task_templates, build_ops_status_report):
                    with self.assertRaises(ValueError):
                        operation(bad)

        for label, target in (("live", output), ("dangling", self.root / "missing_target")):
            with self.subTest(label=label):
                junction = self.junction(label, target)
                with self.assertRaises(ValueError):
                    verify_windows_task_templates(junction)
                with self.assertRaises(ValueError):
                    export_windows_task_templates(junction)
                with self.assertRaises(ValueError):
                    build_ops_status_report(junction)

    def test_templates_cli_export_verify_and_command_errors_use_no_environment(self):
        dest = self.root / "templates"
        base = ("ops-windows-templates", "--dir", dest, "--action")
        code, out, err = self.cli(*base, "export", "--workspace-rel", "fixtures/synthetic")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["workspace_rel"], "fixtures/synthetic")
        before = _snapshot(self.root)
        self.assertEqual(self.cli(*base, "verify"), (0, out, ""))
        self.assertEqual(_snapshot(self.root), before)
        for command, reason in (
            ("ops-run-dual-brief", "ops_job_invalid"),
            ("ops-status-report", "ops_status_invalid"),
            ("ops-windows-templates", "ops_templates_invalid"),
        ):
            self.assert_cli_failure((command, f"--{_CANARY}"), reason)
            self.assert_cli_failure((command, "--workspace", self.workspace, "--workspace", self.workspace), reason)
            code, usage, err = self.cli(command, "--help")
            self.assertEqual((code, err), (0, ""))
            self.assertIn(command, usage)


if __name__ == "__main__":
    unittest.main()
