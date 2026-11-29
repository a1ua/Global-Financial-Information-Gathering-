"""Offline developer checks for the Batch49 readiness and evidence commands."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.external_gates import (
    validate_external_gate_evidence,
    validate_external_gate_preflight,
)
from market_intel.contracts.scheduled_sessions import compile_scheduled_sessions
from market_intel.llm import ModelClient, ModelError, ModelResponse, Policy
from market_intel.llm.binding import ensure_workspace_ledger
from market_intel.llm.deepseek import DeepSeekTransport
from market_intel.ops.external_gates import (
    assemble_external_gate_evidence,
    preflight_external_gates,
    render_external_gate_evidence_markdown,
)
from test_deepseek import FakeOpener, FakeResponse, completion
from test_market_sample_audit import calendar, response
from test_model_call_info import REQUEST


NOW = "2026-11-10T23:59:00Z"
STAMP = datetime(2026, 11, 10, 23, 59, tzinfo=timezone.utc)
KEY_NAME = "DEEPSEEK_API_KEY"
KEY = "fixturePrivateKeyCanaryOmega"
PROVIDER_ID = "fixture-provider-original-id-canary-zeta"
ROOT_MARKER = "private-gate-workspace-canary"
PRICE = 81234.56789
GAPS = ["actual_session_open_arrival_semantics", "historical_revision_retention_terms",
        "live_license_scope_signoff"]


class _EnvironmentProbe:
    def __init__(self, value=None, *, allow_key=False):
        self.value = value
        self.allow_key = allow_key
        self.reads = []

    def __getitem__(self, name):
        self.reads.append(name)
        if not self.allow_key or name != KEY_NAME:
            raise AssertionError("unexpected environment read")
        if self.value is None:
            raise KeyError(name)
        return self.value

    def get(self, name, default=None):
        try:
            return self[name]
        except KeyError:
            return default

    def __contains__(self, name):
        return self.get(name) is not None


def _snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in (root, *root.rglob("*"))
    }


class ExternalGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = self.temp / (ROOT_MARKER + " # % 中")
        self.workspace.mkdir()
        self.ledger = self.workspace / "llm-state.db"

    def _cli(self, command, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([command, *map(str, args)])
        return code, stdout.getvalue(), stderr.getvalue()

    def _result(self, command, args, *, code=0):
        actual, stdout, stderr = self._cli(command, *args)
        self.assertEqual(actual, code, stderr)
        self.assertEqual(stderr, "")
        return json.loads(stdout)

    def _assert_invalid_cli(self, command, *args):
        code, stdout, stderr = self._cli(command, *args)
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIsInstance(json.loads(stderr), dict)
        self._assert_private(stderr)
        return stderr

    def _assert_private(self, output):
        for canary in (ROOT_MARKER, KEY, "fixturePrivateKey", "CanaryOmega", PROVIDER_ID,
                       "private-provider-message", "private-output-marker", "private-input-marker", str(PRICE)):
            self.assertNotIn(canary, output)

    def _preflight(self, **kwargs):
        return preflight_external_gates(self.workspace, now_utc=NOW, **kwargs)

    def _market_files(self, exchange="SSE", *days):
        source = calendar()
        symbol = "000300.SH"
        if exchange == "SZSE":
            source.update(calendar_id="szse.batch49.fixture", exchange=exchange,
                          source_urls=["https://www.szse.cn/example/calendar"])
            symbol = "399300.SZ"
        calendar_file = self.workspace / f"{exchange}-calendar.json"
        calendar_file.write_text(json.dumps(source), encoding="utf-8")
        sample = self.workspace / f"{exchange}-sample.json"
        sample.write_bytes(response(*days, symbol=symbol))
        return dict(market_exchange=exchange, calendar_file=calendar_file, sample_file=sample,
                    symbol=symbol, start_date="2026-10-07", end_date="2026-10-09")

    @staticmethod
    def _market_cli(scope):
        return [item for key, value in scope.items() for item in ("--" + key.replace("_", "-"), value)]

    def _client(self, transport, **policy_overrides):
        policy = dict(enabled=True, max_retries=0, daily_tokens=100_000, budget_currency="CNY",
                      daily_micro_units=10_000_000, input_micro_units_per_million_tokens=2_000_000,
                      output_micro_units_per_million_tokens=8_000_000)
        policy.update(policy_overrides)
        return ModelClient(self.ledger, Policy(**policy), transport, clock=lambda: STAMP)

    def _call(self):
        ensure_workspace_ledger(self.workspace)
        raw = completion(id=PROVIDER_ID, choices=[{"finish_reason": "stop", "message": {
            "role": "assistant", "content": '{"label":"private-output-marker"}'}}])
        transport = DeepSeekTransport("offline-transport-fixture", opener=FakeOpener(FakeResponse(raw)))
        client = self._client(transport, provider="deepseek", model="deepseek-flash", max_input_tokens=16_384)
        return client.generate({"text": "private-input-marker"}, **REQUEST).call_id

    def _receipt(self, call_id):
        claim = self.workspace / "claim with spaces #.json"
        claim.write_text(json.dumps({
            "schema_version": "provider-receipt-claim/0.1", "call_id": call_id,
            "response_id_sha256": sha256(PROVIDER_ID.encode()).hexdigest(), "provider": "deepseek",
            "model": "deepseek-flash", "utc_day": NOW[:10], "currency": "CNY", "input_tokens": 20,
            "output_tokens": 8, "billed_micro_units": 104,
        }, indent=2) + "\n", encoding="utf-8")
        return claim

    def test_default_preflight_never_reads_environment_or_initializes_ledger(self):
        before = _snapshot(self.workspace)
        env = _EnvironmentProbe()
        with patch.object(os, "environ", env), patch("sqlite3.connect", side_effect=AssertionError("no ledger")):
            report = self._preflight()
        observed = report["nlp01_deepseek"]
        self.assertFalse(report["overall_ready"])
        self.assertEqual(observed["ledger_status"], "uninitialized")
        self.assertEqual(observed["blocking_reasons"], ["key_env_not_checked", "ledger_not_initialized"])
        self.assertIs(observed["key_env_checked"], False)
        self.assertIsNone(observed["key_env_present"])
        self.assertIsNone(observed["key_format_valid"])
        self.assertEqual(env.reads, [])
        self.assertEqual(_snapshot(self.workspace), before)

    def test_unbound_legacy_and_schema3_are_detected_without_migration(self):
        binding = ensure_workspace_ledger(self.workspace)
        (self.workspace / "llm-binding.json").unlink()
        report = self._preflight()
        nlp = report["nlp01_deepseek"]
        self.assertEqual(nlp["ledger_status"], "unbound")
        self.assertEqual(nlp["ledger_id"], binding["ledger_id"])
        self.assertIn("ledger_unbound_adoption_required", nlp["blocking_reasons"])
        self.assertNotIn("ledger_schema3_required", nlp["blocking_reasons"])
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("DROP TABLE ledger_identity")
            db.execute("PRAGMA user_version=2")
        before = _snapshot(self.workspace)
        legacy = self._preflight()["nlp01_deepseek"]
        self.assertEqual(legacy["ledger_status"], "unbound")
        self.assertIsNone(legacy["ledger_id"])
        self.assertIn("ledger_schema3_required", legacy["blocking_reasons"])
        self.assertEqual(_snapshot(self.workspace), before)

    def test_bound_preflight_explicit_key_check_only_reports_format_and_presence(self):
        ensure_workspace_ledger(self.workspace)
        args = ("--workspace", self.workspace, "--now", NOW, "--check-key-env")
        cases = ((None, False, False, "deepseek_key_missing"),
                 (KEY + " ", True, False, "deepseek_key_format_invalid"),
                 (KEY + "\x7f", True, False, "deepseek_key_format_invalid"),
                 (KEY + "钥", True, False, "deepseek_key_format_invalid"),
                 (KEY + "z" * 4096, True, False, "deepseek_key_format_invalid"),
                 (KEY, True, True, None))
        before = _snapshot(self.workspace)
        for value, present, valid, blocked_by in cases:
            with self.subTest(reason=blocked_by), patch.object(os, "environ", _EnvironmentProbe(value, allow_key=True)):
                code, stdout, stderr = self._cli("gate-readiness-preflight", *args)
                self.assertEqual(code, 2 if blocked_by else 0)
                self.assertEqual(stderr, "")
                self._assert_private(stdout + stderr)
                report = json.loads(stdout)
                nlp = report["nlp01_deepseek"]
                self.assertEqual(nlp["ledger_status"], "bound_ok")
                self.assertIs(nlp["key_env_present"], present)
                self.assertIs(nlp["key_format_valid"], valid)
                self.assertEqual(nlp["blocking_reasons"], [blocked_by] if blocked_by else [])
                self.assertIs(report["overall_ready"], not blocked_by)
        self.assertEqual(_snapshot(self.workspace), before)

    def test_restore_marker_blocks_a_bound_ledger(self):
        ensure_workspace_ledger(self.workspace)
        marker = self.workspace / "ledger-backup-manifest.json"
        marker.write_text("{}", encoding="utf-8")
        before = _snapshot(self.workspace)
        with patch.object(os, "environ", _EnvironmentProbe(KEY, allow_key=True)):
            nlp = self._preflight(check_key_env=True)["nlp01_deepseek"]
        self.assertTrue(nlp["isolated_backup_marker_present"])
        self.assertIn("isolated_restore_not_live", nlp["blocking_reasons"])
        self.assertFalse(nlp["ready_for_controlled_smoke"])
        self.assertEqual(_snapshot(self.workspace), before)

    def test_ledger_wal_and_hot_sidecar_bar_all_sqlite_opens(self):
        call_id = self._call()
        for mode in ("wal", "journal", "shm", "short_header"):
            with self.subTest(mode=mode):
                original = self.ledger.read_bytes()
                sidecar = Path(str(self.ledger) + "-" + mode)
                if mode == "wal":
                    with closing(sqlite3.connect(self.ledger)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                elif mode == "short_header":
                    self.ledger.write_bytes(original[:99])
                else:
                    sidecar.write_bytes(b"synthetic unreadable sidecar")
                before = _snapshot(self.workspace)
                try:
                    with patch("sqlite3.connect", side_effect=AssertionError("unsafe ledger opened")):
                        nlp = self._preflight()["nlp01_deepseek"]
                        self.assertEqual(nlp["ledger_status"], "binding_error" if mode == "short_header"
                                         else "unsupported_journal_mode")
                        self._assert_invalid_cli("assemble-gate-evidence", "--workspace", self.workspace,
                                                 "--call-id", call_id, "--now", NOW)
                    self.assertEqual(_snapshot(self.workspace), before)
                finally:
                    if mode in {"wal", "short_header"}:
                        self.ledger.write_bytes(original)
                    else:
                        sidecar.unlink()

    def test_consumption_distinguishes_success_failure_pending_and_utc_day(self):
        ensure_workspace_ledger(self.workspace)
        client = self._client(lambda *_: ModelResponse('{"label":"ok"}', 20, 8))
        client.generate({"attempt": "finished"}, **REQUEST)

        def abort_request(error):
            def abort(*_):
                raise error
            return abort

        for state, error in (("failed", TimeoutError()), ("pending", KeyboardInterrupt())):
            client.transport = abort_request(error)
            with self.assertRaises((ModelError, KeyboardInterrupt)):
                client.generate({"attempt": state}, **REQUEST)
        with closing(sqlite3.connect(self.ledger)) as db:
            reserved = db.execute("SELECT SUM(reserved_cost), SUM(reserved_tokens) FROM calls "
                                  "WHERE status IN ('failed', 'pending')").fetchone()
        with patch.object(os, "environ", _EnvironmentProbe(KEY, allow_key=True)):
            result = self._preflight(check_key_env=True)["nlp01_deepseek"]
            next_day = preflight_external_gates(self.workspace, now_utc="2026-11-11T00:00:00Z",
                                                check_key_env=True)["nlp01_deepseek"]
        self.assertEqual(result["blocking_reasons"], ["pending_calls_present"])
        budget = result["budget"]
        self.assertEqual(budget["consumed_micro_units"], 104 + reserved[0])
        self.assertEqual(budget["remaining_micro_units"], 10_000_000 - 104 - reserved[0])
        self.assertEqual(budget["consumed_tokens"], 28 + reserved[1])
        self.assertEqual(budget["remaining_tokens"], 100_000 - 28 - reserved[1])
        for status in ("failed", "pending", "succeeded"):
            self.assertEqual(budget[f"day_{status}_calls"], 1)
        self.assertTrue(next_day["ready_for_controlled_smoke"])
        self.assertEqual(next_day["budget"]["consumed_micro_units"], 0)
        self.assertEqual(next_day["budget"]["day_pending_calls"], 0)

    def test_budget_exhaustion_keeps_failed_reservation_and_blocks(self):
        ensure_workspace_ledger(self.workspace)

        def timeout(*_):
            raise TimeoutError

        client = self._client(timeout, max_output_tokens=100, input_micro_units_per_million_tokens=1,
                              output_micro_units_per_million_tokens=99_999_990_000)
        with self.assertRaises(ModelError):
            client.generate({"charged": "full synthetic reservation"}, **REQUEST)
        with patch.object(os, "environ", _EnvironmentProbe(KEY, allow_key=True)):
            nlp = self._preflight(check_key_env=True)["nlp01_deepseek"]
        self.assertFalse(nlp["ready_for_controlled_smoke"])
        self.assertEqual(nlp["budget"]["consumed_micro_units"], 10_000_000)
        self.assertEqual(nlp["budget"]["remaining_micro_units"], 0)
        self.assertEqual(nlp["budget"]["day_failed_calls"], 1)
        self.assertEqual(nlp["blocking_reasons"], ["daily_budget_exhausted"])

    def test_market_complete_and_incomplete_for_both_exchanges(self):
        for exchange in ("SSE", "SZSE"):
            with self.subTest(exchange=exchange):
                scope = self._market_files(exchange, "20261008", "20261009")
                args = ("--workspace", self.workspace, "--now", NOW, "--skip-nlp01", *self._market_cli(scope))
                with patch.object(os, "environ", _EnvironmentProbe()):
                    complete = self._result("gate-readiness-preflight", args)
                self.assertTrue(complete["overall_ready"])
                self.assertFalse(complete["nlp01_deepseek"]["evaluated"])
                market = complete["mkt01_market"]
                self.assertEqual(market["sample_audit_status"], "complete")
                self.assertEqual(market["blocking_reasons"], [])
                self.assertEqual(market["remaining_acceptance_gaps"], GAPS)
                snapshot = compile_scheduled_sessions(json.loads(scope["calendar_file"].read_bytes()))
                self.assertEqual(market["calendar_snapshot_sha256"], snapshot["snapshot_sha256"])
                scope["sample_file"].write_bytes(response("20261009", symbol=scope["symbol"]))
                incomplete = self._result("gate-readiness-preflight", args, code=2)["mkt01_market"]
                self.assertEqual(incomplete["sample_audit_status"], "incomplete")
                self.assertEqual(incomplete["blocking_reasons"], ["sample_coverage_incomplete"])

    def test_invalid_sample_and_calendar_and_missing_sample_report_blockers(self):
        scope = self._market_files("SSE", "20261008", "20261009")
        sample = scope.pop("sample_file")
        calendar_only = self._preflight(evaluate_nlp01=False, **scope)["mkt01_market"]
        self.assertEqual(calendar_only["calendar_status"], "valid")
        self.assertEqual(calendar_only["blocking_reasons"], ["sample_not_provided"])
        sample.write_bytes(b'{"unexpected":"private-provider-message"}')
        invalid = self._preflight(evaluate_nlp01=False, sample_file=sample, **scope)["mkt01_market"]
        self.assertEqual(invalid["sample_audit_status"], "invalid")
        self.assertEqual(invalid["blocking_reasons"], ["sample_invalid"])
        self.assertEqual(invalid["response_sha256"], sha256(sample.read_bytes()).hexdigest())
        scope["calendar_file"].write_text("{}", encoding="utf-8")
        bad_calendar = self._preflight(evaluate_nlp01=False, **scope)["mkt01_market"]
        self.assertEqual(bad_calendar["calendar_status"], "invalid")
        self.assertIsNone(bad_calendar["calendar_snapshot_sha256"])
        self.assertIn("calendar_invalid", bad_calendar["blocking_reasons"])

    def test_market_revisions_export_dates_and_counts_without_ohlc(self):
        scope = self._market_files("SSE", "20261008", "20261009")
        raw = scope["sample_file"].read_bytes()
        after = self.workspace / "sample-after.json"
        changed = json.loads(raw)
        changed["data"]["items"][1][2:] = [PRICE, PRICE + 2, PRICE - 1, PRICE + 1]
        for status, contents, dates in (
            ("unchanged", raw + b" ", []),
            ("changed", json.dumps(changed).encode(), ["2026-10-09"]),
            ("coverage_incomplete", response("20261009"), []),
        ):
            with self.subTest(status=status):
                after.write_bytes(contents)
                before = _snapshot(self.workspace)
                report = assemble_external_gate_evidence(now_utc=NOW, sample_after_file=after, **scope)
                self.assertEqual(report["mkt01_evidence"]["revision_comparison"], {
                    "after_response_sha256": sha256(contents).hexdigest(), "status": status,
                    "changed_sessions_count": len(dates), "changed_dates": dates,
                })
                self._assert_private(json.dumps(report) + render_external_gate_evidence_markdown(report))
                self.assertEqual(_snapshot(self.workspace), before)

    def test_market_scope_diagnostics_only_keep_the_dates_and_counts(self):
        scope = self._market_files("SSE", "20261009", "20261009", "20261007", "20261012")
        market = assemble_external_gate_evidence(now_utc=NOW, **scope)["mkt01_evidence"]
        self.assertEqual(market["coverage_status"], "incomplete")
        self.assertEqual(market["expected_sessions_count"], 2)
        self.assertEqual(market["missing_sessions_count"], 1)
        self.assertEqual(market["duplicate_sessions_count"], 1)
        self.assertEqual(market["unexpected_sessions_count"], 2)
        self.assertEqual(market["scope_diagnostics"], {"outside_requested_range": ["2026-10-12"],
                                                       "inside_range_not_scheduled": ["2026-10-07"]})

    def test_combined_cli_receipt_and_revision_outputs_are_read_only_and_sanitized(self):
        call_id = self._call()
        receipt = self._receipt(call_id)
        scope = self._market_files("SZSE", "20261008", "20261009")
        after = self.workspace / "second-ohlc-sample.json"
        raw = json.loads(scope["sample_file"].read_bytes())
        raw["data"]["items"][0][2:] = [PRICE, PRICE + 2, PRICE - 1, PRICE + 1]
        after.write_bytes(json.dumps(raw).encode())
        args = ("--workspace", self.workspace, "--call-id", call_id, "--receipt-claim", receipt,
                "--sample-after-file", after, "--now", NOW, *self._market_cli(scope))
        before = _snapshot(self.workspace)
        with (patch.object(os, "environ", _EnvironmentProbe(KEY)),
              patch.object(DeepSeekTransport, "__call__", side_effect=AssertionError("model was called")),
              patch("socket.create_connection", side_effect=AssertionError("network was called"))):
            evidence = self._result("assemble-gate-evidence", args)
            code, markdown, stderr = self._cli("assemble-gate-evidence", *args, "--format", "markdown")
        self.assertEqual((code, stderr), (0, ""))
        self.assertTrue(evidence["read_only"])
        for flag in ("network_called", "model_called", "invoice_verified", "settlement_allowed", "switch_allowed"):
            self.assertIs(evidence[flag], False)
        nlp = evidence["nlp01_evidence"]
        self.assertEqual(nlp["call_id"], call_id)
        self.assertEqual(nlp["response_id_sha256"], sha256(PROVIDER_ID.encode()).hexdigest())
        self.assertEqual(nlp["receipt_comparison"], {
            "claim_sha256": sha256(receipt.read_bytes()).hexdigest(), "status": "unverified_comparison",
            "missing_local_fields": [], "mismatched_fields": [], "amount_comparison": "configured_estimate_only",
        })
        self.assertEqual(evidence["mkt01_evidence"]["revision_comparison"]["status"], "changed")
        self.assertEqual(_snapshot(self.workspace), before)
        with (patch("builtins.open", side_effect=AssertionError("renderer I/O")),
              patch.object(Path, "open", side_effect=AssertionError("renderer I/O")),
              patch("sqlite3.connect", side_effect=AssertionError("renderer I/O")),
              patch.object(os, "environ", _EnvironmentProbe())):
            first = render_external_gate_evidence_markdown(evidence)
            self.assertEqual(first, render_external_gate_evidence_markdown(evidence))
        self.assertEqual(markdown.rstrip("\n"), first.rstrip("\n"))
        self._assert_private(json.dumps(evidence) + markdown + stderr)
        receipt.write_text(json.dumps({"supplier_response_id": PROVIDER_ID, "value": KEY}), encoding="utf-8")
        before = _snapshot(self.workspace)
        self._assert_invalid_cli("assemble-gate-evidence", *args, "--format", "markdown")
        self.assertEqual(_snapshot(self.workspace), before)

    def test_cli_front_door_failures_are_json_and_do_not_initialize_workspace(self):
        missing = self.workspace / "never-created"
        bad = ("--workspace", self.workspace, "--now", NOW)
        first = self._assert_invalid_cli("gate-readiness-preflight", "--workspace", missing, "--now", NOW)
        pairs = (
            ("--workspace", self.workspace, "--now", KEY),
            ("--workspace", rf"\\server\share\{ROOT_MARKER}"),
            ("--workspace", "//server/share/" + ROOT_MARKER),
            (*bad, "--market-exchange", KEY),
            (*bad, "--skip-nlp01"),
            (*bad, "--unexpected", KEY),
        )
        for args in pairs:
            self.assertEqual(self._assert_invalid_cli("gate-readiness-preflight", *args), first)
        self._assert_invalid_cli("assemble-gate-evidence", "--call-id", KEY, "--now", NOW)
        self._assert_invalid_cli("assemble-gate-evidence", *bad, "--format", KEY)
        self.assertFalse(missing.exists())

    def test_linked_workspace_inputs_and_ledger_fail_closed(self):
        def create_link(path, target):
            if os.name == "nt":
                result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(path), str(target)],
                                        capture_output=True, check=False)
                self.assertEqual(result.returncode, 0, "junction creation failed")
                self.addCleanup(path.rmdir)
            else:
                path.symlink_to(target, target_is_directory=True)
                self.addCleanup(path.unlink)

        scope = self._market_files("SSE", "20261008", "20261009")
        workspace_link = self.temp / "linked-workspace"
        create_link(workspace_link, self.workspace)
        self._assert_invalid_cli("gate-readiness-preflight", "--workspace", workspace_link, "--now", NOW)
        scope["sample_file"] = workspace_link / scope["sample_file"].name
        self._assert_invalid_cli("gate-readiness-preflight", "--workspace", self.workspace, "--now", NOW,
                                 "--skip-nlp01", *self._market_cli(scope))
        target = self.temp / "ledger-target"
        target.mkdir()
        create_link(self.ledger, target)
        with patch("sqlite3.connect", side_effect=AssertionError("linked ledger opened")):
            nlp = self._preflight()["nlp01_deepseek"]
            self.assertEqual(nlp["ledger_status"], "symlink_forbidden")
            self.assertIn("ledger_symlink_forbidden", nlp["blocking_reasons"])
            self._assert_invalid_cli("assemble-gate-evidence", "--workspace", self.workspace,
                                     "--call-id", "call_" + "a" * 32, "--now", NOW)

    def test_preflight_validator_rejects_inconsistent_and_type_confused_reports(self):
        ensure_workspace_ledger(self.workspace)
        scope = self._market_files("SSE", "20261008", "20261009")
        with patch.object(os, "environ", _EnvironmentProbe(KEY, allow_key=True)):
            good = self._preflight(check_key_env=True, **scope)
        original = deepcopy(good)
        validate_external_gate_preflight(good)
        self.assertEqual(good, original)
        only_market = self._preflight(evaluate_nlp01=False, **scope)
        only_nlp = self._preflight()
        with self.assertRaises(ContractError):
            validate_external_gate_preflight({
                **only_market, "mkt01_market": only_nlp["mkt01_market"], "overall_ready": False,
                "reason_codes": ["read_only_preflight", "no_network_calls", "preflight_blocked"],
            })
        for path, value in (
            (("overall_ready",), False), (("overall_ready",), 1),
            (("budget_day_utc",), "2026-11-11"), (("reason_codes",), ["preflight_ready"]),
            (("nlp01_deepseek", "ledger_id"), None),
            (("nlp01_deepseek", "isolated_backup_marker_present"), True),
            (("nlp01_deepseek", "key_env_present"), None),
            (("nlp01_deepseek", "key_env_checked"), False),
            (("nlp01_deepseek", "ready_for_controlled_smoke"), False),
            (("nlp01_deepseek", "blocking_reasons"), ["pending_calls_present"]),
            (("nlp01_deepseek", "budget", "day_pending_calls"), 1),
            (("nlp01_deepseek", "budget", "consumed_tokens"), True),
            (("nlp01_deepseek", "budget", "remaining_micro_units"), 0),
            (("mkt01_market", "remaining_acceptance_gaps"), []),
            (("mkt01_market", "calendar_snapshot_sha256"), None),
            (("mkt01_market", "sample_audit_status"), "incomplete"),
            (("mkt01_market", "ready_for_sample_acceptance"), False),
            (("mkt01_market", "blocking_reasons"), ["sample_invalid"]),
        ):
            with self.subTest(path=path):
                candidate = deepcopy(good)
                target = candidate
                for field in path[:-1]:
                    target = target[field]
                target[path[-1]] = value
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(candidate)

    def test_evidence_validator_checks_revisions_safety_flags_and_track_consistency(self):
        call_id = self._call()
        scope = self._market_files("SSE", "20261008", "20261009")
        after = self.workspace / "incomplete-revision.json"
        after.write_bytes(response("20261009"))
        evidence = assemble_external_gate_evidence(workspace=self.workspace, call_id=call_id, now_utc=NOW,
                                                   sample_after_file=after, **scope)
        original = deepcopy(evidence)
        validate_external_gate_evidence(evidence)
        self.assertEqual(evidence, original)
        changes = (
            {"workspace_sha256": None}, {"nlp01_evidence": None, "mkt01_evidence": None},
            {"reason_codes": ["read_only_evidence_assembly", "no_raw_secrets_or_paths"]},
            *({field: True} for field in ("network_called", "model_called", "invoice_verified",
                                           "settlement_allowed", "switch_allowed")),
            {"read_only": 1},
            {"nlp01_evidence": {**evidence["nlp01_evidence"], "output_tokens": True}},
            {"nlp01_evidence": {**evidence["nlp01_evidence"], "response_id_sha256": PROVIDER_ID}},
            {"mkt01_evidence": {**evidence["mkt01_evidence"], "observed_sessions_count": True}},
        )
        for change in changes:
            with self.subTest(fields=tuple(change)), self.assertRaises(ContractError) as failure:
                validate_external_gate_evidence({**evidence, **change})
            self._assert_private(str(failure.exception))
        for revision_change in ({"changed_sessions_count": 1, "changed_dates": ["2026-10-08"]},
                                {"status": "changed"}, {"changed_sessions_count": False},
                                {"status": "unchanged", "changed_sessions_count": 1,
                                 "changed_dates": ["2026-10-08"]}):
            candidate = deepcopy(evidence)
            candidate["mkt01_evidence"]["revision_comparison"].update(revision_change)
            with self.subTest(fields=tuple(revision_change)), self.assertRaises(ContractError):
                render_external_gate_evidence_markdown(candidate)


if __name__ == "__main__":
    unittest.main()
