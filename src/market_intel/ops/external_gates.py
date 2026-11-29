"""Offline readiness checks and sanitized evidence for external acceptance gates."""

from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3

from ..contracts import instant
from ..contracts.external_gates import (
    ACCEPTANCE_GAPS,
    DAILY_CAP_MICRO_UNITS,
    DAILY_TOKEN_CAP,
    derive_evidence_reason_codes,
    derive_market_blocking_reasons,
    derive_nlp_blocking_reasons,
    derive_preflight_reason_codes,
    validate_external_gate_evidence,
    validate_external_gate_preflight,
)
from ..contracts.ops_schedule import validate_calendar_date
from ..contracts.scheduled_sessions import compile_scheduled_sessions
from ..llm.binding import _identity, check_workspace_ledger
from ..llm.client import _strict_loads
from ..pipeline.market_sample_audit import audit_sse_index_sample, audit_szse_index_sample, compare_index_samples
from .backup import _linked
from .llm_backup import _readonly
from .provider_preflight import preflight_provider_evidence
from .provider_receipt import compare_provider_receipt
from .workspace_health import _sqlite_status, _workspace_root


_MARKET_AUDITS = {"SSE": audit_sse_index_sample, "SZSE": audit_szse_index_sample}
_SYMBOL_SUFFIX = {"SSE": "SH", "SZSE": "SZ"}
_INPUT_LIMIT = 256 * 1024
_BUDGET_OUTCOMES = ("pending", "failed", "succeeded")
_CALL_FIELDS = (
    "ledger_id", "call_id", "call_status", "provider", "model", "currency", "started_at", "finished_at",
    "input_tokens", "output_tokens", "reserved_cost_micro_units", "charged_cost_micro_units",
    "correlation_status", "response_id_sha256",
)
_OFFLINE_FLAGS = {"read_only": True, "network_called": False, "model_called": False}


def _timestamp(now_utc):
    now = datetime.now(timezone.utc) if now_utc is None else instant(now_utc, "external_gates.now_utc")
    return now.isoformat().replace("+00:00", "Z")


def _read_input(path, *, limit=_INPUT_LIMIT):
    try:
        raw_path = os.fspath(path)
        if type(raw_path) is not str or not raw_path.strip() or raw_path.startswith(("\\\\", "//")):
            raise ValueError
        path = Path(raw_path).absolute()
        if path.drive.startswith("\\\\") or any(_linked(p) for p in (*reversed(path.parents), path)):
            raise ValueError
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError
        return raw
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError("external_gate_input_file_invalid") from None


def _market_scope(exchange, calendar_file, sample_file, symbol, start_date, end_date, *, evidence=False):
    if all(value is None for value in (exchange, calendar_file, sample_file, symbol, start_date, end_date)):
        return None
    if type(exchange) is not str or exchange not in _MARKET_AUDITS:
        raise ValueError("external_gate_market_exchange_invalid")
    if (calendar_file is None and sample_file is None
            or evidence and (calendar_file is None or sample_file is None)
            or sample_file is not None and (symbol is None or start_date is None or end_date is None)):
        raise ValueError("external_gate_market_inputs_required")
    if symbol is not None and (
        type(symbol) is not str or re.fullmatch(r"[0-9]{6}\." + _SYMBOL_SUFFIX[exchange], symbol) is None
    ):
        raise ValueError("external_gate_market_symbol_invalid")
    validate_calendar_date(start_date, "external_gates.start_date", nullable=True)
    validate_calendar_date(end_date, "external_gates.end_date", nullable=True)
    if start_date and end_date and (start_date > end_date or start_date[:4] != end_date[:4]):
        raise ValueError("external_gate_market_dates_invalid")
    return {"symbol": symbol, "start_date": start_date, "end_date": end_date}


def _compile_calendar(raw, exchange, scope):
    source = _strict_loads(raw.decode("utf-8"))
    calendar = compile_scheduled_sessions(source)
    start, end = scope["start_date"], scope["end_date"]
    if calendar["exchange"] != exchange or any(day and int(day[:4]) != calendar["year"] for day in (start, end)):
        raise ValueError("external_gate_calendar_scope_invalid")
    if start and end and not any(start <= day <= end for day in calendar["scheduled_sessions"]):
        raise ValueError("external_gate_calendar_scope_invalid")
    return source, calendar


def _empty_budget():
    return {
        "currency": "CNY", "daily_cap_micro_units": DAILY_CAP_MICRO_UNITS, "daily_token_cap": DAILY_TOKEN_CAP,
        "consumed_micro_units": 0, "remaining_micro_units": DAILY_CAP_MICRO_UNITS,
        "consumed_tokens": 0, "remaining_tokens": DAILY_TOKEN_CAP,
        "day_pending_calls": 0, "day_failed_calls": 0, "day_succeeded_calls": 0,
    }


def _ledger_file_status(root):
    if _linked(root / "llm-binding.json"):
        return "symlink_forbidden"
    return _sqlite_status(root / "llm-state.db")


def _day_budget(path, day, ledger_id):
    budget = _empty_budget()
    with _readonly(path) as db:
        db.execute("BEGIN")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != 3 or _identity(db) != ledger_id:
                raise ValueError("external_gate_ledger_identity_invalid")
            bucket = db.execute("SELECT currency FROM days WHERE day=?", (day,)).fetchone()
            for row in db.execute(
                "SELECT status, reserved_cost, charged_cost, reserved_tokens, charged_tokens FROM calls WHERE day=?",
                (day,),
            ):
                status, reserved_cost, charged_cost, reserved_tokens, charged_tokens = row
                if (bucket is None or status not in _BUDGET_OUTCOMES
                        or any(type(n) is not int or n < 0 for n in row[1:])
                        or charged_cost > reserved_cost or charged_tokens > reserved_tokens):
                    raise ValueError("external_gate_ledger_budget_invalid")
                budget[f"day_{status}_calls"] += 1
                budget["consumed_micro_units"] += charged_cost if status == "succeeded" else reserved_cost
                budget["consumed_tokens"] += charged_tokens if status == "succeeded" else reserved_tokens
            if bucket is not None and bucket[0] != "CNY":
                raise ValueError("external_gate_ledger_currency_invalid")
        finally:
            db.rollback()
    budget["remaining_micro_units"] = max(0, DAILY_CAP_MICRO_UNITS - budget["consumed_micro_units"])
    budget["remaining_tokens"] = max(0, DAILY_TOKEN_CAP - budget["consumed_tokens"])
    return budget


def _observe_ledger(root, day):
    budget = _empty_budget()
    try:
        status = _ledger_file_status(root)
        if status in {"symlink_forbidden", "unsupported_journal_mode"}:
            return status, None, budget
        if status == "corrupt":
            return "binding_error", None, budget
        binding = root / "llm-binding.json"
        if binding.exists() and not binding.is_file():
            return "binding_error", None, budget
        checked = check_workspace_ledger(root)
        ledger_id = checked["ledger_id"]
        if checked["status"] == "bound":
            if _ledger_file_status(root) != "ok":
                return "binding_error", None, budget
            return "bound_ok", ledger_id, _day_budget(root / "llm-state.db", day, ledger_id)
        if checked["status"] in {"uninitialized", "unbound"}:
            return checked["status"], ledger_id, budget
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        pass
    return "binding_error", None, budget


def _nlp_preflight(root, day, evaluated, check_key_env):
    result = {
        "evaluated": evaluated, "ready_for_controlled_smoke": False, "provider": "deepseek", "model": "deepseek-flash",
        "isolated_backup_marker_present": False, "ledger_status": "not_evaluated", "ledger_id": None,
        "key_env_checked": False, "key_env_present": None, "key_format_valid": None, "budget": _empty_budget(),
        "blocking_reasons": [],
    }
    if not evaluated:
        return result
    marker = root / "ledger-backup-manifest.json"
    result["isolated_backup_marker_present"] = _linked(marker) or marker.exists()
    result["ledger_status"], result["ledger_id"], result["budget"] = _observe_ledger(root, day)
    if check_key_env:
        key = os.environ.get("DEEPSEEK_API_KEY")
        result["key_env_checked"] = True
        result["key_env_present"] = key is not None
        result["key_format_valid"] = (key is not None and 1 <= len(key) <= 4096
                                      and all("!" <= char <= "~" for char in key))
    result["blocking_reasons"] = derive_nlp_blocking_reasons(result)
    result["ready_for_controlled_smoke"] = not result["blocking_reasons"]
    return result


def _market_preflight(exchange, calendar_file, sample_file, scope):
    result = {
        "evaluated": scope is not None, "ready_for_sample_acceptance": False, "exchange": exchange,
        "symbol": None, "start_date": None, "end_date": None,
        "calendar_status": "not_evaluated", "calendar_snapshot_sha256": None,
        "sample_audit_status": "not_evaluated", "response_sha256": None,
        "blocking_reasons": [], "remaining_acceptance_gaps": [],
    }
    if scope is None:
        return result
    result.update(scope)
    result["remaining_acceptance_gaps"] = list(ACCEPTANCE_GAPS)
    source = None
    if calendar_file is not None:
        raw_calendar = _read_input(calendar_file)
        try:
            source, calendar = _compile_calendar(raw_calendar, exchange, scope)
            result.update(calendar_status="valid", calendar_snapshot_sha256=calendar["snapshot_sha256"])
        except (ValueError, RecursionError):
            result["calendar_status"] = "invalid"
    if sample_file is not None:
        raw_sample = _read_input(sample_file)
        result.update(sample_audit_status="invalid", response_sha256=sha256(raw_sample).hexdigest())
        if source is not None:
            try:
                audit = _MARKET_AUDITS[exchange](raw_sample, source, **scope)["audit"]
                result["sample_audit_status"] = audit["status"]
            except (ValueError, RecursionError):
                pass
    result["blocking_reasons"] = derive_market_blocking_reasons(result)
    result["ready_for_sample_acceptance"] = not result["blocking_reasons"] and result["sample_audit_status"] == "complete"
    return result


def preflight_external_gates(workspace, *, now_utc=None, evaluate_nlp01=True, check_key_env=False,
                             market_exchange=None, calendar_file=None, sample_file=None,
                             symbol=None, start_date=None, end_date=None):
    """Check local prerequisites for at least one external gate without performing it."""
    root = _workspace_root(workspace)
    stamp = _timestamp(now_utc)
    if type(evaluate_nlp01) is not bool or type(check_key_env) is not bool:
        raise ValueError("external_gate_evaluation_flag_invalid")
    scope = _market_scope(market_exchange, calendar_file, sample_file, symbol, start_date, end_date)
    if not evaluate_nlp01 and scope is None:
        raise ValueError("external_gate_evaluation_required")
    market = _market_preflight(market_exchange, calendar_file, sample_file, scope)
    nlp = _nlp_preflight(root, stamp[:10], evaluate_nlp01, check_key_env)
    report = {
        "schema_version": "external-gate-preflight/0.1", "evaluated_at": stamp, "budget_day_utc": stamp[:10],
        "workspace_sha256": sha256(str(root).encode("utf-8")).hexdigest(), **_OFFLINE_FLAGS,
        "overall_ready": ((not evaluate_nlp01 or nlp["ready_for_controlled_smoke"])
                          and (scope is None or market["ready_for_sample_acceptance"])),
        "nlp01_deepseek": nlp, "mkt01_market": market,
    }
    report["reason_codes"] = derive_preflight_reason_codes(report)
    validate_external_gate_preflight(report)
    return report


def _nlp_evidence(root, call_id, receipt_claim_file):
    raw_claim = _read_input(receipt_claim_file, limit=16 * 1024) if receipt_claim_file is not None else None
    if _ledger_file_status(root) != "ok":
        raise ValueError("external_gate_ledger_unavailable")
    # The provider preflight obtains its validated call summary from inspect_model_call.
    preflight = preflight_provider_evidence(root, call_id)
    call = preflight["call_summary"]
    comparison = None
    if raw_claim is not None:
        claim = _strict_loads(raw_claim.decode("utf-8"))
        if _ledger_file_status(root) != "ok":
            raise ValueError("external_gate_ledger_unavailable")
        receipt = compare_provider_receipt(root, call_id, claim)
        if receipt["call_summary"] != call:
            raise ValueError("external_gate_call_changed_during_assembly")
        comparison = {
            "claim_sha256": sha256(raw_claim).hexdigest(), "status": receipt["status"],
            "missing_local_fields": sorted(receipt["missing_local_fields"]),
            "mismatched_fields": sorted(receipt["mismatched_fields"]),
            "amount_comparison": receipt["amount_comparison"],
        }
    return {
        **{field: call[field] for field in _CALL_FIELDS}, "budget_day_utc": preflight["budget_day_utc"],
        "evidence_gaps": sorted(preflight["evidence_gaps"]), "receipt_comparison": comparison,
    }


def _market_evidence(exchange, calendar_file, sample_file, sample_after_file, scope):
    source, _ = _compile_calendar(_read_input(calendar_file), exchange, scope)
    before = _read_input(sample_file)
    result = _MARKET_AUDITS[exchange](before, source, explain_scope=True, **scope)
    audit = result["audit"]
    revision = None
    if sample_after_file is not None:
        after = _read_input(sample_after_file)
        comparison = compare_index_samples(before, after, source, exchange=exchange, **scope)
        dates = [item["session_date"] for item in comparison["changed_sessions"] or ()]
        revision = {
            "after_response_sha256": comparison["after_response_sha256"], "status": comparison["status"],
            "changed_sessions_count": len(dates), "changed_dates": dates,
        }
    return {
        "exchange": exchange, **scope, "calendar_id": result["calendar_id"],
        "calendar_snapshot_sha256": result["calendar_snapshot_sha256"], "response_sha256": result["response_sha256"],
        "coverage_status": audit["status"], "expected_sessions_count": audit["expected_count"],
        "observed_sessions_count": audit["bar_count"], "missing_sessions_count": len(audit["missing_sessions"]),
        "duplicate_sessions_count": len(audit["duplicate_sessions"]),
        "unexpected_sessions_count": len(audit["unexpected_sessions"]),
        "scope_diagnostics": result["scope_diagnostics"], "revision_comparison": revision,
    }


def assemble_external_gate_evidence(*, workspace=None, call_id=None, receipt_claim_file=None,
                                    market_exchange=None, calendar_file=None, sample_file=None,
                                    sample_after_file=None, symbol=None, start_date=None, end_date=None, now_utc=None):
    """Assemble an allowlisted summary from existing local evidence only."""
    stamp = _timestamp(now_utc)
    scope = _market_scope(market_exchange, calendar_file, sample_file, symbol, start_date, end_date, evidence=True)
    if (call_id is not None and workspace is None or receipt_claim_file is not None and call_id is None
            or sample_after_file is not None and scope is None or call_id is None and scope is None):
        raise ValueError("external_gate_evidence_inputs_required")
    root = _workspace_root(workspace) if workspace is not None else None
    nlp = _nlp_evidence(root, call_id, receipt_claim_file) if call_id is not None else None
    market = _market_evidence(market_exchange, calendar_file, sample_file, sample_after_file, scope) if scope else None
    report = {
        "schema_version": "external-gate-evidence/0.1", "assembled_at": stamp,
        "workspace_sha256": sha256(str(root).encode("utf-8")).hexdigest() if root is not None else None,
        **_OFFLINE_FLAGS, "invoice_verified": False, "settlement_allowed": False, "switch_allowed": False,
        "nlp01_evidence": nlp, "mkt01_evidence": market,
    }
    report["reason_codes"] = derive_evidence_reason_codes(report)
    validate_external_gate_evidence(report)
    return report


def render_external_gate_evidence_markdown(report):
    """Render the validated, sanitized evidence without reading input files."""
    validate_external_gate_evidence(report)
    lines = ["# 外部闸门离线取证摘要", "", f"- 组装时间 `{report['assembled_at']}`"]
    if report["workspace_sha256"] is not None:
        lines.append(f"- 工作区 SHA-256 `{report['workspace_sha256']}`")
    lines.append("- 账单认证、结算及生产切换仍待独立验收。")
    nlp = report["nlp01_evidence"]
    if nlp is not None:
        lines.extend(["", "## NLP-01 模型调用", "",
                      f"- 本地调用 `{nlp['call_id']}`，状态 `{nlp['call_status']}`",
                      f"- 模型 `{nlp['provider']}` / `{nlp['model']}`，UTC 预算日 `{nlp['budget_day_utc']}`",
                      f"- 账本 `{nlp['ledger_id']}`，币种 `{nlp['currency']}`",
                      f"- 响应 ID SHA-256 `{nlp['response_id_sha256'] or '—'}`",
                      "- 取证缺口 " + "、".join(f"`{gap}`" for gap in nlp["evidence_gaps"])])
        receipt = nlp["receipt_comparison"]
        if receipt is not None:
            lines.extend([f"- 手工账单声明 SHA-256 `{receipt['claim_sha256']}`",
                          f"- 比对状态 `{receipt['status']}`，金额口径 `{receipt['amount_comparison']}`",
                          "- 本地缺失字段 " + ("、".join(sorted(receipt["missing_local_fields"])) or "—"),
                          "- 不匹配字段 " + ("、".join(sorted(receipt["mismatched_fields"])) or "—")])
    market = report["mkt01_evidence"]
    if market is not None:
        lines.extend(["", "## MKT-01 行情样本", "",
                      f"- `{market['exchange']}` / `{market['symbol']}`，`{market['start_date']}` 至 `{market['end_date']}`",
                      f"- 覆盖 `{market['coverage_status']}`，计划 {market['expected_sessions_count']}，"
                      f"样本 {market['observed_sessions_count']}，缺失 {market['missing_sessions_count']}，"
                      f"重复 {market['duplicate_sessions_count']}，意外 {market['unexpected_sessions_count']}",
                      f"- 日历 SHA-256 `{market['calendar_snapshot_sha256']}`",
                      f"- 样本 SHA-256 `{market['response_sha256']}`"])
        revision = market["revision_comparison"]
        if revision is not None:
            lines.extend([f"- 二次取样 SHA-256 `{revision['after_response_sha256']}`",
                          f"- 比对状态 `{revision['status']}`，变更 {revision['changed_sessions_count']} 个交易日",
                          "- 变更日期 " + ("、".join(revision["changed_dates"]) or "—")])
    return "\n".join(lines) + "\n"
