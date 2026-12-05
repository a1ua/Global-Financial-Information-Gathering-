import argparse
import getopt
from hashlib import sha256
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

from .contracts.candidate_snapshot import canonical_json
from .contracts.weekly_review import summarize_synthetic_week
from .contracts.synthetic_extraction import evaluate_synthetic_extraction
from .capture import SOURCES, collect_all, collect_source, now
from .offline import connect, ingest_fixture, render, replay_report
from .pipeline.capture_state import checkpoint
from .ops.backup import create_backup, restore_backup, verify_backup
from .report.verify import verify_report
from .report.conflicts import inspect_session_brief_conflicts, render_session_brief_conflicts_markdown
from .report.render import publish_dual_report, verify_published_dual_report
from .report.session_brief import _safe_file, render_session_brief, replay_session_brief, verify_session_brief
from .report.selection import (
    render_report_selection_markdown,
    select_report_inputs_from_extraction,
    select_report_inputs_from_store,
)
from .report.validation import validate_report_draft_for_publication
from .report.weekly_review import render_synthetic_week_markdown
from .llm import ModelClient, ModelError, Policy
from .llm.deepseek import DeepSeekTransport
from .llm.correlation import response_id_sha256
from .llm.binding import check_workspace_ledger, ensure_workspace_ledger
from .ops.llm_backup import create_ledger_backup, restore_ledger_backup, verify_ledger_backup
from .ops.reconciliation import preview_reconciliation, prepare_audit_observation
from .ops.audit_journal import append_observation, verify_audit_journal
from .ops.recovery_preflight import preflight_ledger_recovery
from .pipeline.candidates import select_candidates
from .pipeline.process.cluster import (
    adjudicate_synthetic_event_clusters,
    evaluate_synthetic_event_clusters,
    plan_synthetic_event_clusters,
)
from .pipeline.process.evidence import _safe_path, render_extraction_run_markdown, verify_extraction_run_file
from .pipeline.process.evaluation import (
    evaluate_extraction_run_files,
    render_extraction_evaluation_markdown,
    verify_support_review_file,
)
from .pipeline.process.extract import run_extraction_candidates
from .pipeline.evidence_candidates import plan_evidence_candidates
from .pipeline.market_sample_audit import audit_sse_index_sample, audit_szse_index_sample, compare_index_samples
from .ops.candidate_snapshot import (freeze_candidate_snapshot, verify_candidate_snapshot_file,
                                     replay_candidate_snapshot, verify_candidate_replay)
from .ops.market_replay import create_market_replay, verify_market_replay
from .ops.model_calls import inspect_model_call
from .ops.provider_preflight import preflight_provider_evidence
from .ops.provider_receipt import compare_provider_receipt
from .ops.scheduler import (
    acquire_run_lock,
    plan_missed_runs,
    read_ops_status,
    record_ops_run,
    release_run_lock,
    render_windows_task_template,
)
from .ops.session_runner import run_guarded_session_brief
from .ops.workspace_health import audit_workspace_health, render_workspace_health_markdown
from .ops.external_gates import (
    assemble_external_gate_evidence,
    preflight_external_gates,
    render_external_gate_evidence_markdown,
)
from .review.calculate import evaluate_and_record_prediction, verify_review_results_ledger
from .review.maturity import build_maturity_queue, build_review_market_snapshot
from .review.predictions import commit_frozen_prediction, verify_prediction_ledger
from .review.protocol import build_evaluation_protocol
from .llm.batch import run_mock_candidates
from .llm.client import _strict_loads
from .ops.backup import _linked


def _deepseek_policy(*, enabled=False):
    return Policy(provider="deepseek", model="deepseek-flash", enabled=enabled,
                  budget_currency="CNY", daily_micro_units=10_000_000, daily_tokens=100_000,
                  input_micro_units_per_million_tokens=2_000_000,
                  output_micro_units_per_million_tokens=8_000_000,
                  max_input_tokens=16384, max_retries=0)


def _load_candidate_input(path):
    try:
        path = path.absolute()
        if any(_linked(item) for item in (path, *path.parents)):
            raise ValueError("candidate_input_link_forbidden")
        if not path.is_file():
            raise ValueError("candidate_input_missing")
        with path.open("rb") as stream:
            raw = stream.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("candidate_input_too_large")
        try:
            return _strict_loads(raw.decode("utf-8"))
        except (ModelError, UnicodeError):
            raise ValueError("candidate_input_invalid") from None
    except OSError:
        raise ValueError("candidate_input_io_error") from None


def _read_local_sample_file(path, *, limit, role):
    try:
        path = path.absolute()
        if path.drive.startswith("\\\\") or any(_linked(item) for item in (path, *path.parents)):
            raise ValueError(f"{role}_unsupported")
        if not path.is_file():
            raise ValueError(f"{role}_missing")
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except OSError:
        raise ValueError(f"{role}_io_error") from None
    if len(raw) > limit:
        raise ValueError(f"{role}_too_large")
    return raw


def _hash_provider_response_id():
    if sys.stdin.isatty():
        raise ValueError("provider_correlation_invalid")
    try:
        # One 256-byte ID, an optional CRLF, and one byte to detect excess input.
        raw = sys.stdin.buffer.read(259)
    except OSError:
        raise ValueError("provider_response_id_input_error") from None
    if raw.endswith(b"\r\n"):
        raw = raw[:-2]
    elif raw.endswith(b"\n"):
        raw = raw[:-1]
    try:
        value = raw.decode("ascii")
    except UnicodeError:
        raise ValueError("provider_correlation_invalid") from None
    return {"response_id_sha256": response_id_sha256(value)}


def _candidate_command(args):
    batch = _load_candidate_input(args.input)
    selection = select_candidates(batch, args.cutoff, args.max_candidates)
    if args.command == "candidate-plan":
        return {**{k: v for k, v in selection.items() if k != "selected"},
                "selected_ids": [c["candidate_id"] for c in selection["selected"]]}
    policy = Policy(provider="mock", model="mock-candidates/0.1", enabled=True,
                    budget_currency="CNY", daily_micro_units=10_000_000, daily_tokens=100_000,
                    input_micro_units_per_million_tokens=2_000_000,
                    output_micro_units_per_million_tokens=8_000_000,
                    max_input_tokens=16384, max_retries=0)
    binding = ensure_workspace_ledger(args.workspace) if selection["selected"] else None
    return run_mock_candidates(batch, args.workspace / "llm-state.db", args.cutoff, args.max_candidates,
                               policy=policy, expected_ledger_id=binding["ledger_id"] if binding else None)


def _deepseek_command(args):
    ledger = args.workspace / "llm-state.db"
    if args.command == "deepseek-check":
        binding = check_workspace_ledger(args.workspace)
        return {"status": "configured_not_called", "provider": "deepseek", "model": "deepseek-flash",
                "currency": "CNY", "daily_limit_micro_cny": 10_000_000, "daily_tokens": 100_000,
                "budget_day_timezone": "UTC", "live_enabled": False,
                "ledger": binding["ledger"], "ledger_exists": ledger.is_file(), "binding": binding,
                "key_env": "DEEPSEEK_API_KEY", "key_checked": False,
                "account_wide_limit": False}
    if not args.live:
        raise ModelError("explicit_live_flag_required")
    if (args.workspace / "ledger-backup-manifest.json").exists():
        raise ModelError("isolated_ledger_not_live")
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        raise ModelError("deepseek_key_not_configured")
    transport = DeepSeekTransport(key)
    binding = ensure_workspace_ledger(args.workspace)
    client = ModelClient(Path(binding["ledger"]), _deepseek_policy(enabled=True), transport)
    if client.ledger_id != binding["ledger_id"]:
        raise ModelError("ledger_identity_mismatch")
    started_day = now()[:10]
    result = client.generate(
        {"title": "Synthetic integration check; no market fact.", "is_synthetic": True},
        system_prompt='Return JSON {"category":"other"} for this synthetic integration check only.',
        prompt_version="deepseek-smoke/0.1", rules_version="synthetic-only/0.1",
        output_schema={"type": "object", "properties": {"category": {"type": "string", "enum": ["other"]}},
                       "required": ["category"], "additionalProperties": False},
        schema_version="synthetic-category/0.1", parameters={"temperature": 0})
    return {"status": "validated_synthetic_smoke", "synthetic": True, "provider": "deepseek",
            "model": "deepseek-flash", "call_id": result.call_id, "cache_hit": result.cache_hit,
            "output": result.value, "ledger_id": client.ledger_id,
            "budget_by_utc_day": {day: client.usage(day) for day in sorted({started_day, now()[:10]})}}


class _ConflictArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        raise ValueError("session_brief_conflicts_invalid") from None


def _conflict_failure():
    print(json.dumps({"status": "failed", "error_type": "ValueError",
                      "reason": "session_brief_conflicts_invalid"}), file=sys.stderr)
    return 1


def _inspect_conflicts_command(args):
    try:
        database = _safe_file(args.workspace, "market.db")
        # SQLite may create or update sidecars even on a read-only WAL connection.
        with database.open("rb") as stream:
            header = stream.read(20)
        if header[18:20] != b"\x01\x01":
            raise ValueError("session_brief_conflicts_requires_rollback_database")
        db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            report = inspect_session_brief_conflicts(db, args.workspace, args.report_id)
        finally:
            db.close()
        output = (render_session_brief_conflicts_markdown(report) if args.format == "markdown"
                  else json.dumps(report, ensure_ascii=False))
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        return _conflict_failure()
    print(output)
    return 0


class _WorkspaceAuditArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        raise ValueError("workspace_health_invalid") from None


def _workspace_audit_failure():
    print(json.dumps({"status": "failed", "error_type": "ValueError",
                      "reason": "workspace_health_invalid"}), file=sys.stderr)
    return 1


def _workspace_audit_command(args):
    try:
        scheduled = None
        if args.calendar_file is not None:
            raw = _read_local_sample_file(args.calendar_file, limit=262_144, role="workspace_audit_calendar")
            scheduled = _strict_loads(raw.decode("utf-8"))
            if type(scheduled) is not dict:
                raise ValueError("workspace_health_invalid_calendar")
        elif args.session_dates is not None:
            scheduled = [part.strip() for part in args.session_dates.split(",")]
        report = audit_workspace_health(
            args.workspace, now_utc=args.now, scheduled_dates=scheduled,
            display_timezone=args.display_timezone, pre_market_local=args.pre_market_local,
            post_market_local=args.post_market_local,
        )
        output = (render_workspace_health_markdown(report) if args.format == "markdown"
                  else json.dumps(report, ensure_ascii=False))
    except (OSError, ValueError, RecursionError):
        return _workspace_audit_failure()
    print(output)
    return {"healthy_offline_degraded": 0, "degraded_warnings": 2, "unhealthy": 3}[report["overall_status"]]


def _external_gate_failure():
    print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": "external_gate_invalid"}),
          file=sys.stderr)
    return 1


def _external_gate_command(command, argv):
    options = {"workspace": None, "now": None, "market-exchange": None, "calendar-file": None,
               "sample-file": None, "symbol": None, "start-date": None, "end-date": None}
    if command == "gate-readiness-preflight":
        options.update(workspace="data/live", **{"skip-nlp01": False, "check-key-env": False})
    else:
        options.update({"call-id": None, "receipt-claim": None, "sample-after-file": None, "format": "json"})
    switches = {name for name, default in options.items() if default is False}
    # argparse localizes help via gettext, which inspects the process environment even on valid calls.
    try:
        parsed, extra = getopt.getopt(list(argv), "h", ["help", *(
            name if name in switches else name + "=" for name in options
        )])
    except getopt.GetoptError:
        return _external_gate_failure()
    if extra:
        return _external_gate_failure()
    if any(name in {"-h", "--help"} for name, _ in parsed):
        usage = " ".join(f"[--{name}{'' if name in switches else ' VALUE'}]" for name in options)
        print(f"usage: market-intel {command} {usage}")
        return 0
    for name, value in parsed:
        name = name.removeprefix("--")
        options[name] = True if name in switches else value
    args = argparse.Namespace(**{name.replace("-", "_"): value for name, value in options.items()})
    market = {"market_exchange": args.market_exchange, "calendar_file": args.calendar_file,
              "sample_file": args.sample_file, "symbol": args.symbol,
              "start_date": args.start_date, "end_date": args.end_date}
    try:
        if command == "gate-readiness-preflight":
            report = preflight_external_gates(
                args.workspace, now_utc=args.now, evaluate_nlp01=not args.skip_nlp01,
                check_key_env=args.check_key_env, **market,
            )
            output = json.dumps(report, ensure_ascii=False)
            code = 0 if report["overall_ready"] else 2
        else:
            if args.format not in {"json", "markdown"}:
                return _external_gate_failure()
            report = assemble_external_gate_evidence(
                workspace=args.workspace, call_id=args.call_id, receipt_claim_file=args.receipt_claim,
                sample_after_file=args.sample_after_file, now_utc=args.now, **market,
            )
            output = (render_external_gate_evidence_markdown(report) if args.format == "markdown"
                      else json.dumps(report, ensure_ascii=False))
            code = 0
    except (OSError, ValueError, sqlite3.Error, RecursionError):
        return _external_gate_failure()
    print(output)
    return code


def _extraction_command(command, argv):
    verify = command == "verify-extraction-run"
    invalid = "extraction_verification_invalid" if verify else "extraction_run_invalid"
    known_model_errors = {
        "explicit_live_flag_required", "isolated_ledger_not_live", "deepseek_key_not_configured",
        "deepseek_invalid_key", "extraction_mock_transport_required", "deepseek_transport_required",
    }
    try:
        options = ({"replay": None, "input": None} if verify else {
            "replay": None, "workspace": None, "mode": "mock", "max-items": "5", "output": None,
            "format": "json", "live": False, "allow-synthetic-live": False,
        })
        switches = {name for name, value in options.items() if value is False}
        parsed, extra = getopt.getopt(list(argv), "h", ["help", *(
            name if name in switches else name + "=" for name in options
        )])
        if extra:
            raise ValueError
        if any(name in {"-h", "--help"} for name, _ in parsed):
            usage = " ".join(f"[--{name}{'' if name in switches else ' VALUE'}]" for name in options)
            print(f"usage: market-intel {command} {usage}")
            return 0
        for flag, value in parsed:
            name = flag.removeprefix("--")
            options[name] = True if name in switches else value
        if options["replay"] is None:
            raise ValueError
        if verify:
            if options["input"] is None:
                raise ValueError
            report = verify_extraction_run_file(options["replay"], options["input"])
            output = json.dumps(report, ensure_ascii=False)
            code = 0
        else:
            mode, workspace = options["mode"], options["workspace"]
            if mode not in {"mock", "live"} or options["format"] not in {"json", "markdown"}:
                raise ValueError
            if re.fullmatch(r"[0-9]+", options["max-items"]) is None:
                raise ValueError
            if workspace is None:
                workspace = "data/live" if mode == "live" else "out/extraction-mock"
            report = run_extraction_candidates(
                options["replay"], workspace, mode=mode, allow_live=options["live"],
                allow_synthetic_live=options["allow-synthetic-live"], max_items=int(options["max-items"]),
                output_path=options["output"],
            )
            output = (render_extraction_run_markdown(report) if options["format"] == "markdown"
                      else json.dumps(report, ensure_ascii=False))
            code = 2 if report["status"] == "stopped" else 0
    except (getopt.GetoptError, OSError, ValueError, sqlite3.Error, RecursionError) as error:
        reason, error_type = invalid, "ValueError"
        if not verify and len(error.args) == 1 and type(error.args[0]) is str:
            if isinstance(error, ModelError) and error.args[0] in known_model_errors:
                reason, error_type = error.args[0], "ModelError"
            elif error.args[0] == "synthetic_replay_requires_explicit_live_opt_in":
                reason = error.args[0]
        print(json.dumps({"status": "failed", "error_type": error_type, "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return code


def _extraction_evaluation_command(command, argv):
    verify = command == "verify-support-review"
    reason = "extraction_support_review_invalid" if verify else "extraction_evaluation_invalid"
    options = {"replay": None, "result": None, "support-review": None}
    if not verify:
        options.update(labels=None, format="json")
    try:
        arguments = iter(argv)
        show_help = False
        for flag in arguments:
            if flag in {"-h", "--help"}:
                show_help = True
                continue
            name, separator, value = flag.partition("=")
            if not name.startswith("--") or name[2:] not in options:
                raise ValueError
            if not separator:
                value = next(arguments, "")
                if value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            options[name[2:]] = value
        if show_help:
            usage = ("--replay DIR --result FILE --support-review FILE" if verify else
                     "--replay DIR --result FILE --labels FILE [--support-review FILE] [--format json|markdown]")
            print(f"usage: market-intel {command} {usage}")
            return 0
        replay, result, support = (options[name] for name in ("replay", "result", "support-review"))
        if replay is None or result is None:
            raise ValueError
        if verify:
            if support is None:
                raise ValueError
            report = verify_support_review_file(replay, result, support)
            output = json.dumps(report, ensure_ascii=False)
        else:
            if options["labels"] is None or options["format"] not in {"json", "markdown"}:
                raise ValueError
            report = evaluate_extraction_run_files(replay, result, options["labels"], support_review_path=support)
            output = (render_extraction_evaluation_markdown(report) if options["format"] == "markdown"
                      else json.dumps(report, ensure_ascii=False))
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 0


def _report_selection_command(command, argv):
    validate = command == "validate-report-citations"
    reason = "report_citation_validation_invalid" if validate else "report_selection_invalid"
    options = {"workspace": None, "replay": None, "result": None, "support-review": None}
    if validate:
        options["draft"] = None
    else:
        options.update(cutoff=None, format="json")
    include_synthetic = False
    show_help = False
    try:
        arguments = iter(argv)
        for flag in arguments:
            if flag in {"-h", "--help"}:
                show_help = True
                continue
            if not validate and flag == "--include-synthetic":
                include_synthetic = True
                continue
            name, separator, value = flag.partition("=")
            if not name.startswith("--") or name[2:] not in options:
                raise ValueError
            if not separator:
                value = next(arguments, "")
                if value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            options[name[2:]] = value
        if show_help:
            source = "(--workspace DIR | --replay DIR --result FILE [--support-review FILE])"
            usage = (f"--draft FILE {source}" if validate else
                     f"--cutoff UTC_Z {source} [--include-synthetic] [--format json|markdown]")
            print(f"usage: market-intel {command} {usage}")
            return 0
        workspace, replay, result, review = (options[k] for k in ("workspace", "replay", "result", "support-review"))
        if workspace is not None:
            if any(value is not None for value in (replay, result, review)):
                raise ValueError
        elif replay is None or result is None:
            raise ValueError
        if validate:
            if options["draft"] is None:
                raise ValueError
            gate = validate_report_draft_for_publication(options["draft"], workspace=workspace, replay_dir=replay,
                                                        result_path=result, support_review_path=review)
            output = json.dumps(gate, ensure_ascii=False)
            code = 0 if gate["publication_allowed"] else 2
        else:
            cutoff, format_ = options["cutoff"], options["format"]
            if cutoff is None or format_ not in {"json", "markdown"}:
                raise ValueError
            draft = (select_report_inputs_from_store(workspace, cutoff, include_synthetic=include_synthetic)
                     if workspace is not None else select_report_inputs_from_extraction(
                         replay, result, cutoff, support_review_path=review, include_synthetic=include_synthetic))
            output = (render_report_selection_markdown(draft) if format_ == "markdown"
                      else json.dumps(draft, ensure_ascii=False))
            code = 0
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return code


def _dual_report_command(command, argv):
    publish = command == "publish-dual-report"
    reason = "dual_report_publish_invalid" if publish else "dual_report_verification_invalid"
    fields = {
        "archive": "archive_root", "report-id": "report_id", "workspace": "workspace",
        "replay": "replay_dir", "result": "result_path", "support-review": "support_review_path",
    }
    required = {"archive_root", "report_id"}
    switches = {}
    if publish:
        fields.update({
            "run-id": "run_id", "report-type": "report_type", "session-date": "market_session_date",
            "cutoff": "cutoff", "display-timezone": "display_timezone", "market-data-as-of": "market_data_as_of",
            "supersedes": "supersedes_report_id", "generated-at": "generated_at", "draft": "draft_or_path",
        })
        required.update(("run_id", "report_type", "market_session_date", "cutoff"))
        switches = {"--include-synthetic": "include_synthetic", "--retrospective": "retrospective"}
    options = {}
    show_help = False
    try:
        arguments = iter(argv)
        for flag in arguments:
            if flag in {"-h", "--help"}:
                show_help = True
                continue
            if flag in switches:
                options[switches[flag]] = True
                continue
            name, separator, value = flag.partition("=")
            if not name.startswith("--") or name[2:] not in fields:
                raise ValueError
            if not separator:
                value = next(arguments, "")
                if value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            options[fields[name[2:]]] = value
        if show_help:
            source = "(--workspace DIR | --replay DIR --result FILE [--support-review FILE])"
            details = (
                "--run-id ID --report-type pre_market|post_market --session-date YYYY-MM-DD --cutoff UTC_Z "
                f"{source} [--draft FILE] [--display-timezone IANA] [--market-data-as-of UTC_Z] "
                "[--supersedes ID] [--include-synthetic] [--retrospective] [--generated-at UTC_Z]"
                if publish else f"[{source}]"
            )
            print(f"usage: market-intel {command} --archive DIR --report-id ID {details}")
            return 0
        if not required <= options.keys():
            raise ValueError
        result = publish_dual_report(**options) if publish else verify_published_dual_report(**options)
        output = json.dumps(result, ensure_ascii=False)
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 2 if result.get("status") == "blocked_by_citation_gate" else 0


def _read_review_input(value, *, review_dir=None, limit=1024 * 1024):
    path = _safe_path(value)
    if review_dir is not None and (path.is_relative_to(review_dir) or review_dir.is_relative_to(path)):
        raise ValueError
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return _strict_loads(data.decode("utf-8"))


def _review_protocol_command(command, argv):
    fields, usage, reason = {
        "freeze-evaluation-protocol": (
            ("input",), "--input FILE", "evaluation_protocol_invalid",
        ),
        "commit-prediction": (
            ("review-dir", "protocol", "calendar", "prediction"),
            "--review-dir DIR --protocol FILE --calendar FILE --prediction FILE [--committed-at UTC_Z]",
            "prediction_commit_invalid",
        ),
        "verify-prediction-ledger": (
            ("review-dir",), "--review-dir DIR", "prediction_ledger_invalid",
        ),
    }[command]
    allowed = {*fields, "committed-at"} if command == "commit-prediction" else set(fields)
    values = {}
    show_help = False
    try:
        arguments = iter(argv)
        for flag in arguments:
            if flag in {"-h", "--help"}:
                show_help = True
                continue
            name, separator, value = flag.partition("=")
            if not name.startswith("--") or name[2:] not in allowed:
                raise ValueError
            if not separator:
                value = next(arguments, "")
                if value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            values[name[2:]] = value
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        if not set(fields) <= values.keys():
            raise ValueError
        if command == "freeze-evaluation-protocol":
            result = build_evaluation_protocol(_read_review_input(values["input"]))
        elif command == "verify-prediction-ledger":
            result = verify_prediction_ledger(values["review-dir"])
        else:
            review_dir = _safe_path(values["review-dir"])
            prediction = _read_review_input(values["prediction"], review_dir=review_dir)
            protocol = _read_review_input(values["protocol"], review_dir=review_dir)
            calendar = _read_review_input(values["calendar"], review_dir=review_dir)
            result = commit_frozen_prediction(
                review_dir, prediction, protocol, calendar, committed_at=values.get("committed-at"),
            )
        output = canonical_json(result)
    except (TypeError, ValueError, OSError, RecursionError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 0


_REVIEW_EVALUATION_COMMANDS = {
    "freeze-market-snapshot": (
        ("input",), (), "--input FILE", "review_market_snapshot_invalid",
    ),
    "build-maturity-queue": (
        ("review-dir", "as-of"), ("snapshots",),
        "--review-dir DIR --as-of UTC_Z [--snapshots FILE]", "maturity_queue_invalid",
    ),
    "evaluate-prediction": (
        ("review-dir", "prediction-id", "as-of", "review-result-id"),
        ("target-snapshot", "benchmark-snapshot", "evaluation-kind", "supersedes", "calculated-at"),
        "--review-dir DIR --prediction-id ID --as-of UTC_Z --review-result-id ID "
        "[--target-snapshot FILE] [--benchmark-snapshot FILE] "
        "[--evaluation-kind first_evaluation|revision_recalculation] [--supersedes ID] [--calculated-at UTC_Z]",
        "review_evaluation_invalid",
    ),
    "verify-review-results-ledger": (
        ("review-dir",), (), "--review-dir DIR", "review_results_ledger_invalid",
    ),
}


def _review_evaluation_command(command, argv):
    required, optional, usage, reason = _REVIEW_EVALUATION_COMMANDS[command]
    allowed = set(required + optional)
    values = {}
    show_help = False
    try:
        arguments = iter(argv)
        for flag in arguments:
            if flag in {"-h", "--help"}:
                show_help = True
                continue
            name, equals, value = flag.partition("=")
            key = name[2:]
            if not name.startswith("--") or key not in allowed or key in values:
                raise ValueError
            if not equals:
                value = next(arguments, "")
                if value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            values[key] = value
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        if not set(required) <= values.keys():
            raise ValueError
        if command == "freeze-market-snapshot":
            result = build_review_market_snapshot(_read_review_input(values["input"]))
        else:
            review_dir = _safe_path(values["review-dir"])
            if command == "build-maturity-queue":
                snapshots = (_read_review_input(values["snapshots"], review_dir=review_dir, limit=2 * 1024 * 1024)
                             if "snapshots" in values else None)
                if "snapshots" in values and type(snapshots) is not list:
                    raise ValueError
                result = build_maturity_queue(review_dir, as_of=values["as-of"], snapshots=snapshots)
            elif command == "evaluate-prediction":
                snapshots = {}
                for flag in ("target-snapshot", "benchmark-snapshot"):
                    if flag in values:
                        snapshot = _read_review_input(values[flag], review_dir=review_dir)
                        if type(snapshot) is not dict:
                            raise ValueError
                        snapshots[flag.replace("-", "_")] = snapshot
                result = evaluate_and_record_prediction(
                    review_dir, values["prediction-id"], as_of=values["as-of"],
                    review_result_id=values["review-result-id"],
                    evaluation_kind=values.get("evaluation-kind", "first_evaluation"),
                    supersedes_review_result_id=values.get("supersedes"), calculated_at=values.get("calculated-at"),
                    **snapshots,
                )
            else:
                result = verify_review_results_ledger(review_dir)
        output = canonical_json(result)
    except (TypeError, ValueError, OSError, RecursionError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 2 if result.get("status") == "pending_not_recorded" else 0


_WEEKLY_REVIEW_COMMANDS = {
    "summarize-weekly-review": (
        ("review-dir", "week-monday", "as-of"),
        ("display-timezone", "revision-policy", "format"),
        "--review-dir DIR --week-monday YYYY-MM-DD --as-of UTC_Z [--display-timezone IANA] "
        "[--revision-policy latest_as_of|first_evaluation_only] [--format json|markdown|html]",
        "weekly_review_invalid",
    ),
    "publish-weekly-review": (
        ("review-dir", "archive-dir", "report-id", "week-monday", "as-of"),
        ("display-timezone", "revision-policy", "generated-at"),
        "--review-dir DIR --archive-dir DIR --report-id ID --week-monday YYYY-MM-DD --as-of UTC_Z "
        "[--display-timezone IANA] [--revision-policy latest_as_of|first_evaluation_only] [--generated-at UTC_Z]",
        "weekly_review_publish_invalid",
    ),
    "verify-weekly-review": (
        ("archive-dir", "report-id"), ("review-dir",),
        "--archive-dir DIR --report-id ID [--review-dir DIR]", "weekly_review_verification_invalid",
    ),
}


def _weekly_review_command(command, argv):
    from .review.summary import (
        publish_weekly_review,
        render_weekly_review_html,
        render_weekly_review_markdown,
        summarize_weekly_review,
        verify_weekly_review_archive,
    )

    required, optional, usage, reason = _WEEKLY_REVIEW_COMMANDS[command]
    allowed = set(required + optional)
    values = {}
    show_help = False
    try:
        arguments = iter(argv)
        for argument in arguments:
            if type(argument) is not str:
                raise ValueError
            if argument in {"--help", "-h"}:
                if show_help:
                    raise ValueError
                show_help = True
                continue
            option, equals, value = argument.partition("=")
            key = option[2:]
            if not option.startswith("--") or key not in allowed or key in values:
                raise ValueError
            if not equals:
                value = next(arguments, "")
                if type(value) is not str or value.startswith("-"):
                    raise ValueError
            if not value:
                raise ValueError
            values[key] = value
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        if not set(required) <= values.keys():
            raise ValueError
        if command == "verify-weekly-review":
            result = verify_weekly_review_archive(
                values["archive-dir"], values["report-id"], review_dir=values.get("review-dir"),
            )
            output = canonical_json(result) + "\n"
        else:
            scope = {
                "week_monday": values["week-monday"], "as_of": values["as-of"],
                "display_timezone": values.get("display-timezone", "Asia/Shanghai"),
                "revision_policy": values.get("revision-policy", "latest_as_of"),
            }
            if command == "publish-weekly-review":
                result = publish_weekly_review(
                    values["review-dir"], values["archive-dir"], values["report-id"],
                    generated_at=values.get("generated-at"), **scope,
                )
                output = canonical_json(result) + "\n"
            else:
                renderers = {
                    "json": lambda summary: canonical_json(summary) + "\n",
                    "markdown": render_weekly_review_markdown,
                    "html": render_weekly_review_html,
                }
                renderer = renderers.get(values.get("format", "json"))
                if renderer is None:
                    raise ValueError
                output = renderer(summarize_weekly_review(values["review-dir"], **scope))
    except (TypeError, ValueError, OSError, RecursionError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output, end="")
    return 0


_OPS01_COMMANDS = {
    "ops-run-dual-brief": (
        ("workspace", "archive-dir", "job", "session-date", "cutoff", "run-id", "report-id"),
        ("scheduled-for", "display-timezone", "market-data-as-of", "supersedes", "ttl-seconds", "now", "lock-id",
         "replay-dir", "extraction-result", "support-review"),
        ("include-synthetic", "retrospective-catchup", "no-recover-expired", "simulate-network-failure"),
        "--workspace DIR --archive-dir DIR --job pre_market|post_market --session-date YYYY-MM-DD "
        "--cutoff UTC_Z --run-id ID --report-id ID [--scheduled-for UTC_Z] [--display-timezone IANA] "
        "[--market-data-as-of UTC_Z] [--supersedes ID] [--include-synthetic] [--retrospective-catchup] "
        "[--ttl-seconds N] [--now UTC_Z] [--lock-id ID] [--no-recover-expired] [--simulate-network-failure] "
        "[--replay-dir DIR --extraction-result FILE [--support-review FILE]]",
        "ops_job_invalid",
    ),
    "ops-status-report": (
        ("workspace",), ("now", "session-dates", "calendar-file", "display-timezone", "pre-market", "post-market",
                          "format"), (),
        "--workspace DIR [--now UTC_Z] [--session-dates DATES | --calendar-file FILE] "
        "[--display-timezone IANA] [--pre-market HH:MM] [--post-market HH:MM] [--format json|markdown]",
        "ops_status_invalid",
    ),
    "ops-windows-templates": (
        ("action", "dir"), ("workspace-rel", "archive-rel", "pre-market", "post-market"), (),
        "--action export|verify --dir DIR [--workspace-rel PATH] [--archive-rel PATH] "
        "[--pre-market HH:MM] [--post-market HH:MM]",
        "ops_templates_invalid",
    ),
}


def _ops01_parse(argv, required, optional, switches):
    allowed = set(required + optional + switches)
    values = {}
    show_help = False
    arguments = iter(argv)
    for argument in arguments:
        if type(argument) is not str:
            raise ValueError
        if argument in {"--help", "-h"}:
            if show_help:
                raise ValueError
            show_help = True
            continue
        name, equals, value = argument.partition("=")
        key = name[2:]
        if not name.startswith("--") or key not in allowed or key in values:
            raise ValueError
        if key in switches:
            if equals:
                raise ValueError
            values[key] = True
            continue
        if not equals:
            value = next(arguments, "")
        if type(value) is not str or not value or (not equals and value.startswith("-")):
            raise ValueError
        values[key] = value
    if not show_help and not set(required) <= values.keys():
        raise ValueError
    return values, show_help


def _ops01_job_command(values):
    from .ops.jobs import run_locked_dual_brief_job

    ttl = values.get("ttl-seconds", "900")
    if not ttl.isascii() or not ttl.isdecimal() or len(ttl) > 5:
        raise ValueError
    result = run_locked_dual_brief_job(
        values["workspace"], values["archive-dir"], job_name=values["job"],
        market_session_date=values["session-date"], cutoff=values["cutoff"],
        run_id=values["run-id"], report_id=values["report-id"],
        scheduled_for=values.get("scheduled-for"),
        display_timezone=values.get("display-timezone", "Asia/Shanghai"),
        market_data_as_of=values.get("market-data-as-of"), supersedes_report_id=values.get("supersedes"),
        include_synthetic="include-synthetic" in values,
        retrospective_catchup="retrospective-catchup" in values,
        ttl_seconds=int(ttl), now_utc=values.get("now"), lock_id=values.get("lock-id"),
        recover_expired="no-recover-expired" not in values,
        simulate_network_failure="simulate-network-failure" in values,
        replay_dir=values.get("replay-dir"), result_path=values.get("extraction-result"),
        support_review_path=values.get("support-review"),
    )
    status = result["status"]
    if status in {"succeeded", "degraded"}:
        code = 0
    elif status in {"skipped_locked", "blocked_by_citation_gate"}:
        code = 2
    else:
        code = 1
    return canonical_json(result) + "\n", code


def _ops01_status_command(values):
    from .ops.status import build_ops_status_report, render_ops_status_markdown

    output_format = values.get("format", "json")
    if output_format not in {"json", "markdown"} or {"session-dates", "calendar-file"} <= values.keys():
        raise ValueError
    workspace = _safe_path(values["workspace"])
    scheduled = None
    if "calendar-file" in values:
        scheduled = _read_review_input(values["calendar-file"], review_dir=workspace, limit=1024 * 1024)
        if type(scheduled) not in (list, dict):
            raise ValueError
    elif "session-dates" in values:
        scheduled = values["session-dates"].split(",")
    result = build_ops_status_report(
        workspace, now_utc=values.get("now"), scheduled_dates=scheduled,
        display_timezone=values.get("display-timezone", "Asia/Shanghai"),
        pre_market_local=values.get("pre-market", "08:30"), post_market_local=values.get("post-market", "16:30"),
    )
    return (render_ops_status_markdown(result) if output_format == "markdown" else canonical_json(result) + "\n"), 0


def _ops01_templates_command(values):
    from .ops.jobs import export_windows_task_templates, verify_windows_task_templates

    if values["action"] == "export":
        result = export_windows_task_templates(
            values["dir"], workspace_rel=values.get("workspace-rel", "data/live"),
            archive_rel=values.get("archive-rel", "out/dual-reports"),
            pre_market_local=values.get("pre-market", "08:30"), post_market_local=values.get("post-market", "16:30"),
        )
    elif values["action"] == "verify" and set(values) == {"action", "dir"}:
        result = verify_windows_task_templates(values["dir"])
    else:
        raise ValueError
    return canonical_json(result) + "\n", 0


def _ops01_command(command, argv):
    required, optional, switches, usage, reason = _OPS01_COMMANDS[command]
    handlers = {
        "ops-run-dual-brief": _ops01_job_command,
        "ops-status-report": _ops01_status_command,
        "ops-windows-templates": _ops01_templates_command,
    }
    try:
        values, show_help = _ops01_parse(argv, required, optional, switches)
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        output, exit_code = handlers[command](values)
    except (TypeError, ValueError, OSError, RecursionError, ModelError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output, end="")
    return exit_code


_CLUSTER_INPUT_LIMIT = 2 * 1024 * 1024
_CLUSTER_COMMANDS = {
    "build-cluster-snapshot": (
        ("cutoff", "cluster-version-id"),
        ("input", "replay-dir", "extraction-result", "supersedes", "adjudications"),
        ("include-synthetic",),
        "(--input FILE | --replay-dir DIR --extraction-result FILE) --cutoff UTC_Z "
        "--cluster-version-id ID [--supersedes ID] [--adjudications FILE] [--include-synthetic]",
        "cluster_snapshot_invalid",
    ),
    "commit-cluster-snapshot": (
        ("cluster-dir", "snapshot"), (), (), "--cluster-dir DIR --snapshot FILE", "cluster_commit_invalid",
    ),
    "verify-cluster-ledger": (
        ("cluster-dir",), (), (), "--cluster-dir DIR", "cluster_ledger_invalid",
    ),
    "evaluate-cluster-snapshot": (
        ("snapshot", "labels"), (), (), "--snapshot FILE --labels FILE", "cluster_evaluation_invalid",
    ),
}


def _cluster_command(command, argv):
    from .pipeline.process.cluster import (
        build_event_cluster_snapshot,
        build_event_cluster_snapshot_from_extraction,
        commit_cluster_snapshot,
        evaluate_cluster_snapshot,
        verify_cluster_snapshot_ledger,
    )

    required, optional, switches, usage, reason = _CLUSTER_COMMANDS[command]
    try:
        values, show_help = _ops01_parse(argv, required, optional, switches)
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        file_options = {"input", "extraction-result", "adjudications", "snapshot", "labels"}
        paths = {name: _safe_path(values[name]) for name in values.keys() & file_options}
        if len(set(paths.values())) != len(paths):
            raise ValueError
        for name in ("cluster-dir", "replay-dir"):
            if name in values:
                directory = _safe_path(values[name])
                if any(path.is_relative_to(directory) or directory.is_relative_to(path) for path in paths.values()):
                    raise ValueError
                paths[name] = directory

        def read(name):
            return _read_review_input(paths[name], limit=_CLUSTER_INPUT_LIMIT)

        if command == "build-cluster-snapshot":
            has_bundles = "input" in paths
            extraction_paths = paths.keys() & {"replay-dir", "extraction-result"}
            if (has_bundles and extraction_paths) or (not has_bundles and len(extraction_paths) != 2):
                raise ValueError
            settings = {
                "cutoff": values["cutoff"],
                "cluster_version_id": values["cluster-version-id"],
                "supersedes_cluster_version_id": values.get("supersedes"),
                "include_synthetic": values.get("include-synthetic", False),
            }
            if "adjudications" in paths:
                settings["adjudications"] = read("adjudications")
                if type(settings["adjudications"]) is not list:
                    raise ValueError
            if has_bundles:
                result = build_event_cluster_snapshot(read("input"), **settings)
            else:
                result = build_event_cluster_snapshot_from_extraction(
                    paths["replay-dir"], paths["extraction-result"], **settings,
                )
        elif command == "commit-cluster-snapshot":
            result = commit_cluster_snapshot(paths["cluster-dir"], read("snapshot"))
        elif command == "verify-cluster-ledger":
            result = verify_cluster_snapshot_ledger(paths["cluster-dir"])
        else:
            result = evaluate_cluster_snapshot(read("snapshot"), read("labels"))
        output = canonical_json(result)
    except (TypeError, ValueError, OSError, RuntimeError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 0


_MARKET_SYNC_COMMANDS = {
    "build-market-calendar": (
        (), ("spec", "market-dir", "calendar-snapshot-id"), ("export-evaluation-calendar",),
        "(--spec FILE | --market-dir DIR --calendar-snapshot-id ID) [--export-evaluation-calendar]",
        "market_calendar_invalid",
    ),
    "commit-market-calendar": (
        ("market-dir", "calendar"), (), (), "--market-dir DIR --calendar FILE", "market_calendar_commit_invalid",
    ),
    "audit-market-sync-batch": (
        ("calendar", "batch"), ("max-daily-move-bps",), (), "--calendar FILE --batch FILE [--max-daily-move-bps N]",
        "market_quality_audit_invalid",
    ),
    "commit-market-sync-batch": (
        ("market-dir", "batch"), ("max-daily-move-bps",), (), "--market-dir DIR --batch FILE [--max-daily-move-bps N]",
        "market_sync_commit_invalid",
    ),
    "export-market-snapshot": (
        ("market-dir",), ("snapshot-id", "request"), (), "--market-dir DIR (--snapshot-id ID | --request FILE)",
        "market_snapshot_export_invalid",
    ),
    "freeze-market-sync-snapshot": (
        ("market-dir", "request"), (), (), "--market-dir DIR --request FILE", "market_snapshot_freeze_invalid",
    ),
    "verify-market-ledger": (
        ("market-dir",), (), (), "--market-dir DIR", "market_ledger_invalid",
    ),
}


def _market_sync_command(command, argv):
    from .market import (
        audit_market_sync_batch,
        build_market_calendar_version,
        build_market_snapshot_from_ledger,
        commit_market_calendar,
        commit_market_sync_batch,
        export_evaluation_session_calendar,
        freeze_market_snapshot_from_ledger,
        read_frozen_market_snapshot,
        read_market_calendar,
        verify_market_ledger,
    )

    required, optional, switches, usage, reason = _MARKET_SYNC_COMMANDS[command]
    try:
        values, show_help = _ops01_parse(argv, required, optional, switches)
        if show_help:
            print(f"usage: market-intel {command} {usage}")
            return 0
        directory = _safe_path(values["market-dir"]) if "market-dir" in values else None
        file_keys = values.keys() & {"spec", "calendar", "batch", "request"}
        paths = {name: _safe_path(values[name]) for name in file_keys}
        if len(set(paths.values())) != len(paths):
            raise ValueError

        def read(name):
            return _read_review_input(paths[name], review_dir=directory, limit=2 * 1024 * 1024)

        threshold = values.get("max-daily-move-bps", "5000")
        if re.fullmatch(r"[0-9]+", threshold) is None:
            raise ValueError
        max_move = int(threshold)
        if not 1 <= max_move <= 100000:
            raise ValueError

        if command == "build-market-calendar":
            source = values.keys() - {"export-evaluation-calendar"}
            if source == {"spec"}:
                result = build_market_calendar_version(read("spec"))
            elif source == {"market-dir", "calendar-snapshot-id"}:
                result = read_market_calendar(directory, values["calendar-snapshot-id"])
            else:
                raise ValueError
            if "export-evaluation-calendar" in values:
                result = export_evaluation_session_calendar(result)
        elif command == "commit-market-calendar":
            result = commit_market_calendar(directory, read("calendar"))
        elif command == "audit-market-sync-batch":
            result = audit_market_sync_batch(read("calendar"), read("batch"), max_daily_move_bps=max_move)
        elif command == "commit-market-sync-batch":
            result = commit_market_sync_batch(directory, read("batch"), max_daily_move_bps=max_move)
        elif command == "export-market-snapshot":
            source = values.keys() - {"market-dir"}
            if source == {"request"}:
                result = build_market_snapshot_from_ledger(directory, read("request"))
            elif source == {"snapshot-id"}:
                result = read_frozen_market_snapshot(directory, values["snapshot-id"])
            else:
                raise ValueError
        elif command == "freeze-market-sync-snapshot":
            result = freeze_market_snapshot_from_ledger(directory, read("request"))
        else:
            result = verify_market_ledger(directory)
        if result is None:
            raise ValueError
        output = canonical_json(result)
    except (TypeError, ValueError, OSError, RuntimeError, OverflowError, sqlite3.Error):
        print(json.dumps({"status": "failed", "error_type": "ValueError", "reason": reason}), file=sys.stderr)
        return 1
    print(output)
    return 2 if command == "audit-market-sync-batch" and not result["commit_eligible"] else 0


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    command = next(iter(arguments), None)
    if command in {"gate-readiness-preflight", "assemble-gate-evidence"}:
        return _external_gate_command(command, arguments[1:])
    if command in {"run-extraction-candidates", "verify-extraction-run"}:
        return _extraction_command(command, arguments[1:])
    if command in {"verify-support-review", "evaluate-extraction-run"}:
        return _extraction_evaluation_command(command, arguments[1:])
    if command in {"select-report-inputs", "validate-report-citations"}:
        return _report_selection_command(command, arguments[1:])
    if command in {"publish-dual-report", "verify-dual-report"}:
        return _dual_report_command(command, arguments[1:])
    if command in {"freeze-evaluation-protocol", "commit-prediction", "verify-prediction-ledger"}:
        return _review_protocol_command(command, arguments[1:])
    if command in _REVIEW_EVALUATION_COMMANDS:
        return _review_evaluation_command(command, arguments[1:])
    if command in _WEEKLY_REVIEW_COMMANDS:
        return _weekly_review_command(command, arguments[1:])
    if command in _OPS01_COMMANDS:
        return _ops01_command(command, arguments[1:])
    if command in _CLUSTER_COMMANDS:
        return _cluster_command(command, arguments[1:])
    if command in _MARKET_SYNC_COMMANDS:
        return _market_sync_command(command, arguments[1:])
    parser = argparse.ArgumentParser(description="Evidence-first market intelligence; bounded source capture and recovery")
    conflict_command = next(iter(arguments), None) == "inspect-session-brief-conflicts"
    audit_command = next(iter(arguments), None) == "ops-workspace-audit"
    parser_class = argparse.ArgumentParser
    if conflict_command:
        parser_class = _ConflictArgumentParser
    elif audit_command:
        parser_class = _WorkspaceAuditArgumentParser
    sub = parser.add_subparsers(dest="command", required=True, parser_class=parser_class)
    demo = sub.add_parser("demo", help="Generate a clearly synthetic offline example")
    demo.add_argument("--workspace", type=Path, default=Path("out/demo"))
    demo.add_argument("--fixture", type=Path)
    for command in ("collect-fed", "collect-nbs", "collect-all"):
        collect = sub.add_parser(command, help="Discover a fixed official list and consume queued metadata")
        collect.add_argument("--workspace", type=Path, default=Path("data/live"))
        collect.add_argument("--limit", type=int, default=5)
        collect.add_argument("--transport", choices=("python", "node"), default="python")
    resume = sub.add_parser("resume", help="Consume persisted pending work without network access")
    resume.add_argument("--workspace", type=Path, default=Path("data/live"))
    resume.add_argument("--source", choices=("fed", "nbs", "all"), required=True)
    resume.add_argument("--limit", type=int, default=5)
    brief = sub.add_parser("brief", help="Generate an evidence snapshot, without model or price analysis")
    brief.add_argument("--workspace", type=Path, default=Path("data/live"))
    brief.add_argument("--cutoff", default=None)
    brief.add_argument("--report-id", default=None)
    replay = sub.add_parser("replay", help="Replay exact published input versions into a separate destination")
    replay.add_argument("--workspace", type=Path, default=Path("data/live"))
    replay.add_argument("--report-id", required=True)
    replay.add_argument("--destination", type=Path, default=Path("out/replay"))
    status = sub.add_parser("status")
    status.add_argument("--workspace", type=Path, default=Path("data/live"))
    validate = sub.add_parser("validate-report", help="Verify published manifest, evidence closure and file hashes")
    validate.add_argument("--workspace", type=Path, default=Path("data/live"))
    validate.add_argument("--report-id", required=True)
    sb = sub.add_parser("session-brief", help="Generate a dual-template (HTML + Markdown) degraded session brief")
    sb.add_argument("--workspace", type=Path, default=Path("data/live"))
    sb.add_argument("--report-type", choices=("pre_market", "post_market"), required=True)
    sb.add_argument("--session-date", required=True)
    sb.add_argument("--cutoff", default=None)
    sb.add_argument("--report-id", default=None)
    sb.add_argument("--run-id", default=None)
    sb.add_argument("--display-timezone", default="Asia/Shanghai")
    sb.add_argument("--supersedes", default=None)
    sb.add_argument("--synthetic-empty", action="store_true")
    sb_verify = sub.add_parser("verify-session-brief", help="Verify published dual-template session brief read-only")
    sb_verify.add_argument("--workspace", type=Path, default=Path("data/live"))
    sb_verify.add_argument("--report-id", required=True)
    sb_conflicts = sub.add_parser("inspect-session-brief-conflicts", help="Audit verified brief conflicts read-only")
    sb_conflicts.add_argument("--workspace", type=Path, default=Path("data/live"))
    sb_conflicts.add_argument("--report-id", required=True)
    sb_conflicts.add_argument("--format", choices=("json", "markdown"), default="json")
    sb_replay = sub.add_parser("replay-session-brief", help="Replay a verified dual-template session brief into a separate destination")
    sb_replay.add_argument("--workspace", type=Path, default=Path("data/live"))
    sb_replay.add_argument("--report-id", required=True)
    sb_replay.add_argument("--destination", type=Path, default=Path("out/replay-session"))
    backup = sub.add_parser("backup", help="Create a SQLite-consistent evidence backup at a new destination")
    backup.add_argument("--workspace", type=Path, default=Path("data/live"))
    backup.add_argument("--destination", type=Path, required=True)
    verify = sub.add_parser("verify-backup", help="Validate a backup without restoring it")
    verify.add_argument("--backup", type=Path, required=True)
    restore = sub.add_parser("restore", help="Restore a verified backup into a new workspace only")
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--destination", type=Path, required=True)
    for command in ("deepseek-check", "deepseek-smoke"):
        model = sub.add_parser(command, help="Inspect configuration or explicitly run one synthetic DeepSeek call")
        model.add_argument("--workspace", type=Path, default=Path("data/live"))
        if command == "deepseek-smoke":
            model.add_argument("--live", action="store_true", help="Explicitly allow the configured paid API call")
    ledger_bind = sub.add_parser("ledger-bind", help="Initialize or explicitly adopt a fixed workspace ledger")
    ledger_bind.add_argument("--workspace", type=Path, default=Path("data/live"))
    ledger_bind.add_argument("--adopt-existing", action="store_true")
    ledger_backup = sub.add_parser("ledger-backup", help="Snapshot a model budget ledger to a new directory")
    ledger_backup.add_argument("--ledger", type=Path, required=True)
    ledger_backup.add_argument("--destination", type=Path, required=True)
    ledger_verify = sub.add_parser("verify-ledger-backup", help="Verify a budget ledger snapshot read-only")
    ledger_verify.add_argument("--backup", type=Path, required=True)
    ledger_restore = sub.add_parser("restore-ledger", help="Restore a ledger snapshot as a new isolated copy")
    ledger_restore.add_argument("--backup", type=Path, required=True)
    ledger_restore.add_argument("--destination", type=Path, required=True)
    reconciliation = sub.add_parser("ledger-reconcile-preview", help="Compare an unverified statement read-only; never settle fees")
    reconciliation.add_argument("--workspace", type=Path, default=Path("data/live"))
    reconciliation.add_argument("--statement", type=Path, required=True)
    preflight = sub.add_parser("ledger-recovery-preflight", help="Compare a recovery candidate read-only; never switch production")
    preflight.add_argument("--workspace", type=Path, default=Path("data/live"))
    preflight.add_argument("--backup", type=Path, required=True)
    audit = sub.add_parser("ledger-audit-record", help="Explicitly append an unverified preview observation to a local audit journal")
    audit.add_argument("--workspace", type=Path, default=Path("data/live"))
    audit.add_argument("--statement", type=Path, required=True)
    audit.add_argument("--journal", type=Path, required=True)
    audit_verify = sub.add_parser("verify-ledger-audit", help="Check a local audit chain; no external trust or switch permission")
    audit_verify.add_argument("--journal", type=Path, required=True)
    for command in ("candidate-plan", "candidate-mock-run"):
        candidate = sub.add_parser(command, help="Plan or explicitly run bounded synthetic candidates with mock responses only")
        candidate.add_argument("--input", type=Path, required=True)
        candidate.add_argument("--cutoff", required=True)
        candidate.add_argument("--max-candidates", type=int, default=5)
        if command == "candidate-mock-run":
            candidate.add_argument("--workspace", type=Path, default=Path("out/candidate-mock"))
    evidence_candidates = sub.add_parser("evidence-candidate-plan", help="Read existing evidence versions and visibility receipts; no models or capture")
    evidence_candidates.add_argument("--workspace", type=Path, default=Path("data/live"))
    evidence_candidates.add_argument("--cutoff", required=True)
    evidence_candidates.add_argument("--max-candidates", type=int, default=5)
    evidence_candidates.add_argument("--include-synthetic", action="store_true")
    for command in ("freeze-evidence-candidates", "verify-evidence-candidates", "replay-evidence-candidates"):
        snapshot = sub.add_parser(command, help="Freeze or verify exact evidence inputs; no models or source refresh")
        snapshot.add_argument("--workspace", type=Path, default=Path("data/live"))
        if command == "freeze-evidence-candidates":
            snapshot.add_argument("--cutoff", required=True)
            snapshot.add_argument("--max-candidates", type=int, default=5)
            snapshot.add_argument("--include-synthetic", action="store_true")
        else:
            snapshot.add_argument("--manifest", type=Path, required=True)
        if command != "verify-evidence-candidates":
            snapshot.add_argument("--destination", type=Path, required=True)
    replay_verify = sub.add_parser("verify-candidate-replay", help="Verify a self-contained candidate replay offline")
    replay_verify.add_argument("--replay", type=Path, required=True)
    call_info = sub.add_parser("model-call-info", help="Read one bound model call summary; no model or settlement")
    call_info.add_argument("--workspace", type=Path, default=Path("data/live"))
    call_info.add_argument("--call-id", required=True)
    provider_preflight = sub.add_parser("provider-evidence-preflight", help="List supplier evidence gaps read-only; never verify or settle invoices")
    provider_preflight.add_argument("--workspace", type=Path, default=Path("data/live"))
    provider_preflight.add_argument("--call-id", required=True)
    receipt = sub.add_parser("compare-provider-receipt", help="Compare a local, unverified receipt claim")
    receipt.add_argument("--workspace", type=Path, required=True)
    receipt.add_argument("--call-id", required=True)
    receipt.add_argument("--claim", type=Path, required=True)
    sub.add_parser("hash-provider-response-id", help="Hash one provider response ID from redirected stdin")
    for exchange in ("sse", "szse"):
        market_audit = sub.add_parser(
            f"{exchange}-index-sample-audit",
            help=f"Audit a local index response against fixed {exchange.upper()} scheduled dates")
        market_audit.add_argument("--calendar", type=Path, required=True)
        market_audit.add_argument("--response", type=Path, required=True)
        market_audit.add_argument("--symbol", required=True)
        market_audit.add_argument("--start-date", required=True)
        market_audit.add_argument("--end-date", required=True)
        market_audit.add_argument("--explain-scope", action="store_true",
                                  help="Separate unexpected dates outside the range from unscheduled dates inside it")
    market_compare = sub.add_parser("compare-index-samples", help="Compare two local index samples against one schedule")
    market_compare.add_argument("--exchange", choices=("SSE", "SZSE"), required=True)
    for flag in ("--calendar", "--before", "--after"):
        market_compare.add_argument(flag, type=Path, required=True)
    for flag in ("--symbol", "--start-date", "--end-date"):
        market_compare.add_argument(flag, required=True)
    market_replay = sub.add_parser("create-synthetic-market-replay", help="Save a self-contained synthetic market replay")
    market_replay.add_argument("--input", type=Path, required=True)
    market_replay.add_argument("--destination", type=Path, required=True)
    market_verify = sub.add_parser("verify-synthetic-market-replay", help="Verify a saved synthetic market replay offline")
    market_verify.add_argument("--replay", type=Path, required=True)
    weekly_review = sub.add_parser("summarize-synthetic-week", help="Summarize local synthetic evaluation results")
    weekly_review.add_argument("--input", type=Path, required=True)
    weekly_review.add_argument("--week-monday", required=True)
    weekly_review.add_argument("--format", choices=("json", "markdown"), default="json")
    extraction_eval = sub.add_parser("evaluate-synthetic-extraction", help="Score local labeled synthetic extraction cases")
    extraction_eval.add_argument("--input", type=Path, required=True)
    extraction_eval.add_argument("--cutoff", required=True)
    extraction_eval.add_argument("--include-provenance", action="store_true",
                                 help="Include the SHA-256 of the input bytes and the applied UTC cutoff")
    extraction_eval.add_argument("--include-diagnostics", action="store_true",
                                 help="List the input positions of incorrect, invalid, and missing proposals")
    for command, help_text in (
        ("plan-synthetic-event-clusters", "Group local synthetic event candidates"),
        ("evaluate-synthetic-event-clusters", "Score exact candidates against labeled synthetic pairs"),
        ("adjudicate-synthetic-event-clusters", "Validate human decisions on synthetic title-review pairs"),
    ):
        event_clusters = sub.add_parser(command, help=help_text)
        event_clusters.add_argument("--input", type=Path, required=True)
        event_clusters.add_argument("--cutoff", required=True)
        if command == "evaluate-synthetic-event-clusters":
            event_clusters.add_argument("--include-title-review", action="store_true",
                                        help="Report labeled pairs added by the title review queue")
    ops_st = sub.add_parser("ops-status", help="Inspect workspace lock and run journal read-only")
    ops_st.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_st.add_argument("--now", default=None)
    ops_acq = sub.add_parser("ops-lock-acquire", help="Atomically acquire workspace single-instance run lock")
    ops_acq.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_acq.add_argument("--job", choices=("pre_market", "post_market", "collect_all", "manual_recovery"), required=True)
    ops_acq.add_argument("--run-id", required=True)
    ops_acq.add_argument("--ttl-seconds", type=int, default=900)
    ops_acq.add_argument("--now", default=None)
    ops_acq.add_argument("--lock-id", default=None)
    ops_acq.add_argument("--no-recover-expired", action="store_true")
    ops_rel = sub.add_parser("ops-lock-release", help="Release workspace single-instance run lock by owner lock_id")
    ops_rel.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_rel.add_argument("--lock-id", required=True)
    ops_rec = sub.add_parser("ops-record-run", help="Append one validated ops-run-record/0.1 entry to runs.jsonl")
    ops_rec.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_rec.add_argument("--input", type=Path, required=True)
    ops_plan = sub.add_parser("ops-plan-recovery", help="Plan missed pre/post market runs read-only; no auto execution")
    ops_plan.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_plan_src = ops_plan.add_mutually_exclusive_group(required=True)
    ops_plan_src.add_argument("--session-dates", default=None, help="Comma-separated YYYY-MM-DD dates")
    ops_plan_src.add_argument("--calendar-file", type=Path, default=None, help="JSON scheduled-session-snapshot/0.1 file")
    ops_plan.add_argument("--now", default=None)
    ops_plan.add_argument("--display-timezone", default="Asia/Shanghai")
    ops_plan.add_argument("--pre-market-local", default="08:30")
    ops_plan.add_argument("--post-market-local", default="16:30")
    ops_audit = sub.add_parser("ops-workspace-audit", help="Audit local workspace integrity read-only")
    ops_audit.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_audit.add_argument("--now", default=None)
    ops_audit_schedule = ops_audit.add_mutually_exclusive_group()
    ops_audit_schedule.add_argument("--session-dates", help="Comma-separated YYYY-MM-DD dates")
    ops_audit_schedule.add_argument("--calendar-file", type=Path, help="JSON scheduled-session-snapshot/0.1 file")
    ops_audit.add_argument("--display-timezone", default="Asia/Shanghai")
    ops_audit.add_argument("--pre-market-local", default="08:30")
    ops_audit.add_argument("--post-market-local", default="16:30")
    ops_audit.add_argument("--format", choices=("json", "markdown"), default="json")
    sub.add_parser("gate-readiness-preflight", help="Check local external-gate prerequisites read-only")
    sub.add_parser("assemble-gate-evidence", help="Assemble sanitized local gate evidence read-only")
    sub.add_parser("run-extraction-candidates", help="Run bounded extraction over frozen candidates")
    sub.add_parser("verify-extraction-run", help="Verify extraction output against frozen candidates read-only")
    sub.add_parser("verify-support-review", help="Verify a human support review against a frozen extraction run")
    sub.add_parser("evaluate-extraction-run", help="Evaluate a frozen extraction run against independent labels read-only")
    sub.add_parser("select-report-inputs", help="Select report inputs at a fixed UTC cutoff read-only")
    sub.add_parser("validate-report-citations", help="Check a report draft's citations before publication read-only")
    sub.add_parser("publish-dual-report", help="Publish a citation-checked HTML and Markdown report")
    sub.add_parser("verify-dual-report", help="Verify an archived dual-format report read-only")
    sub.add_parser("freeze-evaluation-protocol", help="Validate and hash an evaluation protocol")
    sub.add_parser("commit-prediction", help="Seal a prediction in the independent review ledger")
    sub.add_parser("verify-prediction-ledger", help="Verify the independent prediction ledger read-only")
    ops_tpl = sub.add_parser("ops-render-task-template", help="Render dry-run Windows Task Scheduler XML template; never installs")
    ops_tpl.add_argument("--job", choices=("pre_market", "post_market"), required=True)
    ops_tpl.add_argument("--task-name", required=True)
    ops_tpl.add_argument("--trigger-time", required=True)
    ops_tpl.add_argument("--display-timezone", default="Asia/Shanghai")
    ops_tpl.add_argument("--workspace-rel", default="data/live")
    ops_tpl.add_argument("--start-date", default="2026-11-24")
    ops_tpl.add_argument("--output", type=Path, default=None)
    ops_run = sub.add_parser("ops-run-session-brief", help="Lock-guarded offline session-brief render, verify, and run-journal append")
    ops_run.add_argument("--workspace", type=Path, default=Path("data/live"))
    ops_run.add_argument("--report-type", choices=("pre_market", "post_market"), required=True)
    ops_run.add_argument("--session-date", required=True)
    ops_run.add_argument("--cutoff", default=None)
    ops_run.add_argument("--run-id", default=None)
    ops_run.add_argument("--report-id", default=None)
    ops_run.add_argument("--scheduled-for", default=None)
    ops_run.add_argument("--display-timezone", default="Asia/Shanghai")
    ops_run.add_argument("--supersedes", default=None)
    ops_run.add_argument("--synthetic-empty", action="store_true")
    ops_run.add_argument("--retrospective-catchup", action="store_true")
    ops_run.add_argument("--ttl-seconds", type=int, default=900)
    ops_run.add_argument("--now", default=None)
    ops_run.add_argument("--lock-id", default=None)
    ops_run.add_argument("--no-recover-expired", action="store_true")
    if audit_command:
        try:
            args, extra = parser.parse_known_args(argv)
        except ValueError:
            return _workspace_audit_failure()
        return _workspace_audit_failure() if extra else _workspace_audit_command(args)
    if conflict_command:
        try:
            args, extra = parser.parse_known_args(argv)
        except ValueError:
            return _conflict_failure()
        return _conflict_failure() if extra else _inspect_conflicts_command(args)
    args = parser.parse_args(argv)
    try:
        if args.command == "ops-run-session-brief":
            result = run_guarded_session_brief(
                args.workspace,
                report_type=args.report_type,
                market_session_date=args.session_date,
                cutoff=args.cutoff or now(),
                run_id=args.run_id,
                report_id=args.report_id,
                scheduled_for=args.scheduled_for,
                display_timezone=args.display_timezone,
                supersedes_report_id=args.supersedes,
                default_synthetic=args.synthetic_empty,
                retrospective_catchup=args.retrospective_catchup,
                ttl_seconds=args.ttl_seconds,
                now_utc=args.now,
                lock_id=args.lock_id,
                recover_expired=not args.no_recover_expired,
            )
            print(json.dumps(result, ensure_ascii=False))
            if result["status"] == "degraded":
                return 0
            if result["status"] == "skipped_locked":
                return 2
            return 1
        if args.command == "ops-status":
            print(json.dumps(read_ops_status(args.workspace, now_utc=args.now), ensure_ascii=False))
            return 0
        if args.command == "ops-lock-acquire":
            result = acquire_run_lock(
                args.workspace,
                job_name=args.job,
                run_id=args.run_id,
                ttl_seconds=args.ttl_seconds,
                now_utc=args.now,
                lock_id=args.lock_id,
                recover_expired=not args.no_recover_expired,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["acquired"] else 2
        if args.command == "ops-lock-release":
            print(json.dumps(release_run_lock(args.workspace, lock_id=args.lock_id), ensure_ascii=False))
            return 0
        if args.command == "ops-record-run":
            raw = _read_local_sample_file(args.input, limit=65_536, role="ops_run_record")
            try:
                payload = _strict_loads(raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("ops_run_record_invalid") from None
            print(json.dumps(record_ops_run(args.workspace, payload), ensure_ascii=False))
            return 0
        if args.command == "ops-plan-recovery":
            if args.calendar_file is not None:
                raw = _read_local_sample_file(args.calendar_file, limit=262_144, role="ops_calendar_file")
                try:
                    scheduled = _strict_loads(raw.decode("utf-8"))
                except (ModelError, UnicodeError):
                    raise ValueError("ops_calendar_file_invalid") from None
            else:
                scheduled = [part.strip() for part in args.session_dates.split(",") if part.strip()]
            result = plan_missed_runs(
                args.workspace,
                scheduled_dates=scheduled,
                now_utc=args.now,
                display_timezone=args.display_timezone,
                pre_market_local=args.pre_market_local,
                post_market_local=args.post_market_local,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "ops-render-task-template":
            result = render_windows_task_template(
                job_name=args.job,
                task_name=args.task_name,
                trigger_local_time=args.trigger_time,
                display_timezone=args.display_timezone,
                workspace_rel=args.workspace_rel,
                start_date=args.start_date,
                output_path=args.output,
            )
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in {"create-synthetic-market-replay", "verify-synthetic-market-replay"}:
            result = (create_market_replay(args.input, args.destination)
                      if args.command == "create-synthetic-market-replay"
                      else verify_market_replay(args.replay))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "provider-evidence-preflight":
            print(json.dumps(preflight_provider_evidence(args.workspace, args.call_id), ensure_ascii=False))
            return 0
        if args.command == "compare-provider-receipt":
            raw = _read_local_sample_file(args.claim, limit=16 * 1024, role="provider_receipt_claim")
            try:
                claim = _strict_loads(raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("provider_receipt_claim_invalid") from None
            print(json.dumps(compare_provider_receipt(args.workspace, args.call_id, claim), ensure_ascii=False))
            return 0
        if args.command == "hash-provider-response-id":
            print(json.dumps(_hash_provider_response_id()))
            return 0
        if args.command == "model-call-info":
            print(json.dumps(inspect_model_call(args.workspace, args.call_id), ensure_ascii=False))
            return 0
        if args.command in ("freeze-evidence-candidates", "verify-evidence-candidates",
                            "replay-evidence-candidates", "verify-candidate-replay"):
            if args.command == "freeze-evidence-candidates":
                result = freeze_candidate_snapshot(args.workspace, args.destination, args.cutoff,
                                                   args.max_candidates, include_synthetic=args.include_synthetic)
            elif args.command == "verify-evidence-candidates":
                result = verify_candidate_snapshot_file(args.workspace, args.manifest)
            elif args.command == "replay-evidence-candidates":
                result = replay_candidate_snapshot(args.workspace, args.manifest, args.destination)
            else:
                result = verify_candidate_replay(args.replay)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in {"plan-synthetic-event-clusters", "evaluate-synthetic-event-clusters",
                            "adjudicate-synthetic-event-clusters"}:
            raw = _read_local_sample_file(args.input, limit=1_048_576, role="synthetic_event_cluster_input")
            try:
                payload = _strict_loads(raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("synthetic_event_cluster_input_invalid") from None
            if args.command == "evaluate-synthetic-event-clusters":
                if type(payload) is not dict or payload.keys() != {"bundles", "labels"}:
                    raise ValueError("synthetic_event_cluster_evaluation_invalid")
                result = evaluate_synthetic_event_clusters(
                    payload["bundles"], payload["labels"], cutoff=args.cutoff,
                    include_title_review=args.include_title_review,
                )
            elif args.command == "adjudicate-synthetic-event-clusters":
                if type(payload) is not dict or payload.keys() != {"bundles", "decisions"}:
                    raise ValueError("synthetic_event_cluster_adjudication_invalid")
                result = adjudicate_synthetic_event_clusters(payload["bundles"], payload["decisions"],
                                                            cutoff=args.cutoff)
            else:
                result = plan_synthetic_event_clusters(payload, cutoff=args.cutoff)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command == "evaluate-synthetic-extraction":
            raw = _read_local_sample_file(args.input, limit=1_048_576, role="synthetic_extraction_input")
            try:
                cases = _strict_loads(raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("synthetic_extraction_input_invalid") from None
            report = evaluate_synthetic_extraction(cases, cutoff=args.cutoff,
                                                   include_diagnostics=args.include_diagnostics)
            if args.include_provenance:
                report["provenance"] = {"input_sha256": sha256(raw).hexdigest(), "cutoff": args.cutoff}
            print(json.dumps(report, ensure_ascii=False))
            return 0
        if args.command == "summarize-synthetic-week":
            raw = _read_local_sample_file(args.input, limit=1_048_576, role="weekly_review_input")
            try:
                results = _strict_loads(raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("weekly_review_input_invalid") from None
            summary = summarize_synthetic_week(results, week_monday=args.week_monday)
            if args.format == "markdown":
                print(render_synthetic_week_markdown(summary))
            else:
                print(json.dumps(summary, ensure_ascii=False))
            return 0
        if args.command in {"sse-index-sample-audit", "szse-index-sample-audit", "compare-index-samples"}:
            calendar_raw = _read_local_sample_file(args.calendar, limit=262_144, role="market_sample_file")
            try:
                calendar = _strict_loads(calendar_raw.decode("utf-8"))
            except (ModelError, UnicodeError):
                raise ValueError("market_sample_calendar_invalid") from None
            if args.command == "compare-index-samples":
                result = compare_index_samples(
                    _read_local_sample_file(args.before, limit=262_144, role="market_sample_before"),
                    _read_local_sample_file(args.after, limit=262_144, role="market_sample_after"),
                    calendar, exchange=args.exchange, symbol=args.symbol,
                    start_date=args.start_date, end_date=args.end_date,
                )
                print(json.dumps(result, ensure_ascii=False))
                return 2 if result["status"] == "coverage_incomplete" else 0
            audit = audit_sse_index_sample if args.command == "sse-index-sample-audit" else audit_szse_index_sample
            result = audit(
                _read_local_sample_file(args.response, limit=262_144, role="market_sample_file"), calendar, symbol=args.symbol,
                start_date=args.start_date, end_date=args.end_date, explain_scope=args.explain_scope)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["audit"]["status"] == "complete" else 2
        if args.command == "evidence-candidate-plan":
            print(json.dumps(plan_evidence_candidates(args.workspace, args.cutoff, args.max_candidates,
                                                      include_synthetic=args.include_synthetic), ensure_ascii=False))
            return 0
        if args.command in ("candidate-plan", "candidate-mock-run"):
            result = _candidate_command(args)
            print(json.dumps(result, ensure_ascii=False))
            return 1 if result.get("status") == "stopped" else 0
        if args.command == "verify-ledger-audit":
            print(json.dumps(verify_audit_journal(args.journal), ensure_ascii=False))
            return 0
        if args.command == "ledger-audit-record":
            try:
                root = args.workspace.resolve()
                journal = args.journal.resolve()
                roles = (args.statement, root / "llm-state.db", root / "llm-binding.json")
                if journal.is_relative_to(root) or any(
                        journal == path.resolve() or (journal.exists() and path.exists() and journal.samefile(path))
                        for path in roles):
                    raise ValueError("ledger_audit_path_conflict")
            except OSError:
                raise ValueError("ledger_audit_path_error") from None
            observation = prepare_audit_observation(args.workspace, args.statement)
            print(json.dumps(append_observation(args.journal, observation), ensure_ascii=False))
            return 0
        if args.command in ("ledger-reconcile-preview", "ledger-recovery-preflight"):
            result = (preview_reconciliation(args.workspace, args.statement)
                      if args.command == "ledger-reconcile-preview"
                      else preflight_ledger_recovery(args.workspace, args.backup))
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in ("deepseek-check", "deepseek-smoke", "ledger-bind", "ledger-backup", "verify-ledger-backup", "restore-ledger"):
            if args.command.startswith("deepseek-"):
                result = _deepseek_command(args)
            elif args.command == "ledger-bind":
                result = ensure_workspace_ledger(args.workspace, adopt_existing=args.adopt_existing)
            elif args.command == "ledger-backup":
                result = create_ledger_backup(args.ledger, args.destination)
            elif args.command == "verify-ledger-backup":
                result = verify_ledger_backup(args.backup)
            else:
                result = restore_ledger_backup(args.backup, args.destination)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command in ("backup", "verify-backup", "restore"):
            if args.command == "backup":
                result = create_backup(args.workspace, args.destination)
            elif args.command == "verify-backup":
                result = verify_backup(args.backup)
            else:
                result = restore_backup(args.backup, args.destination)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.command not in ("demo", "collect-fed", "collect-nbs", "collect-all") and not (args.workspace / "market.db").exists():
            raise ValueError("workspace_database_missing")
        db = sqlite3.connect((args.workspace / "market.db").resolve().as_uri() + "?mode=ro", uri=True) if args.command in ("validate-report", "verify-session-brief") else connect(args.workspace / "market.db")
        try:
            if args.command == "demo":
                fixture = args.fixture.read_text(encoding="utf-8") if args.fixture else files("market_intel").joinpath("fixtures/demo.json").read_text(encoding="utf-8")
                ingest_fixture(db, json.loads(fixture), args.workspace)
                path = render(db, args.workspace, "2026-11-06T00:30:00Z", "demo_A_pre_v3")
                result = {"status": "degraded", "synthetic": True, "report": str((path / "brief.html").resolve())}
            elif args.command == "collect-all":
                result = collect_all(db, args.workspace, limit=args.limit, transport=args.transport)
            elif args.command in ("collect-fed", "collect-nbs"):
                result = collect_source(db, args.workspace, source=args.command.split("-")[1], limit=args.limit, transport=args.transport)
            elif args.command == "resume":
                result = collect_all(db, args.workspace, limit=args.limit, resume=True) if args.source == "all" else collect_source(db, args.workspace, source=args.source, limit=args.limit, resume=True)
            elif args.command == "brief":
                path = render(db, args.workspace, args.cutoff or now(), args.report_id or "source_" + uuid4().hex, report_kind="source_snapshot")
                result = {"status": "degraded", "report": str((path / "brief.html").resolve())}
            elif args.command == "replay":
                path = replay_report(db, args.workspace, args.report_id, args.destination)
                result = {"status": "replayed", "report": str((path / "brief.html").resolve())}
            elif args.command == "validate-report":
                result = verify_report(db, args.workspace, args.report_id)
            elif args.command == "session-brief":
                path = render_session_brief(
                    db,
                    args.workspace,
                    cutoff=args.cutoff or now(),
                    report_id=args.report_id or f"{args.report_type}_{uuid4().hex}",
                    report_type=args.report_type,
                    market_session_date=args.session_date,
                    run_id=args.run_id,
                    display_timezone=args.display_timezone,
                    supersedes_report_id=args.supersedes,
                    default_synthetic=args.synthetic_empty,
                )
                manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
                result = {
                    "status": manifest["status"],
                    "report_id": manifest["report_id"],
                    "run_id": manifest["run_id"],
                    "report_type": manifest["report_type"],
                    "market_session_date": manifest["market_session_date"],
                    "is_synthetic": manifest["is_synthetic"],
                    "supersedes_report_id": manifest["supersedes_report_id"],
                    "html": str((path / "brief.html").resolve()),
                    "markdown": str((path / "brief.md").resolve()),
                    "manifest": str((path / "manifest.json").resolve()),
                }
            elif args.command == "verify-session-brief":
                result = verify_session_brief(db, args.workspace, args.report_id)
            elif args.command == "replay-session-brief":
                path = replay_session_brief(db, args.workspace, args.report_id, args.destination)
                result = {
                    "status": "replayed",
                    "report_id": args.report_id,
                    "html": str((path / "brief.html").resolve()),
                    "markdown": str((path / "brief.md").resolve()),
                    "manifest": str((path / "manifest.json").resolve()),
                }
            else:
                result = {"schema_version": db.execute("PRAGMA user_version").fetchone()[0], "counts": {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ("raw_items", "event_versions", "evidence")}}
                result["sources"] = {key: checkpoint(db, value["id"]) for key, value in SOURCES.items()}
        finally:
            db.close()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "failed", "error_type": type(exc).__name__, "reason": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if result.get("status") == "failed":
        return 1
    if any(source.get("status") == "failed" for source in result.get("sources", []) if isinstance(source, dict)):
        return 2
    return 0
