"""Read-only operations reports over the offline scheduler's lock and run journal."""

from collections import Counter
from hashlib import sha256
from html import escape
import re

from ..contracts import SHA256, choice, fail, instant, record
from ..contracts.candidate_snapshot import payload_sha256
from ..contracts.ops_schedule import (
    JOB_NAMES,
    OUTCOMES,
    RECOVERY_ACTION_FIELDS,
    RECOVERY_PLAN_FIELDS,
    SCHEMA_RECOVERY_PLAN,
    SESSION_JOBS,
    validate_calendar_date,
    validate_hhmm,
    validate_ops_recovery_plan,
    validate_timezone_strict,
)
from ..pipeline.process.evidence import _safe_path
from ..report.templates import _redact
from .scheduler import plan_missed_runs, read_ops_status

__all__ = [
    "SCHEMA_OPS_STATUS_REPORT",
    "OVERALL_STATUSES",
    "LOCK_STATES",
    "ATTENTION_CODES",
    "validate_ops_status_report",
    "build_ops_status_report",
    "render_ops_status_markdown",
]

SCHEMA_OPS_STATUS_REPORT = "ops-status-report/0.1"
OVERALL_STATUSES = frozenset({"ok", "attention_required", "blocked_or_corrupt"})
LOCK_STATES = frozenset({"unlocked", "active", "expired", "corrupt"})
ATTENTION_CODES = frozenset({
    "lock_corrupt",
    "lock_expired",
    "missed_runs_present",
    "network_failures_present",
    "runtime_failures_present",
    "lock_conflicts_present",
    "no_runs_recorded",
})

_REPORT_FIELDS = {
    "schema_version", "evaluated_at", "workspace_sha256", "read_only", "network_called",
    "model_called", "overall_status", "lock_state", "total_runs", "counts_by_outcome",
    "stale_locks_archived_count", "missed_slots_count", "recent_failure_runs_count",
    "lock_conflict_runs_count", "last_run_by_job", "recovery_plan", "attention_codes", "status_sha256",
}
_LAST_RUN_FIELDS = {"run_id", "market_session_date", "outcome", "finished_at", "report_id"}
_COUNT_FIELDS = (
    "total_runs", "stale_locks_archived_count", "missed_slots_count",
    "recent_failure_runs_count", "lock_conflict_runs_count",
)
_OPS_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def _object_keys(value, field):
    if type(value) is not dict or any(type(key) is not str for key in value):
        fail(field, "object_with_plain_string_keys_required")


def _strict_record(value, fields, field):
    _object_keys(value, field)
    record(value, fields, field)


def _count(value, field):
    if type(value) is not int or value < 0:
        fail(field, "nonnegative_integer_required")


def _ops_id(value, field, *, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not str or _OPS_ID.fullmatch(value) is None:
        fail(field, "invalid_ops_id")


def _utc(value, field):
    if type(value) is not str or not value.isascii():
        fail(field, "utc_z_timestamp_required")
    instant(value, field)


def _attention(report):
    outcome_counts = report["counts_by_outcome"]
    facts = {
        "lock_corrupt": report["lock_state"] == "corrupt",
        "lock_expired": report["lock_state"] == "expired",
        "missed_runs_present": report["missed_slots_count"] > 0,
        "network_failures_present": outcome_counts["failed_network"] > 0,
        "runtime_failures_present": outcome_counts["failed_runtime"] > 0,
        "lock_conflicts_present": report["lock_conflict_runs_count"] > 0,
        "no_runs_recorded": report["total_runs"] == 0,
    }
    return sorted(code for code, present in facts.items() if present)


def _overall(attention_codes):
    if "lock_corrupt" in attention_codes:
        return "blocked_or_corrupt"
    return "attention_required" if attention_codes else "ok"


def _validate_last_runs(last_runs, counts, total):
    _object_keys(last_runs, "ops_status_report.last_run_by_job")
    if bool(last_runs) != (total > 0):
        fail("ops_status_report.last_run_by_job", "total_runs_mismatch")
    last_outcomes = Counter()
    run_ids = set()
    for job, run in last_runs.items():
        field = "ops_status_report.last_run_by_job"
        choice(job, JOB_NAMES, field)
        _strict_record(run, _LAST_RUN_FIELDS, field)
        _ops_id(run["run_id"], field + ".run_id")
        _ops_id(run["report_id"], field + ".report_id", nullable=True)
        validate_calendar_date(run["market_session_date"], field + ".market_session_date",
                               nullable=job not in SESSION_JOBS)
        _utc(run["finished_at"], field + ".finished_at")
        outcome = run["outcome"]
        choice(outcome, OUTCOMES, field + ".outcome")
        if run["run_id"] in run_ids or (
            outcome in {"skipped_locked", "failed_network", "failed_runtime"} and run["report_id"] is not None
        ):
            fail(field, "invalid_last_run")
        run_ids.add(run["run_id"])
        last_outcomes[outcome] += 1
    if any(number > counts[outcome] for outcome, number in last_outcomes.items()):
        fail("ops_status_report.last_run_by_job", "outcome_count_mismatch")


def _validate_recovery(plan, evaluated_at):
    field = "ops_status_report.recovery_plan"
    _strict_record(plan, RECOVERY_PLAN_FIELDS, field)
    choice(plan["schema_version"], {SCHEMA_RECOVERY_PLAN}, field + ".schema_version")
    _utc(plan["evaluated_at"], field + ".evaluated_at")
    if plan["evaluated_at"] != evaluated_at:
        fail(field, "evaluated_at_mismatch")
    actions = plan["pending_recovery_actions"]
    if type(actions) is not list:
        fail(field + ".pending_recovery_actions", "list_required")
    for action in actions:
        _strict_record(action, RECOVERY_ACTION_FIELDS, field + ".action")
        _utc(action["scheduled_for"], field + ".action.scheduled_for")
    validate_ops_recovery_plan(plan)


def validate_ops_status_report(report):
    """Validate the exact report schema and its derived values without mutation."""
    _strict_record(report, _REPORT_FIELDS, "ops_status_report")
    choice(report["schema_version"], {SCHEMA_OPS_STATUS_REPORT}, "ops_status_report.schema_version")
    _utc(report["evaluated_at"], "ops_status_report.evaluated_at")
    for key in ("workspace_sha256", "status_sha256"):
        if type(report[key]) is not str or SHA256.fullmatch(report[key]) is None:
            fail("ops_status_report." + key, "sha256_required")
    for key, expected in (("read_only", True), ("network_called", False), ("model_called", False)):
        if report[key] is not expected:
            fail("ops_status_report." + key, "offline_readonly_guard")
    choice(report["lock_state"], LOCK_STATES, "ops_status_report.lock_state")
    choice(report["overall_status"], OVERALL_STATUSES, "ops_status_report.overall_status")
    for field in _COUNT_FIELDS:
        _count(report[field], "ops_status_report." + field)

    counts = report["counts_by_outcome"]
    _strict_record(counts, OUTCOMES, "ops_status_report.counts_by_outcome")
    for outcome in OUTCOMES:
        _count(counts[outcome], "ops_status_report.counts_by_outcome")
    if sum(counts.values()) != report["total_runs"]:
        fail("ops_status_report.total_runs", "outcome_count_mismatch")
    if report["recent_failure_runs_count"] != counts["failed_network"] + counts["failed_runtime"]:
        fail("ops_status_report.recent_failure_runs_count", "failure_count_mismatch")
    if report["lock_conflict_runs_count"] != counts["skipped_locked"]:
        fail("ops_status_report.lock_conflict_runs_count", "lock_conflict_count_mismatch")
    _validate_last_runs(report["last_run_by_job"], counts, report["total_runs"])

    plan = report["recovery_plan"]
    if plan is not None:
        _validate_recovery(plan, report["evaluated_at"])
    if report["missed_slots_count"] != (0 if plan is None else plan["missed_slots"]):
        fail("ops_status_report.missed_slots_count", "recovery_count_mismatch")

    attention = report["attention_codes"]
    if type(attention) is not list:
        fail("ops_status_report.attention_codes", "list_required")
    for code in attention:
        choice(code, ATTENTION_CODES, "ops_status_report.attention_codes")
    if attention != _attention(report):
        fail("ops_status_report.attention_codes", "attention_derivation_mismatch")
    if report["overall_status"] != _overall(attention):
        fail("ops_status_report.overall_status", "status_derivation_mismatch")
    if report["status_sha256"] != payload_sha256({k: v for k, v in report.items() if k != "status_sha256"}):
        fail("ops_status_report.status_sha256", "digest_mismatch")


def build_ops_status_report(
    workspace,
    *,
    now_utc=None,
    scheduled_dates=None,
    display_timezone="Asia/Shanghai",
    pre_market_local="08:30",
    post_market_local="16:30",
):
    """Read scheduler state and optionally evaluate missing slots at one cutoff."""
    try:
        root = _safe_path(workspace)
        if root.exists() and not root.is_dir():
            raise ValueError
        if now_utc is not None:
            _utc(now_utc, "ops_status_report.evaluated_at")
        validate_timezone_strict(display_timezone, "ops_status_report.display_timezone")
        pre = validate_hhmm(pre_market_local, "ops_status_report.pre_market_local")
        post = validate_hhmm(post_market_local, "ops_status_report.post_market_local")
        if pre >= post:
            raise ValueError

        status = read_ops_status(root, now_utc=now_utc)
        evaluated_at = status["evaluated_at"]
        plan = None
        if scheduled_dates is not None:
            if type(scheduled_dates) is dict:
                _object_keys(scheduled_dates, "ops_status_report.scheduled_dates")
                choice(scheduled_dates.get("schema_version"), {"scheduled-session-snapshot/0.1"},
                       "ops_status_report.scheduled_dates.schema_version")
            plan = plan_missed_runs(
                root, scheduled_dates=scheduled_dates, now_utc=evaluated_at, display_timezone=display_timezone,
                pre_market_local=pre_market_local, post_market_local=post_market_local,
            )
        counts = status["counts_by_outcome"]
        report = {
            "schema_version": SCHEMA_OPS_STATUS_REPORT,
            "evaluated_at": evaluated_at,
            "workspace_sha256": sha256(str(root).encode("utf-8")).hexdigest(),
            "read_only": True,
            "network_called": False,
            "model_called": False,
            "lock_state": status["lock"]["state"],
            "total_runs": status["total_runs"],
            "counts_by_outcome": counts,
            "stale_locks_archived_count": status["stale_locks_archived_count"],
            "missed_slots_count": 0 if plan is None else plan["missed_slots"],
            "recent_failure_runs_count": counts["failed_network"] + counts["failed_runtime"],
            "lock_conflict_runs_count": counts["skipped_locked"],
            "last_run_by_job": status["last_run_by_job"],
            "recovery_plan": plan,
        }
        report["attention_codes"] = _attention(report)
        report["overall_status"] = _overall(report["attention_codes"])
        report["status_sha256"] = payload_sha256(report)
        validate_ops_status_report(report)
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
        raise ValueError("ops_status_invalid") from None
    return report


def _markdown_code(value):
    if value is None:
        return "—"
    text = _redact(_CONTROL_CHARACTERS.sub(" ", value))
    if not text.strip():
        return "—"
    # Render one inline code span. Encoded structural characters cannot create
    # a new link, table cell, raw HTML element or code-span boundary.
    safe = escape(text, quote=True).replace("`", "&#96;").replace("|", "&#124;")
    return f"`{safe}`"


def render_ops_status_markdown(report):
    """Render a validated status report as escaped, deterministic LF Markdown."""
    validate_ops_status_report(report)
    counts = report["counts_by_outcome"]
    lines = [
        "# 运维状态报告",
        "",
        "本报告为离线只读检查，补跑建议需人工复核和执行。",
        "",
        f"- 评估时间 {_markdown_code(report['evaluated_at'])}",
        f"- 工作区 SHA-256 {_markdown_code(report['workspace_sha256'])}",
        f"- 总体状态 {_markdown_code(report['overall_status'])}",
        f"- 锁状态 {_markdown_code(report['lock_state'])}",
        f"- 已归档过期锁 {report['stale_locks_archived_count']} 个",
        f"- 台账共 {report['total_runs']} 条，失败 {report['recent_failure_runs_count']} 条，"
        f"锁冲突 {report['lock_conflict_runs_count']} 条",
        "",
        "| 运行结果 | 记录数 |",
        "| --- | ---: |",
    ]
    lines.extend(f"| {_markdown_code(outcome)} | {counts[outcome]} |" for outcome in sorted(OUTCOMES))
    lines.extend(("", "## 需关注事项", ""))
    if report["attention_codes"]:
        lines.extend(f"- {_markdown_code(code)}" for code in report["attention_codes"])
    else:
        lines.append("当前无需关注事项。")

    lines.extend(("", "## 各作业最近记录", ""))
    last_runs = report["last_run_by_job"]
    if last_runs:
        lines.extend(("| 作业 | 运行 ID | 交易日期 | 结果 | 完成时间 | 报告 ID |",
                      "| --- | --- | --- | --- | --- | --- |"))
        for job, run in sorted(last_runs.items()):
            values = (job, run["run_id"], run["market_session_date"], run["outcome"], run["finished_at"],
                      run["report_id"])
            lines.append("| " + " | ".join(map(_markdown_code, values)) + " |")
    else:
        lines.append("暂无运行记录。")

    lines.extend(("", "## 漏跑与补跑建议", ""))
    plan = report["recovery_plan"]
    if plan is None:
        lines.append("未提供交易日历，漏跑情况未评估。")
    else:
        lines.append(f"已检查 {plan['scheduled_slots_checked']} 个到期槽位，"
                     f"完成 {plan['completed_slots']} 个，漏跑 {plan['missed_slots']} 个。")
        for action in plan["pending_recovery_actions"]:
            lines.extend((
                "",
                f"- {_markdown_code(action['market_session_date'])} {_markdown_code(action['job_name'])}，"
                f"计划时间 {_markdown_code(action['scheduled_for'])}，"
                f"原因 {_markdown_code(action['miss_reason'])}，"
                f"上次失败运行 {_markdown_code(action['last_failed_run_id'])}",
                f"  - 建议补跑命令 {_markdown_code(action['recommended_command'])}",
            ))
    return "\n".join(lines) + "\n"

