"""Independent adversarial QA suite for Batch48 (B48-WORKSPACE-HEALTH-AUDIT)."""

import builtins
from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel.cli import main as cli_main
from market_intel.contracts import ContractError
from market_intel.contracts.workspace_health import (
    OUTCOMES,
    SCHEMA_VERSION,
    derive_reason_codes,
    validate_workspace_health_report,
)
from market_intel.llm.binding import ensure_workspace_ledger
from market_intel.offline import ingest_fixture, render
from market_intel.ops.scheduler import acquire_run_lock, record_ops_run
from market_intel.ops.workspace_health import (
    audit_workspace_health,
    render_workspace_health_markdown,
)
from market_intel.report.session_brief import render_session_brief
from market_intel.store import connect
from test_ops_scheduler import _sample_run
from test_session_brief import _make_bundle


NOW = "2026-11-23T09:00:00Z"
CUTOFF = "2026-11-23T00:30:00Z"
POST_CUTOFF = "2026-11-23T08:30:00Z"
SESSION = "2026-11-23"
CANARY_SECRET = "sk-deepseek-qa-b48-secret-canary-987654"
CANARY_TEXT = "QA_B48_PRIVATE_TEXT_CANARY_XZ91"
CANARY_PATH = "qa-b48-path-canary # %25 中文工作区"


def _make_junction(test_case, link_path, target_path):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            test_case.skipTest("Windows directory junctions unavailable")
        test_case.addCleanup(lambda p=link_path: p.rmdir() if p.exists() or p.is_symlink() else None)
    else:
        link_path.symlink_to(target_path, target_is_directory=True)
        test_case.addCleanup(lambda p=link_path: p.unlink() if p.is_symlink() else None)


def _snapshot(root):
    entries = {}
    for path in (root, *sorted(root.rglob("*"))):
        rel = path.relative_to(root).as_posix()
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        is_reparse = bool(getattr(st, "st_file_attributes", 0) & 0x400)
        if path.is_symlink() or is_reparse:
            entries[rel] = ("link", st.st_mtime_ns)
        elif path.is_file():
            entries[rel] = ("file", st.st_mtime_ns, path.read_bytes())
        else:
            entries[rel] = ("dir", st.st_mtime_ns)
    return entries


def _base_valid_report():
    return {
        "schema_version": SCHEMA_VERSION,
        "evaluated_at": NOW,
        "workspace_sha256": "a" * 64,
        "read_only": True,
        "overall_status": "healthy_offline_degraded",
        "database": {
            "status": "ok",
            "schema_version": 5,
            "integrity_check_ok": True,
            "foreign_key_check_ok": True,
            "raw_items_count": 0,
            "event_versions_count": 0,
            "evidence_count": 0,
            "receipts_count": 0,
        },
        "raw_evidence": {
            "status": "ok",
            "checked_files": 0,
            "missing_files": 0,
            "hash_mismatches": 0,
            "symlink_violations": 0,
        },
        "reports": {
            "status": "ok",
            "total_reports": 0,
            "verified_legacy_reports": 0,
            "verified_session_briefs": 0,
            "failed_reports": 0,
            "failed_report_ids": [],
            "invalid_entries_count": 0,
            "orphaned_staging_dirs_count": 0,
            "session_brief_direct_contradictions": 0,
            "session_brief_prior_revision_contradictions": 0,
        },
        "ops": {
            "lock_state": "unlocked",
            "journal_status": "empty",
            "total_runs": 0,
            "counts_by_outcome": {outcome: 0 for outcome in OUTCOMES},
            "stale_locks_archived_count": 0,
            "leftover_temp_locks_count": 0,
        },
        "recovery": {
            "evaluated": False,
            "status": "not_evaluated",
            "scheduled_slots_checked": 0,
            "completed_slots": 0,
            "missed_slots": 0,
        },
        "llm_ledger": {
            "status": "not_configured",
            "ledger_id": None,
        },
        "findings": [],
        "counts": {
            "critical_findings": 0,
            "warning_findings": 0,
        },
        "reason_codes": [
            "read_only_audit",
            "offline_audit_only",
            "all_offline_checks_passed",
        ],
    }


class Batch48ContractValidatorQATests(unittest.TestCase):
    """Adversarial unit tests for validate_workspace_health_report."""

    def assert_rejected(self, payload, *, canary=None):
        before = deepcopy(payload)
        with self.assertRaises(ContractError) as ctx:
            validate_workspace_health_report(payload)
        self.assertEqual(payload, before, "validator must never mutate input")
        if canary is not None:
            self.assertNotIn(canary, str(ctx.exception))

    def test_exact_top_and_subobject_keys_enforced(self):
        base = _base_valid_report()
        self.assertEqual(len(base), 14)
        before = deepcopy(base)
        validate_workspace_health_report(base)
        self.assertEqual(base, before)

        for non_dict in (None, [], "str", 123, True):
            with self.subTest(non_dict=non_dict):
                with self.assertRaises(ContractError):
                    validate_workspace_health_report(non_dict)

        for key in list(base):
            with self.subTest(missing_top=key):
                cand = deepcopy(base)
                del cand[key]
                self.assert_rejected(cand)
        cand = deepcopy(base)
        cand["extra_" + CANARY_TEXT] = 1
        self.assert_rejected(cand, canary=CANARY_TEXT)

        sub_paths = (
            ("database",),
            ("raw_evidence",),
            ("reports",),
            ("ops",),
            ("ops", "counts_by_outcome"),
            ("recovery",),
            ("llm_ledger",),
            ("counts",),
        )
        for path in sub_paths:
            target = base
            for seg in path:
                target = target[seg]
            for key in list(target):
                with self.subTest(missing_sub=(path, key)):
                    cand = deepcopy(base)
                    obj = cand
                    for seg in path:
                        obj = obj[seg]
                    del obj[key]
                    self.assert_rejected(cand)
            with self.subTest(extra_sub=path):
                cand = deepcopy(base)
                obj = cand
                for seg in path:
                    obj = obj[seg]
                obj["unexpected_" + CANARY_TEXT] = 0
                self.assert_rejected(cand, canary=CANARY_TEXT)

        # Finding exact 4-key check
        with_finding = deepcopy(base)
        with_finding["ops"]["lock_state"] = "expired"
        with_finding["overall_status"] = "degraded_warnings"
        with_finding["findings"] = [{
            "severity": "warning",
            "component": "ops",
            "code": "ops_lock_expired",
            "target_id": None,
        }]
        with_finding["counts"]["warning_findings"] = 1
        with_finding["reason_codes"] = derive_reason_codes(
            "degraded_warnings", with_finding["recovery"], with_finding["llm_ledger"],
        )
        validate_workspace_health_report(with_finding)
        for key in ("severity", "component", "code", "target_id"):
            cand = deepcopy(with_finding)
            del cand["findings"][0][key]
            self.assert_rejected(cand)
        cand = deepcopy(with_finding)
        cand["findings"][0]["extra"] = CANARY_TEXT
        self.assert_rejected(cand, canary=CANARY_TEXT)

    def test_bool_masquerading_as_int_and_negative_rejected_across_all_int_fields(self):
        base = _base_valid_report()
        int_locations = [
            ("database", "schema_version"),
            ("database", "raw_items_count"),
            ("database", "event_versions_count"),
            ("database", "evidence_count"),
            ("database", "receipts_count"),
            ("raw_evidence", "checked_files"),
            ("raw_evidence", "missing_files"),
            ("raw_evidence", "hash_mismatches"),
            ("raw_evidence", "symlink_violations"),
            ("reports", "total_reports"),
            ("reports", "verified_legacy_reports"),
            ("reports", "verified_session_briefs"),
            ("reports", "failed_reports"),
            ("reports", "invalid_entries_count"),
            ("reports", "orphaned_staging_dirs_count"),
            ("reports", "session_brief_direct_contradictions"),
            ("reports", "session_brief_prior_revision_contradictions"),
            ("ops", "total_runs"),
            ("ops", "stale_locks_archived_count"),
            ("ops", "leftover_temp_locks_count"),
            ("recovery", "scheduled_slots_checked"),
            ("recovery", "completed_slots"),
            ("recovery", "missed_slots"),
            ("counts", "critical_findings"),
            ("counts", "warning_findings"),
        ] + [("ops", "counts_by_outcome", outcome) for outcome in OUTCOMES]

        for loc in int_locations:
            for bad in (True, False, -1, 1.0, "0"):
                with self.subTest(loc=loc, bad=bad):
                    cand = deepcopy(base)
                    obj = cand
                    for seg in loc[:-1]:
                        obj = obj[seg]
                    obj[loc[-1]] = bad
                    self.assert_rejected(cand)

        for bad_ver in (0, 6, -1, None):
            with self.subTest(schema_version=bad_ver):
                cand = deepcopy(base)
                cand["database"]["schema_version"] = bad_ver
                self.assert_rejected(cand)

    def test_all_reason_codes_combinations_and_overall_status_bidirectional_checks(self):
        for overall in ("healthy_offline_degraded", "degraded_warnings", "unhealthy"):
            for evaluated in (False, True):
                for bound in (False, True):
                    with self.subTest(overall=overall, evaluated=evaluated, bound=bound):
                        r = _base_valid_report()
                        r["overall_status"] = overall
                        if evaluated:
                            r["recovery"].update(evaluated=True, status="ok")
                        if bound:
                            r["llm_ledger"].update(status="bound_ok", ledger_id="ledger_" + "b" * 32)
                        if overall == "degraded_warnings":
                            r["ops"]["lock_state"] = "expired"
                            r["findings"] = [{
                                "severity": "warning",
                                "component": "ops",
                                "code": "ops_lock_expired",
                                "target_id": None,
                            }]
                            r["counts"]["warning_findings"] = 1
                        elif overall == "unhealthy":
                            r["ops"]["lock_state"] = "corrupt"
                            r["findings"] = [{
                                "severity": "critical",
                                "component": "ops",
                                "code": "ops_lock_corrupt",
                                "target_id": None,
                            }]
                            r["counts"]["critical_findings"] = 1
                        expected = derive_reason_codes(overall, r["recovery"], r["llm_ledger"])
                        r["reason_codes"] = list(expected)
                        validate_workspace_health_report(r)

                        # Missing any derived reason code fails
                        for code in expected:
                            cand = deepcopy(r)
                            cand["reason_codes"].remove(code)
                            self.assert_rejected(cand)
                        # Duplicate reason code fails
                        cand = deepcopy(r)
                        cand["reason_codes"].append(expected[0])
                        self.assert_rejected(cand)
                        # Wrong overall_status for the counts fails
                        for other_status in ("healthy_offline_degraded", "degraded_warnings", "unhealthy"):
                            if other_status == overall:
                                continue
                            cand = deepcopy(r)
                            cand["overall_status"] = other_status
                            cand["reason_codes"] = derive_reason_codes(
                                other_status, cand["recovery"], cand["llm_ledger"],
                            )
                            self.assert_rejected(cand)

    def test_findings_sorting_dedup_rules_and_target_id_validation(self):
        r = _base_valid_report()
        r["database"].update(raw_items_count=1)
        r["raw_evidence"].update(status="corrupt", checked_files=1, missing_files=1)
        r["reports"].update(
            status="corrupt",
            total_reports=2,
            failed_reports=2,
            failed_report_ids=["rep_a", "rep_b"],
            orphaned_staging_dirs_count=1,
        )
        r["ops"].update(lock_state="expired")
        r["overall_status"] = "unhealthy"
        r["findings"] = [
            {"severity": "critical", "component": "raw_evidence", "code": "raw_evidence_missing", "target_id": None},
            {"severity": "critical", "component": "reports", "code": "report_verification_failed", "target_id": "rep_a"},
            {"severity": "critical", "component": "reports", "code": "report_verification_failed", "target_id": "rep_b"},
            {"severity": "warning", "component": "ops", "code": "ops_lock_expired", "target_id": None},
            {"severity": "warning", "component": "reports", "code": "orphaned_report_staging_dir", "target_id": None},
        ]
        r["counts"] = {"critical_findings": 3, "warning_findings": 2}
        r["reason_codes"] = derive_reason_codes("unhealthy", r["recovery"], r["llm_ledger"])
        validate_workspace_health_report(r)

        # Out-of-order findings (warning before critical, or rep_b before rep_a) rejected
        for swap_a, swap_b in ((0, 3), (1, 2), (3, 4)):
            cand = deepcopy(r)
            cand["findings"][swap_a], cand["findings"][swap_b] = cand["findings"][swap_b], cand["findings"][swap_a]
            self.assert_rejected(cand)

        # Wrong severity or wrong component for a valid code
        cand = deepcopy(r)
        cand["findings"][3]["severity"] = "critical"
        cand["counts"] = {"critical_findings": 4, "warning_findings": 1}
        self.assert_rejected(cand)

        cand = deepcopy(r)
        cand["findings"][3]["component"] = "reports"
        self.assert_rejected(cand)

        # Invalid target_id values rejected without echo
        for bad_target in (
            f"a/{CANARY_TEXT}",
            f"a\\{CANARY_TEXT}",
            f"bad {CANARY_TEXT}",
            "",
            "x" * 129,
            123,
            f"id\n{CANARY_TEXT}",
        ):
            with self.subTest(bad_target=bad_target):
                cand = deepcopy(r)
                cand["findings"][0]["target_id"] = bad_target
                self.assert_rejected(cand, canary=CANARY_TEXT)

        # Unsorted or duplicate failed_report_ids rejected
        cand = deepcopy(r)
        cand["reports"]["failed_report_ids"] = ["rep_b", "rep_a"]
        self.assert_rejected(cand)

        cand = deepcopy(r)
        cand["reports"]["failed_report_ids"] = ["rep_a", "rep_a"]
        self.assert_rejected(cand)

    def test_ledger_id_and_top_field_format_rejections(self):
        base = _base_valid_report()
        # Non-null ledger_id disallowed for non-identifiable statuses
        for status, extra_finding in (
            ("not_configured", None),
            ("binding_error", ("critical", "llm_ledger", "llm_ledger_binding_error")),
            ("unsupported_journal_mode", ("critical", "llm_ledger", "llm_ledger_unsupported_journal_mode")),
            ("symlink_forbidden", ("critical", "llm_ledger", "workspace_symlink_detected")),
        ):
            with self.subTest(status=status):
                cand = deepcopy(base)
                cand["llm_ledger"] = {"status": status, "ledger_id": "ledger_" + "a" * 32}
                if extra_finding is not None:
                    sev, comp, code = extra_finding
                    cand["overall_status"] = "unhealthy"
                    cand["findings"] = [{"severity": sev, "component": comp, "code": code, "target_id": None}]
                    cand["counts"] = {"critical_findings": 1, "warning_findings": 0}
                    cand["reason_codes"] = derive_reason_codes("unhealthy", cand["recovery"], cand["llm_ledger"])
                self.assert_rejected(cand)

        # Invalid workspace_sha256, evaluated_at, read_only
        for bad_sha in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n", CANARY_TEXT):
            cand = deepcopy(base)
            cand["workspace_sha256"] = bad_sha
            self.assert_rejected(cand, canary=CANARY_TEXT)
        for bad_ts in (
            "2026-11-23T09:00:00+00:00",
            "2026-11-23T09:00:00",
            "2026-02-29T00:00:00Z",
            "２０２６-11-23T09:00:00Z",
            CANARY_TEXT,
        ):
            cand = deepcopy(base)
            cand["evaluated_at"] = bad_ts
            self.assert_rejected(cand, canary=CANARY_TEXT)
        for bad_ro in (False, 1, "true", None):
            cand = deepcopy(base)
            cand["read_only"] = bad_ro
            self.assert_rejected(cand)

        # Recovery evaluated/status/slot mismatches
        recovery_bad = (
            {"evaluated": True, "status": "not_evaluated", "scheduled_slots_checked": 0, "completed_slots": 0, "missed_slots": 0},
            {"evaluated": False, "status": "ok", "scheduled_slots_checked": 0, "completed_slots": 0, "missed_slots": 0},
            {"evaluated": True, "status": "ok", "scheduled_slots_checked": 2, "completed_slots": 1, "missed_slots": 0},
            {"evaluated": True, "status": "missed_runs_detected", "scheduled_slots_checked": 1, "completed_slots": 1, "missed_slots": 0},
            {"evaluated": False, "status": "not_evaluated", "scheduled_slots_checked": 1, "completed_slots": 1, "missed_slots": 0},
        )
        for rec in recovery_bad:
            cand = deepcopy(base)
            cand["recovery"] = rec
            cand["reason_codes"] = derive_reason_codes(cand["overall_status"], rec, cand["llm_ledger"])
            self.assert_rejected(cand)

    def test_adversarial_validator_bypasses_contradictory_component_states_must_fail(self):
        """Contradictory component status vs overall_status/findings/cross-component state must be rejected."""
        # Bypass 1: raw_evidence.status == "corrupt" with healthy_offline_degraded and zero findings
        cand = _base_valid_report()
        cand["raw_evidence"]["status"] = "corrupt"
        with self.subTest("raw_corrupt_with_healthy_overall"):
            self.assert_rejected(cand)

        # Bypass 2: reports.status == "corrupt" with healthy_offline_degraded and zero findings
        cand = _base_valid_report()
        cand["reports"]["status"] = "corrupt"
        with self.subTest("reports_corrupt_with_healthy_overall"):
            self.assert_rejected(cand)

        # Bypass 3: database unavailable ("missing") while raw_evidence.status == "ok" or reports.status == "ok"
        for comp in ("raw_evidence", "reports"):
            cand = _base_valid_report()
            cand["database"].update(
                status="missing", schema_version=None,
                integrity_check_ok=False, foreign_key_check_ok=False,
            )
            cand["raw_evidence"]["status"] = "skipped_database_unavailable"
            cand["reports"]["status"] = "skipped_database_unavailable"
            cand[comp]["status"] = "ok"
            cand["overall_status"] = "unhealthy"
            cand["findings"] = [{
                "severity": "critical", "component": "database",
                "code": "database_missing", "target_id": None,
            }]
            cand["counts"] = {"critical_findings": 1, "warning_findings": 0}
            cand["reason_codes"] = derive_reason_codes("unhealthy", cand["recovery"], cand["llm_ledger"])
            with self.subTest(f"db_missing_but_{comp}_ok"):
                self.assert_rejected(cand)

        # Bypass 4: spurious workspace_symlink_detected on healthy database / raw / reports / bound ledger / recovery
        for comp in ("database", "raw_evidence", "reports", "recovery", "llm_ledger"):
            cand = _base_valid_report()
            if comp == "llm_ledger":
                cand["llm_ledger"] = {"status": "bound_ok", "ledger_id": "ledger_" + "a" * 32}
            cand["overall_status"] = "unhealthy"
            cand["findings"] = [{
                "severity": "critical", "component": comp,
                "code": "workspace_symlink_detected", "target_id": None,
            }]
            cand["counts"] = {"critical_findings": 1, "warning_findings": 0}
            cand["reason_codes"] = derive_reason_codes("unhealthy", cand["recovery"], cand["llm_ledger"])
            with self.subTest(f"spurious_symlink_on_healthy_{comp}"):
                self.assert_rejected(cand)

        # Bypass 5: recovery skipped_journal_corrupt when ops.journal_status is empty/ok (and inverse)
        cand = _base_valid_report()
        cand["recovery"].update(evaluated=True, status="skipped_journal_corrupt")
        cand["reason_codes"] = derive_reason_codes("healthy_offline_degraded", cand["recovery"], cand["llm_ledger"])
        with self.subTest("recovery_skipped_journal_corrupt_when_journal_empty"):
            self.assert_rejected(cand)

        cand = _base_valid_report()
        cand["ops"]["journal_status"] = "corrupt"
        cand["recovery"].update(evaluated=True, status="ok")
        cand["overall_status"] = "unhealthy"
        cand["findings"] = [{
            "severity": "critical", "component": "ops",
            "code": "ops_run_journal_corrupt", "target_id": None,
        }]
        cand["counts"] = {"critical_findings": 1, "warning_findings": 0}
        cand["reason_codes"] = derive_reason_codes("unhealthy", cand["recovery"], cand["llm_ledger"])
        with self.subTest("recovery_ok_when_journal_corrupt"):
            self.assert_rejected(cand)

        # Bypass 6: llm_ledger status bound_ok with null ledger_id
        cand = _base_valid_report()
        cand["llm_ledger"] = {"status": "bound_ok", "ledger_id": None}
        cand["reason_codes"] = derive_reason_codes("healthy_offline_degraded", cand["recovery"], cand["llm_ledger"])
        with self.subTest("bound_ok_with_null_ledger_id"):
            self.assert_rejected(cand)


class Batch48RuntimeSecurityQATests(unittest.TestCase):
    """Adversarial runtime, read-only, SQLite pre-check, junction, redaction, and CLI tests."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.workspace = self.root / "ws_parent" / CANARY_PATH
        self.workspace.mkdir(parents=True)
        self.db_path = self.workspace / "market.db"
        connect(self.db_path).close()

    def run_cli(self, *args, workspace=None, include_now=True):
        cmd = ["ops-workspace-audit", "--workspace", str(self.workspace if workspace is None else workspace)]
        if include_now:
            cmd.extend(["--now", NOW])
        cmd.extend(args)
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(cmd)
        return code, out.getvalue(), err.getvalue()

    def add_bundle(self, suffix, *, available_at="2026-11-23T00:06:00Z", previous=None, relation="supports", text=None):
        bundle = _make_bundle(
            suffix=suffix,
            title=f"Secret title {CANARY_TEXT} {suffix}",
            text=text or f"Secret body {CANARY_TEXT} {suffix}",
            available_at=available_at,
        )
        if previous is not None:
            bundle["event"].update(
                event_id=previous["event_id"],
                version=previous["version"] + 1,
                supersedes_event_version_id=previous["event_version_id"],
            )
        bundle["evidence"]["relation"] = relation
        with closing(connect(self.db_path)) as db:
            ingest_fixture(db, bundle, self.workspace)
        return bundle

    def test_empty_and_minimal_workspace_creates_zero_files_or_dirs(self):
        # 1. Completely empty workspace (no market.db, raw/, reports/, ops/, llm-state.db)
        empty_ws = self.root / "completely_empty_ws"
        empty_ws.mkdir()
        before = _snapshot(empty_ws)
        report = audit_workspace_health(empty_ws, now_utc=NOW)
        self.assertEqual(_snapshot(empty_ws), before)
        self.assertEqual(list(empty_ws.iterdir()), [])
        self.assertEqual(report["overall_status"], "unhealthy")
        self.assertEqual(report["database"]["status"], "missing")
        self.assertEqual(report["raw_evidence"], {
            "status": "skipped_database_unavailable",
            "checked_files": 0, "missing_files": 0, "hash_mismatches": 0, "symlink_violations": 0,
        })
        self.assertEqual(report["reports"]["status"], "skipped_database_unavailable")
        self.assertEqual(report["ops"]["lock_state"], "unlocked")
        self.assertEqual(report["ops"]["journal_status"], "empty")
        self.assertEqual(report["llm_ledger"], {"status": "not_configured", "ledger_id": None})

        # 2. Minimal workspace (only market.db)
        before_min = _snapshot(self.workspace)
        report_min = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(_snapshot(self.workspace), before_min)
        self.assertEqual([p.name for p in self.workspace.iterdir()], ["market.db"])
        self.assertEqual(report_min["overall_status"], "healthy_offline_degraded")

    def test_sqlite_prechecks_for_both_market_db_and_llm_state_db(self):
        # Test market.db pre-checks: WAL bytes, single WAL byte, 0-byte, 16-byte, 99-byte, garbage, sidecars
        valid_bytes = self.db_path.read_bytes()
        bad_headers = (
            ("zero_bytes", b"", "corrupt", "database_corrupt"),
            ("short_16", b"SQLite format 3\x00", "corrupt", "database_corrupt"),
            ("short_99", valid_bytes[:99], "corrupt", "database_corrupt"),
            ("garbage_100", b"X" * 100, "corrupt", "database_corrupt"),
            ("wal_22", valid_bytes[:18] + b"\x02\x02" + valid_bytes[20:], "unsupported_journal_mode", "database_unsupported_journal_mode"),
            ("wal_21", valid_bytes[:18] + b"\x02\x01" + valid_bytes[20:], "unsupported_journal_mode", "database_unsupported_journal_mode"),
            ("wal_12", valid_bytes[:18] + b"\x01\x02" + valid_bytes[20:], "unsupported_journal_mode", "database_unsupported_journal_mode"),
            ("bad_ver_33", valid_bytes[:18] + b"\x03\x03" + valid_bytes[20:], "corrupt", "database_corrupt"),
        )
        for label, content, exp_status, exp_code in bad_headers:
            with self.subTest(market_db=label):
                self.db_path.write_bytes(content)
                before = _snapshot(self.workspace)
                with patch("sqlite3.connect") as mock_connect:
                    report = audit_workspace_health(self.workspace, now_utc=NOW)
                mock_connect.assert_not_called()
                self.assertEqual(_snapshot(self.workspace), before)
                self.assertEqual(report["database"]["status"], exp_status)
                self.assertIn(exp_code, {f["code"] for f in report["findings"]})
                for sfx in ("-wal", "-shm", "-journal"):
                    self.assertFalse((self.workspace / ("market.db" + sfx)).exists())

        # Restore valid market.db, now test llm-state.db pre-checks!
        self.db_path.write_bytes(valid_bytes)
        ensure_workspace_ledger(self.workspace)
        llm_db = self.workspace / "llm-state.db"
        llm_valid = llm_db.read_bytes()

        # Real WAL switch on llm-state.db
        with closing(sqlite3.connect(llm_db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = _snapshot(self.workspace)
        real_connect = sqlite3.connect
        with patch("sqlite3.connect", wraps=real_connect) as spy:
            report = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertTrue(all("llm-state.db" not in str(c.args[0]) for c in spy.call_args_list))
        self.assertEqual(_snapshot(self.workspace), before)
        self.assertEqual(report["llm_ledger"], {"status": "unsupported_journal_mode", "ledger_id": None})
        self.assertIn("llm_ledger_unsupported_journal_mode", {f["code"] for f in report["findings"]})

        # Sidecars, 0-byte, truncated, garbage on llm-state.db -> never opens llm-state.db
        for label, content, sidecar, exp_status, exp_code in (
            ("zero_bytes", b"", None, "binding_error", "llm_ledger_binding_error"),
            ("short_16", b"SQLite format 3\x00", None, "binding_error", "llm_ledger_binding_error"),
            ("short_99", llm_valid[:99], None, "binding_error", "llm_ledger_binding_error"),
            ("garbage_100", b"Z" * 100, None, "binding_error", "llm_ledger_binding_error"),
            ("sidecar_wal", llm_valid, "-wal", "unsupported_journal_mode", "llm_ledger_unsupported_journal_mode"),
            ("sidecar_shm", llm_valid, "-shm", "unsupported_journal_mode", "llm_ledger_unsupported_journal_mode"),
            ("sidecar_journal", llm_valid, "-journal", "unsupported_journal_mode", "llm_ledger_unsupported_journal_mode"),
        ):
            with self.subTest(llm_db=label):
                for sfx in ("-wal", "-shm", "-journal"):
                    p = self.workspace / ("llm-state.db" + sfx)
                    if p.exists():
                        p.unlink()
                llm_db.write_bytes(content)
                if sidecar is not None:
                    (self.workspace / ("llm-state.db" + sidecar)).write_bytes(b"sidecar")
                before = _snapshot(self.workspace)
                with patch("sqlite3.connect", wraps=real_connect) as spy:
                    report = audit_workspace_health(self.workspace, now_utc=NOW)
                self.assertTrue(all("llm-state.db" not in str(c.args[0]) for c in spy.call_args_list))
                self.assertEqual(_snapshot(self.workspace), before)
                self.assertEqual(report["llm_ledger"], {"status": exp_status, "ledger_id": None})
                self.assertIn(exp_code, {f["code"] for f in report["findings"]})

    def test_deepseek_api_key_and_raw_paths_and_content_never_leaked(self):
        self.add_bundle("canary1", relation="contradicts")
        with closing(connect(self.db_path)) as db:
            render(db, self.workspace, CUTOFF, "leg_canary")
            render_session_brief(
                db, self.workspace, report_type="pre_market",
                market_session_date=SESSION, cutoff=CUTOFF,
                report_id="sb_canary", default_synthetic=True,
            )
        ledger = ensure_workspace_ledger(self.workspace)
        self.assertIn("ledger", ledger)
        raw_ledger_path = ledger["ledger"]

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": CANARY_SECRET}):
            before = _snapshot(self.workspace)
            code_j, out_j, err_j = self.run_cli("--format", "json")
            code_m, out_m, err_m = self.run_cli("--format", "markdown")
            self.assertEqual((code_j, err_j), (2, ""))
            self.assertEqual((code_m, err_m), (2, ""))
            self.assertEqual(_snapshot(self.workspace), before)

            parsed = json.loads(out_j)
            self.assertEqual(parsed["llm_ledger"], {"status": "bound_ok", "ledger_id": ledger["ledger_id"]})
            self.assertIn("llm_ledger_bound_offline", parsed["reason_codes"])

            for rendered in (out_j, out_m):
                for forbidden in (
                    CANARY_SECRET,
                    CANARY_TEXT,
                    CANARY_PATH,
                    str(self.workspace),
                    raw_ledger_path,
                    "llm-state.db",
                    "https://example.com",
                    os.environ.get("USERNAME", "NEVER_MATCH_EMPTY_USER") or "NEVER_MATCH_EMPTY_USER",
                ):
                    if len(forbidden) >= 4:
                        self.assertNotIn(forbidden, rendered)

    def test_simultaneous_multi_component_fault_isolation_and_exit_3(self):
        b1 = self.add_bundle("keep")
        b2 = self.add_bundle("gone", text=f"delete me {CANARY_TEXT}")
        with closing(connect(self.db_path)) as db:
            leg_dir = render(db, self.workspace, CUTOFF, "leg_tamper")
            sb_dir = render_session_brief(
                db, self.workspace, report_type="pre_market",
                market_session_date=SESSION, cutoff=CUTOFF,
                report_id="sb_tamper", default_synthetic=True,
            )
        # 1. Corrupt raw_evidence (1-byte flip + 1 missing)
        p1 = self.workspace / b1["raw"]["content_ref"]
        orig = p1.read_bytes()
        p1.write_bytes(bytes([orig[0] ^ 0xFF]) + orig[1:])
        (self.workspace / b2["raw"]["content_ref"]).unlink()
        # 2. Tamper brief.md by 1 byte & legacy brief.html by 1 byte
        sb_md = sb_dir / "brief.md"
        sb_bytes = sb_md.read_bytes()
        sb_md.write_bytes(bytes([sb_bytes[0] ^ 1]) + sb_bytes[1:])
        leg_html = leg_dir / "brief.html"
        leg_bytes = leg_html.read_bytes()
        leg_html.write_bytes(bytes([leg_bytes[0] ^ 1]) + leg_bytes[1:])
        # 3. Orphaned .staging-xyz dir + invalid report dir name + file in reports/
        (self.workspace / "reports" / ".staging-xyz").mkdir()
        (self.workspace / "reports" / "bad name!").mkdir()
        (self.workspace / "reports" / "stray_file.txt").write_text(CANARY_TEXT, encoding="utf-8")
        # 4. Corrupt ops/run.lock + corrupt ops/runs.jsonl + leftover temp locks
        ops = self.workspace / "ops"
        ops.mkdir()
        (ops / "run.lock").write_text("{bad lock", encoding="utf-8")
        (ops / "runs.jsonl").write_text("not-json\n", encoding="utf-8")
        (ops / ".lock-staging-abc").write_text("tmp", encoding="utf-8")
        (ops / ".stale-recovery.lock").write_text("tmp", encoding="utf-8")
        (ops / ".runs-journal.lock").write_text("tmp", encoding="utf-8")
        # 5. Corrupt llm-binding.json
        ensure_workspace_ledger(self.workspace)
        (self.workspace / "llm-binding.json").write_text("{corrupt", encoding="utf-8")

        before = _snapshot(self.workspace)
        code, stdout, stderr = self.run_cli("--session-dates", SESSION)
        self.assertEqual((code, stderr), (3, ""))
        self.assertEqual(_snapshot(self.workspace), before)
        report = json.loads(stdout)
        validate_workspace_health_report(report)
        self.assertEqual(report["overall_status"], "unhealthy")
        self.assertEqual(report["reports"]["failed_report_ids"], ["leg_tamper", "sb_tamper"])
        self.assertEqual(report["reports"]["invalid_entries_count"], 2)
        self.assertEqual(report["reports"]["orphaned_staging_dirs_count"], 1)
        self.assertEqual(report["ops"]["leftover_temp_locks_count"], 3)
        self.assertEqual(report["recovery"]["status"], "skipped_journal_corrupt")
        self.assertEqual(report["llm_ledger"], {"status": "binding_error", "ledger_id": None})

        codes = {(f["severity"], f["component"], f["code"]) for f in report["findings"]}
        self.assertEqual(codes, {
            ("critical", "raw_evidence", "raw_evidence_missing"),
            ("critical", "raw_evidence", "raw_evidence_hash_mismatch"),
            ("critical", "reports", "report_verification_failed"),
            ("critical", "reports", "report_directory_invalid"),
            ("critical", "ops", "ops_lock_corrupt"),
            ("critical", "ops", "ops_run_journal_corrupt"),
            ("critical", "llm_ledger", "llm_ledger_binding_error"),
            ("warning", "reports", "orphaned_report_staging_dir"),
            ("warning", "ops", "leftover_ops_temp_lock"),
        })
        self.assertNotIn(CANARY_TEXT, stdout)

    def test_db_unavailable_with_invalid_and_staging_reports_plus_ops_and_ledger(self):
        ensure_workspace_ledger(self.workspace)
        (self.workspace / "reports" / ".staging-orphan").mkdir(parents=True)
        (self.workspace / "reports" / "bad name!").mkdir(parents=True)
        acquire_run_lock(
            self.workspace, job_name="pre_market", run_id="r1",
            lock_id="l1", ttl_seconds=60, now_utc=CUTOFF,
        )
        self.db_path.unlink()

        before = _snapshot(self.workspace)
        report = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(_snapshot(self.workspace), before)
        validate_workspace_health_report(report)
        self.assertEqual(report["database"]["status"], "missing")
        self.assertEqual(report["raw_evidence"], {
            "status": "skipped_database_unavailable",
            "checked_files": 0, "missing_files": 0, "hash_mismatches": 0, "symlink_violations": 0,
        })
        self.assertEqual(report["reports"]["status"], "corrupt")
        self.assertEqual(report["reports"]["total_reports"], 0)
        self.assertEqual(report["reports"]["invalid_entries_count"], 1)
        self.assertEqual(report["reports"]["orphaned_staging_dirs_count"], 1)
        self.assertEqual(report["ops"]["lock_state"], "expired")
        self.assertEqual(report["llm_ledger"]["status"], "bound_ok")
        self.assertIn("llm_ledger_bound_offline", report["reason_codes"])

    def test_multi_session_brief_contradiction_summation_and_supplement_chain(self):
        v1 = self.add_bundle("v1", available_at="2026-11-23T00:10:00Z", relation="contradicts")["event"]
        with closing(connect(self.db_path)) as db:
            render_session_brief(
                db, self.workspace, report_type="pre_market",
                market_session_date=SESSION, cutoff=CUTOFF,
                report_id="sb_v1", default_synthetic=True,
            )
        v2 = self.add_bundle("v2", available_at="2026-11-23T00:20:00Z", previous=v1, relation="supports")["event"]
        with closing(connect(self.db_path)) as db:
            render_session_brief(
                db, self.workspace, report_type="pre_market",
                market_session_date=SESSION, cutoff=CUTOFF,
                report_id="sb_v2", supersedes_report_id="sb_v1", default_synthetic=True,
            )
        self.add_bundle("v3", available_at="2026-11-23T05:00:00Z", previous=v2, relation="contradicts")
        with closing(connect(self.db_path)) as db:
            render_session_brief(
                db, self.workspace, report_type="post_market",
                market_session_date=SESSION, cutoff=POST_CUTOFF,
                report_id="sb_post", default_synthetic=True,
            )

        # sb_v1: 1 direct (published), 0 prior
        # sb_v2: 1 direct (0 published, 1 prior=v1)
        # sb_post: 2 direct (1 published=v3, 1 prior=v1)
        report = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(report["overall_status"], "degraded_warnings")
        self.assertEqual(report["reports"]["verified_session_briefs"], 3)
        self.assertEqual(report["reports"]["session_brief_direct_contradictions"], 4)
        self.assertEqual(report["reports"]["session_brief_prior_revision_contradictions"], 2)
        self.assertEqual(
            {(f["severity"], f["component"], f["code"]) for f in report["findings"]},
            {("warning", "reports", "session_brief_contradictions_present")},
        )

    def test_ops_active_lock_cross_workspace_lock_duplicate_run_id_and_failed_runtime(self):
        # Active lock -> healthy_offline_degraded (exit 0)
        acquire_run_lock(
            self.workspace, job_name="pre_market", run_id="r_active",
            lock_id="l_active", ttl_seconds=600, now_utc=NOW,
        )
        # Non-failure run record (skipped_locked) does NOT trigger ops_recent_failures_present
        record_ops_run(self.workspace, _sample_run(
            run_id="run_skip", outcome="skipped_locked",
            reason_codes=["lock_held_active"], report_id=None,
        ))
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (0, ""))
        rep = json.loads(out)
        self.assertEqual(rep["ops"]["lock_state"], "active")
        self.assertEqual(rep["ops"]["journal_status"], "ok")
        self.assertEqual(rep["ops"]["total_runs"], 1)
        self.assertEqual(rep["findings"], [])

        # failed_runtime triggers ops_recent_failures_present (exit 2)
        record_ops_run(self.workspace, _sample_run(
            run_id="run_fail_rt", outcome="failed_runtime",
            reason_codes=["runtime_error"], report_id=None,
        ))
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (2, ""))
        self.assertIn("ops_recent_failures_present", {f["code"] for f in json.loads(out)["findings"]})

        # Cross-workspace lock copied from another workspace -> ops_lock_corrupt (exit 3)
        other_ws = self.root / "other_ws"
        other_ws.mkdir()
        acquire_run_lock(
            other_ws, job_name="pre_market", run_id="r_other",
            lock_id="l_other", ttl_seconds=600, now_utc=NOW,
        )
        (self.workspace / "ops" / "run.lock").write_bytes((other_ws / "ops" / "run.lock").read_bytes())
        # Duplicate run_id in runs.jsonl -> ops_run_journal_corrupt
        jpath = self.workspace / "ops" / "runs.jsonl"
        first_line = jpath.read_text(encoding="utf-8").splitlines()[0]
        jpath.write_text(jpath.read_text(encoding="utf-8") + first_line + "\n", encoding="utf-8")

        code, out, err = self.run_cli()
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["ops"]["lock_state"], "corrupt")
        self.assertEqual(rep["ops"]["journal_status"], "corrupt")
        self.assertEqual(rep["ops"]["total_runs"], 0)
        self.assertTrue({"ops_lock_corrupt", "ops_run_journal_corrupt"} <= {f["code"] for f in rep["findings"]})

    def test_llm_ledger_all_binding_error_variants_and_unbound(self):
        # 1. Orphan llm-binding.json without llm-state.db -> binding_error
        (self.workspace / "llm-binding.json").write_text("{}", encoding="utf-8")
        rep = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(rep["llm_ledger"], {"status": "binding_error", "ledger_id": None})
        (self.workspace / "llm-binding.json").unlink()

        # 2. Valid bound_ok -> then wrong ledger_path -> binding_error
        ensure_workspace_ledger(self.workspace)
        binding_path = self.workspace / "llm-binding.json"
        binding = json.loads(binding_path.read_text(encoding="utf-8"))
        wrong_path = deepcopy(binding)
        wrong_path["ledger_path"] = str(self.root / "elsewhere" / "llm-state.db")
        binding_path.write_text(json.dumps(wrong_path), encoding="utf-8")
        rep = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(rep["llm_ledger"], {"status": "binding_error", "ledger_id": None})

        # 3. Wrong ledger_id -> binding_error
        wrong_id = deepcopy(binding)
        wrong_id["ledger_id"] = "ledger_" + "0" * 32
        binding_path.write_text(json.dumps(wrong_id), encoding="utf-8")
        rep = audit_workspace_health(self.workspace, now_utc=NOW)
        self.assertEqual(rep["llm_ledger"], {"status": "binding_error", "ledger_id": None})

        # 4. Unbound (remove llm-binding.json) -> unbound warning (exit 2)
        binding_path.unlink()
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (2, ""))
        rep = json.loads(out)
        self.assertEqual(rep["llm_ledger"]["status"], "unbound")
        self.assertEqual(rep["llm_ledger"]["ledger_id"], binding["ledger_id"])
        self.assertIn("llm_ledger_unbound", {f["code"] for f in rep["findings"]})

    def test_windows_junction_preflight_and_internal_components(self):
        outside = self.root / "outside_target"
        outside.mkdir()
        secret_file = outside / "outside.txt"
        secret_file.write_text(CANARY_TEXT, encoding="utf-8")

        # 1. Workspace itself is a junction -> CLI exit 1, stdout empty, JSON stderr
        ws_junc = self.root / "ws_self_junction"
        _make_junction(self, ws_junc, self.workspace)
        code, out, err = self.run_cli(workspace=ws_junc)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "workspace_health_invalid")

        # 2. Workspace ancestor is a junction -> CLI exit 1
        anc_junc = self.root / "ws_ancestor_junction"
        _make_junction(self, anc_junc, self.workspace.parent)
        code, out, err = self.run_cli(workspace=anc_junc / self.workspace.name)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "workspace_health_invalid")

        # 3. Internal junctions across components -> CLI exit 3, workspace_symlink_detected
        def make_fresh_ws(name):
            ws = self.root / name
            ws.mkdir()
            connect(ws / "market.db").close()
            return ws

        # 3a. raw/ is a junction
        ws = make_fresh_ws("j_raw_dir")
        b = _make_bundle(suffix="jr", text="raw text", available_at="2026-11-23T00:06:00Z")
        with closing(connect(ws / "market.db")) as db:
            ingest_fixture(db, b, ws)
        raw_file = ws / b["raw"]["content_ref"]
        raw_file.unlink()
        raw_file.parent.rmdir()
        _make_junction(self, ws / "raw", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertIn(("raw_evidence", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3b. raw/<sha>.txt is a junction inside raw/
        ws = make_fresh_ws("j_raw_item")
        with closing(connect(ws / "market.db")) as db:
            ingest_fixture(db, b, ws)
        raw_item = ws / b["raw"]["content_ref"]
        raw_item.unlink()
        _make_junction(self, raw_item, outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["raw_evidence"]["symlink_violations"], 1)
        self.assertIn(("raw_evidence", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3c. reports/ is a junction
        ws = make_fresh_ws("j_reports_dir")
        _make_junction(self, ws / "reports", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertIn(("reports", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3d. reports/<id> is a junction
        ws = make_fresh_ws("j_report_child")
        (ws / "reports").mkdir()
        _make_junction(self, ws / "reports" / "rep_junc", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertIn(("reports", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3e. ops/ is a junction
        ws = make_fresh_ws("j_ops_dir")
        _make_junction(self, ws / "ops", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["ops"]["lock_state"], "symlink_forbidden")
        self.assertEqual(rep["ops"]["journal_status"], "symlink_forbidden")
        self.assertIn(("ops", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3f. llm-binding.json is a junction
        ws = make_fresh_ws("j_ledger")
        _make_junction(self, ws / "llm-binding.json", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["llm_ledger"], {"status": "symlink_forbidden", "ledger_id": None})
        self.assertIn(("llm_ledger", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3g. market.db is a junction
        ws = self.root / "j_market_db"
        ws.mkdir()
        _make_junction(self, ws / "market.db", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["database"]["status"], "symlink_forbidden")
        self.assertIn(("database", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3h. reports/<id>/brief.md is a junction
        ws = make_fresh_ws("j_report_brief_child")
        (ws / "reports" / "rep_inner").mkdir(parents=True)
        _make_junction(self, ws / "reports" / "rep_inner" / "brief.md", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertIn(
            ("reports", "workspace_symlink_detected", "rep_inner"),
            {(f["component"], f["code"], f["target_id"]) for f in rep["findings"]},
        )

        # 3i. ops/stale-locks is a junction
        ws = make_fresh_ws("j_ops_stale")
        (ws / "ops").mkdir()
        _make_junction(self, ws / "ops" / "stale-locks", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertIn(("ops", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # 3j. llm-state.db is a junction
        ws = make_fresh_ws("j_llm_db")
        _make_junction(self, ws / "llm-state.db", outside)
        code, out, err = self.run_cli(workspace=ws)
        self.assertEqual((code, err), (3, ""))
        rep = json.loads(out)
        self.assertEqual(rep["llm_ledger"], {"status": "symlink_forbidden", "ledger_id": None})
        self.assertIn(("llm_ledger", "workspace_symlink_detected"), {(f["component"], f["code"]) for f in rep["findings"]})

        # Outside file completely untouched
        self.assertEqual(secret_file.read_text(encoding="utf-8"), CANARY_TEXT)

    def test_cli_preflight_exit_1_matrix_and_markdown_zero_io_determinism(self):
        # File-not-dir workspace
        file_ws = self.root / "not_a_dir.txt"
        file_ws.write_text(CANARY_TEXT, encoding="utf-8")

        # Invalid calendar files (JSON array, oversize > 256 KiB)
        arr_cal = self.root / "array_cal.json"
        arr_cal.write_text('["2026-11-23"]', encoding="utf-8")
        big_cal = self.root / "big_cal.json"
        big_cal.write_text("{" + " " * 270_000 + "}", encoding="utf-8")

        bad_cli_cases = (
            (self.root / "does_not_exist", ()),
            (file_ws, ()),
            (r"\\server\share\ws", ()),
            ("//server/share/ws", ()),
            (self.workspace, ("--now", "not-a-timestamp")),
            (self.workspace, ("--display-timezone", "Asia/shanghai")),
            (self.workspace, ("--session-dates", "")),
            (self.workspace, ("--session-dates", "2026-02-29")),
            (self.workspace, ("--session-dates", f"{SESSION},{SESSION}")),
            (self.workspace, ("--calendar-file", str(arr_cal))),
            (self.workspace, ("--calendar-file", str(big_cal))),
            (self.workspace, ("--calendar-file", r"\\server\share\cal.json")),
            (self.workspace, ("--pre-market-local", "16:30", "--post-market-local", "16:30")),
            (self.workspace, ("--pre-market-local", "17:00", "--post-market-local", "08:30")),
        )
        for ws, extra in bad_cli_cases:
            with self.subTest(ws=str(ws), extra=extra):
                code, out, err = self.run_cli(*extra, workspace=ws, include_now=("--now" not in extra))
                self.assertEqual((code, out), (1, ""))
                parsed = json.loads(err)
                self.assertEqual(parsed, {
                    "status": "failed",
                    "error_type": "ValueError",
                    "reason": "workspace_health_invalid",
                })
                self.assertNotIn(CANARY_TEXT, err)

        # Markdown renderer: validates, deterministic, zero I/O, zero mutation
        report = audit_workspace_health(self.workspace, now_utc=NOW)
        snapshot_report = deepcopy(report)
        with patch.object(builtins, "open", side_effect=AssertionError("open forbidden")), \
             patch.object(Path, "open", side_effect=AssertionError("Path.open forbidden")), \
             patch("sqlite3.connect", side_effect=AssertionError("sqlite3 forbidden")):
            md1 = render_workspace_health_markdown(report)
            shuffled = deepcopy(report)
            shuffled["reason_codes"] = list(reversed(shuffled["reason_codes"]))
            md2 = render_workspace_health_markdown(shuffled)
        self.assertEqual(md1, md2)
        self.assertEqual(report, snapshot_report)
        self.assertIn(report["workspace_sha256"], md1)


if __name__ == "__main__":
    unittest.main()
