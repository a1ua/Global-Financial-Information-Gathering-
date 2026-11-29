"""Pure validation of read-only workspace health reports."""

import re

from . import SHA256, choice, fail, instant, record


SCHEMA_VERSION = "ops-workspace-health/0.1"
OUTCOMES = ("degraded", "failed_network", "failed_runtime", "skipped_locked", "succeeded")
_STATUS_REASONS = {
    "healthy_offline_degraded": "all_offline_checks_passed",
    "degraded_warnings": "warnings_require_attention",
    "unhealthy": "critical_integrity_failures",
}
_COMPONENTS = {"database", "raw_evidence", "reports", "ops", "recovery", "llm_ledger"}
_TOP_FIELDS = _COMPONENTS | {
    "schema_version", "evaluated_at", "workspace_sha256", "read_only",
    "overall_status", "findings", "counts", "reason_codes",
}
_REPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TARGET_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_LEDGER_ID = re.compile(r"ledger_[0-9a-f]{32}")
_SEVERITY_RANK = {"critical": 0, "warning": 1}
_DB_COUNT_FIELDS = {"raw_items_count", "event_versions_count", "evidence_count", "receipts_count"}
_RAW_COUNT_FIELDS = {"checked_files", "missing_files", "hash_mismatches", "symlink_violations"}
_REPORT_COUNT_FIELDS = {
    "total_reports", "verified_legacy_reports", "verified_session_briefs", "failed_reports",
    "invalid_entries_count", "orphaned_staging_dirs_count",
    "session_brief_direct_contradictions", "session_brief_prior_revision_contradictions",
}
_OPS_COUNT_FIELDS = {"total_runs", "stale_locks_archived_count", "leftover_temp_locks_count"}
_RECOVERY_COUNT_FIELDS = {"scheduled_slots_checked", "completed_slots", "missed_slots"}
_AUDIT_STATUSES = {"ok", "skipped_database_unavailable", "corrupt"}
_DATABASE_FINDINGS = {
    "missing": "database_missing",
    "unsupported_journal_mode": "database_unsupported_journal_mode",
    "corrupt": "database_corrupt",
}
_LEDGER_FINDINGS = {
    "unbound": "llm_ledger_unbound",
    "unsupported_journal_mode": "llm_ledger_unsupported_journal_mode",
    "binding_error": "llm_ledger_binding_error",
}
_FINDING_RULES = {
    "workspace_symlink_detected": ("critical", None),
    "database_missing": ("critical", "database"),
    "database_unsupported_journal_mode": ("critical", "database"),
    "database_corrupt": ("critical", "database"),
    "raw_evidence_missing": ("critical", "raw_evidence"),
    "raw_evidence_hash_mismatch": ("critical", "raw_evidence"),
    "report_verification_failed": ("critical", "reports"),
    "report_directory_invalid": ("critical", "reports"),
    "orphaned_report_staging_dir": ("warning", "reports"),
    "session_brief_contradictions_present": ("warning", "reports"),
    "ops_lock_corrupt": ("critical", "ops"),
    "ops_lock_expired": ("warning", "ops"),
    "ops_run_journal_corrupt": ("critical", "ops"),
    "ops_recent_failures_present": ("warning", "ops"),
    "leftover_ops_temp_lock": ("warning", "ops"),
    "missed_scheduled_runs": ("warning", "recovery"),
    "llm_ledger_unbound": ("warning", "llm_ledger"),
    "llm_ledger_unsupported_journal_mode": ("critical", "llm_ledger"),
    "llm_ledger_binding_error": ("critical", "llm_ledger"),
}


def derive_reason_codes(overall_status, recovery, llm_ledger):
    """Produce the contract reason codes in a deterministic order."""
    codes = ["read_only_audit", "offline_audit_only", _STATUS_REASONS[overall_status]]
    if recovery["evaluated"]:
        codes.append("recovery_window_checked")
    if llm_ledger["status"] == "bound_ok":
        codes.append("llm_ledger_bound_offline")
    return codes


def finding_sort_key(finding):
    return (
        _SEVERITY_RANK[finding["severity"]], finding["component"],
        finding["code"], finding["target_id"] or "",
    )


def _count_record(value, counts, path, *, other=()):
    record(value, counts | set(other), path)
    for field in counts:
        count = value[field]
        if type(count) is not int or count < 0:
            fail(f"{path}.{field}", "nonnegative_integer_required")


def _match(value, pattern, path, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or not pattern.fullmatch(value):
        fail(path, "invalid_format")


def _validate_database(database):
    checks = ("integrity_check_ok", "foreign_key_check_ok")
    _count_record(database, _DB_COUNT_FIELDS, "database", other=("status", "schema_version", *checks))
    choice(database["status"], _DATABASE_FINDINGS.keys() | {"ok", "symlink_forbidden"}, "database.status")
    healthy = database["status"] == "ok"
    version = database["schema_version"]
    if healthy:
        if type(version) is not int or not 1 <= version <= 5:
            fail("database.schema_version", "invalid_schema_version")
    elif version is not None or any(database[field] for field in _DB_COUNT_FIELDS):
        fail("database", "unavailable_database_mismatch")
    if any(database[field] is not healthy for field in checks):
        fail("database", "database_flag_mismatch")


def _validate_raw_evidence(raw, database):
    _count_record(raw, _RAW_COUNT_FIELDS, "raw_evidence", other=("status",))
    status = raw["status"]
    choice(status, _AUDIT_STATUSES, "raw_evidence.status")
    if status == "ok":
        if database["status"] != "ok":
            fail("raw_evidence", "unavailable_database_mismatch")
        if any(raw[field] for field in _RAW_COUNT_FIELDS - {"checked_files"}):
            fail("raw_evidence", "raw_status_mismatch")
    if status == "skipped_database_unavailable" and (
        database["status"] == "ok" or any(raw[field] for field in _RAW_COUNT_FIELDS)
    ):
        fail("raw_evidence", "unavailable_database_mismatch")
    if raw["checked_files"] > database["raw_items_count"]:
        fail("raw_evidence.checked_files", "raw_count_mismatch")


def _validate_reports(reports, database):
    path = "reports"
    _count_record(reports, _REPORT_COUNT_FIELDS, path, other=("status", "failed_report_ids"))
    status = reports["status"]
    choice(status, _AUDIT_STATUSES, "reports.status")
    verified = reports["verified_legacy_reports"] + reports["verified_session_briefs"]
    if reports["total_reports"] != verified + reports["failed_reports"]:
        fail(path, "report_total_mismatch")
    ids = reports["failed_report_ids"]
    if type(ids) is not list or len(ids) != reports["failed_reports"]:
        fail("reports.failed_report_ids", "report_count_mismatch")
    for report_id in ids:
        _match(report_id, _REPORT_ID, "reports.failed_report_ids")
    if any(left >= right for left, right in zip(ids, ids[1:])):
        fail("reports.failed_report_ids", "invalid_order_or_duplicate")
    if status == "ok" and (reports["failed_reports"] or reports["invalid_entries_count"]):
        fail(path, "report_status_mismatch")
    database_ok = database["status"] == "ok"
    if (status == "skipped_database_unavailable" and database_ok
            or not database_ok and (status == "ok" or verified)):
        fail(path, "unavailable_database_mismatch")
    direct = reports["session_brief_direct_contradictions"]
    prior = reports["session_brief_prior_revision_contradictions"]
    if prior > direct or (direct and not reports["verified_session_briefs"]):
        fail(path, "contradiction_total_mismatch")


def _validate_ops(ops):
    _count_record(ops, _OPS_COUNT_FIELDS, "ops", other=("lock_state", "journal_status", "counts_by_outcome"))
    choice(ops["lock_state"], {"unlocked", "active", "expired", "corrupt", "symlink_forbidden"}, "ops.lock_state")
    choice(ops["journal_status"], {"ok", "empty", "corrupt", "symlink_forbidden"}, "ops.journal_status")
    outcomes = ops["counts_by_outcome"]
    _count_record(outcomes, set(OUTCOMES), "ops.counts_by_outcome")
    if sum(outcomes.values()) != ops["total_runs"] or (ops["journal_status"] != "ok" and ops["total_runs"]):
        fail("ops", "run_total_mismatch")


def _validate_recovery(recovery, ops):
    _count_record(recovery, _RECOVERY_COUNT_FIELDS, "recovery", other=("evaluated", "status"))
    status = recovery["status"]
    skipped = {"not_evaluated", "skipped_journal_corrupt"}
    choice(status, skipped | {"ok", "missed_runs_detected"}, "recovery.status")
    if recovery["evaluated"] is not (status != "not_evaluated"):
        fail("recovery.evaluated", "recovery_flag_mismatch")
    journal_unavailable = ops["journal_status"] in {"corrupt", "symlink_forbidden"}
    if recovery["evaluated"] and (status == "skipped_journal_corrupt") != journal_unavailable:
        fail("recovery.status", "journal_status_mismatch")
    checked = recovery["scheduled_slots_checked"]
    missed = recovery["missed_slots"]
    if checked != recovery["completed_slots"] + missed or (status in skipped and checked):
        fail("recovery", "slot_total_mismatch")
    if (status == "missed_runs_detected") != (missed > 0):
        fail("recovery", "missed_slots_mismatch")


def _validate_ledger(ledger):
    record(ledger, {"status", "ledger_id"}, "llm_ledger")
    identifiable = {"bound_ok", "unbound"}
    choice(ledger["status"], _LEDGER_FINDINGS.keys() | identifiable | {"not_configured", "symlink_forbidden"},
           "llm_ledger.status")
    _match(ledger["ledger_id"], _LEDGER_ID, "llm_ledger.ledger_id", nullable=ledger["status"] != "bound_ok")
    if ledger["status"] not in identifiable and ledger["ledger_id"] is not None:
        fail("llm_ledger.ledger_id", "ledger_status_mismatch")


def _validate_findings(payload):
    findings = payload["findings"]
    if type(findings) is not list:
        fail("findings", "array_required")
    previous = None
    present = {}
    linked = set()
    critical = warning = 0
    for finding in findings:
        record(finding, {"severity", "component", "code", "target_id"}, "findings")
        code, component, severity = finding["code"], finding["component"], finding["severity"]
        target = finding["target_id"]
        choice(code, _FINDING_RULES, "findings.code")
        choice(component, _COMPONENTS, "findings.component")
        choice(severity, _SEVERITY_RANK, "findings.severity")
        expected_severity, expected_component = _FINDING_RULES[code]
        if severity != expected_severity or expected_component not in (None, component):
            fail("findings", "finding_rule_mismatch")
        _match(target, _TARGET_ID, "findings.target_id", nullable=True)
        key = finding_sort_key(finding)
        if previous is not None and previous >= key:
            fail("findings", "invalid_order_or_duplicate")
        previous = key
        if code == "workspace_symlink_detected":
            if component == "recovery":
                fail("findings.component", "finding_rule_mismatch")
            linked.add(component)
        else:
            present.setdefault(code, set()).add(target)
        critical += severity == "critical"
        warning += severity == "warning"
    _validate_finding_triggers(payload, present, linked)
    return critical, warning


def _validate_finding_triggers(payload, present, linked):
    database, raw, reports, ops, recovery, ledger = (payload[component] for component in (
        "database", "raw_evidence", "reports", "ops", "recovery", "llm_ledger",
    ))
    required = {
        _DATABASE_FINDINGS.get(database["status"]),
        _LEDGER_FINDINGS.get(ledger["status"]),
    }
    outcomes = ops["counts_by_outcome"]
    required.update(code for applies, code in (
        (raw["missing_files"], "raw_evidence_missing"),
        (raw["hash_mismatches"], "raw_evidence_hash_mismatch"),
        (reports["failed_reports"], "report_verification_failed"),
        (reports["invalid_entries_count"], "report_directory_invalid"),
        (reports["orphaned_staging_dirs_count"], "orphaned_report_staging_dir"),
        (reports["session_brief_direct_contradictions"], "session_brief_contradictions_present"),
        (ops["lock_state"] == "expired", "ops_lock_expired"),
        (ops["lock_state"] == "corrupt", "ops_lock_corrupt"),
        (ops["journal_status"] == "corrupt", "ops_run_journal_corrupt"),
        (outcomes["failed_network"] or outcomes["failed_runtime"], "ops_recent_failures_present"),
        (ops["leftover_temp_locks_count"], "leftover_ops_temp_lock"),
        (recovery["missed_slots"], "missed_scheduled_runs"),
    ) if applies)
    required.discard(None)
    if present.keys() != required:
        fail("findings", "finding_triggers_mismatch")
    if present.get("report_verification_failed", set()) != set(reports["failed_report_ids"]):
        fail("findings.target_id", "failed_report_ids_mismatch")
    if "report_directory_invalid" in present and present["report_directory_invalid"] != {None}:
        fail("findings.target_id", "invalid_report_entry_requires_null")
    for component, status in (("database", database["status"]), ("llm_ledger", ledger["status"])):
        if (component in linked) != (status == "symlink_forbidden"):
            fail("findings", "symlink_status_mismatch")
    if ((raw["symlink_violations"] and "raw_evidence" not in linked)
            or ("symlink_forbidden" in (ops["lock_state"], ops["journal_status"]) and "ops" not in linked)):
        fail("findings", "symlink_finding_required")
    if ("raw_evidence" in linked and raw["status"] == "ok"
            or "reports" in linked and reports["status"] != "corrupt"):
        fail("findings", "symlink_status_mismatch")

    if raw["status"] == "corrupt" and not (
        raw["missing_files"] or raw["hash_mismatches"] or raw["symlink_violations"] or "raw_evidence" in linked
    ):
        fail("raw_evidence", "corruption_evidence_required")
    if reports["status"] == "corrupt" and not (
        reports["failed_reports"] or reports["invalid_entries_count"] or "reports" in linked
    ):
        fail("reports", "corruption_evidence_required")


def validate_workspace_health_report(payload):
    """Validate the exact report without reading external state or changing the input."""
    record(payload, _TOP_FIELDS, "workspace_health")
    choice(payload["schema_version"], {SCHEMA_VERSION}, "schema_version")
    instant(payload["evaluated_at"], "evaluated_at")
    _match(payload["workspace_sha256"], SHA256, "workspace_sha256")
    if payload["read_only"] is not True:
        fail("read_only", "true_required")
    choice(payload["overall_status"], _STATUS_REASONS, "overall_status")

    database = payload["database"]
    _validate_database(database)
    _validate_raw_evidence(payload["raw_evidence"], database)
    _validate_reports(payload["reports"], database)
    _validate_ops(payload["ops"])
    _validate_recovery(payload["recovery"], payload["ops"])
    _validate_ledger(payload["llm_ledger"])

    critical, warning = _validate_findings(payload)
    counts = payload["counts"]
    _count_record(counts, {"critical_findings", "warning_findings"}, "counts")
    if (counts["critical_findings"], counts["warning_findings"]) != (critical, warning):
        fail("counts", "finding_total_mismatch")
    status = "unhealthy" if critical else "degraded_warnings" if warning else "healthy_offline_degraded"
    if payload["overall_status"] != status:
        fail("overall_status", "finding_status_mismatch")
    expected = set(derive_reason_codes(status, payload["recovery"], payload["llm_ledger"]))
    reasons = payload["reason_codes"]
    if type(reasons) is not list:
        fail("reason_codes", "array_required")
    for reason in reasons:
        choice(reason, expected, "reason_codes")
    if set(reasons) != expected or len(reasons) != len(expected):
        fail("reason_codes", "derived_reasons_mismatch")
