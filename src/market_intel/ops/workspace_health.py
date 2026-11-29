"""Read-only, offline integrity audit for a local market intelligence workspace."""

from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3

from ..contracts import instant
from ..contracts.ops_schedule import validate_hhmm, validate_timezone_strict
from ..contracts.workspace_health import (
    OUTCOMES,
    SCHEMA_VERSION,
    derive_reason_codes,
    finding_sort_key,
    validate_workspace_health_report,
)
from ..llm.binding import check_workspace_ledger
from ..llm.client import _strict_loads
from ..report.conflicts import inspect_session_brief_conflicts
from ..report.session_brief import verify_session_brief
from ..report.verify import verify_report
from .backup import _hash_file, _linked
from .scheduler import (
    _extract_scheduled_dates,
    _load_run_journal,
    _local_slot_to_utc,
    inspect_run_lock,
    plan_missed_runs,
)


_REPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TABLE_COUNTS = {
    "raw_items_count": "raw_items",
    "event_versions_count": "event_versions",
    "evidence_count": "evidence",
    "receipts_count": "availability_receipts",
}
_READ_ERRORS = (OSError, ValueError, RecursionError)
_VERIFY_ERRORS = _READ_ERRORS + (sqlite3.Error, KeyError, TypeError, OverflowError)


def _workspace_root(workspace):
    try:
        raw = os.fspath(workspace)
        if not isinstance(raw, str) or not raw.strip() or raw.startswith(("\\\\", "//")):
            raise ValueError
        path = Path(raw).absolute()
        if path.drive.startswith("\\\\") or any(_linked(p) for p in (*reversed(path.parents), path)):
            raise ValueError
        if not path.is_dir():
            raise ValueError
        return path.resolve(strict=True)
    except (OSError, TypeError, ValueError, RuntimeError):
        raise ValueError("workspace_health_invalid_workspace") from None


def _validate_schedule(scheduled_dates, display_timezone, pre_market_local, post_market_local):
    tz = validate_timezone_strict(display_timezone, "workspace_health.display_timezone")
    pre = validate_hhmm(pre_market_local, "workspace_health.pre_market_local")
    post = validate_hhmm(post_market_local, "workspace_health.post_market_local")
    if pre >= post:
        raise ValueError("workspace_health_invalid_schedule")
    if scheduled_dates is not None:
        try:
            for _, day in _extract_scheduled_dates(scheduled_dates):
                _local_slot_to_utc(day, *pre, tz)
                _local_slot_to_utc(day, *post, tz)
        except (ValueError, OverflowError):
            raise ValueError("workspace_health_invalid_schedule") from None


def _sqlite_status(path):
    """Check every relevant path before a SQLite connection can be opened."""
    sidecars = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(_linked(item) for item in (path, *sidecars)):
        return "symlink_forbidden"
    if any(item.exists() for item in sidecars):
        return "unsupported_journal_mode"
    if not path.exists():
        return "missing"
    if not path.is_file():
        return "corrupt"
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00"):
        return "corrupt"
    if 2 in header[18:20]:
        return "unsupported_journal_mode"
    return "ok" if header[18:20] == b"\x01\x01" else "corrupt"


def _read_raw_refs(db):
    refs, mismatches = {}, 0
    for row_id, payload in db.execute("SELECT id, payload FROM raw_items"):
        try:
            raw = _strict_loads(payload)
            ref = raw["content_ref"]
            if not isinstance(ref, str):
                raise ValueError
            refs.setdefault(ref, None)
            checksum = raw["content_sha256"]
            if not isinstance(checksum, str) or not _SHA256.fullmatch(checksum):
                raise ValueError
            if ref != f"raw/{checksum}.txt":
                raise ValueError
            refs[ref] = checksum
            if (raw["raw_item_id"] != row_id
                    or sha256(raw["normalized_text"].encode("utf-8")).hexdigest() != checksum):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            mismatches += 1
    return refs, mismatches


def _audit_database(root, add):
    path = root / "market.db"
    db = None
    try:
        status = _sqlite_status(path)
        if status == "ok":
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 1 <= version <= 5:
                raise ValueError
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if not set(_TABLE_COUNTS.values()) <= tables:
                raise ValueError
            counts = {name: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                      for name, table in _TABLE_COUNTS.items()}
            refs, mismatches = _read_raw_refs(db)
            db.rollback()
            return db, {"status": "ok", "schema_version": version, "integrity_check_ok": True,
                        "foreign_key_check_ok": True, **counts}, refs, mismatches
    except _READ_ERRORS + (sqlite3.Error,):
        status = "corrupt"
        if db is not None:
            db.close()

    code = "workspace_symlink_detected" if status == "symlink_forbidden" else f"database_{status}"
    add("critical", "database", code)
    return None, {"status": status, "schema_version": None, "integrity_check_ok": False,
                  "foreign_key_check_ok": False, **dict.fromkeys(_TABLE_COUNTS, 0)}, {}, 0


def _audit_raw(root, db_available, refs, mismatches, add):
    directory = root / "raw"
    linked_names = set()
    root_linked = False
    root_unreadable = False
    try:
        root_linked = _linked(directory)
        if not root_linked and directory.is_dir():
            linked_names = {entry.name for entry in directory.iterdir() if _linked(entry)}
        elif not root_linked and directory.exists():
            root_unreadable = True
    except OSError:
        root_unreadable = True

    if root_linked or linked_names:
        add("critical", "raw_evidence", "workspace_symlink_detected")
    if not db_available:
        return {"status": "skipped_database_unavailable", "checked_files": 0,
                "missing_files": 0, "hash_mismatches": 0, "symlink_violations": 0}

    missing, symlinks = 0, 0
    if root_unreadable and not refs:
        mismatches += 1
    for checksum in sorted(value for value in refs.values() if value is not None):
        path = directory / f"{checksum}.txt"
        try:
            if root_linked or path.name in linked_names or _linked(path):
                symlinks += 1
            elif root_unreadable:
                mismatches += 1
            elif not path.is_file():
                missing += 1
            elif _hash_file(path)["sha256"] != checksum:
                mismatches += 1
        except OSError:
            mismatches += 1
    if symlinks:
        add("critical", "raw_evidence", "workspace_symlink_detected")
    if missing:
        add("critical", "raw_evidence", "raw_evidence_missing")
    if mismatches:
        add("critical", "raw_evidence", "raw_evidence_hash_mismatch")
    status = "corrupt" if (root_linked or linked_names or symlinks or missing or mismatches) else "ok"
    return {"status": status, "checked_files": len(refs), "missing_files": missing,
            "hash_mismatches": mismatches, "symlink_violations": symlinks}


def _reject_legacy_raw_links(db, root, manifest):
    # The legacy verifier checks symlinks but can resolve a junction before checking.
    # Inspect the actual evidence paths first when the raw tree is known to contain links.
    event_ids = manifest["input_manifest"]["event_version_ids"]
    if event_ids and _linked(root / "raw"):
        raise ValueError("report_symlink_not_allowed")
    for event_id in event_ids:
        row = db.execute("SELECT payload FROM event_versions WHERE id=?", (event_id,)).fetchone()
        raw_ids = _strict_loads(row[0])["input_raw_item_ids"]
        for raw_id in raw_ids:
            record = db.execute("SELECT payload FROM raw_items WHERE id=?", (raw_id,)).fetchone()
            checksum = _strict_loads(record[0])["content_sha256"]
            if isinstance(checksum, str) and _SHA256.fullmatch(checksum) and _linked(root / "raw" / f"{checksum}.txt"):
                raise ValueError("report_symlink_not_allowed")


def _audit_reports(root, db, raw_has_links, add):
    directory = root / "reports"
    legacy, briefs, invalid, staging, direct, prior = 0, 0, 0, 0, 0, 0
    failed = []
    linked = False
    entries = []
    try:
        if _linked(directory):
            linked, invalid = True, 1
            add("critical", "reports", "workspace_symlink_detected")
        elif directory.is_dir():
            entries = sorted(directory.iterdir())
        elif directory.exists():
            invalid = 1
    except OSError:
        invalid = 1

    for entry in entries:
        report_id = entry.name
        is_staging = report_id.startswith(".staging-")
        try:
            if _linked(entry):
                linked = True
                add("critical", "reports", "workspace_symlink_detected")
                invalid += not is_staging
                continue
            if is_staging:
                staging += entry.is_dir()
                continue
            if not _REPORT_ID.fullmatch(report_id) or not entry.is_dir():
                invalid += 1
                continue
        except OSError:
            invalid += not is_staging
            continue

        try:
            if any(_linked(child) for child in entry.iterdir()):
                raise ValueError("report_symlink_not_allowed")
            if db is None:
                continue
            manifest_path = entry / "manifest.json"
            if not manifest_path.is_file():
                raise ValueError
            manifest = _strict_loads(manifest_path.read_text(encoding="utf-8"))
            schema = manifest["schema_version"]
            if schema == "report-manifest/0.1":
                if raw_has_links:
                    _reject_legacy_raw_links(db, root, manifest)
                verify_report(db, root, report_id)
                legacy += 1
            elif schema == "session-brief-manifest/0.1":
                verify_session_brief(db, root, report_id)
                counts = inspect_session_brief_conflicts(db, root, report_id)["counts"]
                direct += counts["direct_contradictions"]
                prior += counts["prior_revision_contradictions"]
                briefs += 1
            else:
                raise ValueError
        except _VERIFY_ERRORS as exc:
            link_error = str(exc) == "report_symlink_not_allowed"
            if link_error:
                linked = True
                add("critical", "reports", "workspace_symlink_detected", report_id)
            if db is not None:
                failed.append(report_id)
                add("critical", "reports", "report_verification_failed", report_id)
            elif not link_error:
                invalid += 1

    if invalid:
        add("critical", "reports", "report_directory_invalid")
    if staging:
        add("warning", "reports", "orphaned_report_staging_dir")
    if direct:
        add("warning", "reports", "session_brief_contradictions_present")
    if failed or invalid or linked:
        status = "corrupt"
    else:
        status = "ok" if db is not None else "skipped_database_unavailable"
    return {"status": status, "total_reports": legacy + briefs + len(failed),
            "verified_legacy_reports": legacy, "verified_session_briefs": briefs,
            "failed_reports": len(failed), "failed_report_ids": sorted(failed),
            "invalid_entries_count": invalid, "orphaned_staging_dirs_count": staging,
            "session_brief_direct_contradictions": direct,
            "session_brief_prior_revision_contradictions": prior}


def _audit_ops(root, evaluated_at, add):
    ops = root / "ops"
    lock, journal = "unlocked", "empty"
    counts = dict.fromkeys(OUTCOMES, 0)
    stale, temp = 0, 0
    try:
        if _linked(ops):
            lock = journal = "symlink_forbidden"
        elif ops.exists() and not ops.is_dir():
            lock = journal = "corrupt"
        elif ops.is_dir():
            lock_path = ops / "run.lock"
            try:
                lock = ("symlink_forbidden" if _linked(lock_path)
                        else inspect_run_lock(root, now_utc=evaluated_at)["state"])
            except _READ_ERRORS:
                lock = "corrupt"

            try:
                if any(_linked(ops / name) for name in ("runs.jsonl", ".runs-journal.lock")):
                    journal = "symlink_forbidden"
                else:
                    records, _ = _load_run_journal(root)
                    for record in records:
                        counts[record["outcome"]] += 1
                    journal = "ok" if records else "empty"
            except _READ_ERRORS:
                journal = "corrupt"

            try:
                for item in ops.iterdir():
                    if _linked(item):
                        add("critical", "ops", "workspace_symlink_detected")
                    elif (item.name.startswith(".lock-staging-")
                          or item.name in {".stale-recovery.lock", ".runs-journal.lock"}):
                        temp += item.is_file()
                archive = ops / "stale-locks"
                if not _linked(archive) and archive.is_dir():
                    for item in archive.iterdir():
                        if _linked(item):
                            add("critical", "ops", "workspace_symlink_detected")
                        elif item.suffix == ".json" and item.is_file():
                            stale += 1
            except OSError:
                if lock != "symlink_forbidden":
                    lock = "corrupt"
    except OSError:
        lock = journal = "corrupt"

    if "symlink_forbidden" in (lock, journal):
        add("critical", "ops", "workspace_symlink_detected")
    if lock == "corrupt":
        add("critical", "ops", "ops_lock_corrupt")
    if lock == "expired":
        add("warning", "ops", "ops_lock_expired")
    if journal == "corrupt":
        add("critical", "ops", "ops_run_journal_corrupt")
    if temp:
        add("warning", "ops", "leftover_ops_temp_lock")
    return {"lock_state": lock, "journal_status": journal, "total_runs": sum(counts.values()),
            "counts_by_outcome": counts, "stale_locks_archived_count": stale,
            "leftover_temp_locks_count": temp}


def _audit_recovery(root, scheduled_dates, evaluated_at, schedule, ops, add):
    evaluated = scheduled_dates is not None
    result = {"evaluated": evaluated, "status": "not_evaluated", "scheduled_slots_checked": 0,
              "completed_slots": 0, "missed_slots": 0}
    if not evaluated:
        return result
    result["status"] = "skipped_journal_corrupt"
    if ops["journal_status"] in {"corrupt", "symlink_forbidden"}:
        return result
    try:
        plan = plan_missed_runs(root, scheduled_dates=scheduled_dates, now_utc=evaluated_at, **schedule)
    except _READ_ERRORS:
        # The planner reopens the journal; it may have changed since the first read.
        ops.update(journal_status="corrupt", total_runs=0, counts_by_outcome=dict.fromkeys(OUTCOMES, 0))
        add("critical", "ops", "ops_run_journal_corrupt")
        return result
    for key in ("scheduled_slots_checked", "completed_slots", "missed_slots"):
        result[key] = plan[key]
    result["status"] = "missed_runs_detected" if result["missed_slots"] else "ok"
    if result["missed_slots"]:
        add("warning", "recovery", "missed_scheduled_runs")
    return result


def _audit_ledger(root, add):
    ledger_id = None
    try:
        binding = root / "llm-binding.json"
        status = _sqlite_status(root / "llm-state.db")
        if _linked(binding) or status == "symlink_forbidden":
            status = "symlink_forbidden"
            add("critical", "llm_ledger", "workspace_symlink_detected")
        elif status == "unsupported_journal_mode":
            add("critical", "llm_ledger", "llm_ledger_unsupported_journal_mode")
        elif status == "missing" and not binding.exists():
            status = "not_configured"
        elif status == "ok" and (not binding.exists() or binding.is_file()):
            checked = check_workspace_ledger(root)
            status = {"bound": "bound_ok", "unbound": "unbound"}[checked["status"]]
            ledger_id = checked["ledger_id"]
            if status == "unbound":
                add("warning", "llm_ledger", "llm_ledger_unbound")
        else:
            status = "binding_error"
    except _READ_ERRORS + (KeyError, sqlite3.Error):
        status = "binding_error"
    if status == "binding_error":
        add("critical", "llm_ledger", "llm_ledger_binding_error")
    return {"status": status, "ledger_id": ledger_id}


def audit_workspace_health(workspace, *, now_utc=None, scheduled_dates=None,
                           display_timezone="Asia/Shanghai", pre_market_local="08:30",
                           post_market_local="16:30"):
    """Inspect independent workspace components without writing or opening the network."""
    root = _workspace_root(workspace)
    now = datetime.now(timezone.utc) if now_utc is None else instant(now_utc, "workspace_health.now_utc")
    evaluated_at = now.isoformat().replace("+00:00", "Z")
    schedule = {"display_timezone": display_timezone, "pre_market_local": pre_market_local,
                "post_market_local": post_market_local}
    _validate_schedule(scheduled_dates, **schedule)

    findings = set()

    def add(severity, component, code, target_id=None):
        findings.add((severity, component, code, target_id))

    db, database, refs, mismatches = _audit_database(root, add)
    try:
        raw_evidence = _audit_raw(root, db is not None, refs, mismatches, add)
        raw_has_links = ("critical", "raw_evidence", "workspace_symlink_detected", None) in findings
        reports = _audit_reports(root, db, raw_has_links, add)
    finally:
        if db is not None:
            db.close()
    ops = _audit_ops(root, evaluated_at, add)
    recovery = _audit_recovery(root, scheduled_dates, evaluated_at, schedule, ops, add)
    if any(ops["counts_by_outcome"][outcome] for outcome in ("failed_network", "failed_runtime")):
        add("warning", "ops", "ops_recent_failures_present")
    llm_ledger = _audit_ledger(root, add)

    ordered = sorted((dict(zip(("severity", "component", "code", "target_id"), finding))
                      for finding in findings), key=finding_sort_key)
    critical = sum(finding["severity"] == "critical" for finding in ordered)
    warnings = len(ordered) - critical
    status = "unhealthy" if critical else "degraded_warnings" if warnings else "healthy_offline_degraded"
    report = {
        "schema_version": SCHEMA_VERSION, "evaluated_at": evaluated_at,
        "workspace_sha256": sha256(str(root).encode("utf-8")).hexdigest(), "read_only": True,
        "overall_status": status, "database": database, "raw_evidence": raw_evidence,
        "reports": reports, "ops": ops, "recovery": recovery, "llm_ledger": llm_ledger,
        "findings": ordered, "counts": {"critical_findings": critical, "warning_findings": warnings},
        "reason_codes": derive_reason_codes(status, recovery, llm_ledger),
    }
    validate_workspace_health_report(report)
    return report


def render_workspace_health_markdown(report):
    """Format a validated report from its controlled values only."""
    validate_workspace_health_report(report)
    db, raw, published = report["database"], report["raw_evidence"], report["reports"]
    ops, recovery, ledger = report["ops"], report["recovery"], report["llm_ledger"]
    counts = report["counts"]
    lines = [
        "# 工作区离线健康体检", "",
        f"- 总体状态 `{report['overall_status']}`",
        f"- 评估时间 `{report['evaluated_at']}`",
        f"- 工作区 SHA-256 `{report['workspace_sha256']}`",
        f"- 严重问题 {counts['critical_findings']} 项，告警 {counts['warning_findings']} 项",
        "", "| 检查项 | 状态 | 摘要 |", "| --- | --- | --- |",
        f"| 数据库 | `{db['status']}` | {db['raw_items_count']} 条原始记录 |",
        f"| 原始证据 | `{raw['status']}` | {raw['checked_files']} 个引用，缺失 {raw['missing_files']}，"
        f"哈希异常 {raw['hash_mismatches']}，链接异常 {raw['symlink_violations']} |",
        f"| 已发布报告 | `{published['status']}` | {published['total_reports']} 份，"
        f"失败 {published['failed_reports']}，冲突 {published['session_brief_direct_contradictions']} |",
        f"| 运维 | `{ops['lock_state']}` / `{ops['journal_status']}` | {ops['total_runs']} 条运行记录 |",
        f"| 漏跑检查 | `{recovery['status']}` | {recovery['scheduled_slots_checked']} 个到期槽，"
        f"漏跑 {recovery['missed_slots']} |",
        f"| 模型账本 | `{ledger['status']}` | {ledger['ledger_id'] or '—'} |",
    ]
    if report["findings"]:
        lines.extend(["", "## 发现的问题", ""])
        for item in report["findings"]:
            target = f" · `{item['target_id']}`" if item["target_id"] is not None else ""
            lines.append(f"- `{item['severity']}` · `{item['component']}` · `{item['code']}`{target}")
    return "\n".join(lines) + "\n"
