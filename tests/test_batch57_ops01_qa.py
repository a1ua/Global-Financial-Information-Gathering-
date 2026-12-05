"""Independent adversarial QA suite for Batch57 (QA-B57 / OPS-01)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from importlib.resources import files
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
import xml.etree.ElementTree as ET

from market_intel.cli import main
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.offline import ingest_fixture
import market_intel.ops.jobs as jobs_mod
from market_intel.ops.jobs import (
    DUAL_JOB_REASON_CODES,
    DUAL_JOB_STATUSES,
    SCHEMA_DUAL_JOB_RESULT,
    SCHEMA_WINDOWS_TEMPLATE_BUNDLE,
    WINDOWS_TEMPLATE_BUNDLE_VERSION,
    WINDOWS_TEMPLATE_FILES,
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
import market_intel.ops.status as status_mod
from market_intel.ops.status import (
    ATTENTION_CODES,
    LOCK_STATES,
    OVERALL_STATUSES,
    SCHEMA_OPS_STATUS_REPORT,
    build_ops_status_report,
    render_ops_status_markdown,
    validate_ops_status_report,
)
from market_intel.report.render import verify_published_dual_report
from market_intel.store import connect
import test_extraction_runner as extraction_fixtures


_REPO_ROOT = Path(__file__).resolve().parents[1]
_CANARY = "QA_B57_SECRET_CANARY_NEVER_ECHO_9317"
_DAY = "2026-11-06"
_NEXT_DAY = "2026-11-09"
_T_STALE = "2026-11-06T00:05:00Z"
_T_PRE = "2026-11-06T00:30:00Z"
_T_CUTOFF = "2026-11-06T08:30:00Z"
_T_NOW = "2026-11-06T09:00:00Z"
_T_LATER = "2026-11-06T10:00:00Z"
_T_OVERLAY_CUTOFF = "2026-11-30T00:00:00Z"
_T_OVERLAY_NOW = "2026-11-30T01:00:00Z"
_FIVE_TEMPLATE_FILES = frozenset({
    "pre_market.xml", "post_market.xml", "run-job.ps1", "install-tasks.ps1", "manifest.json",
})
_JOB_MOD_PATH = "market_intel.ops.jobs"


class _DictSub(dict):
    pass


class _ListSub(list):
    pass


class _StrSub(str):
    pass


class _IntSub(int):
    pass


class _StrictNoEnv(dict):
    def _boom(self, *_args, **_kwargs):
        raise AssertionError("os.environ access is strictly forbidden")

    __getitem__ = __setitem__ = __delitem__ = get = pop = setdefault = update = (
        __contains__
    ) = __iter__ = keys = items = values = copy = _boom


def _is_reparse(path):
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _snapshot_tree(root):
    root = Path(root)
    if not root.exists():
        return None
    state = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        st = item.lstat()
        reparse = bool(getattr(st, "st_file_attributes", 0) & 0x400)
        digest = (
            sha256(item.read_bytes()).hexdigest()
            if item.is_file() and not item.is_symlink() and not reparse
            else None
        )
        state[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    return state


def _rehash(payload, hash_field):
    out = deepcopy(payload)
    out[hash_field] = payload_sha256({k: v for k, v in out.items() if k != hash_field})
    return out


def _make_run_record(
    *,
    run_id="run_qa_01",
    job_name="post_market",
    market_session_date=_DAY,
    scheduled_for=_T_CUTOFF,
    started_at=_T_CUTOFF,
    finished_at=_T_NOW,
    outcome="succeeded",
    reason_codes=None,
    report_id="rpt_qa_01",
    lock_id="lock_qa_01",
    stale_lock_recovered=False,
    is_synthetic=False,
):
    if reason_codes is None:
        default_reasons = {
            "succeeded": ["normal_completion"],
            "degraded": ["degraded_no_market_data"],
            "skipped_locked": ["lock_held_active"],
            "failed_network": ["network_unreachable"],
            "failed_runtime": ["runtime_error"],
        }
        reason_codes = list(default_reasons[outcome])
        if stale_lock_recovered:
            reason_codes.append("stale_lock_recovered")
        if is_synthetic and outcome in {"succeeded", "degraded"}:
            reason_codes.append("synthetic_fixture")
    return {
        "schema_version": "ops-run-record/0.1",
        "run_id": run_id,
        "job_name": job_name,
        "market_session_date": market_session_date,
        "scheduled_for": scheduled_for,
        "started_at": started_at,
        "finished_at": finished_at,
        "outcome": outcome,
        "reason_codes": reason_codes,
        "report_id": report_id,
        "lock_id": lock_id,
        "stale_lock_recovered": stale_lock_recovered,
        "is_synthetic": is_synthetic,
    }


def _valid_dual_job_result(status="succeeded", *, stale_lock_recovered=False, reason_code=None, retrospective=False):
    default_reason = {
        "succeeded": "normal_completion",
        "degraded": "degraded_publication",
        "skipped_locked": "lock_held_active",
        "blocked_corrupt_lock": "lock_corrupt_manual_check_required",
        "blocked_by_citation_gate": "citation_gate_blocked",
        "failed_network": "network_unreachable",
        "failed_runtime": "runtime_error",
    }[status]
    reason_code = default_reason if reason_code is None else reason_code
    published = status in {"succeeded", "degraded"}
    held_lock = status not in {"skipped_locked", "blocked_corrupt_lock"}
    recorded = status != "blocked_corrupt_lock"
    lock_id = "lock_qa_01" if held_lock else None
    report_id = "rpt_qa_01" if published else None
    manifest_status = "published" if status == "succeeded" else ("degraded" if status == "degraded" else None)
    run_record = None
    if recorded:
        outcome = "failed_runtime" if status == "blocked_by_citation_gate" else status
        reasons = None
        if status == "degraded":
            reasons = ["degraded_no_market_data"]
            if retrospective:
                reasons.append("retrospective_catchup")
            if stale_lock_recovered:
                reasons.append("stale_lock_recovered")
        run_record = _make_run_record(
            outcome=outcome,
            reason_codes=reasons,
            report_id=report_id,
            lock_id=lock_id,
            stale_lock_recovered=stale_lock_recovered,
            is_synthetic=False,
        )
    return {
        "schema_version": SCHEMA_DUAL_JOB_RESULT,
        "status": status,
        "job_name": "post_market",
        "run_id": "run_qa_01",
        "market_session_date": _DAY,
        "cutoff": _T_CUTOFF,
        "scheduled_for": _T_CUTOFF,
        "retrospective_catchup": retrospective,
        "report_id": report_id,
        "verified": published,
        "recorded_run": recorded,
        "lock_id": lock_id,
        "lock_released": held_lock,
        "stale_lock_recovered": stale_lock_recovered,
        "recovered_stale_lock_id": "old_stale_lock" if stale_lock_recovered else None,
        "archived_stale_lock": "ops/stale-locks/old_stale_lock-20261106T090000Z-abcd1234.json" if stale_lock_recovered else None,
        "reason_code": reason_code,
        "is_synthetic": False,
        "manifest_status": manifest_status,
        "run_record": run_record,
        "network_called": False,
    }


def _valid_status_report(
    *,
    lock_state="unlocked",
    counts=None,
    missed_slots=0,
    with_plan=False,
    last_run_by_job=None,
):
    if counts is None:
        counts = {
            "degraded": 0,
            "failed_network": 0,
            "failed_runtime": 0,
            "skipped_locked": 0,
            "succeeded": 1,
        }
    total = sum(counts.values())
    if last_run_by_job is None:
        if total == 0:
            last_run_by_job = {}
        else:
            last_run_by_job = {
                "post_market": {
                    "run_id": "run_qa_01",
                    "market_session_date": _DAY,
                    "outcome": next(k for k, v in counts.items() if v > 0),
                    "finished_at": _T_NOW,
                    "report_id": "rpt_qa_01" if counts["succeeded"] or counts["degraded"] else None,
                }
            }
    plan = None
    if with_plan:
        actions = []
        if missed_slots >= 1:
            actions.append({
                "market_session_date": _DAY,
                "job_name": "pre_market",
                "scheduled_for": _T_PRE,
                "miss_reason": "offline_or_missed",
                "last_failed_run_id": None,
                "recommended_command": "python -X utf8 -m market_intel session-brief --report-type pre_market --session-date 2026-11-06 --cutoff 2026-11-06T00:30:00Z --report-id pre_20261106_catchup",
            })
        if missed_slots >= 2:
            actions.append({
                "market_session_date": _DAY,
                "job_name": "post_market",
                "scheduled_for": _T_CUTOFF,
                "miss_reason": "offline_or_missed",
                "last_failed_run_id": None,
                "recommended_command": "python -X utf8 -m market_intel session-brief --report-type post_market --session-date 2026-11-06 --cutoff 2026-11-06T08:30:00Z --report-id post_20261106_catchup",
            })
        completed = 2 - len(actions)
        reasons = ["read_only_plan", "no_auto_execution", "missed_runs_detected" if actions else "all_due_slots_completed"]
        plan = {
            "schema_version": "ops-missed-run-plan/0.1",
            "evaluated_at": _T_NOW,
            "display_timezone": "Asia/Shanghai",
            "pre_market_local": "08:30",
            "post_market_local": "16:30",
            "window_start_date": _DAY,
            "window_end_date": _DAY,
            "scheduled_slots_checked": 2,
            "completed_slots": completed,
            "missed_slots": len(actions),
            "pending_recovery_actions": actions,
            "auto_execute": False,
            "reason_codes": reasons,
        }
    recent_fail = counts["failed_network"] + counts["failed_runtime"]
    lock_conf = counts["skipped_locked"]
    attention = []
    if lock_state == "corrupt":
        attention.append("lock_corrupt")
    if lock_state == "expired":
        attention.append("lock_expired")
    if missed_slots > 0:
        attention.append("missed_runs_present")
    if counts["failed_network"] > 0:
        attention.append("network_failures_present")
    if counts["failed_runtime"] > 0:
        attention.append("runtime_failures_present")
    if lock_conf > 0:
        attention.append("lock_conflicts_present")
    if total == 0:
        attention.append("no_runs_recorded")
    attention.sort()
    overall = (
        "blocked_or_corrupt"
        if "lock_corrupt" in attention
        else ("attention_required" if attention else "ok")
    )
    report = {
        "schema_version": SCHEMA_OPS_STATUS_REPORT,
        "evaluated_at": _T_NOW,
        "workspace_sha256": "a" * 64,
        "read_only": True,
        "network_called": False,
        "model_called": False,
        "overall_status": overall,
        "lock_state": lock_state,
        "total_runs": total,
        "counts_by_outcome": counts,
        "stale_locks_archived_count": 0,
        "missed_slots_count": missed_slots,
        "recent_failure_runs_count": recent_fail,
        "lock_conflict_runs_count": lock_conf,
        "last_run_by_job": last_run_by_job,
        "recovery_plan": plan,
        "attention_codes": attention,
    }
    report["status_sha256"] = payload_sha256(report)
    return report


def _valid_template_bundle():
    bundle = {
        "schema_version": SCHEMA_WINDOWS_TEMPLATE_BUNDLE,
        "bundle_version": WINDOWS_TEMPLATE_BUNDLE_VERSION,
        "workspace_rel": "data/live",
        "archive_rel": "out/dual-reports",
        "pre_market_local": "08:30",
        "post_market_local": "16:30",
        "installed_to_os": False,
        "auto_enabled": False,
        "contains_credentials": False,
        "read_only_safe_defaults": True,
        "files": {
            "pre_market_xml": {"filename": "pre_market.xml", "sha256": "1" * 64, "size_bytes": 100},
            "post_market_xml": {"filename": "post_market.xml", "sha256": "2" * 64, "size_bytes": 101},
            "run_job_ps1": {"filename": "run-job.ps1", "sha256": "3" * 64, "size_bytes": 102},
            "install_tasks_ps1": {"filename": "install-tasks.ps1", "sha256": "4" * 64, "size_bytes": 103},
        },
    }
    bundle["bundle_sha256"] = payload_sha256(bundle)
    return bundle


class Batch57OPS01QATests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="qa_b57_")))
        self.workspace = self.root / "workspace"
        self.archive = self.root / "archive"
        self.workspace.mkdir()
        self.overlay_seq = 0
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("real network call forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def _seed_store(self, workspace=None):
        ws = self.workspace if workspace is None else workspace
        ws.mkdir(parents=True, exist_ok=True)
        with closing(connect(ws / "market.db")) as db:
            fixture = json.loads(files("market_intel").joinpath("fixtures/demo.json").read_text(encoding="utf-8"))
            ingest_fixture(db, fixture, ws)

    def _make_junction(self, link, target):
        link = Path(link)
        target = Path(target)
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.addCleanup(lambda p=link: p.rmdir() if p.exists() or p.is_symlink() or _is_reparse(p) else None)
        else:
            link.symlink_to(target, target_is_directory=True)
            self.addCleanup(lambda p=link: p.unlink(missing_ok=True))
        return link

    def _cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(os, "environ", _StrictNoEnv()),
            patch("argparse.ArgumentParser", side_effect=AssertionError("argparse forbidden")),
            patch("getopt.getopt", side_effect=AssertionError("getopt forbidden")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def _make_real_overlay(self, *, synthetic=False, reviewed_verdict="supported"):
        self.overlay_seq += 1
        root = self.root / f"overlay_{self.overlay_seq}"
        fixture = SimpleNamespace(
            root=root,
            source=root / "source",
            workspace=root / "workspace",
            replay=root / "replay",
            result_file=root / "result.json",
            review_file=root / "review.json",
        )
        runner = extraction_fixtures.ExtractionRunnerTests
        text = "正文第一条：政策公告正式发布并包含可核验数据。"
        title = "正式政策公告标题"
        bundle = runner.bundle(fixture, "item1", text=text, metadata=False, synthetic=synthetic)
        wire = extraction_fixtures._wire(
            text,
            title=title,
            fact_summary="政策公告摘要",
            relation="supports",
            claim_key="fact_summary",
        )
        runner.make_replay(fixture, bundle)
        replies = iter([extraction_fixtures._response(wire)])
        fixture.result = runner.run_extract(
            fixture,
            run_id=f"extract_run_{self.overlay_seq}",
            mode="mock",
            max_items=1,
            output_path=fixture.result_file,
            transport=lambda *_: next(replies),
        )
        if reviewed_verdict is not None:
            identity = ("index", "event_id", "event_version_id", "raw_item_id", "content_sha256")
            rows = []
            for item in fixture.result["results"]:
                proposal = item["proposal"]
                rows.append({
                    **{key: item[key] for key in identity},
                    "locator_start": proposal["locator"]["start"],
                    "locator_end": proposal["locator"]["end"],
                    "quote_sha256": sha256(proposal["quote"].encode("utf-8")).hexdigest(),
                    "verdict": reviewed_verdict,
                    "review_note": "独立QA核验通过",
                })
            payload = {
                "schema_version": "extraction-support-review-input/0.1",
                "review_id": f"rev_qa_{self.overlay_seq}",
                "reviewer_id": "qa_b57",
                "reviewed_at": "2026-11-29T12:00:00Z",
                "run_id": fixture.result["run_id"],
                "result_sha256": sha256(fixture.result_file.read_bytes()).hexdigest(),
                "reviews": rows,
            }
            fixture.review_file.write_bytes(canonical_json(payload).encode("utf-8"))
        return fixture

    # ------------------------------------------------------------------
    # 1. Exported Symbols & Exact Schema Field Counts
    # ------------------------------------------------------------------

    def test_01_exported_symbols_and_exact_field_counts(self):
        for symbol in (
            "SCHEMA_DUAL_JOB_RESULT",
            "SCHEMA_WINDOWS_TEMPLATE_BUNDLE",
            "WINDOWS_TEMPLATE_BUNDLE_VERSION",
            "DUAL_JOB_STATUSES",
            "DUAL_JOB_REASON_CODES",
            "WINDOWS_TEMPLATE_FILES",
            "validate_ops_dual_job_result",
            "validate_windows_template_bundle",
            "run_locked_dual_brief_job",
            "export_windows_task_templates",
            "verify_windows_task_templates",
        ):
            self.assertTrue(hasattr(jobs_mod, symbol), f"missing jobs symbol: {symbol}")

        for symbol in (
            "SCHEMA_OPS_STATUS_REPORT",
            "OVERALL_STATUSES",
            "LOCK_STATES",
            "ATTENTION_CODES",
            "validate_ops_status_report",
            "build_ops_status_report",
            "render_ops_status_markdown",
        ):
            self.assertTrue(hasattr(status_mod, symbol), f"missing status symbol: {symbol}")

        self.assertEqual(SCHEMA_DUAL_JOB_RESULT, "ops-dual-job-result/0.1")
        self.assertEqual(SCHEMA_WINDOWS_TEMPLATE_BUNDLE, "ops-windows-template-bundle/0.1")
        self.assertEqual(WINDOWS_TEMPLATE_BUNDLE_VERSION, "ops01-windows-templates/0.1")
        self.assertEqual(SCHEMA_OPS_STATUS_REPORT, "ops-status-report/0.1")
        self.assertEqual(
            DUAL_JOB_STATUSES,
            frozenset({
                "succeeded", "degraded", "skipped_locked", "blocked_corrupt_lock",
                "blocked_by_citation_gate", "failed_network", "failed_runtime",
            }),
        )
        self.assertEqual(
            DUAL_JOB_REASON_CODES,
            frozenset({
                "normal_completion", "degraded_publication", "lock_held_active",
                "stale_lock_recovery_disabled", "lock_corrupt_manual_check_required",
                "citation_gate_blocked", "network_unreachable", "runtime_error",
            }),
        )
        self.assertEqual(WINDOWS_TEMPLATE_FILES, _FIVE_TEMPLATE_FILES)
        self.assertEqual(OVERALL_STATUSES, frozenset({"ok", "attention_required", "blocked_or_corrupt"}))
        self.assertEqual(LOCK_STATES, frozenset({"unlocked", "active", "expired", "corrupt"}))
        self.assertEqual(
            ATTENTION_CODES,
            frozenset({
                "lock_corrupt", "lock_expired", "missed_runs_present",
                "network_failures_present", "runtime_failures_present",
                "lock_conflicts_present", "no_runs_recorded",
            }),
        )

        # Exact field counts & missing/extra key rejection for all 3 schemas.
        job_res = _valid_dual_job_result("succeeded")
        self.assertEqual(len(job_res), 21)
        validate_ops_dual_job_result(job_res)
        for key in list(job_res):
            mutated = deepcopy(job_res)
            del mutated[key]
            with self.subTest(schema="dual_job_missing", key=key), self.assertRaises(ValueError):
                validate_ops_dual_job_result(mutated)
        with self.assertRaises(ValueError):
            validate_ops_dual_job_result({**job_res, "extra_field": True})

        st_rep = _valid_status_report(with_plan=True, missed_slots=1)
        self.assertEqual(len(st_rep), 18)
        self.assertEqual(len(st_rep["counts_by_outcome"]), 5)
        self.assertEqual(len(st_rep["last_run_by_job"]["post_market"]), 5)
        validate_ops_status_report(st_rep)
        for key in list(st_rep):
            mutated = deepcopy(st_rep)
            del mutated[key]
            with self.subTest(schema="status_missing", key=key), self.assertRaises(ValueError):
                validate_ops_status_report(mutated)
        with self.assertRaises(ValueError):
            validate_ops_status_report(_rehash({**st_rep, "extra_field": 1}, "status_sha256"))

        bundle = _valid_template_bundle()
        self.assertEqual(len(bundle), 12)
        self.assertEqual(len(bundle["files"]), 4)
        for entry in bundle["files"].values():
            self.assertEqual(len(entry), 3)
        validate_windows_template_bundle(bundle)
        for key in list(bundle):
            mutated = deepcopy(bundle)
            del mutated[key]
            with self.subTest(schema="bundle_missing", key=key), self.assertRaises(ValueError):
                validate_windows_template_bundle(mutated)
        for key in list(bundle["files"]):
            mutated = deepcopy(bundle)
            del mutated["files"][key]
            with self.subTest(schema="bundle_files_missing", key=key), self.assertRaises(ValueError):
                validate_windows_template_bundle(_rehash(mutated, "bundle_sha256"))

    # ------------------------------------------------------------------
    # 2. Strict Typing, Subclasses, Non-ASCII, Surrogates, No Env/Echo
    # ------------------------------------------------------------------

    def test_02_pure_validators_strict_types_subclasses_non_ascii_and_no_canary(self):
        job_ok = _valid_dual_job_result("succeeded")
        st_ok = _valid_status_report(with_plan=True, missed_slots=1)
        tpl_ok = _valid_template_bundle()

        with patch.object(os, "environ", _StrictNoEnv()):
            before_j, before_s, before_t = deepcopy(job_ok), deepcopy(st_ok), deepcopy(tpl_ok)
            validate_ops_dual_job_result(job_ok)
            validate_ops_status_report(st_ok)
            validate_windows_template_bundle(tpl_ok)
            self.assertEqual((job_ok, st_ok, tpl_ok), (before_j, before_s, before_t))

            # Dual job result strict attacks
            bad_jobs = [
                _DictSub(job_ok),
                {_StrSub(k) if k == "run_id" else k: v for k, v in job_ok.items()},
                {**job_ok, "run_id": _StrSub("run_qa_01")},
                {**job_ok, "run_id": f"{_CANARY}/bad"},
                {**job_ok, "run_id": "run_\ud800"},
                {**job_ok, "run_id": "run_\x07"},
                {**job_ok, "market_session_date": "\u0662\u0660\u0662\u0666-11-06"},
                {**job_ok, "cutoff": "\uff12\uff10\uff12\uff16-11-06T08:30:00Z"},
                {**job_ok, "scheduled_for": "2026-11-06T08:30:00\uff3a"},
                {**job_ok, "verified": 1},
                {**job_ok, "network_called": 0},
                {**job_ok, "lock_released": 1},
                {**job_ok, "run_record": _DictSub(job_ok["run_record"])},
                {
                    **job_ok,
                    "run_record": {
                        _StrSub(k) if k == "outcome" else k: v for k, v in job_ok["run_record"].items()
                    },
                },
                {
                    **job_ok,
                    "run_record": {**job_ok["run_record"], "reason_codes": _ListSub(["normal_completion"])},
                },
                {
                    **job_ok,
                    "run_record": {**job_ok["run_record"], "reason_codes": [_StrSub("normal_completion")]},
                },
                {
                    **job_ok,
                    "run_record": {**job_ok["run_record"], "started_at": "\uff12\uff10\uff12\uff16-11-06T08:30:00Z"},
                },
            ]
            for idx, bad in enumerate(bad_jobs):
                with self.subTest(bad_job=idx), self.assertRaises(ValueError) as ctx:
                    validate_ops_dual_job_result(bad)
                self.assertNotIn(_CANARY, str(ctx.exception))

            # Status report strict attacks
            bad_statuses = [
                _DictSub(st_ok),
                {_StrSub(k) if k == "lock_state" else k: v for k, v in st_ok.items()},
                _rehash({**st_ok, "read_only": 1}, "status_sha256"),
                _rehash({**st_ok, "network_called": 0}, "status_sha256"),
                _rehash({**st_ok, "model_called": 0}, "status_sha256"),
                _rehash({**st_ok, "total_runs": True}, "status_sha256"),
                _rehash({**st_ok, "total_runs": _IntSub(1)}, "status_sha256"),
                _rehash({**st_ok, "stale_locks_archived_count": False}, "status_sha256"),
                _rehash({**st_ok, "evaluated_at": "\uff12\uff10\uff12\uff16-11-06T09:00:00Z"}, "status_sha256"),
                _rehash({**st_ok, "workspace_sha256": f"{_CANARY}"}, "status_sha256"),
                {**st_ok, "counts_by_outcome": _DictSub(st_ok["counts_by_outcome"])},
                {
                    **st_ok,
                    "counts_by_outcome": {
                        _StrSub(k) if k == "succeeded" else k: v for k, v in st_ok["counts_by_outcome"].items()
                    },
                },
                {**st_ok, "counts_by_outcome": {**st_ok["counts_by_outcome"], "succeeded": True}},
                {**st_ok, "counts_by_outcome": {**st_ok["counts_by_outcome"], "succeeded": _IntSub(1)}},
                {**st_ok, "last_run_by_job": _DictSub(st_ok["last_run_by_job"])},
                {
                    **st_ok,
                    "last_run_by_job": {
                        _StrSub("post_market"): st_ok["last_run_by_job"]["post_market"],
                    },
                },
                {
                    **st_ok,
                    "last_run_by_job": {
                        "post_market": _DictSub(st_ok["last_run_by_job"]["post_market"]),
                    },
                },
                {**st_ok, "attention_codes": _ListSub(st_ok["attention_codes"])},
                {**st_ok, "attention_codes": [_StrSub(c) for c in st_ok["attention_codes"]]},
                {**st_ok, "recovery_plan": _DictSub(st_ok["recovery_plan"])},
                {
                    **st_ok,
                    "recovery_plan": {
                        **st_ok["recovery_plan"],
                        "pending_recovery_actions": _ListSub(st_ok["recovery_plan"]["pending_recovery_actions"]),
                    },
                },
                {
                    **st_ok,
                    "recovery_plan": {
                        **st_ok["recovery_plan"],
                        "pending_recovery_actions": [
                            {
                                **st_ok["recovery_plan"]["pending_recovery_actions"][0],
                                "recommended_command": "cmd_\ud800",
                            }
                        ],
                    },
                },
            ]
            for idx, bad in enumerate(bad_statuses):
                with self.subTest(bad_status=idx), self.assertRaises(ValueError) as ctx:
                    validate_ops_status_report(bad)
                self.assertNotIn(_CANARY, str(ctx.exception))

            # Template bundle strict attacks
            bad_bundles = [
                _DictSub(tpl_ok),
                {_StrSub(k) if k == "workspace_rel" else k: v for k, v in tpl_ok.items()},
                _rehash({**tpl_ok, "workspace_rel": _StrSub("data/live")}, "bundle_sha256"),
                _rehash({**tpl_ok, "workspace_rel": f"../{_CANARY}/bad"}, "bundle_sha256"),
                _rehash({**tpl_ok, "pre_market_local": "\uff10\uff18:\uff13\uff10"}, "bundle_sha256"),
                _rehash({**tpl_ok, "installed_to_os": 0}, "bundle_sha256"),
                _rehash({**tpl_ok, "auto_enabled": 0}, "bundle_sha256"),
                _rehash({**tpl_ok, "contains_credentials": 0}, "bundle_sha256"),
                _rehash({**tpl_ok, "read_only_safe_defaults": 1}, "bundle_sha256"),
                {**tpl_ok, "files": _DictSub(tpl_ok["files"])},
                {
                    **tpl_ok,
                    "files": {_StrSub(k) if k == "run_job_ps1" else k: v for k, v in tpl_ok["files"].items()},
                },
                {
                    **tpl_ok,
                    "files": {
                        **tpl_ok["files"],
                        "run_job_ps1": _DictSub(tpl_ok["files"]["run_job_ps1"]),
                    },
                },
                {
                    **tpl_ok,
                    "files": {
                        **tpl_ok["files"],
                        "run_job_ps1": {**tpl_ok["files"]["run_job_ps1"], "size_bytes": True},
                    },
                },
                {
                    **tpl_ok,
                    "files": {
                        **tpl_ok["files"],
                        "run_job_ps1": {**tpl_ok["files"]["run_job_ps1"], "size_bytes": _IntSub(102)},
                    },
                },
                {
                    **tpl_ok,
                    "files": {
                        **tpl_ok["files"],
                        "run_job_ps1": {**tpl_ok["files"]["run_job_ps1"], "size_bytes": 0},
                    },
                },
            ]
            for idx, bad in enumerate(bad_bundles):
                with self.subTest(bad_bundle=idx), self.assertRaises(ValueError) as ctx:
                    validate_windows_template_bundle(bad)
                self.assertNotIn(_CANARY, str(ctx.exception))

    # ------------------------------------------------------------------
    # 3. Bidirectional Cross-Field Invariants: ops-dual-job-result/0.1
    # ------------------------------------------------------------------

    def test_03_dual_job_result_bidirectional_invariants(self):
        # All 7 statuses valid (including both skipped_locked reason codes and stale recovery).
        valid_cases = [
            _valid_dual_job_result("succeeded"),
            _valid_dual_job_result("succeeded", stale_lock_recovered=True),
            _valid_dual_job_result("degraded"),
            _valid_dual_job_result("degraded", retrospective=True, stale_lock_recovered=True),
            _valid_dual_job_result("skipped_locked", reason_code="lock_held_active"),
            _valid_dual_job_result("skipped_locked", reason_code="stale_lock_recovery_disabled"),
            _valid_dual_job_result("blocked_corrupt_lock"),
            _valid_dual_job_result("blocked_by_citation_gate"),
            _valid_dual_job_result("failed_network", stale_lock_recovered=True),
            _valid_dual_job_result("failed_runtime"),
        ]
        for idx, case in enumerate(valid_cases):
            with self.subTest(valid_case=idx):
                validate_ops_dual_job_result(case)

        ok_succ = _valid_dual_job_result("succeeded")
        ok_deg = _valid_dual_job_result("degraded", retrospective=True)
        ok_skip = _valid_dual_job_result("skipped_locked")
        ok_corrupt = _valid_dual_job_result("blocked_corrupt_lock")
        ok_cite = _valid_dual_job_result("blocked_by_citation_gate")
        ok_stale = _valid_dual_job_result("failed_runtime", stale_lock_recovered=True)

        bad_mutations = [
            # succeeded invariants
            {**ok_succ, "manifest_status": "degraded"},
            {**ok_succ, "manifest_status": None},
            {**ok_succ, "reason_code": "degraded_publication"},
            {**ok_succ, "is_synthetic": True, "run_record": {**ok_succ["run_record"], "is_synthetic": True, "reason_codes": ["normal_completion", "synthetic_fixture"]}},
            {**ok_succ, "retrospective_catchup": True},
            {**ok_succ, "report_id": None, "run_record": {**ok_succ["run_record"], "report_id": None}},
            {**ok_succ, "verified": False},
            # degraded invariants
            {**ok_deg, "manifest_status": "published"},
            {**ok_deg, "reason_code": "normal_completion"},
            {**ok_deg, "retrospective_catchup": False},  # run_record still has retrospective_catchup
            # lock binding invariants
            {**ok_succ, "lock_id": None, "run_record": {**ok_succ["run_record"], "lock_id": None}},
            {**ok_succ, "lock_released": False},
            {**ok_skip, "lock_id": "lock_x", "run_record": {**ok_skip["run_record"], "lock_id": "lock_x"}},
            {**ok_skip, "lock_released": True},
            {**ok_corrupt, "lock_id": "lock_x", "lock_released": True},
            # stale_lock_recovered bidirectional invariants
            {**ok_stale, "recovered_stale_lock_id": ok_stale["lock_id"]},  # self-reference
            {**ok_stale, "recovered_stale_lock_id": None},
            {**ok_stale, "archived_stale_lock": None},
            {**ok_stale, "archived_stale_lock": "ops/stale-locks/../escape.json"},
            {**ok_stale, "archived_stale_lock": "ops/stale-locks/bad\x00.json"},
            {**ok_stale, "archived_stale_lock": "other/old.json"},
            {**ok_succ, "recovered_stale_lock_id": "old_lock"},
            {**ok_succ, "archived_stale_lock": "ops/stale-locks/old.json"},
            {**ok_skip, "stale_lock_recovered": True, "recovered_stale_lock_id": "old", "archived_stale_lock": "ops/stale-locks/old.json"},
            # non-published states forbidden publication fields
            {**ok_skip, "report_id": "rpt_x", "verified": True, "manifest_status": "degraded"},
            {**ok_cite, "is_synthetic": True, "run_record": {**ok_cite["run_record"], "is_synthetic": True}},
            {**ok_corrupt, "recorded_run": True, "run_record": _make_run_record(outcome="failed_runtime", report_id=None, lock_id=None)},
            {**ok_corrupt, "recorded_run": True},
            {**ok_skip, "recorded_run": False, "run_record": None},
            # outcome mapping & shared field parity
            {**ok_cite, "run_record": {**ok_cite["run_record"], "outcome": "failed_network", "reason_codes": ["network_unreachable"]}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "job_name": "pre_market"}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "market_session_date": _NEXT_DAY}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "scheduled_for": None}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "report_id": "other_rpt"}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "lock_id": "other_lock"}},
            {**ok_succ, "run_record": {**ok_succ["run_record"], "stale_lock_recovered": True, "reason_codes": ["normal_completion", "stale_lock_recovered"]}},
        ]
        for idx, mutated in enumerate(bad_mutations):
            with self.subTest(bad_dual_job_invariant=idx), self.assertRaises(ValueError):
                validate_ops_dual_job_result(mutated)

    # ------------------------------------------------------------------
    # 4. Bidirectional Invariants: status-report & windows-template-bundle
    # ------------------------------------------------------------------

    def test_04_status_report_and_template_bundle_bidirectional_invariants(self):
        # Clean ok status
        clean = _valid_status_report()
        self.assertEqual(clean["overall_status"], "ok")
        self.assertEqual(clean["attention_codes"], [])
        validate_ops_status_report(clean)

        # Every attention code individually + corrupt precedence
        for kwargs, expected_code, expected_overall in (
            ({"lock_state": "corrupt"}, "lock_corrupt", "blocked_or_corrupt"),
            ({"lock_state": "expired"}, "lock_expired", "attention_required"),
            ({"with_plan": True, "missed_slots": 1}, "missed_runs_present", "attention_required"),
            ({"counts": {"degraded": 0, "failed_network": 1, "failed_runtime": 0, "skipped_locked": 0, "succeeded": 0}}, "network_failures_present", "attention_required"),
            ({"counts": {"degraded": 0, "failed_network": 0, "failed_runtime": 1, "skipped_locked": 0, "succeeded": 0}}, "runtime_failures_present", "attention_required"),
            ({"counts": {"degraded": 0, "failed_network": 0, "failed_runtime": 0, "skipped_locked": 1, "succeeded": 0}}, "lock_conflicts_present", "attention_required"),
            ({"counts": {"degraded": 0, "failed_network": 0, "failed_runtime": 0, "skipped_locked": 0, "succeeded": 0}}, "no_runs_recorded", "attention_required"),
        ):
            rep = _valid_status_report(**kwargs)
            self.assertIn(expected_code, rep["attention_codes"])
            self.assertEqual(rep["overall_status"], expected_overall)
            validate_ops_status_report(rep)

        # Corrupt + expired-impossible + failures + missed -> blocked_or_corrupt
        corrupt_multi = _valid_status_report(
            lock_state="corrupt",
            counts={"degraded": 0, "failed_network": 1, "failed_runtime": 1, "skipped_locked": 1, "succeeded": 0},
            with_plan=True,
            missed_slots=2,
        )
        self.assertEqual(corrupt_multi["overall_status"], "blocked_or_corrupt")
        validate_ops_status_report(corrupt_multi)

        # Tampered derivations must all fail
        bad_status_cases = [
            _rehash({**clean, "overall_status": "attention_required"}, "status_sha256"),
            _rehash({**clean, "attention_codes": ["lock_expired"]}, "status_sha256"),
            _rehash({**corrupt_multi, "overall_status": "attention_required"}, "status_sha256"),
            _rehash({**corrupt_multi, "attention_codes": list(reversed(corrupt_multi["attention_codes"]))}, "status_sha256"),
            _rehash({**corrupt_multi, "attention_codes": corrupt_multi["attention_codes"] + ["lock_corrupt"]}, "status_sha256"),
            _rehash({**corrupt_multi, "recent_failure_runs_count": 1}, "status_sha256"),
            _rehash({**corrupt_multi, "lock_conflict_runs_count": 0}, "status_sha256"),
            _rehash({**corrupt_multi, "missed_slots_count": 1}, "status_sha256"),
            _rehash(
                {
                    **corrupt_multi,
                    "recovery_plan": {**corrupt_multi["recovery_plan"], "evaluated_at": _T_LATER},
                },
                "status_sha256",
            ),
            _rehash({**clean, "last_run_by_job": {}}, "status_sha256"),
            {**clean, "status_sha256": "f" * 64},
        ]
        for idx, bad in enumerate(bad_status_cases):
            with self.subTest(bad_status_inv=idx), self.assertRaises(ValueError):
                validate_ops_status_report(bad)

        # Template bundle invariants
        tpl = _valid_template_bundle()
        bad_tpl_cases = [
            _rehash({**tpl, "workspace_rel": "data/live", "archive_rel": "DATA/LIVE"}, "bundle_sha256"),
            _rehash({**tpl, "workspace_rel": "data/live", "archive_rel": "data/live/sub"}, "bundle_sha256"),
            _rehash({**tpl, "workspace_rel": "out/dual-reports/sub", "archive_rel": "out/dual-reports"}, "bundle_sha256"),
            _rehash({**tpl, "workspace_rel": "../outside"}, "bundle_sha256"),
            _rehash({**tpl, "workspace_rel": "data\\live"}, "bundle_sha256"),
            _rehash({**tpl, "workspace_rel": "data/CON/live"}, "bundle_sha256"),
            _rehash({**tpl, "archive_rel": "out/aux.txt"}, "bundle_sha256"),
            _rehash({**tpl, "archive_rel": "out/trailing."}, "bundle_sha256"),
            _rehash({**tpl, "pre_market_local": "16:30", "post_market_local": "16:30"}, "bundle_sha256"),
            _rehash({**tpl, "pre_market_local": "17:00", "post_market_local": "16:30"}, "bundle_sha256"),
            _rehash({**tpl, "installed_to_os": True}, "bundle_sha256"),
            _rehash({**tpl, "auto_enabled": True}, "bundle_sha256"),
            _rehash({**tpl, "contains_credentials": True}, "bundle_sha256"),
            _rehash({**tpl, "read_only_safe_defaults": False}, "bundle_sha256"),
            _rehash(
                {
                    **tpl,
                    "files": {
                        **tpl["files"],
                        "pre_market_xml": {**tpl["files"]["pre_market_xml"], "filename": "other.xml"},
                    },
                },
                "bundle_sha256",
            ),
            {**tpl, "bundle_sha256": "0" * 64},
        ]
        for idx, bad in enumerate(bad_tpl_cases):
            with self.subTest(bad_tpl_inv=idx), self.assertRaises(ValueError):
                validate_windows_template_bundle(bad)

    # ------------------------------------------------------------------
    # 5. Pre-Lock Guards: Zero Dirty Lock / Journal / Archive & Junctions
    # ------------------------------------------------------------------

    def test_05_prelock_guards_zero_dirty_writes_and_junctions(self):
        self._seed_store()
        live_dir = self.root / "live_target"
        live_dir.mkdir()
        j_live_ws = self._make_junction(self.root / "j_live_ws", self.workspace)
        j_dang_ws = self._make_junction(self.root / "j_dang_ws", self.root / "missing_ws")
        j_live_arch = self._make_junction(self.root / "j_live_arch", live_dir)
        j_dang_arch = self._make_junction(self.root / "j_dang_arch", self.root / "missing_arch")
        j_dang_rep = self._make_junction(self.root / "j_dang_rep", self.root / "missing_rep")

        empty_ws = self.root / "ws_no_db"
        empty_ws.mkdir()

        base_kwargs = {
            "job_name": "post_market",
            "market_session_date": _DAY,
            "cutoff": _T_CUTOFF,
            "scheduled_for": _T_CUTOFF,
            "now_utc": _T_NOW,
            "run_id": "prelock_run_01",
            "report_id": "prelock_rpt_01",
            "include_synthetic": True,
        }

        prelock_cases = [
            (self.workspace, self.archive, {"job_name": "collect_all"}),
            (self.workspace, self.archive, {"job_name": "manual_recovery"}),
            (self.workspace, self.archive, {"market_session_date": "2026-02-29"}),
            (self.workspace, self.archive, {"cutoff": "2026-11-06T08:30:00+08:00"}),
            (self.workspace, self.archive, {"scheduled_for": "not-a-timestamp"}),
            (self.workspace, self.archive, {"market_data_as_of": _T_NOW}),  # after cutoff
            (self.workspace, self.archive, {"ttl_seconds": 29}),
            (self.workspace, self.archive, {"ttl_seconds": 86401}),
            (self.workspace, self.archive, {"ttl_seconds": True}),
            (self.workspace, self.archive, {"ttl_seconds": _IntSub(900)}),
            (self.workspace, self.archive, {"pid": 0}),
            (self.workspace, self.archive, {"pid": True}),
            (self.workspace, self.archive, {"report_id": "CON"}),
            (self.workspace, self.archive, {"report_id": "LPT9"}),
            (self.workspace, self.archive, {"run_id": f"{_CANARY}/bad"}),
            (self.workspace, self.workspace, {}),
            (self.workspace, self.workspace / "sub", {}),
            (self.workspace, self.root, {}),
            (r"\\server\share\ws", self.archive, {}),
            (self.workspace, "//server/share/arch", {}),
            (j_live_ws, self.archive, {}),
            (j_dang_ws, self.archive, {}),
            (self.workspace, j_live_arch, {}),
            (self.workspace, j_dang_arch, {}),
            (empty_ws, self.archive, {}),  # missing market.db
            (self.workspace, self.archive, {"supersedes_report_id": "nonexistent_parent"}),
            (self.workspace, self.archive, {"result_path": self.root / "orphan.json"}),
            (self.workspace, self.archive, {"replay_dir": j_dang_rep, "result_path": self.root / "r.json"}),
        ]

        before = _snapshot_tree(self.root)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            for idx, (ws, arch, overrides) in enumerate(prelock_cases):
                with self.subTest(prelock_case=idx), self.assertRaises(ValueError) as ctx:
                    run_locked_dual_brief_job(ws, arch, **{**base_kwargs, **overrides})
                self.assertNotIn(_CANARY, str(ctx.exception))
                self.assertEqual(_snapshot_tree(self.root), before)
        acq.assert_not_called()

        # Existing report target as dangling NTFS junction -> dual_report_already_exists pre-lock
        self.archive.mkdir()
        self._make_junction(self.archive / "prelock_rpt_01", self.root / "missing_rpt_target")
        before = _snapshot_tree(self.root)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            with self.assertRaisesRegex(ValueError, "dual_report_already_exists"):
                run_locked_dual_brief_job(self.workspace, self.archive, **base_kwargs)
            self.assertEqual(_snapshot_tree(self.root), before)
        acq.assert_not_called()

        # Corrupt runs.jsonl & duplicate run_id -> pre-lock without creating lock
        ops_dir = self.workspace / "ops"
        ops_dir.mkdir()
        journal = ops_dir / "runs.jsonl"
        journal.write_text("{corrupt\n", encoding="utf-8")
        before = _snapshot_tree(self.root)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            with self.assertRaises(ValueError):
                run_locked_dual_brief_job(self.workspace, self.archive, **{**base_kwargs, "report_id": "prelock_rpt_02"})
            self.assertEqual(_snapshot_tree(self.root), before)
        acq.assert_not_called()

        journal.unlink()
        record_ops_run(self.workspace, _make_run_record(run_id="dup_run_01", report_id="old_rpt"))
        before = _snapshot_tree(self.root)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            with self.assertRaisesRegex(ValueError, "ops_run_id_conflict"):
                run_locked_dual_brief_job(
                    self.workspace, self.archive, **{**base_kwargs, "run_id": "dup_run_01", "report_id": "prelock_rpt_02"}
                )
            self.assertEqual(_snapshot_tree(self.root), before)
        acq.assert_not_called()

        # Active lock with colliding run_id -> pre-lock ops_run_id_conflict
        acquire_run_lock(self.workspace, job_name="post_market", run_id="active_run_01", now_utc=_T_NOW, lock_id="lk_act")
        before = _snapshot_tree(self.root)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            with self.assertRaisesRegex(ValueError, "ops_run_id_conflict"):
                run_locked_dual_brief_job(
                    self.workspace, self.archive, **{**base_kwargs, "run_id": "active_run_01", "report_id": "prelock_rpt_02"}
                )
            self.assertEqual(_snapshot_tree(self.root), before)
        acq.assert_not_called()
        release_run_lock(self.workspace, lock_id="lk_act")

        # ops dir itself as dangling NTFS junction -> rejected pre-lock
        ws_jops = self.root / "ws_jops"
        self._seed_store(ws_jops)
        self._make_junction(ws_jops / "ops", self.root / "missing_ops_dir")
        before = _snapshot_tree(ws_jops)
        with patch(f"{_JOB_MOD_PATH}.acquire_run_lock", wraps=acquire_run_lock) as acq:
            with self.assertRaises(ValueError):
                run_locked_dual_brief_job(ws_jops, self.root / "arch_jops", **base_kwargs)
            self.assertEqual(_snapshot_tree(ws_jops), before)
        acq.assert_not_called()

    # ------------------------------------------------------------------
    # 6. Full Locked Job Lifecycle (Real Succeeded, Catchup, Failures)
    # ------------------------------------------------------------------

    def test_06_locked_job_lifecycle_real_succeeded_catchup_and_honest_outcomes(self):
        # 6A: REAL unmocked succeeded path via non-synthetic extraction_overlay + market_data_as_of + support review
        overlay = self._make_real_overlay(synthetic=False, reviewed_verdict="supported")
        ws_real = self.root / "ws_real"
        ws_real.mkdir()
        arch_real = self.root / "arch_real"

        with patch.object(os, "environ", _StrictNoEnv()):
            succ = run_locked_dual_brief_job(
                ws_real,
                arch_real,
                job_name="post_market",
                market_session_date="2026-11-30",
                cutoff=_T_OVERLAY_CUTOFF,
                scheduled_for=_T_OVERLAY_CUTOFF,
                now_utc=_T_OVERLAY_NOW,
                run_id="real_succ_01",
                report_id="rpt_real_succ_01",
                market_data_as_of=_T_OVERLAY_CUTOFF,
                replay_dir=overlay.replay,
                result_path=overlay.result_file,
                support_review_path=overlay.review_file,
            )
        validate_ops_dual_job_result(succ)
        self.assertEqual(succ["status"], "succeeded")
        self.assertEqual(succ["manifest_status"], "published")
        self.assertEqual(succ["reason_code"], "normal_completion")
        self.assertIs(succ["is_synthetic"], False)
        self.assertIs(succ["retrospective_catchup"], False)
        self.assertIs(succ["verified"], True)
        self.assertIs(succ["lock_released"], True)
        self.assertEqual(succ["run_record"]["outcome"], "succeeded")
        self.assertEqual(verify_published_dual_report(arch_real, "rpt_real_succ_01")["status"], "verified")
        self.assertEqual(inspect_run_lock(ws_real, now_utc=_T_OVERLAY_NOW)["state"], "unlocked")

        # 6B: REAL unmocked retrospective_catchup=True on the EXACT SAME clean overlay MUST be degraded!
        catchup = run_locked_dual_brief_job(
            ws_real,
            arch_real,
            job_name="post_market",
            market_session_date="2026-11-30",
            cutoff=_T_OVERLAY_CUTOFF,
            scheduled_for=_T_OVERLAY_CUTOFF,
            now_utc=_T_OVERLAY_NOW,
            run_id="real_catchup_02",
            report_id="rpt_real_catchup_02",
            market_data_as_of=_T_OVERLAY_CUTOFF,
            retrospective_catchup=True,
            supersedes_report_id="rpt_real_succ_01",
            replay_dir=overlay.replay,
            result_path=overlay.result_file,
            support_review_path=overlay.review_file,
        )
        validate_ops_dual_job_result(catchup)
        self.assertEqual(catchup["status"], "degraded")
        self.assertEqual(catchup["manifest_status"], "degraded")
        self.assertEqual(catchup["reason_code"], "degraded_publication")
        self.assertIs(catchup["retrospective_catchup"], True)
        self.assertIn("retrospective_catchup", catchup["run_record"]["reason_codes"])
        self.assertEqual(verify_published_dual_report(arch_real, "rpt_real_catchup_02")["status"], "verified")
        self.assertEqual(inspect_run_lock(ws_real, now_utc=_T_OVERLAY_NOW)["state"], "unlocked")

        # 6C: Active lock -> skipped_locked, zero archive writes, active lock preserved
        self._seed_store()
        acquire_run_lock(self.workspace, job_name="post_market", run_id="holder_01", now_utc=_T_NOW, lock_id="lk_hold")
        lock_file = self.workspace / "ops" / "run.lock"
        lock_before = (lock_file.read_bytes(), lock_file.stat().st_mtime_ns)
        skipped = run_locked_dual_brief_job(
            self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
            cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="dup_trigger_01", report_id="rpt_skip_01",
            include_synthetic=True,
        )
        validate_ops_dual_job_result(skipped)
        self.assertEqual(skipped["status"], "skipped_locked")
        self.assertEqual(skipped["reason_code"], "lock_held_active")
        self.assertIs(skipped["recorded_run"], True)
        self.assertEqual(skipped["run_record"]["outcome"], "skipped_locked")
        self.assertEqual((lock_file.read_bytes(), lock_file.stat().st_mtime_ns), lock_before)
        self.assertFalse(self.archive.exists())
        release_run_lock(self.workspace, lock_id="lk_hold")

        # 6D: Expired lock with recover_expired=False -> skipped_locked (stale_lock_recovery_disabled)
        acquire_run_lock(self.workspace, job_name="post_market", run_id="stale_01", now_utc=_T_STALE, ttl_seconds=60, lock_id="lk_stale")
        stale_bytes = lock_file.read_bytes()
        skipped_exp = run_locked_dual_brief_job(
            self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
            cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="no_rec_01", report_id="rpt_norec_01",
            include_synthetic=True, recover_expired=False,
        )
        validate_ops_dual_job_result(skipped_exp)
        self.assertEqual(skipped_exp["status"], "skipped_locked")
        self.assertEqual(skipped_exp["reason_code"], "stale_lock_recovery_disabled")
        self.assertEqual(lock_file.read_bytes(), stale_bytes)
        self.assertFalse((self.workspace / "ops" / "stale-locks").exists())
        self.assertFalse(self.archive.exists())

        # 6E: Expired lock with recover_expired=True -> atomically archived, executes store degraded, releases lock
        recovered = run_locked_dual_brief_job(
            self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
            cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="rec_01", report_id="rpt_rec_01",
            include_synthetic=True, recover_expired=True,
        )
        validate_ops_dual_job_result(recovered)
        self.assertEqual(recovered["status"], "degraded")
        self.assertIs(recovered["stale_lock_recovered"], True)
        self.assertEqual(recovered["recovered_stale_lock_id"], "lk_stale")
        self.assertNotEqual(recovered["lock_id"], "lk_stale")
        self.assertEqual((self.workspace / recovered["archived_stale_lock"]).read_bytes(), stale_bytes)
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_T_NOW)["state"], "unlocked")

        # 6F: Corrupt lock -> blocked_corrupt_lock, ZERO writes (journal & archive untouched)
        ws_corrupt = self.root / "ws_corrupt"
        self._seed_store(ws_corrupt)
        (ws_corrupt / "ops").mkdir()
        (ws_corrupt / "ops" / "run.lock").write_bytes(b"corrupt-lock-bytes")
        before_corrupt = _snapshot_tree(ws_corrupt)
        arch_corrupt = self.root / "arch_corrupt"
        blocked_lock = run_locked_dual_brief_job(
            ws_corrupt, arch_corrupt, job_name="post_market", market_session_date=_DAY,
            cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="corrupt_run_01", report_id="rpt_corrupt_01",
            include_synthetic=True,
        )
        validate_ops_dual_job_result(blocked_lock)
        self.assertEqual(blocked_lock["status"], "blocked_corrupt_lock")
        self.assertIs(blocked_lock["recorded_run"], False)
        self.assertIsNone(blocked_lock["run_record"])
        self.assertEqual(_snapshot_tree(ws_corrupt), before_corrupt)
        self.assertFalse(arch_corrupt.exists())

        # 6G: simulate_network_failure -> failed_network, zero archive, lock released
        net_fail = run_locked_dual_brief_job(
            self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
            cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="net_fail_01", report_id="rpt_net_01",
            simulate_network_failure=True,
        )
        validate_ops_dual_job_result(net_fail)
        self.assertEqual(net_fail["status"], "failed_network")
        self.assertEqual(net_fail["reason_code"], "network_unreachable")
        self.assertIs(net_fail["network_called"], False)
        self.assertIn("network_unreachable", net_fail["run_record"]["reason_codes"])
        self.assertFalse((self.archive / "rpt_net_01").exists())
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_T_NOW)["state"], "unlocked")

        # 6H: REAL publish_dual_report blocked by citation gate (tampered quote triggers real gate failure)
        from market_intel.report.selection import select_report_inputs_from_store as _real_select

        def _tampered_select(*args, **kwargs):
            draft = _real_select(*args, **kwargs)
            draft["facts"][0]["citations"][0]["quote"] = "tampered quote not matching source"
            return draft

        with patch("market_intel.report.render.select_report_inputs_from_store", side_effect=_tampered_select):
            cited = run_locked_dual_brief_job(
                self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
                cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="cite_block_01", report_id="rpt_cite_01",
                include_synthetic=True,
            )
        validate_ops_dual_job_result(cited)
        self.assertEqual(cited["status"], "blocked_by_citation_gate")
        self.assertEqual(cited["reason_code"], "citation_gate_blocked")
        self.assertEqual(cited["run_record"]["outcome"], "failed_runtime")
        self.assertFalse((self.archive / "rpt_cite_01").exists())
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_T_NOW)["state"], "unlocked")

        # 6I: Runtime failure during publish & verify -> failed_runtime, lock released, zero canary leak
        with patch(f"{_JOB_MOD_PATH}.publish_dual_report", side_effect=RuntimeError(_CANARY)):
            rt_fail = run_locked_dual_brief_job(
                self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
                cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="rt_fail_01", report_id="rpt_rt_01",
            )
        validate_ops_dual_job_result(rt_fail)
        self.assertEqual(rt_fail["status"], "failed_runtime")
        self.assertNotIn(_CANARY, json.dumps(rt_fail))
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_T_NOW)["state"], "unlocked")

        # Verify tampering in verifier also maps to failed_runtime and releases lock
        with patch(f"{_JOB_MOD_PATH}.verify_published_dual_report", side_effect=ValueError(_CANARY)):
            vf_fail = run_locked_dual_brief_job(
                self.workspace, self.archive, job_name="post_market", market_session_date=_DAY,
                cutoff=_T_CUTOFF, now_utc=_T_NOW, run_id="vf_fail_01", report_id="rpt_vf_01",
                include_synthetic=True,
            )
        validate_ops_dual_job_result(vf_fail)
        self.assertEqual(vf_fail["status"], "failed_runtime")
        self.assertNotIn(_CANARY, json.dumps(vf_fail))
        self.assertEqual(inspect_run_lock(self.workspace, now_utc=_T_NOW)["state"], "unlocked")

    # ------------------------------------------------------------------
    # 7. Strictly Read-Only Status, Anti-Lookahead & Markdown Sanitization
    # ------------------------------------------------------------------

    def test_07_ops_status_readonly_point_in_time_all_states_and_markdown(self):
        # 7A: Empty workspace (no ops/) -> strictly read-only, attention_required + no_runs_recorded
        before = _snapshot_tree(self.workspace)
        with patch.object(os, "environ", _StrictNoEnv()):
            empty_rep = build_ops_status_report(self.workspace, now_utc=_T_NOW)
            empty_md = render_ops_status_markdown(empty_rep)
        validate_ops_status_report(empty_rep)
        self.assertEqual(empty_rep["overall_status"], "attention_required")
        self.assertEqual(empty_rep["attention_codes"], ["no_runs_recorded"])
        self.assertEqual(empty_rep["lock_state"], "unlocked")
        self.assertEqual(_snapshot_tree(self.workspace), before)
        self.assertFalse((self.workspace / "ops").exists())
        self.assertNotIn("\r", empty_md)
        self.assertIn("离线只读", empty_md)

        # 7B: Clean ok state + point-in-time anti-lookahead on recovery_plan
        # Record pre_market completed at T_PRE, post_market completed LATER at T_LATER
        record_ops_run(
            self.workspace,
            _make_run_record(
                run_id="run_pre_ok", job_name="pre_market", market_session_date=_DAY,
                scheduled_for=_T_PRE, started_at=_T_PRE, finished_at=_T_PRE,
                outcome="succeeded", report_id="rpt_pre_ok",
            ),
        )
        record_ops_run(
            self.workspace,
            _make_run_record(
                run_id="run_post_later", job_name="post_market", market_session_date=_DAY,
                scheduled_for=_T_CUTOFF, started_at=_T_CUTOFF, finished_at=_T_LATER,
                outcome="degraded", report_id="rpt_post_later",
            ),
        )
        before = _snapshot_tree(self.workspace)
        with patch.object(os, "environ", _StrictNoEnv()):
            # At T_NOW (between T_CUTOFF and T_LATER), post_market is due and its T_LATER completion MUST be ignored!
            # And _NEXT_DAY slots are strictly in the future and MUST be ignored!
            pit_rep = build_ops_status_report(
                self.workspace, now_utc=_T_NOW, scheduled_dates=[_DAY, _NEXT_DAY],
            )
            # At T_LATER, both slots on _DAY are completed and _NEXT_DAY is still future -> overall_status == "ok"!
            ok_rep = build_ops_status_report(
                self.workspace, now_utc=_T_LATER, scheduled_dates=[_DAY, _NEXT_DAY],
            )
        self.assertEqual(_snapshot_tree(self.workspace), before)
        self.assertEqual(pit_rep["missed_slots_count"], 1)
        self.assertEqual(pit_rep["recovery_plan"]["scheduled_slots_checked"], 2)
        self.assertEqual(pit_rep["recovery_plan"]["pending_recovery_actions"][0]["job_name"], "post_market")
        self.assertEqual(pit_rep["attention_codes"], ["missed_runs_present"])
        self.assertEqual(pit_rep["overall_status"], "attention_required")

        self.assertEqual(ok_rep["missed_slots_count"], 0)
        self.assertEqual(ok_rep["attention_codes"], [])
        self.assertEqual(ok_rep["overall_status"], "ok")
        self.assertEqual(ok_rep["lock_state"], "unlocked")

        # Active lock -> lock_state="active", still overall_status="ok" when no failures/missed
        acquire_run_lock(self.workspace, job_name="post_market", run_id="act_01", now_utc=_T_LATER, lock_id="lk_act_s")
        act_rep = build_ops_status_report(self.workspace, now_utc=_T_LATER, scheduled_dates=[_DAY])
        self.assertEqual(act_rep["lock_state"], "active")
        self.assertEqual(act_rep["overall_status"], "ok")
        release_run_lock(self.workspace, lock_id="lk_act_s")

        # 7C: Reject UNC, regular file, real & dangling NTFS junctions on workspace & ops children
        ws_file = self.root / "not_a_dir.txt"
        ws_file.write_text("x", encoding="utf-8")
        j_live = self._make_junction(self.root / "j_st_live", self.workspace)
        j_dang = self._make_junction(self.root / "j_st_dang", self.root / "missing_st")
        for bad_ws in (r"\\server\share\ws", "//server/share/ws", ws_file, j_live, j_dang):
            with self.subTest(bad_ws=str(bad_ws)), self.assertRaisesRegex(ValueError, "ops_status_invalid"):
                build_ops_status_report(bad_ws, now_utc=_T_NOW)

        ws_jchild = self.root / "ws_jchild"
        (ws_jchild / "ops").mkdir(parents=True)
        self._make_junction(ws_jchild / "ops" / "stale-locks", self.root / "missing_stale")
        with self.assertRaisesRegex(ValueError, "ops_status_invalid"):
            build_ops_status_report(ws_jchild, now_utc=_T_NOW)

        # 7D: Markdown escaping & secret redaction under _StrictNoEnv
        evil_cmd = (
            f"<script>alert(1)</script> <img src=x onerror=1> | `code` [x](javascript:alert(1)) "
            f"\u202e\u0085\u2028\u2029 sk-1234567890abcdef Bearer tok_1234567890 "
            f"api_key={_CANARY} https://alice:{_CANARY}@evil.example/x C:\\Users\\{_CANARY}\\secret.txt /etc/passwd"
        )
        poisoned = _valid_status_report(lock_state="corrupt", with_plan=True, missed_slots=1)
        poisoned["recovery_plan"]["pending_recovery_actions"][0]["recommended_command"] = evil_cmd
        poisoned = _rehash(poisoned, "status_sha256")
        before_poison = deepcopy(poisoned)
        with patch.object(os, "environ", _StrictNoEnv()):
            md = render_ops_status_markdown(poisoned)
        self.assertEqual(poisoned, before_poison)
        self.assertNotIn("\r", md)
        for forbidden in (
            "<script>", "<img", _CANARY, "sk-1234567890abcdef", "tok_1234567890",
            "alice:", "/etc/passwd", "\u202e", "\u0085", "\u2028", "\u2029",
        ):
            self.assertNotIn(forbidden, md)
        cmd_line = next(line for line in md.splitlines() if "建议补跑命令" in line)
        self.assertEqual(cmd_line.count("`"), 2)
        self.assertIn("&#96;", cmd_line)
        self.assertIn("&#124;", cmd_line)
        self.assertIn("&lt;script&gt;", cmd_line)
        self.assertIn("凭证已隐藏", cmd_line)

    # ------------------------------------------------------------------
    # 8. Windows Task Templates, scripts/windows/ & docs/operations.md
    # ------------------------------------------------------------------

    def test_08_windows_templates_committed_export_verify_and_runbook(self):
        checked_in = _REPO_ROOT / "scripts" / "windows"
        self.assertEqual({p.name for p in checked_in.iterdir()}, _FIVE_TEMPLATE_FILES)
        before_checked = _snapshot_tree(checked_in)

        fresh_dir = self.root / "fresh_templates"
        with patch.object(os, "environ", _StrictNoEnv()):
            exported = export_windows_task_templates(fresh_dir)
            verified_checked = verify_windows_task_templates(checked_in)
            verified_fresh = verify_windows_task_templates(fresh_dir)
        self.assertEqual(verified_checked, exported)
        self.assertEqual(verified_fresh, exported)
        self.assertEqual(_snapshot_tree(checked_in), before_checked)

        for name in _FIVE_TEMPLATE_FILES:
            raw = (checked_in / name).read_bytes()
            self.assertEqual(raw, (fresh_dir / name).read_bytes())
            self.assertNotIn(b"\r", raw)

        # XML safety & zero credentials audit
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        for xml_name, expected_time in (("pre_market.xml", "08:30:00"), ("post_market.xml", "16:30:00")):
            xml_text = (checked_in / xml_name).read_text(encoding="utf-8")
            root_el = ET.fromstring(xml_text)
            self.assertEqual(root_el.findtext("t:Triggers/t:CalendarTrigger/t:Enabled", namespaces=ns), "false")
            self.assertEqual(root_el.findtext("t:Settings/t:Enabled", namespaces=ns), "false")
            self.assertEqual(root_el.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")
            self.assertEqual(root_el.findtext("t:Settings/t:StartWhenAvailable", namespaces=ns), "true")
            self.assertEqual(root_el.findtext("t:Actions/t:Exec/t:Command", namespaces=ns), "%MARKET_INTEL_PYTHON%")
            self.assertTrue(root_el.findtext("t:Triggers/t:CalendarTrigger/t:StartBoundary", namespaces=ns).endswith(expected_time))
            for secret_word in ("Password", "LogonType", "DEEPSEEK_API_KEY", "sk-", "Bearer "):
                self.assertNotIn(secret_word, xml_text)

        # PowerShell scripts audit
        install_ps1 = (checked_in / "install-tasks.ps1").read_text(encoding="utf-8")
        run_ps1 = (checked_in / "run-job.ps1").read_text(encoding="utf-8")
        self.assertIn("DefaultParameterSetName = 'DryRun'", install_ps1)
        self.assertIn("[switch]$Apply", install_ps1)
        self.assertNotIn("/ENABLE", install_ps1.upper())
        self.assertIn("Remove-Item Env:DEEPSEEK_API_KEY", run_ps1)
        self.assertIn("ops-run-dual-brief", run_ps1)

        # Safe dry-run execution of committed install-tasks.ps1 via `powershell -File` (zero OS mutation)
        if os.name == "nt":
            with self.subTest(powershell_file="install-tasks.ps1"):
                dry = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(checked_in / "install-tasks.ps1")],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(dry.returncode, 0, dry.stderr)
                lines = [line.strip() for line in dry.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 2)
                self.assertIn("market_intel_pre_market", lines[0])
                self.assertIn("market_intel_post_market", lines[1])

            for blank_root in ("", "   "):
                with self.subTest(powershell_file="install-tasks.ps1", blank_root=repr(blank_root)):
                    bad_inst = subprocess.run(
                        [
                            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", str(checked_in / "install-tasks.ps1"),
                            "-RepositoryRoot", blank_root,
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertNotEqual(bad_inst.returncode, 0)
                    self.assertEqual(bad_inst.stdout, "")
                    self.assertIn("Use a local repository root.", bad_inst.stderr)

            # Also verify `run-job.ps1` invoked via `powershell -File` with default -RepositoryRoot
            ps_repo = self.root / "ps_repo"
            ps_ws = ps_repo / "ws_iso"
            self._seed_store(ps_ws)
            ps_tpl = ps_repo / "scripts" / "windows"
            export_windows_task_templates(ps_tpl, workspace_rel="ws_iso", archive_rel="arch_iso")
            ps_env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            ps_env["MARKET_INTEL_PYTHON"] = sys.executable
            ps_env["DEEPSEEK_API_KEY"] = _CANARY
            with self.subTest(powershell_file="run-job.ps1"):
                default_root_run = subprocess.run(
                    [
                        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_tpl / "run-job.ps1"),
                        "-Job", "post_market", "-SessionDate", _DAY, "-Cutoff", _T_CUTOFF,
                        "-RunId", "ps_def_01", "-ReportId", "ps_def_rpt",
                    ],
                    env=ps_env, capture_output=True, text=True, check=False,
                )
                self.assertNotIn("ParameterArgumentValidationErrorEmptyStringNotAllowed", default_root_run.stderr)

            for blank_root in ("", "   "):
                with self.subTest(powershell_file="run-job.ps1", blank_root=repr(blank_root)):
                    bad_run = subprocess.run(
                        [
                            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_tpl / "run-job.ps1"),
                            "-Job", "post_market", "-SessionDate", _DAY, "-Cutoff", _T_CUTOFF,
                            "-RunId", "ps_blank_01", "-ReportId", "ps_blank_rpt",
                            "-RepositoryRoot", blank_root,
                        ],
                        env=ps_env, capture_output=True, text=True, check=False,
                    )
                    self.assertNotEqual(bad_run.returncode, 0)
                    self.assertEqual(bad_run.stdout, "")
                    self.assertIn("Use a local repository root.", bad_run.stderr)

            unc_run = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_tpl / "run-job.ps1"),
                    "-Job", "post_market", "-SessionDate", _DAY, "-Cutoff", _T_CUTOFF,
                    "-RunId", "ps_unc_01", "-ReportId", "ps_unc_rpt", "-RepositoryRoot", r"\\server\share",
                ],
                env=ps_env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(unc_run.returncode, 0)

        # Export non-overwrite: existing dir, existing file, real & dangling NTFS junction
        existing_file = self.root / "existing_file"
        existing_file.write_bytes(b"keep")
        j_live_dst = self._make_junction(self.root / "j_live_dst", fresh_dir)
        j_dang_dst = self._make_junction(self.root / "j_dang_dst", self.root / "missing_dst")
        for existing in (fresh_dir, existing_file, j_live_dst, j_dang_dst):
            before = _snapshot_tree(self.root)
            with self.subTest(existing=existing.name), self.assertRaisesRegex(ValueError, "ops_template_destination_exists"):
                export_windows_task_templates(existing)
            self.assertEqual(_snapshot_tree(self.root), before)

        # Export under a junction parent -> ops_templates_invalid, zero writes
        with self.assertRaisesRegex(ValueError, "ops_templates_invalid"):
            export_windows_task_templates(j_live_dst / "child")
        with self.assertRaisesRegex(ValueError, "ops_templates_invalid"):
            export_windows_task_templates(j_dang_dst / "child")

        # Verify tampering detection even when manifest.json is rehashed (deterministic rerender check)
        for tamper_file, old_b, new_b in (
            ("pre_market.xml", b"<Enabled>false", b"<Enabled>true"),
            ("post_market.xml", b"IgnoreNew", b"Parallel"),
            ("run-job.ps1", b"Remove-Item Env:DEEPSEEK_API_KEY", b"# stripped"),
            ("install-tasks.ps1", b"$DryRun = $true", b"$DryRun = $false"),
        ):
            t_dir = self.root / f"tamper_{tamper_file.replace('.', '_')}"
            bundle = export_windows_task_templates(t_dir)
            new_bytes = (t_dir / tamper_file).read_bytes().replace(old_b, new_b)
            self.assertNotEqual(new_bytes, (t_dir / tamper_file).read_bytes())
            (t_dir / tamper_file).write_bytes(new_bytes)
            key = next(k for k, v in bundle["files"].items() if v["filename"] == tamper_file)
            bundle["files"][key]["sha256"] = sha256(new_bytes).hexdigest()
            bundle["files"][key]["size_bytes"] = len(new_bytes)
            bundle = _rehash(bundle, "bundle_sha256")
            (t_dir / "manifest.json").write_bytes((canonical_json(bundle) + "\n").encode("utf-8"))
            before = _snapshot_tree(t_dir)
            with self.subTest(tampered=tamper_file), self.assertRaisesRegex(ValueError, "ops_templates_invalid"):
                verify_windows_task_templates(t_dir)
            self.assertEqual(_snapshot_tree(t_dir), before)

        # Verify rejects BOM, duplicate JSON keys, NaN, Infinity, deep recursion, CRLF, missing file, junction
        for label, bad_manifest in (
            ("bom", b"\xef\xbb\xbf" + (fresh_dir / "manifest.json").read_bytes()),
            ("dup_key", b'{"schema_version":"a","schema_version":"a"}'),
            ("nan", b'{"x":NaN}'),
            ("inf", b'{"x":Infinity}'),
            ("deep", b"[" * 2500 + b"]" * 2500),
            ("oversize", b" " * (1024 * 1024 + 1)),
        ):
            m_dir = self.root / f"bad_manifest_{label}"
            export_windows_task_templates(m_dir)
            (m_dir / "manifest.json").write_bytes(bad_manifest)
            with self.subTest(bad_manifest=label), self.assertRaisesRegex(ValueError, "ops_templates_invalid"):
                verify_windows_task_templates(m_dir)

        # docs/operations.md content audit
        ops_doc = (_REPO_ROOT / "docs" / "operations.md").read_text(encoding="utf-8")
        for required_topic in (
            "pre_market", "post_market", "08:30", "16:30",
            "ops/run.lock", "ops/stale-locks/", "ops/runs.jsonl",
            "skipped_locked", "blocked_corrupt_lock", "blocked_by_citation_gate",
            "failed_network", "failed_runtime", "retrospective_catchup",
            "StartWhenAvailable", "data/live", "QA-02", "-DryRun", "-Apply",
        ):
            self.assertIn(required_topic, ops_doc)

    # ------------------------------------------------------------------
    # 9. Zero-Env Pure-Python CLI & Real Subprocess Exit Codes (0/2/1)
    # ------------------------------------------------------------------

    def test_09_zero_env_pure_python_cli_and_real_subprocesses(self):
        self._seed_store()
        overlay = self._make_real_overlay(synthetic=False, reviewed_verdict="supported")
        ws_real = self.root / "cli_ws_real"
        ws_real.mkdir()
        arch_real = self.root / "cli_arch_real"

        # 9A: ops-run-dual-brief exit 0 (real succeeded via extraction overlay)
        code, out, err = self._cli(
            "ops-run-dual-brief",
            f"--workspace={ws_real}",
            "--archive-dir", str(arch_real),
            "--job", "post_market",
            "--session-date", "2026-11-30",
            "--cutoff", _T_OVERLAY_CUTOFF,
            "--run-id", "cli_real_succ_01",
            "--report-id", "cli_rpt_succ_01",
            "--market-data-as-of", _T_OVERLAY_CUTOFF,
            "--now", _T_OVERLAY_NOW,
            "--replay-dir", str(overlay.replay),
            "--extraction-result", str(overlay.result_file),
            "--support-review", str(overlay.review_file),
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "succeeded")

        # 9B: ops-run-dual-brief exit 0 (degraded), exit 2 (skipped_locked & blocked_by_citation_gate),
        # exit 1 (blocked_corrupt_lock, failed_network, failed_runtime)
        code, out, err = self._cli(
            "ops-run-dual-brief", "--workspace", str(self.workspace), "--archive-dir", str(self.archive),
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "cli_deg_01", "--report-id", "cli_deg_rpt_01", "--now", _T_NOW, "--include-synthetic",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "degraded")

        acquire_run_lock(self.workspace, job_name="post_market", run_id="cli_holder", now_utc=_T_NOW, lock_id="cli_lk")
        code, out, err = self._cli(
            "ops-run-dual-brief", "--workspace", str(self.workspace), "--archive-dir", str(self.archive),
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "cli_skip_01", "--report-id", "cli_skip_rpt", "--now", _T_NOW,
        )
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["status"], "skipped_locked")
        release_run_lock(self.workspace, lock_id="cli_lk")

        with patch(f"{_JOB_MOD_PATH}.publish_dual_report", return_value={"status": "blocked_by_citation_gate"}):
            code, out, err = self._cli(
                "ops-run-dual-brief", "--workspace", str(self.workspace), "--archive-dir", str(self.archive),
                "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
                "--run-id", "cli_cite_01", "--report-id", "cli_cite_rpt", "--now", _T_NOW,
            )
        self.assertEqual((code, err), (2, ""))
        self.assertEqual(json.loads(out)["status"], "blocked_by_citation_gate")

        code, out, err = self._cli(
            "ops-run-dual-brief", "--workspace", str(self.workspace), "--archive-dir", str(self.archive),
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "cli_net_01", "--report-id", "cli_net_rpt", "--now", _T_NOW, "--simulate-network-failure",
        )
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out)["status"], "failed_network")

        with patch(f"{_JOB_MOD_PATH}.publish_dual_report", side_effect=RuntimeError(_CANARY)):
            code, out, err = self._cli(
                "ops-run-dual-brief", "--workspace", str(self.workspace), "--archive-dir", str(self.archive),
                "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
                "--run-id", "cli_rt_01", "--report-id", "cli_rt_rpt", "--now", _T_NOW,
            )
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out)["status"], "failed_runtime")
        self.assertNotIn(_CANARY, out)

        ws_cor = self.root / "cli_ws_corrupt"
        self._seed_store(ws_cor)
        (ws_cor / "ops").mkdir()
        (ws_cor / "ops" / "run.lock").write_bytes(b"corrupt")
        code, out, err = self._cli(
            "ops-run-dual-brief", "--workspace", str(ws_cor), "--archive-dir", str(self.root / "cli_arch_cor"),
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "cli_cor_01", "--report-id", "cli_cor_rpt", "--now", _T_NOW,
        )
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(json.loads(out)["status"], "blocked_corrupt_lock")

        # 9C: ops-status-report CLI (json, markdown, calendar-file list & snapshot, errors)
        cal_file = self.root / "cli_cal.json"
        cal_file.write_bytes(canonical_json([_DAY]).encode("utf-8"))
        code, out, err = self._cli(
            "ops-status-report", "--workspace", str(self.workspace), "--now", _T_NOW, "--calendar-file", str(cal_file),
        )
        self.assertEqual((code, err), (0, ""))
        validate_ops_status_report(json.loads(out))

        code, out, err = self._cli(
            "ops-status-report", "--workspace", str(self.workspace), "--now", _T_NOW,
            "--session-dates", _DAY, "--format", "markdown",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# 运维状态报告", out)

        # calendar-file inside workspace rejected
        in_ws_cal = self.workspace / "inside_cal.json"
        in_ws_cal.write_bytes(canonical_json([_DAY]).encode("utf-8"))
        code, out, err = self._cli(
            "ops-status-report", "--workspace", str(self.workspace), "--calendar-file", str(in_ws_cal),
        )
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "ops_status_invalid")

        # 9D: ops-windows-templates CLI (export, verify, rejecting export flags on verify)
        tpl_out = self.root / "cli_tpl"
        code, out, err = self._cli("ops-windows-templates", "--action", "export", "--dir", str(tpl_out))
        self.assertEqual((code, err), (0, ""))
        validate_windows_template_bundle(json.loads(out))

        code, out2, err = self._cli("ops-windows-templates", "--action", "verify", "--dir", str(tpl_out))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out2, out)

        code, out_bad, err = self._cli(
            "ops-windows-templates", "--action", "verify", "--dir", str(tpl_out), "--workspace-rel", "data/live",
        )
        self.assertEqual((code, out_bad), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "ops_templates_invalid")

        # 9E: Malformed flag matrix across all 3 commands (zero canary/path echo, 0 env reads)
        for cmd, reason in (
            ("ops-run-dual-brief", "ops_job_invalid"),
            ("ops-status-report", "ops_status_invalid"),
            ("ops-windows-templates", "ops_templates_invalid"),
        ):
            for help_flag in ("--help", "-h"):
                code, out, err = self._cli(cmd, help_flag)
                self.assertEqual((code, err), (0, ""))
                self.assertIn(cmd, out)

            malformed_cases = [
                (cmd, "--help", "--help"),
                (cmd, "--help", "-h"),
                (cmd, "--help", f"--{_CANARY}"),
                (cmd, f"--{_CANARY}", "--help"),
                (cmd, "unexpected_positional"),
                (cmd, f"--{_CANARY}=1"),
                (cmd, "--workspace"),
                (cmd, "--workspace", "--help"),
                (cmd, "--workspace="),
                (cmd, _StrSub("--help")),
                (cmd, 12345),
            ]
            if cmd == "ops-run-dual-brief":
                malformed_cases.extend([
                    (cmd, "--include-synthetic=true"),
                    (cmd, "--include-synthetic", "--include-synthetic"),
                    (cmd, "--ttl-seconds", "\u0669\u0660\u0660"),
                ])
            for args in malformed_cases:
                code, out, err = self._cli(*args)
                self.assertEqual(code, 1, f"{cmd} {args}")
                self.assertEqual(out, "", f"{cmd} {args}")
                self.assertNotIn(_CANARY, err)
                self.assertEqual(json.loads(err)["reason"], reason)

        # 9F: Real subprocess invocations with DEEPSEEK_API_KEY removed
        sub_env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        sub_env["PYTHONPATH"] = str(_REPO_ROOT / "src")

        def run_sub(*args):
            return subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "market_intel", *map(str, args)],
                cwd=str(_REPO_ROOT), env=sub_env, capture_output=True, text=True, check=False,
            )

        p_tpl = run_sub("ops-windows-templates", "--action", "verify", "--dir", _REPO_ROOT / "scripts" / "windows")
        self.assertEqual(p_tpl.returncode, 0, p_tpl.stderr)
        validate_windows_template_bundle(json.loads(p_tpl.stdout))

        p_st = run_sub("ops-status-report", "--workspace", self.workspace, "--now", _T_NOW)
        self.assertEqual(p_st.returncode, 0, p_st.stderr)
        validate_ops_status_report(json.loads(p_st.stdout))

        p_job0 = run_sub(
            "ops-run-dual-brief", "--workspace", self.workspace, "--archive-dir", self.archive,
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "sub_ok_01", "--report-id", "sub_rpt_01", "--now", _T_NOW, "--include-synthetic",
        )
        self.assertEqual(p_job0.returncode, 0, p_job0.stderr)
        self.assertEqual(json.loads(p_job0.stdout)["status"], "degraded")

        acquire_run_lock(self.workspace, job_name="post_market", run_id="sub_hold", now_utc=_T_NOW, lock_id="sub_lk")
        p_job2 = run_sub(
            "ops-run-dual-brief", "--workspace", self.workspace, "--archive-dir", self.archive,
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "sub_skip_01", "--report-id", "sub_rpt_02", "--now", _T_NOW,
        )
        self.assertEqual(p_job2.returncode, 2, p_job2.stderr)
        self.assertEqual(json.loads(p_job2.stdout)["status"], "skipped_locked")
        release_run_lock(self.workspace, lock_id="sub_lk")

        p_job1 = run_sub(
            "ops-run-dual-brief", "--workspace", self.workspace, "--archive-dir", self.archive,
            "--job", "post_market", "--session-date", _DAY, "--cutoff", _T_CUTOFF,
            "--run-id", "sub_net_01", "--report-id", "sub_rpt_03", "--now", _T_NOW, "--simulate-network-failure",
        )
        self.assertEqual(p_job1.returncode, 1, p_job1.stderr)
        self.assertEqual(json.loads(p_job1.stdout)["status"], "failed_network")

        p_bad = run_sub("ops-status-report", f"--{_CANARY}")
        self.assertEqual(p_bad.returncode, 1)
        self.assertEqual(p_bad.stdout, "")
        self.assertNotIn(_CANARY, p_bad.stderr)
        self.assertEqual(json.loads(p_bad.stderr)["reason"], "ops_status_invalid")


if __name__ == "__main__":
    unittest.main()
