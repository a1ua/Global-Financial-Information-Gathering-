"""Run an offline, lock-protected dual-format session brief."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path, PureWindowsPath
import re
from shutil import rmtree
from uuid import uuid4

from ..contracts import choice, fail, instant, record
from ..contracts.candidate_snapshot import canonical_json, payload_sha256
from ..contracts.ops_schedule import (
    DEGRADED_REASONS,
    RUN_RECORD_FIELDS,
    SCHEMA_RUN_RECORD,
    SESSION_JOBS,
    _safe_id,
    validate_calendar_date,
    validate_hhmm,
    validate_ops_run_record,
    validate_timezone_strict,
)
from ..contracts.report_render import DEGRADATION_CODES, validate_dual_report_metadata
from ..llm.client import _strict_loads
from ..pipeline.process.evidence import _safe_path
from ..report.render import publish_dual_report, verify_published_dual_report
from ..review.summary import _weekly_rename_noreplace
from .backup import _linked
from .scheduler import (
    _format_utc,
    _load_run_journal,
    _safe_child_no_symlink,
    _validate_safe_rel_workspace,
    acquire_run_lock,
    inspect_run_lock,
    record_ops_run,
    release_run_lock,
    render_windows_task_template,
)


SCHEMA_DUAL_JOB_RESULT = "ops-dual-job-result/0.1"

_JOB_REASONS = {
    "succeeded": {"normal_completion"},
    "degraded": {"degraded_publication"},
    "skipped_locked": {"lock_held_active", "stale_lock_recovery_disabled"},
    "blocked_corrupt_lock": {"lock_corrupt_manual_check_required"},
    "blocked_by_citation_gate": {"citation_gate_blocked"},
    "failed_network": {"network_unreachable"},
    "failed_runtime": {"runtime_error"},
}
DUAL_JOB_STATUSES = frozenset(_JOB_REASONS)
DUAL_JOB_REASON_CODES = frozenset().union(*_JOB_REASONS.values())
_PUBLISHED_STATES = frozenset({"succeeded", "degraded"})
_NO_LOCK_STATES = frozenset({"skipped_locked", "blocked_corrupt_lock"})
_SHARED_RUN_FIELDS = (
    "run_id", "job_name", "market_session_date", "scheduled_for", "report_id",
    "lock_id", "stale_lock_recovered", "is_synthetic",
)
_JOB_RESULT_FIELDS = {
    *_SHARED_RUN_FIELDS, "schema_version", "status", "cutoff", "retrospective_catchup",
    "verified", "recorded_run", "lock_released", "recovered_stale_lock_id",
    "archived_stale_lock", "reason_code", "manifest_status", "run_record", "network_called",
}
_STALE_LOCK_REF = re.compile(r"ops/stale-locks/[A-Za-z0-9_-]+\.json\Z")
_MANIFEST_REASON_MAP = {
    "market_data_unavailable": "degraded_no_market_data",
    "model_unavailable": "degraded_no_model",
    "synthetic_fixture_present": "synthetic_fixture",
    "retrospective": "retrospective_catchup",
}


def _job_utc(value, field, *, nullable=False):
    if value is not None and (type(value) is not str or not value.isascii()):
        fail(field, "utc_z_timestamp_required")
    return instant(value, field, nullable=nullable)


def _job_object(value, fields, name):
    if type(value) is dict and any(type(key) is not str for key in value):
        fail(name, "plain_string_keys_required")
    record(value, fields, name)


def _job_bool(value, field):
    if type(value) is not bool:
        fail(field, "boolean_required")


def validate_ops_dual_job_result(result):
    """Validate the fixed result schema, including the bound run journal entry."""
    _job_object(result, _JOB_RESULT_FIELDS, "ops_dual_job")
    choice(result["schema_version"], {SCHEMA_DUAL_JOB_RESULT}, "ops_dual_job.schema_version")
    choice(result["status"], DUAL_JOB_STATUSES, "ops_dual_job.status")
    choice(result["job_name"], SESSION_JOBS, "ops_dual_job.job_name")
    _safe_id(result["run_id"], "ops_dual_job.run_id")
    for field in ("report_id", "lock_id", "recovered_stale_lock_id"):
        _safe_id(result[field], "ops_dual_job." + field, nullable=True)
    validate_calendar_date(result["market_session_date"], "ops_dual_job.market_session_date")
    _job_utc(result["cutoff"], "ops_dual_job.cutoff")
    _job_utc(result["scheduled_for"], "ops_dual_job.scheduled_for", nullable=True)
    for field in ("retrospective_catchup", "verified", "recorded_run", "lock_released", "stale_lock_recovered", "is_synthetic"):
        _job_bool(result[field], "ops_dual_job." + field)
    if result["network_called"] is not False:
        fail("ops_dual_job.network_called", "offline_only")

    status = result["status"]
    choice(result["reason_code"], _JOB_REASONS[status], "ops_dual_job.reason_code")
    published = status in _PUBLISHED_STATES
    if (result["report_id"] is not None) != published or result["verified"] != published:
        fail("ops_dual_job", "publication_fields_mismatch")
    if status == "succeeded":
        choice(result["manifest_status"], {"published"}, "ops_dual_job.manifest_status")
        if result["is_synthetic"] or result["retrospective_catchup"]:
            fail("ops_dual_job", "inconsistent_normal_completion")
    elif status == "degraded":
        choice(result["manifest_status"], {"degraded"}, "ops_dual_job.manifest_status")
    elif result["manifest_status"] is not None or result["is_synthetic"]:
        fail("ops_dual_job", "unexpected_publication_fields")

    held_lock = status not in _NO_LOCK_STATES
    if (result["lock_id"] is not None) != held_lock or result["lock_released"] != held_lock:
        fail("ops_dual_job", "lock_fields_mismatch")
    archived = result["archived_stale_lock"]
    recovered = result["recovered_stale_lock_id"]
    if result["stale_lock_recovered"]:
        if (not held_lock or recovered is None or recovered == result["lock_id"]
                or type(archived) is not str or not _STALE_LOCK_REF.fullmatch(archived)):
            fail("ops_dual_job", "stale_lock_fields_mismatch")
    elif recovered is not None or archived is not None:
        fail("ops_dual_job", "unexpected_stale_lock_fields")

    entry = result["run_record"]
    recorded = status != "blocked_corrupt_lock"
    if result["recorded_run"] != recorded or (entry is not None) != recorded:
        fail("ops_dual_job", "journal_fields_mismatch")
    if recorded:
        _job_object(entry, RUN_RECORD_FIELDS, "ops_run")
        choice(entry["schema_version"], {SCHEMA_RUN_RECORD}, "ops_run.schema_version")
        for field in ("scheduled_for", "started_at", "finished_at"):
            _job_utc(entry[field], "ops_run." + field, nullable=field == "scheduled_for")
        validate_ops_run_record(entry)
        outcome = "failed_runtime" if status == "blocked_by_citation_gate" else status
        if entry["outcome"] != outcome or any(entry[field] != result[field] for field in _SHARED_RUN_FIELDS):
            fail("ops_dual_job.run_record", "journal_binding_mismatch")
        if status == "degraded" and (
                ("retrospective_catchup" in entry["reason_codes"]) != result["retrospective_catchup"]):
            fail("ops_dual_job.run_record", "retrospective_reason_mismatch")


def _paths_overlap(left, right):
    return left.is_relative_to(right) or right.is_relative_to(left)


def _job_sources(workspace, archive_root, *, replay_dir, result_path, support_review_path):
    workspace = _safe_path(workspace)
    archive = _safe_path(archive_root)
    if not workspace.is_dir() or (archive.exists() and not archive.is_dir()) or _paths_overlap(workspace, archive):
        raise ValueError("ops_job_path_invalid")

    if replay_dir is None:
        if result_path is not None or support_review_path is not None:
            raise ValueError("ops_job_source_invalid")
        market_db = _safe_child_no_symlink(workspace, "market.db")
        if not market_db.is_file():
            raise ValueError("workspace_database_missing")
        for suffix in ("-wal", "-shm", "-journal"):
            _safe_child_no_symlink(workspace, "market.db" + suffix)
        return workspace, archive, {"workspace": workspace}

    if result_path is None:
        raise ValueError("ops_job_source_invalid")
    sources = {
        "replay_dir": _safe_path(replay_dir),
        "result_path": _safe_path(result_path),
        "support_review_path": _safe_path(support_review_path) if support_review_path is not None else None,
    }
    for path in sources.values():
        if path is not None and (_paths_overlap(path, workspace) or _paths_overlap(path, archive)):
            raise ValueError("ops_job_path_invalid")
    if (not sources["replay_dir"].is_dir() or not sources["result_path"].is_file()
            or (sources["support_review_path"] is not None and not sources["support_review_path"].is_file())):
        raise ValueError("ops_job_source_invalid")
    return workspace, archive, sources


def _check_run_id(workspace, run_id):
    _, known_runs = _load_run_journal(workspace)
    if run_id in known_runs:
        raise ValueError("ops_run_id_conflict")


def _finished_at(started, explicit_now):
    if explicit_now is None:
        started = max(started, datetime.now(timezone.utc))
    return _format_utc(started)


def _journal_result(workspace, result, status, reason, reasons, *, started_at, finished_at, manifest=None):
    completed = {
        **result, "status": status, "reason_code": reason, "recorded_run": True,
        "verified": manifest is not None,
        "report_id": manifest["report_id"] if manifest is not None else None,
        "manifest_status": manifest["status"] if manifest is not None else None,
        "is_synthetic": manifest["is_synthetic"] if manifest is not None else False,
    }
    entry = {
        **{field: completed[field] for field in _SHARED_RUN_FIELDS},
        "schema_version": SCHEMA_RUN_RECORD,
        "started_at": started_at, "finished_at": finished_at,
        "outcome": "failed_runtime" if status == "blocked_by_citation_gate" else status,
        "reason_codes": reasons + (["stale_lock_recovered"] if result["stale_lock_recovered"] else []),
    }
    completed["run_record"] = entry
    validate_ops_dual_job_result(completed)
    record_ops_run(workspace, entry)
    return completed


def _degraded_job_reasons(manifest, retrospective):
    reasons = {
        _MANIFEST_REASON_MAP.get(code, "source_partial_failure")
        for code in manifest["reason_codes"] if code in DEGRADATION_CODES
    }
    if retrospective:
        reasons.add("retrospective_catchup")
    if manifest["is_synthetic"]:
        reasons.add("synthetic_fixture")
    if not reasons & DEGRADED_REASONS:
        # A retrospective-only result still needs an upstream degradation reason.
        reasons.add("source_partial_failure")
    return sorted(reasons)


def _execute_dual_job(archive, *, report_id, retrospective, simulate_network_failure, publish_options):
    if simulate_network_failure:
        return "failed_network", "network_unreachable", ["network_unreachable"], None
    try:
        manifest = publish_dual_report(archive, report_id=report_id, retrospective=retrospective, **publish_options)
        if manifest["status"] == "blocked_by_citation_gate":
            return "blocked_by_citation_gate", "citation_gate_blocked", ["runtime_error"], None
        if (manifest["status"] not in {"published", "degraded"} or manifest["report_id"] != report_id
                or type(manifest["is_synthetic"]) is not bool):
            raise ValueError("ops_job_unverified")
        if verify_published_dual_report(archive, report_id)["status"] != "verified":
            raise ValueError("ops_job_unverified")
        if manifest["status"] == "degraded":
            reasons = _degraded_job_reasons(manifest, retrospective)
            return "degraded", "degraded_publication", reasons, manifest
        if retrospective or manifest["is_synthetic"]:
            raise ValueError("ops_job_unverified")
        return "succeeded", "normal_completion", ["normal_completion"], manifest
    except Exception:
        # Report and verifier errors must not leak payloads or paths to the ledger.
        return "failed_runtime", "runtime_error", ["runtime_error"], None


def run_locked_dual_brief_job(
    workspace,
    archive_root,
    *,
    job_name,
    market_session_date,
    cutoff,
    run_id,
    report_id,
    scheduled_for=None,
    display_timezone="Asia/Shanghai",
    market_data_as_of=None,
    supersedes_report_id=None,
    include_synthetic=False,
    retrospective_catchup=False,
    ttl_seconds=900,
    now_utc=None,
    pid=None,
    lock_id=None,
    recover_expired=True,
    simulate_network_failure=False,
    replay_dir=None,
    result_path=None,
    support_review_path=None,
):
    """Publish, verify and journal a dual-format brief under the workspace lock."""
    started = datetime.now(timezone.utc) if now_utc is None else _job_utc(now_utc, "ops_job.now_utc")
    started_at = _format_utc(started)
    validate_dual_report_metadata({
        "report_id": report_id, "run_id": run_id, "report_type": job_name,
        "market_session_date": market_session_date, "information_cutoff": cutoff,
        "generated_at": started_at, "display_timezone": display_timezone,
        "market_data_as_of": market_data_as_of, "supersedes_report_id": supersedes_report_id,
        "retrospective": retrospective_catchup,
    })
    validate_timezone_strict(display_timezone, "ops_job.display_timezone")
    _job_utc(scheduled_for, "ops_job.scheduled_for", nullable=True)
    for flag, field in (
        (include_synthetic, "include_synthetic"), (recover_expired, "recover_expired"),
        (simulate_network_failure, "simulate_network_failure"),
    ):
        _job_bool(flag, "ops_job." + field)
    if type(ttl_seconds) is not int or not 30 <= ttl_seconds <= 86400:
        raise ValueError("invalid_ttl_seconds")
    if datetime.max.replace(tzinfo=timezone.utc) - started < timedelta(seconds=ttl_seconds):
        raise ValueError("ops_job_lock_expiry_invalid")
    if pid is not None and (type(pid) is not int or not 1 <= pid <= 2_147_483_647):
        raise ValueError("invalid_pid")
    _safe_id(lock_id, "ops_job.lock_id", nullable=True)
    for name in (report_id, supersedes_report_id):
        if name is not None and PureWindowsPath(name).is_reserved():
            raise ValueError("invalid_report_id")

    workspace, archive, source = _job_sources(
        workspace, archive_root, replay_dir=replay_dir, result_path=result_path, support_review_path=support_review_path,
    )
    target = archive / report_id
    if _linked(target) or target.exists():
        raise ValueError("dual_report_already_exists")
    if supersedes_report_id is not None and not _safe_path(archive / supersedes_report_id).is_dir():
        raise ValueError("ops_job_supersedes_missing")
    ops_dir = _safe_child_no_symlink(workspace, "ops")
    if ops_dir.exists() and not ops_dir.is_dir():
        raise ValueError("ops_job_path_invalid")
    _check_run_id(workspace, run_id)

    result = {
        "schema_version": SCHEMA_DUAL_JOB_RESULT, "job_name": job_name, "run_id": run_id,
        "market_session_date": market_session_date, "cutoff": cutoff, "scheduled_for": scheduled_for,
        "retrospective_catchup": retrospective_catchup, "report_id": None, "verified": False,
        "recorded_run": False, "lock_id": None, "lock_released": False, "stale_lock_recovered": False,
        "recovered_stale_lock_id": None, "archived_stale_lock": None, "is_synthetic": False,
        "manifest_status": None, "run_record": None, "network_called": False,
    }
    current = inspect_run_lock(workspace, now_utc=started_at)
    current_lock = current["lock"]
    if current["state"] == "active" and current_lock["run_id"] == run_id:
        raise ValueError("ops_run_id_conflict")
    if current["state"] == "expired" and recover_expired and current_lock["lock_id"] == lock_id:
        raise ValueError("stale_lock_id_collision")
    if current["state"] == "corrupt":
        # The scheduler's acquisition probe may create a transient staging file.
        # Detect an already corrupt lock without making even a transient write.
        lock_result = {"status": "blocked_corrupt_lock"}
    else:
        lock_result = acquire_run_lock(
            workspace, job_name=job_name, run_id=run_id, ttl_seconds=ttl_seconds, now_utc=started_at,
            pid=pid, lock_id=lock_id, recover_expired=recover_expired,
        )
    if lock_result["status"] == "blocked_corrupt_lock":
        blocked = {
            **result, "status": "blocked_corrupt_lock", "reason_code": "lock_corrupt_manual_check_required",
        }
        validate_ops_dual_job_result(blocked)
        return blocked
    if not lock_result["acquired"]:
        active = lock_result.get("active_lock")
        if active is not None and active["run_id"] == run_id:
            raise ValueError("ops_run_id_conflict")
        return _journal_result(
            workspace, result, "skipped_locked", lock_result["reason_code"], ["lock_held_active"],
            started_at=started_at, finished_at=_finished_at(started, now_utc),
        )

    held_lock_id = lock_result["lock"]["lock_id"]
    try:
        # An earlier holder can finish and write its run ID between the preflight and acquire.
        _check_run_id(workspace, run_id)
        result.update({
            "lock_id": held_lock_id, "lock_released": True,
            "stale_lock_recovered": lock_result["stale_lock_recovered"],
            "recovered_stale_lock_id": lock_result["recovered_stale_lock_id"],
            "archived_stale_lock": lock_result["archived_stale_lock"],
        })
        status, reason, reasons, manifest = _execute_dual_job(
            archive, report_id=report_id, retrospective=retrospective_catchup,
            simulate_network_failure=simulate_network_failure,
            publish_options={
                **source, "run_id": run_id, "report_type": job_name, "market_session_date": market_session_date,
                "cutoff": cutoff, "generated_at": started_at, "display_timezone": display_timezone,
                "market_data_as_of": market_data_as_of, "supersedes_report_id": supersedes_report_id,
                "include_synthetic": include_synthetic,
            },
        )
        return _journal_result(
            workspace, result, status, reason, reasons, started_at=started_at,
            finished_at=_finished_at(started, now_utc), manifest=manifest,
        )
    finally:
        release_run_lock(workspace, lock_id=held_lock_id)


# Windows template bundle

SCHEMA_WINDOWS_TEMPLATE_BUNDLE = "ops-windows-template-bundle/0.1"
WINDOWS_TEMPLATE_BUNDLE_VERSION = "ops01-windows-templates/0.1"
_WINDOWS_ARTIFACTS = {
    "pre_market_xml": "pre_market.xml",
    "post_market_xml": "post_market.xml",
    "run_job_ps1": "run-job.ps1",
    "install_tasks_ps1": "install-tasks.ps1",
}
_WINDOWS_MANIFEST = "manifest.json"
WINDOWS_TEMPLATE_FILES = frozenset((*_WINDOWS_ARTIFACTS.values(), _WINDOWS_MANIFEST))
_WINDOWS_BUNDLE_FIELDS = frozenset({
    "schema_version", "bundle_version", "workspace_rel", "archive_rel", "pre_market_local",
    "post_market_local", "installed_to_os", "auto_enabled", "contains_credentials",
    "read_only_safe_defaults", "files", "bundle_sha256",
})
_WINDOWS_DEVICES = frozenset({
    "con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10)),
})
_WINDOWS_TEMPLATE_MAX_BYTES = 1024 * 1024


def _windows_object(value, fields, label):
    record(value, fields, label)
    if any(type(key) is not str for key in value):
        fail(label, "invalid_key_type")


def _windows_digest(value, label):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        fail(label, "sha256_required")


def _windows_template_options(workspace_rel, archive_rel, pre_market_local, post_market_local):
    paths = []
    for value in (workspace_rel, archive_rel):
        parts = tuple(_validate_safe_rel_workspace(value).lower().split("/"))
        if any(part.endswith(".") or part.split(".", 1)[0] in _WINDOWS_DEVICES for part in parts):
            raise ValueError("ops_template_relative_path_invalid")
        paths.append(parts)
    workspace_parts, archive_parts = paths
    common_depth = min(len(workspace_parts), len(archive_parts))
    if workspace_parts[:common_depth] == archive_parts[:common_depth]:
        raise ValueError("ops_template_relative_path_overlap")
    before = validate_hhmm(pre_market_local, "pre_market_local")
    after = validate_hhmm(post_market_local, "post_market_local")
    if before >= after:
        raise ValueError("ops_template_time_order_invalid")


def validate_windows_template_bundle(bundle):
    """Check the exact template manifest contract without touching the filesystem."""
    _windows_object(bundle, _WINDOWS_BUNDLE_FIELDS, "ops_windows_template_bundle")
    for key, expected in (
        ("schema_version", SCHEMA_WINDOWS_TEMPLATE_BUNDLE),
        ("bundle_version", WINDOWS_TEMPLATE_BUNDLE_VERSION),
    ):
        if type(bundle[key]) is not str or bundle[key] != expected:
            fail(key, "unsupported_version")
    _windows_template_options(
        bundle["workspace_rel"], bundle["archive_rel"], bundle["pre_market_local"], bundle["post_market_local"]
    )
    for key in ("installed_to_os", "auto_enabled", "contains_credentials"):
        if bundle[key] is not False:
            fail(key, "false_required")
    if bundle["read_only_safe_defaults"] is not True:
        fail("read_only_safe_defaults", "true_required")
    files = bundle["files"]
    _windows_object(files, _WINDOWS_ARTIFACTS.keys(), "template_files")
    for key, filename in _WINDOWS_ARTIFACTS.items():
        item = files[key]
        _windows_object(item, {"filename", "sha256", "size_bytes"}, "template_file")
        if type(item["filename"]) is not str or item["filename"] != filename:
            fail("template_file.filename", "unexpected_filename")
        _windows_digest(item["sha256"], "template_file.sha256")
        if type(item["size_bytes"]) is not int or item["size_bytes"] < 1:
            fail("template_file.size_bytes", "positive_integer_required")
    _windows_digest(bundle["bundle_sha256"], "bundle_sha256")
    if bundle["bundle_sha256"] != payload_sha256({key: value for key, value in bundle.items() if key != "bundle_sha256"}):
        fail("bundle_sha256", "manifest_hash_mismatch")


_WINDOWS_RUN_JOB = """# Run the offline, lock-protected dual report explicitly.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('pre_market', 'post_market')][string]$Job,
    [Parameter(Mandatory)][string]$SessionDate,
    [Parameter(Mandatory)][string]$Cutoff,
    [Parameter(Mandatory)][string]$RunId,
    [Parameter(Mandatory)][string]$ReportId,
    [string]$ScheduledFor,
    [switch]$IncludeSynthetic,
    [switch]$RetrospectiveCatchup,
    [string]$RepositoryRoot = ''
)
$ErrorActionPreference = 'Stop'
if (-not $PSBoundParameters.ContainsKey('RepositoryRoot')) {
    $RepositoryRoot = Join-Path $PSScriptRoot '../..'
} elseif ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
    throw 'Use a local repository root.'
}
$python = $env:MARKET_INTEL_PYTHON
if ([string]::IsNullOrWhiteSpace($python) -or -not [IO.Path]::IsPathRooted($python) -or
    $python.StartsWith('\\\\') -or $python.StartsWith('//') -or
    -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Set MARKET_INTEL_PYTHON to a verified local Python executable.'
}
if ($RepositoryRoot.StartsWith('\\\\') -or $RepositoryRoot.StartsWith('//')) {
    throw 'Use a local repository root.'
}
$root = (Resolve-Path -LiteralPath $RepositoryRoot).Path
$command = @(
    '-X', 'utf8', '-m', 'market_intel', 'ops-run-dual-brief',
    '--workspace', (Join-Path $root '@WORKSPACE@'),
    '--archive-dir', (Join-Path $root '@ARCHIVE@'),
    '--job', $Job, '--session-date', $SessionDate, '--cutoff', $Cutoff,
    '--run-id', $RunId, '--report-id', $ReportId
)
if ($PSBoundParameters.ContainsKey('ScheduledFor')) { $command += @('--scheduled-for', $ScheduledFor) }
if ($IncludeSynthetic) { $command += '--include-synthetic' }
if ($RetrospectiveCatchup) { $command += '--retrospective-catchup' }

$oldPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $root 'src'
    Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
    & $python @command
    $result = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
exit $result
"""

_WINDOWS_INSTALL_TASKS = """# Default -DryRun prints review commands. Explicit -Apply registers disabled tasks.
[CmdletBinding(DefaultParameterSetName = 'DryRun')]
param(
    [Parameter(ParameterSetName = 'DryRun')][switch]$DryRun,
    [Parameter(Mandatory, ParameterSetName = 'Apply')][switch]$Apply,
    [string]$RepositoryRoot = ''
)
$ErrorActionPreference = 'Stop'
if (-not $PSBoundParameters.ContainsKey('RepositoryRoot')) {
    $RepositoryRoot = Join-Path $PSScriptRoot '../..'
} elseif ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
    throw 'Use a local repository root.'
}
if (-not $Apply) { $DryRun = $true }

if ($DryRun) {
    foreach ($job in @('pre_market', 'post_market')) {
        $xml = Join-Path $PSScriptRoot ($job + '.xml')
        Write-Output ('schtasks.exe /Create /TN "market_intel_{0}" /XML "{1}"' -f $job, $xml)
    }
    return
}

$python = $env:MARKET_INTEL_PYTHON
if ([string]::IsNullOrWhiteSpace($python) -or -not [IO.Path]::IsPathRooted($python) -or
    $python.StartsWith('\\\\') -or $python.StartsWith('//') -or
    -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Set MARKET_INTEL_PYTHON to a verified local Python executable.'
}
if ($RepositoryRoot.StartsWith('\\\\') -or $RepositoryRoot.StartsWith('//')) {
    throw 'Use a local repository root.'
}
$root = (Resolve-Path -LiteralPath $RepositoryRoot).Path
$oldPythonPath = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $root 'src'
    Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
    & $python -X utf8 -m market_intel ops-windows-templates --action verify --dir $PSScriptRoot | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'The disabled Windows templates did not pass validation.' }
} finally {
    $env:PYTHONPATH = $oldPythonPath
}
foreach ($job in @('pre_market', 'post_market')) {
    $name = 'market_intel_' + $job
    $xml = Join-Path $PSScriptRoot ($job + '.xml')
    & schtasks.exe /Create /TN $name /XML $xml
    if ($LASTEXITCODE -ne 0) { throw 'The scheduled task registration did not complete.' }
}
"""


def _windows_template_payload(workspace_rel, archive_rel, pre_market_local, post_market_local):
    _windows_template_options(workspace_rel, archive_rel, pre_market_local, post_market_local)
    artifacts = {
        f"{job}.xml": render_windows_task_template(
            job_name=job, task_name=f"market_intel_{job}", trigger_local_time=trigger, workspace_rel=workspace_rel
        )["xml"].encode("utf-8")
        for job, trigger in (("pre_market", pre_market_local), ("post_market", post_market_local))
    }
    artifacts["run-job.ps1"] = (
        _WINDOWS_RUN_JOB.replace("@WORKSPACE@", workspace_rel).replace("@ARCHIVE@", archive_rel).encode("utf-8")
    )
    artifacts["install-tasks.ps1"] = _WINDOWS_INSTALL_TASKS.encode("utf-8")
    bundle = {
        "schema_version": SCHEMA_WINDOWS_TEMPLATE_BUNDLE,
        "bundle_version": WINDOWS_TEMPLATE_BUNDLE_VERSION,
        "workspace_rel": workspace_rel,
        "archive_rel": archive_rel,
        "pre_market_local": pre_market_local,
        "post_market_local": post_market_local,
        "installed_to_os": False,
        "auto_enabled": False,
        "contains_credentials": False,
        "read_only_safe_defaults": True,
        "files": {
            key: {
                "filename": filename, "sha256": sha256(artifacts[filename]).hexdigest(),
                "size_bytes": len(artifacts[filename]),
            }
            for key, filename in _WINDOWS_ARTIFACTS.items()
        },
    }
    bundle["bundle_sha256"] = payload_sha256(bundle)
    artifacts[_WINDOWS_MANIFEST] = (canonical_json(bundle) + "\n").encode("utf-8")
    return bundle, artifacts


def _windows_template_artifacts(directory):
    if not directory.is_dir() or _safe_path(directory) != directory:
        raise ValueError("ops_templates_invalid")
    paths = {item.name: item for item in directory.iterdir()}
    if paths.keys() != WINDOWS_TEMPLATE_FILES:
        raise ValueError("ops_templates_invalid")
    artifacts = {}
    for filename, path in paths.items():
        if _linked(path) or not path.is_file() or _safe_path(path) != path:
            raise ValueError("ops_templates_invalid")
        with path.open("rb") as stream:
            data = stream.read(_WINDOWS_TEMPLATE_MAX_BYTES + 1)
        if not 1 <= len(data) <= _WINDOWS_TEMPLATE_MAX_BYTES:
            raise ValueError("ops_templates_invalid")
        artifacts[filename] = data
    return artifacts


def _windows_template_destination(destination_dir):
    raw = os.fspath(destination_dir)
    if type(raw) is not str or not raw.strip() or raw.startswith(("\\\\", "//")):
        raise ValueError("ops_templates_invalid")
    path = Path(raw).absolute()
    target = _safe_path(path.parent) / path.name
    if _linked(target) or target.exists():
        raise ValueError("ops_template_destination_exists")
    if _safe_path(raw) != target:
        raise ValueError("ops_templates_invalid")
    return target


def export_windows_task_templates(
    destination_dir, *, workspace_rel="data/live", archive_rel="out/dual-reports",
    pre_market_local="08:30", post_market_local="16:30",
):
    """Atomically publish a bundle to a new local directory without OS registration."""
    try:
        target = _windows_template_destination(destination_dir)
        bundle, artifacts = _windows_template_payload(workspace_rel, archive_rel, pre_market_local, post_market_local)
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        if _safe_path(parent) != parent:
            raise ValueError("ops_templates_invalid")
        staging = parent / f".ops-template-staging-{uuid4().hex}"
        staging.mkdir()
        published = False
        try:
            for filename, data in artifacts.items():
                with (staging / filename).open("xb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            if _windows_template_artifacts(staging) != artifacts:
                raise ValueError("ops_templates_invalid")
            try:
                _weekly_rename_noreplace(staging, target)
            except OSError:
                if _linked(target) or target.exists():
                    raise ValueError("ops_template_destination_exists") from None
                raise
            published = True
        finally:
            if not published and staging.parent == parent and _safe_path(staging) == staging:
                rmtree(staging)
        return bundle
    except (OSError, TypeError, RuntimeError, ValueError, AttributeError) as exc:
        reason = "ops_template_destination_exists" if exc.args == ("ops_template_destination_exists",) else "ops_templates_invalid"
        raise ValueError(reason) from None


def verify_windows_task_templates(template_dir):
    """Verify the exact bundle bytes by strict parsing and deterministic rendering."""
    try:
        artifacts = _windows_template_artifacts(_safe_path(template_dir))
        bundle = _strict_loads(artifacts[_WINDOWS_MANIFEST].decode("utf-8"))
        validate_windows_template_bundle(bundle)
        _, expected = _windows_template_payload(
            bundle["workspace_rel"], bundle["archive_rel"], bundle["pre_market_local"], bundle["post_market_local"]
        )
        if artifacts != expected:
            raise ValueError("ops_templates_invalid")
        return bundle
    except (OSError, TypeError, RuntimeError, ValueError) as exc:
        raise ValueError("ops_templates_invalid") from None
