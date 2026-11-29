"""Independent adversarial QA & security review tests for Batch49 (QA-B49)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.request

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.external_gates import (
    ACCEPTANCE_GAPS,
    DAILY_CAP_MICRO_UNITS,
    DAILY_TOKEN_CAP,
    validate_external_gate_evidence,
    validate_external_gate_preflight,
)
from market_intel.llm import ModelClient, ModelError, ModelResponse, Policy
from market_intel.llm.binding import ensure_workspace_ledger
from market_intel.llm.client import ObservedTransportError
from market_intel.llm.deepseek import DeepSeekTransport
from market_intel.ops.external_gates import (
    assemble_external_gate_evidence,
    preflight_external_gates,
    render_external_gate_evidence_markdown,
)
from test_deepseek import FakeOpener, FakeResponse, completion
from test_market_sample_audit import calendar, response
from test_model_call_info import REQUEST


NOW = "2026-11-10T18:30:00Z"
STAMP = datetime(2026, 11, 10, 18, 30, tzinfo=timezone.utc)
PREV_STAMP = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
KEY_NAME = "DEEPSEEK_API_KEY"
CANARY_KEY_VALID = "sk-QaB49CanaryKeyValid998877665544332211"
CANARY_VENDOR_ID = "chatcmpl-sentinel-secret-998877"
CANARY_WS_NAME = "秘密工作区 # %25 验收 QA-B49"
SENTINEL_PRICES = ("4123.7891", "4199.6543", "4011.2345", "4156.9876")
SENTINEL_PRICES_AFTER = ("4223.7891", "4299.6543", "4111.2345", "4256.9876")
EXPECTED_GAPS = list(ACCEPTANCE_GAPS)


class _StrictEnvGuard:
    """Fails immediately on any unauthorized os.environ access."""

    def __init__(self, key_value=None, *, allow_key=False):
        self._key_value = key_value
        self._allow_key = allow_key
        self.reads = []

    def _check(self, name):
        self.reads.append(name)
        if not self._allow_key or name != KEY_NAME:
            raise AssertionError(f"forbidden os.environ read: {name}")

    def __getitem__(self, name):
        self._check(name)
        if self._key_value is None:
            raise KeyError(name)
        return self._key_value

    def get(self, name, default=None):
        self._check(name)
        return default if self._key_value is None else self._key_value

    def __contains__(self, name):
        self._check(name)
        return self._key_value is not None

    def keys(self):
        raise AssertionError("forbidden os.environ.keys() call")

    def items(self):
        raise AssertionError("forbidden os.environ.items() call")

    def values(self):
        raise AssertionError("forbidden os.environ.values() call")

    def __iter__(self):
        raise AssertionError("forbidden os.environ iteration")


def _snapshot_tree(root: Path):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in sorted([root, *root.rglob("*")])
    }


def _set_nested(obj, path, value):
    target = obj
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value


def _sample_with_prices(days, *, symbol="000300.SH", prices=SENTINEL_PRICES):
    o, h, l, c = (float(p) for p in prices)
    payload = {
        "code": 0,
        "msg": None,
        "data": {
            "fields": ["ts_code", "trade_date", "open", "high", "low", "close"],
            "items": [[symbol, day, o, h, l, c] for day in days],
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


class Batch49ExternalGatesQATests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.workspace = self.temp / CANARY_WS_NAME
        self.workspace.mkdir()
        self.ledger = self.workspace / "llm-state.db"

    def _run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def _assert_cli_error(self, *argv, forbidden=()):
        code, stdout, stderr = self._run_cli(*argv)
        self.assertEqual(code, 1, f"expected exit 1, got {code}; stdout={stdout!r}; stderr={stderr!r}")
        self.assertEqual(stdout, "")
        parsed = json.loads(stderr)
        self.assertEqual(
            parsed,
            {"status": "failed", "error_type": "ValueError", "reason": "external_gate_invalid"},
        )
        for token in (CANARY_WS_NAME, CANARY_KEY_VALID, CANARY_VENDOR_ID, *SENTINEL_PRICES, *forbidden):
            self.assertNotIn(token, stderr)
        return parsed

    def _create_junction(self, link_path: Path, target_path: Path):
        if os.name == "nt":
            res = subprocess.run(
                ["cmd", "/d", "/c", "mklink", "/J", str(link_path), str(target_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"mklink /J failed: {res.stdout} {res.stderr}")
            self.addCleanup(lambda: link_path.rmdir() if link_path.exists() or link_path.is_symlink() else None)
        else:
            link_path.symlink_to(target_path, target_is_directory=True)
            self.addCleanup(lambda: link_path.unlink() if link_path.is_symlink() else None)

    def _market_files(self, exchange="SSE", days=("20261008", "20261009"), *, prices=SENTINEL_PRICES, directory=None):
        dest = directory or self.workspace
        cal = calendar()
        symbol = "000300.SH"
        if exchange == "SZSE":
            cal.update(
                calendar_id="szse.qa49.fixture",
                exchange="SZSE",
                source_urls=["https://www.szse.cn/example/qa49"],
            )
            symbol = "399300.SZ"
        cal_file = dest / f"{exchange}-calendar # qa.json"
        cal_file.write_text(json.dumps(cal), encoding="utf-8")
        sample_file = dest / f"{exchange}-sample # qa.json"
        sample_file.write_bytes(_sample_with_prices(days, symbol=symbol, prices=prices))
        return {
            "market_exchange": exchange,
            "calendar_file": cal_file,
            "sample_file": sample_file,
            "symbol": symbol,
            "start_date": "2026-10-07",
            "end_date": "2026-10-09",
        }

    @staticmethod
    def _market_cli(scope):
        args = []
        for k, v in scope.items():
            args.extend(["--" + k.replace("_", "-"), str(v)])
        return args

    def _client(self, transport, *, clock=lambda: STAMP, **overrides):
        policy = dict(
            enabled=True,
            max_retries=0,
            daily_tokens=DAILY_TOKEN_CAP,
            budget_currency="CNY",
            daily_micro_units=DAILY_CAP_MICRO_UNITS,
            input_micro_units_per_million_tokens=2_000_000,
            output_micro_units_per_million_tokens=8_000_000,
            max_input_tokens=16_384,
        )
        policy.update(overrides)
        return ModelClient(self.ledger, Policy(**policy), transport, clock=clock)

    def _record_deepseek_call(self, *, response_id=CANARY_VENDOR_ID, clock=lambda: STAMP,
                              input_tokens=20, output_tokens=8, text_tag="qa-input-secret"):
        ensure_workspace_ledger(self.workspace)
        raw = completion(
            id=response_id,
            choices=[{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"label":"qa-out-secret"}'}}],
            usage={"prompt_tokens": input_tokens, "completion_tokens": output_tokens, "total_tokens": input_tokens + output_tokens},
        )
        transport = DeepSeekTransport("offline-dummy-key", opener=FakeOpener(FakeResponse(raw)))
        client = self._client(transport, clock=clock, provider="deepseek", model="deepseek-flash")
        return client.generate({"text": text_tag}, **REQUEST).call_id

    def _write_receipt_claim(self, call_id, *, currency="CNY", billed=104, input_tokens=20, output_tokens=8,
                             response_hash=None, directory=None, filename="receipt claim # qa.json"):
        dest = directory or self.workspace
        claim_path = dest / filename
        claim = {
            "schema_version": "provider-receipt-claim/0.1",
            "call_id": call_id,
            "response_id_sha256": response_hash or sha256(CANARY_VENDOR_ID.encode("ascii")).hexdigest(),
            "provider": "deepseek",
            "model": "deepseek-flash",
            "utc_day": NOW[:10],
            "currency": currency,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "billed_micro_units": billed,
        }
        claim_path.write_text(json.dumps(claim, indent=2), encoding="utf-8")
        return claim_path

    def _valid_preflight_both(self):
        ensure_workspace_ledger(self.workspace)
        scope = self._market_files("SSE")
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            return preflight_external_gates(self.workspace, now_utc=NOW, check_key_env=True, **scope)

    def _valid_evidence_both(self):
        call_id = self._record_deepseek_call()
        claim = self._write_receipt_claim(call_id)
        scope = self._market_files("SSE")
        after = self.workspace / "SSE-after.json"
        after.write_bytes(_sample_with_prices(("20261008", "20261009"), prices=SENTINEL_PRICES_AFTER))
        return assemble_external_gate_evidence(
            workspace=self.workspace,
            call_id=call_id,
            receipt_claim_file=claim,
            sample_after_file=after,
            now_utc=NOW,
            **scope,
        )

    # ------------------------------------------------------------------
    # 1. Pure contract validator: preflight keys, types, formats, immutability
    # ------------------------------------------------------------------
    def test_preflight_validator_exact_keys_types_formats_and_immutability(self):
        good = self._valid_preflight_both()
        frozen = deepcopy(good)
        validate_external_gate_preflight(good)
        self.assertEqual(good, frozen)

        # Non-dict top level
        for bad_top in (None, [], "str", 123, True):
            with self.subTest(bad_top=type(bad_top).__name__), self.assertRaises(ContractError):
                validate_external_gate_preflight(bad_top)

        # Missing & extra keys on top-level, nlp01_deepseek, budget, mkt01_market
        containers = (
            ((), good),
            (("nlp01_deepseek",), good["nlp01_deepseek"]),
            (("nlp01_deepseek", "budget"), good["nlp01_deepseek"]["budget"]),
            (("mkt01_market",), good["mkt01_market"]),
        )
        for prefix, obj in containers:
            for key in obj:
                with self.subTest(missing=prefix + (key,)):
                    cand = deepcopy(good)
                    target = cand
                    for p in prefix:
                        target = target[p]
                    del target[key]
                    with self.assertRaises(ContractError):
                        validate_external_gate_preflight(cand)
            with self.subTest(extra=prefix):
                cand = deepcopy(good)
                target = cand
                for p in prefix:
                    target = target[p]
                target["unexpected_extra_field"] = 1
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # Bool masquerading as int, negative int, float, str on ALL 9 budget int fields
        budget_int_fields = (
            "daily_cap_micro_units", "daily_token_cap", "consumed_micro_units",
            "remaining_micro_units", "consumed_tokens", "remaining_tokens",
            "day_pending_calls", "day_failed_calls", "day_succeeded_calls",
        )
        for field in budget_int_fields:
            for bad_val in (True, False, -1, 0.0, "0", None):
                with self.subTest(field=field, bad_val=bad_val):
                    cand = deepcopy(good)
                    cand["nlp01_deepseek"]["budget"][field] = bad_val
                    with self.assertRaises(ContractError):
                        validate_external_gate_preflight(cand)

        # Safety flags & schema_version tampering
        for field, bad_vals in (
            ("schema_version", ("external-gate-preflight/0.2", "", None)),
            ("read_only", (False, 1, "true", None)),
            ("network_called", (True, 0, "false", None)),
            ("model_called", (True, 0, "false", None)),
        ):
            for bad_val in bad_vals:
                with self.subTest(field=field, bad_val=bad_val):
                    cand = deepcopy(good)
                    cand[field] = bad_val
                    with self.assertRaises(ContractError):
                        validate_external_gate_preflight(cand)

        # Invalid SHA-256 values
        bad_hashes = ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "a" * 64 + "\n", "", None, 123)
        for path in (("workspace_sha256",), ("mkt01_market", "calendar_snapshot_sha256"), ("mkt01_market", "response_sha256")):
            for bad_hash in bad_hashes:
                with self.subTest(path=path, bad_hash=repr(bad_hash)):
                    cand = deepcopy(good)
                    _set_nested(cand, path, bad_hash)
                    with self.assertRaises(ContractError):
                        validate_external_gate_preflight(cand)

        # Non-ASCII dates, bad dates, non-UTC timestamps, day mismatch
        for bad_date in ("٢٠٢٦-١١-١٠", "2026-1-1", "20261110", "2026-02-29", "2026-11-11", "2026-11-10\n"):
            with self.subTest(bad_date=bad_date):
                cand = deepcopy(good)
                cand["budget_day_utc"] = bad_date
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)
        for bad_ts in ("2026-11-10T18:30:00+00:00", "2026-11-10T18:30:00+08:00", "2026-11-10 18:30:00Z", "2026-11-10T٢٣:00:00Z"):
            with self.subTest(bad_ts=bad_ts):
                cand = deepcopy(good)
                cand["evaluated_at"] = bad_ts
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # Error messages never echo untrusted canary values
        echo_canary = "UNTRUSTED_CANARY_NO_ECHO_49"
        for path in (
            ("schema_version",), ("evaluated_at",), ("budget_day_utc",), ("workspace_sha256",),
            ("nlp01_deepseek", "provider"), ("nlp01_deepseek", "model"),
            ("nlp01_deepseek", "ledger_status"), ("nlp01_deepseek", "ledger_id"),
            ("nlp01_deepseek", "budget", "currency"),
            ("mkt01_market", "exchange"), ("mkt01_market", "symbol"),
            ("mkt01_market", "start_date"), ("mkt01_market", "calendar_status"),
        ):
            with self.subTest(no_echo=path):
                cand = deepcopy(good)
                _set_nested(cand, path, echo_canary)
                with self.assertRaises(ContractError) as ctx:
                    validate_external_gate_preflight(cand)
                self.assertNotIn(echo_canary, str(ctx.exception))

    # ------------------------------------------------------------------
    # 2. Preflight validator cross-field bypass hunting: NLP + budget + overall
    # ------------------------------------------------------------------
    def test_preflight_validator_cross_field_nlp_and_budget_bypasses(self):
        good = self._valid_preflight_both()
        ledger_id = good["nlp01_deepseek"]["ledger_id"]

        # Both tracks evaluated=False must fail
        cand = deepcopy(good)
        cand["nlp01_deepseek"].update(
            evaluated=False, ready_for_controlled_smoke=False, isolated_backup_marker_present=False,
            ledger_status="not_evaluated", ledger_id=None, key_env_checked=False,
            key_env_present=None, key_format_valid=None, blocking_reasons=[],
        )
        cand["mkt01_market"].update(
            evaluated=False, ready_for_sample_acceptance=False, exchange=None, symbol=None,
            start_date=None, end_date=None, calendar_status="not_evaluated", calendar_snapshot_sha256=None,
            sample_audit_status="not_evaluated", response_sha256=None, blocking_reasons=[],
            remaining_acceptance_gaps=[],
        )
        cand["overall_ready"] = False
        cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "preflight_blocked"]
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        # overall_ready forged True when one track is blocked
        blocked_mkt = deepcopy(good)
        blocked_mkt["mkt01_market"].update(
            sample_audit_status="incomplete",
            blocking_reasons=["sample_coverage_incomplete"],
            ready_for_sample_acceptance=False,
        )
        blocked_mkt["overall_ready"] = True
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(blocked_mkt)

        # overall_ready forged False when both evaluated tracks are ready
        cand = deepcopy(good)
        cand["overall_ready"] = False
        cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated", "preflight_blocked"]
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        # Forged ready_for_controlled_smoke=True while evaluated=False
        cand = deepcopy(good)
        cand["nlp01_deepseek"].update(
            evaluated=False, ready_for_controlled_smoke=True, isolated_backup_marker_present=False,
            ledger_status="not_evaluated", ledger_id=None, key_env_checked=False,
            key_env_present=None, key_format_valid=None, blocking_reasons=[],
        )
        cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "mkt01_evaluated", "preflight_ready"]
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        # Omitting required blocking reasons (every single trigger)
        omission_cases = (
            ("isolated_backup", {"isolated_backup_marker_present": True}, []),
            ("key_not_checked", {"key_env_checked": False, "key_env_present": None, "key_format_valid": None}, []),
            ("key_missing", {"key_env_checked": True, "key_env_present": False, "key_format_valid": False}, []),
            ("key_invalid", {"key_env_checked": True, "key_env_present": True, "key_format_valid": False}, []),
            ("uninitialized", {"ledger_status": "uninitialized", "ledger_id": None}, []),
            ("unbound_v3", {"ledger_status": "unbound", "ledger_id": ledger_id}, []),
            ("unbound_legacy_missing_schema3", {"ledger_status": "unbound", "ledger_id": None}, ["ledger_unbound_adoption_required"]),
            ("wal_mode", {"ledger_status": "unsupported_journal_mode", "ledger_id": None}, []),
            ("binding_error", {"ledger_status": "binding_error", "ledger_id": None}, []),
            ("symlink_forbidden", {"ledger_status": "symlink_forbidden", "ledger_id": None}, []),
        )
        for label, updates, bad_reasons in omission_cases:
            with self.subTest(omission=label):
                cand = deepcopy(good)
                cand["nlp01_deepseek"].update(updates)
                cand["nlp01_deepseek"]["blocking_reasons"] = bad_reasons
                cand["nlp01_deepseek"]["ready_for_controlled_smoke"] = not bad_reasons
                cand["overall_ready"] = not bad_reasons
                cand["reason_codes"] = [
                    "read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated",
                    "preflight_ready" if not bad_reasons else "preflight_blocked",
                ]
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # Budget exhaustion omissions (micro_units == 0 AND tokens == 0 separately) + pending_calls
        for label, budget_patch in (
            ("micro_exhausted", {"day_failed_calls": 1, "consumed_micro_units": DAILY_CAP_MICRO_UNITS, "remaining_micro_units": 0}),
            ("tokens_exhausted", {"day_succeeded_calls": 1, "consumed_tokens": DAILY_TOKEN_CAP, "remaining_tokens": 0}),
            ("pending_calls", {"day_pending_calls": 1, "consumed_micro_units": 100, "remaining_micro_units": DAILY_CAP_MICRO_UNITS - 100}),
        ):
            with self.subTest(budget_omission=label):
                cand = deepcopy(good)
                cand["nlp01_deepseek"]["budget"].update(budget_patch)
                cand["nlp01_deepseek"]["blocking_reasons"] = []
                cand["nlp01_deepseek"]["ready_for_controlled_smoke"] = True
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # Spurious blocking reasons when condition is False
        spurious_cases = (
            ("spurious_isolated", {}, ["isolated_restore_not_live"]),
            ("spurious_pending", {}, ["pending_calls_present"]),
            ("spurious_exhausted", {}, ["daily_budget_exhausted"]),
            ("spurious_schema3_on_v3_unbound", {"ledger_status": "unbound", "ledger_id": ledger_id},
             ["ledger_schema3_required", "ledger_unbound_adoption_required"]),
            ("spurious_format_on_missing_key", {"key_env_present": False, "key_format_valid": False},
             ["deepseek_key_format_invalid", "deepseek_key_missing"]),
            ("unsorted_blockers", {"isolated_backup_marker_present": True, "key_env_checked": False,
                                   "key_env_present": None, "key_format_valid": None},
             ["key_env_not_checked", "isolated_restore_not_live"]),
        )
        for label, updates, bad_reasons in spurious_cases:
            with self.subTest(spurious=label):
                cand = deepcopy(good)
                cand["nlp01_deepseek"].update(updates)
                cand["nlp01_deepseek"]["blocking_reasons"] = bad_reasons
                cand["nlp01_deepseek"]["ready_for_controlled_smoke"] = False
                cand["overall_ready"] = False
                cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated", "preflight_blocked"]
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # ledger_id vs ledger_status mismatches
        for status in ("uninitialized", "unsupported_journal_mode", "binding_error", "symlink_forbidden"):
            with self.subTest(nonnull_ledger_id_for=status):
                cand = deepcopy(good)
                cand["nlp01_deepseek"].update(ledger_status=status, ledger_id=ledger_id, ready_for_controlled_smoke=False)
                cand["overall_ready"] = False
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

        # Non-zero budget when ledger_status != bound_ok OR when no calls exist
        cand = deepcopy(good)
        cand["nlp01_deepseek"].update(
            ledger_status="uninitialized", ledger_id=None,
            blocking_reasons=["ledger_not_initialized"], ready_for_controlled_smoke=False,
        )
        cand["nlp01_deepseek"]["budget"].update(
            day_succeeded_calls=1, consumed_micro_units=10, remaining_micro_units=DAILY_CAP_MICRO_UNITS - 10,
        )
        cand["overall_ready"] = False
        cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated", "preflight_blocked"]
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        cand = deepcopy(good)
        cand["nlp01_deepseek"]["budget"].update(consumed_micro_units=10, remaining_micro_units=DAILY_CAP_MICRO_UNITS - 10)
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        # Over-cap consumption clamps remaining to 0 (must pass with daily_budget_exhausted, fail if remaining != 0)
        overcap = deepcopy(good)
        overcap["nlp01_deepseek"]["budget"].update(
            day_failed_calls=1,
            consumed_micro_units=DAILY_CAP_MICRO_UNITS + 500,
            remaining_micro_units=0,
        )
        overcap["nlp01_deepseek"]["blocking_reasons"] = ["daily_budget_exhausted"]
        overcap["nlp01_deepseek"]["ready_for_controlled_smoke"] = False
        overcap["overall_ready"] = False
        overcap["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated", "preflight_blocked"]
        validate_external_gate_preflight(overcap)
        overcap["nlp01_deepseek"]["budget"]["remaining_micro_units"] = 1
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(overcap)

        # Key observation paradox: present=False, valid=True
        cand = deepcopy(good)
        cand["nlp01_deepseek"].update(key_env_checked=True, key_env_present=False, key_format_valid=True)
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

        # Duplicate reason_codes
        cand = deepcopy(good)
        cand["reason_codes"] = [*cand["reason_codes"], "read_only_preflight"]
        with self.assertRaises(ContractError):
            validate_external_gate_preflight(cand)

    # ------------------------------------------------------------------
    # 3. Preflight validator cross-field bypass hunting: MKT-01
    # ------------------------------------------------------------------
    def test_preflight_validator_cross_field_market_bypasses(self):
        good = self._valid_preflight_both()
        cal_sha = good["mkt01_market"]["calendar_snapshot_sha256"]
        rsp_sha = good["mkt01_market"]["response_sha256"]

        cases = (
            ("ready_true_on_incomplete", {"sample_audit_status": "incomplete", "blocking_reasons": ["sample_coverage_incomplete"], "ready_for_sample_acceptance": True}),
            ("ready_true_on_invalid", {"sample_audit_status": "invalid", "blocking_reasons": ["sample_invalid"], "ready_for_sample_acceptance": True}),
            ("complete_with_invalid_calendar", {"calendar_status": "invalid", "calendar_snapshot_sha256": None, "blocking_reasons": ["calendar_invalid"], "ready_for_sample_acceptance": False}),
            ("incomplete_with_not_evaluated_calendar", {"calendar_status": "not_evaluated", "calendar_snapshot_sha256": None, "sample_audit_status": "incomplete", "blocking_reasons": ["calendar_invalid", "sample_coverage_incomplete"], "ready_for_sample_acceptance": False}),
            ("calendar_invalid_with_nonnull_hash", {"calendar_status": "invalid", "calendar_snapshot_sha256": cal_sha, "sample_audit_status": "invalid", "blocking_reasons": ["calendar_invalid", "sample_invalid"], "ready_for_sample_acceptance": False}),
            ("sample_not_evaluated_with_nonnull_hash", {"sample_audit_status": "not_evaluated", "response_sha256": rsp_sha, "blocking_reasons": ["sample_not_provided"], "ready_for_sample_acceptance": False}),
            ("sample_invalid_with_null_hash", {"sample_audit_status": "invalid", "response_sha256": None, "blocking_reasons": ["sample_invalid"], "ready_for_sample_acceptance": False}),
            ("gaps_unsorted", {"remaining_acceptance_gaps": list(reversed(EXPECTED_GAPS))}),
            ("gaps_missing_one", {"remaining_acceptance_gaps": EXPECTED_GAPS[:2]}),
            ("gaps_extra", {"remaining_acceptance_gaps": [*EXPECTED_GAPS, "extra_gap"]}),
            ("sse_with_sz_symbol", {"exchange": "SSE", "symbol": "399300.SZ"}),
            ("szse_with_sh_symbol", {"exchange": "SZSE", "symbol": "000300.SH"}),
            ("reversed_dates", {"start_date": "2026-10-09", "end_date": "2026-10-07"}),
            ("cross_year_dates", {"start_date": "2025-12-31", "end_date": "2026-01-02"}),
            ("complete_with_null_symbol", {"symbol": None}),
            ("evaluated_true_both_not_evaluated", {
                "calendar_status": "not_evaluated", "calendar_snapshot_sha256": None,
                "sample_audit_status": "not_evaluated", "response_sha256": None,
                "blocking_reasons": ["calendar_invalid", "sample_not_provided"], "ready_for_sample_acceptance": False,
            }),
            ("evaluated_false_with_gaps", {
                "evaluated": False, "ready_for_sample_acceptance": False, "exchange": None, "symbol": None,
                "start_date": None, "end_date": None, "calendar_status": "not_evaluated",
                "calendar_snapshot_sha256": None, "sample_audit_status": "not_evaluated",
                "response_sha256": None, "blocking_reasons": [], "remaining_acceptance_gaps": EXPECTED_GAPS,
            }),
            ("evaluated_false_with_exchange", {
                "evaluated": False, "ready_for_sample_acceptance": False, "exchange": "SSE", "symbol": None,
                "start_date": None, "end_date": None, "calendar_status": "not_evaluated",
                "calendar_snapshot_sha256": None, "sample_audit_status": "not_evaluated",
                "response_sha256": None, "blocking_reasons": [], "remaining_acceptance_gaps": [],
            }),
        )
        for label, patch_dict in cases:
            with self.subTest(market_bypass=label):
                cand = deepcopy(good)
                cand["mkt01_market"].update(patch_dict)
                if not cand["mkt01_market"]["evaluated"]:
                    cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "preflight_ready"]
                elif not cand["mkt01_market"]["ready_for_sample_acceptance"]:
                    cand["overall_ready"] = False
                    cand["reason_codes"] = ["read_only_preflight", "no_network_calls", "nlp01_evaluated", "mkt01_evaluated", "preflight_blocked"]
                with self.assertRaises(ContractError):
                    validate_external_gate_preflight(cand)

    # ------------------------------------------------------------------
    # 4. Evidence validator: keys, safety flags, cross-field bypass hunting
    # ------------------------------------------------------------------
    def test_evidence_validator_exact_keys_safety_flags_and_cross_field_bypasses(self):
        good = self._valid_evidence_both()
        frozen = deepcopy(good)
        validate_external_gate_evidence(good)
        self.assertEqual(good, frozen)

        # Missing & extra keys across all 6 nested dict structures
        containers = (
            ((), good),
            (("nlp01_evidence",), good["nlp01_evidence"]),
            (("nlp01_evidence", "receipt_comparison"), good["nlp01_evidence"]["receipt_comparison"]),
            (("mkt01_evidence",), good["mkt01_evidence"]),
            (("mkt01_evidence", "scope_diagnostics"), good["mkt01_evidence"]["scope_diagnostics"]),
            (("mkt01_evidence", "revision_comparison"), good["mkt01_evidence"]["revision_comparison"]),
        )
        for prefix, obj in containers:
            for key in obj:
                with self.subTest(missing=prefix + (key,)):
                    cand = deepcopy(good)
                    target = cand
                    for p in prefix:
                        target = target[p]
                    del target[key]
                    with self.assertRaises(ContractError):
                        validate_external_gate_evidence(cand)
            with self.subTest(extra=prefix):
                cand = deepcopy(good)
                target = cand
                for p in prefix:
                    target = target[p]
                target["extra_key"] = "x"
                with self.assertRaises(ContractError):
                    validate_external_gate_evidence(cand)

        # Both tracks None -> fail; nlp present + workspace_sha256 None -> fail
        cand = deepcopy(good)
        cand.update(nlp01_evidence=None, mkt01_evidence=None, reason_codes=["read_only_evidence_assembly", "no_raw_secrets_or_paths"])
        with self.assertRaises(ContractError):
            validate_external_gate_evidence(cand)

        cand = deepcopy(good)
        cand["workspace_sha256"] = None
        with self.assertRaises(ContractError):
            validate_external_gate_evidence(cand)

        # MKT-only with workspace_sha256=None AND with 64-hex both pass
        mkt_only = deepcopy(good)
        mkt_only["nlp01_evidence"] = None
        mkt_only["reason_codes"] = [
            "read_only_evidence_assembly", "no_raw_secrets_or_paths",
            "mkt01_evidence_included", "mkt01_revision_compared",
        ]
        validate_external_gate_evidence(mkt_only)
        mkt_only["workspace_sha256"] = None
        validate_external_gate_evidence(mkt_only)

        # Tampering ALL 6 safety flags (wrong bool + int masquerading)
        for flag, bad_vals in (
            ("read_only", (False, 1, None)),
            ("network_called", (True, 0, None)),
            ("model_called", (True, 0, None)),
            ("invoice_verified", (True, 0, None)),
            ("settlement_allowed", (True, 0, None)),
            ("switch_allowed", (True, 0, None)),
        ):
            for bad_val in bad_vals:
                with self.subTest(flag=flag, bad_val=bad_val):
                    cand = deepcopy(good)
                    cand[flag] = bad_val
                    with self.assertRaises(ContractError):
                        validate_external_gate_evidence(cand)

        # bool-as-int on ALL integer fields across nlp01_evidence & mkt01_evidence
        int_paths = (
            ("nlp01_evidence", "input_tokens"),
            ("nlp01_evidence", "output_tokens"),
            ("nlp01_evidence", "reserved_cost_micro_units"),
            ("nlp01_evidence", "charged_cost_micro_units"),
            ("mkt01_evidence", "expected_sessions_count"),
            ("mkt01_evidence", "observed_sessions_count"),
            ("mkt01_evidence", "missing_sessions_count"),
            ("mkt01_evidence", "duplicate_sessions_count"),
            ("mkt01_evidence", "unexpected_sessions_count"),
            ("mkt01_evidence", "revision_comparison", "changed_sessions_count"),
        )
        for path in int_paths:
            for bad_val in (True, False, -1, 1.0, "1"):
                with self.subTest(int_path=path, bad_val=bad_val):
                    cand = deepcopy(good)
                    _set_nested(cand, path, bad_val)
                    with self.assertRaises(ContractError):
                        validate_external_gate_evidence(cand)

        # NLP evidence cross-field bypasses
        nlp_bypasses = (
            ("budget_day_vs_started", {"budget_day_utc": "2026-11-09"}),
            ("finished_before_started", {"finished_at": "2026-11-10T18:29:59Z"}),
            ("pending_with_finished_at", {
                "call_status": "pending", "input_tokens": None, "output_tokens": None,
                "charged_cost_micro_units": good["nlp01_evidence"]["reserved_cost_micro_units"],
                "correlation_status": "absent", "response_id_sha256": None,
                "evidence_gaps": ["response_hash_missing", "supplier_receipt_missing", "usage_missing"],
                "receipt_comparison": None,
            }),
            ("half_null_tokens", {"output_tokens": None}),
            ("failed_with_tokens", {"call_status": "failed", "correlation_status": "failure_recorded"}),
            ("charged_gt_reserved", {"charged_cost_micro_units": good["nlp01_evidence"]["reserved_cost_micro_units"] + 1}),
            ("null_usage_charged_lt_reserved", {
                "input_tokens": None, "output_tokens": None, "charged_cost_micro_units": 0,
                "correlation_status": "absent", "response_id_sha256": None,
                "evidence_gaps": ["response_hash_missing", "supplier_receipt_missing", "usage_missing"],
                "receipt_comparison": None,
            }),
            ("recorded_without_hash", {"correlation_status": "recorded", "response_id_sha256": None}),
            ("absent_with_hash", {"correlation_status": "absent"}),
            ("id_unavailable_with_hash", {"correlation_status": "id_unavailable"}),
            ("failure_recorded_on_succeeded", {"correlation_status": "failure_recorded"}),
            ("missing_supplier_gap", {"evidence_gaps": []}),
            ("spurious_usage_gap", {"evidence_gaps": ["supplier_receipt_missing", "usage_missing"]}),
        )
        for label, patch_dict in nlp_bypasses:
            with self.subTest(nlp_bypass=label):
                cand = deepcopy(good)
                cand["nlp01_evidence"].update(patch_dict)
                if cand["nlp01_evidence"]["receipt_comparison"] is None:
                    cand["reason_codes"] = [r for r in cand["reason_codes"] if r != "nlp01_receipt_compared"]
                with self.assertRaises(ContractError):
                    validate_external_gate_evidence(cand)

        # Receipt comparison cross-field bypasses
        for label, rc_patch in (
            ("verified_status", {"status": "verified"}),
            ("spurious_missing_local", {"missing_local_fields": ["input_tokens"]}),
            ("currency_mismatch_without_currency_field", {"amount_comparison": "not_comparable_currency_mismatch", "mismatched_fields": []}),
            ("currency_mismatch_with_billed", {"amount_comparison": "not_comparable_currency_mismatch", "mismatched_fields": ["currency", "billed_micro_units"]}),
            ("estimate_only_with_currency_mismatch", {"amount_comparison": "configured_estimate_only", "mismatched_fields": ["currency"]}),
            ("duplicate_mismatched_fields", {"mismatched_fields": ["input_tokens", "input_tokens"]}),
        ):
            with self.subTest(receipt_bypass=label):
                cand = deepcopy(good)
                cand["nlp01_evidence"]["receipt_comparison"].update(rc_patch)
                with self.assertRaises(ContractError):
                    validate_external_gate_evidence(cand)

        # MKT-01 coverage / scope_diagnostics / revision_comparison bypasses
        mkt_bypasses = (
            ("complete_with_missing", {"missing_sessions_count": 1, "observed_sessions_count": 1}),
            ("incomplete_with_zero_issues", {"coverage_status": "incomplete", "revision_comparison": None}),
            ("expected_zero", {"expected_sessions_count": 0, "observed_sessions_count": 0}),
            ("expected_gt_span", {"expected_sessions_count": 4, "observed_sessions_count": 4}),
            ("duplicate_gt_unique", {
                "coverage_status": "incomplete", "missing_sessions_count": 1, "duplicate_sessions_count": 2,
                "observed_sessions_count": 4, "revision_comparison": None,
            }),
            ("observed_mismatch_no_dup", {"observed_sessions_count": 3}),
            ("scope_outside_contains_in_range", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 1, "observed_sessions_count": 3,
                "scope_diagnostics": {"outside_requested_range": ["2026-10-07"], "inside_range_not_scheduled": []},
                "revision_comparison": None,
            }),
            ("scope_inside_contains_out_of_range", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 1, "observed_sessions_count": 3,
                "scope_diagnostics": {"outside_requested_range": [], "inside_range_not_scheduled": ["2026-10-12"]},
                "revision_comparison": None,
            }),
            ("scope_count_mismatch", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 2, "observed_sessions_count": 4,
                "scope_diagnostics": {"outside_requested_range": ["2026-10-12"], "inside_range_not_scheduled": []},
                "revision_comparison": None,
            }),
            ("scope_expected_plus_inside_gt_span", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 2, "observed_sessions_count": 4,
                "scope_diagnostics": {"outside_requested_range": [], "inside_range_not_scheduled": ["2026-10-07", "2026-10-08"]},
                "revision_comparison": None,
            }),
            ("scope_unsorted", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 2, "observed_sessions_count": 4,
                "scope_diagnostics": {"outside_requested_range": ["2026-10-15", "2026-10-12"], "inside_range_not_scheduled": []},
                "revision_comparison": None,
            }),
            ("scope_duplicate", {
                "coverage_status": "incomplete", "unexpected_sessions_count": 2, "observed_sessions_count": 4,
                "scope_diagnostics": {"outside_requested_range": ["2026-10-12", "2026-10-12"], "inside_range_not_scheduled": []},
                "revision_comparison": None,
            }),
            ("rev_coverage_incomplete_with_changes", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "coverage_incomplete",
                    "changed_sessions_count": 1, "changed_dates": ["2026-10-08"],
                },
            }),
            ("rev_unchanged_with_changes", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "unchanged",
                    "changed_sessions_count": 1, "changed_dates": ["2026-10-08"],
                },
            }),
            ("rev_changed_with_zero", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "changed",
                    "changed_sessions_count": 0, "changed_dates": [],
                },
            }),
            ("rev_changed_dates_unsorted", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "changed",
                    "changed_sessions_count": 2, "changed_dates": ["2026-10-09", "2026-10-08"],
                },
            }),
            ("rev_changed_dates_duplicate", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "changed",
                    "changed_sessions_count": 2, "changed_dates": ["2026-10-08", "2026-10-08"],
                },
            }),
            ("rev_changed_date_outside_range", {
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "changed",
                    "changed_sessions_count": 1, "changed_dates": ["2026-10-12"],
                },
            }),
            ("rev_identical_hash_but_changed", {
                "revision_comparison": {
                    "after_response_sha256": good["mkt01_evidence"]["response_sha256"], "status": "changed",
                    "changed_sessions_count": 1, "changed_dates": ["2026-10-08"],
                },
            }),
            ("rev_identical_hash_but_coverage_incomplete", {
                "revision_comparison": {
                    "after_response_sha256": good["mkt01_evidence"]["response_sha256"], "status": "coverage_incomplete",
                    "changed_sessions_count": 0, "changed_dates": [],
                },
            }),
            ("rev_unchanged_when_before_incomplete", {
                "coverage_status": "incomplete", "missing_sessions_count": 1, "observed_sessions_count": 1,
                "revision_comparison": {
                    "after_response_sha256": "b" * 64, "status": "unchanged",
                    "changed_sessions_count": 0, "changed_dates": [],
                },
            }),
        )
        for label, mkt_patch in mkt_bypasses:
            with self.subTest(mkt_bypass=label):
                cand = deepcopy(good)
                cand["mkt01_evidence"].update(mkt_patch)
                if cand["mkt01_evidence"]["revision_comparison"] is None:
                    cand["reason_codes"] = [r for r in cand["reason_codes"] if r != "mkt01_revision_compared"]
                with self.assertRaises(ContractError):
                    validate_external_gate_evidence(cand)

        # Reason codes tampering
        for bad_reasons in (
            ["read_only_evidence_assembly", "no_raw_secrets_or_paths", "nlp01_evidence_included", "mkt01_evidence_included"],
            [*good["reason_codes"], "read_only_evidence_assembly"],
            [*good["reason_codes"], "extra_reason"],
        ):
            with self.subTest(bad_reasons=bad_reasons):
                cand = deepcopy(good)
                cand["reason_codes"] = bad_reasons
                with self.assertRaises(ContractError):
                    validate_external_gate_evidence(cand)

        # Error messages never echo untrusted values
        echo_canary = "EVIDENCE NO ECHO CANARY 49!"
        for path in (
            ("schema_version",), ("assembled_at",), ("workspace_sha256",),
            ("nlp01_evidence", "call_id"), ("nlp01_evidence", "response_id_sha256"),
            ("mkt01_evidence", "symbol"), ("mkt01_evidence", "calendar_id"),
            ("mkt01_evidence", "revision_comparison", "status"),
        ):
            with self.subTest(no_echo=path):
                cand = deepcopy(good)
                _set_nested(cand, path, echo_canary)
                with self.assertRaises(ContractError) as ctx:
                    validate_external_gate_evidence(cand)
                self.assertNotIn(echo_canary, str(ctx.exception))

    # ------------------------------------------------------------------
    # 5. Zero secret / path / vendor-ID / OHLC leakage across ALL outputs
    # ------------------------------------------------------------------
    def test_zero_secret_path_vendor_id_and_ohlc_leakage_across_all_outputs(self):
        call_id = self._record_deepseek_call()
        claim = self._write_receipt_claim(call_id)
        scope = self._market_files("SSE")
        after = self.workspace / "after # 中文.json"
        after.write_bytes(_sample_with_prices(("20261008", "20261009"), prices=SENTINEL_PRICES_AFTER))

        # Test valid, boundary 4096, boundary 4097, empty, whitespace, control, non-ASCII canary keys
        key_cases = (
            ("valid", CANARY_KEY_VALID, True, True, 0),
            ("valid_len_1379", "sk-QaLenCanary-" + "Q" * 1364, True, True, 0),
            ("len_1", "!", True, True, 0),
            ("len_4096", "K" * 4096, True, True, 0),
            ("len_4097", "K" * 4097, True, False, 2),
            ("empty", "", True, False, 2),
            ("space", "sk-canarySpace 998877", True, False, 2),
            ("tab", "sk-canaryTab\t998877", True, False, 2),
            ("newline", "sk-canaryNL\n998877", True, False, 2),
            ("ctrl", "sk-canaryCtrl\x1f998877", True, False, 2),
            ("del", "sk-canaryDel\x7f998877", True, False, 2),
            ("non_ascii", "sk-canary中文998877", True, False, 2),
            ("absent", None, False, False, 2),
        )
        for label, key_val, exp_present, exp_valid, exp_code in key_cases:
            with self.subTest(key_case=label), patch.object(os, "environ", _StrictEnvGuard(key_val, allow_key=True)):
                code, stdout, stderr = self._run_cli(
                    "gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW,
                    "--check-key-env", *self._market_cli(scope),
                )
                self.assertEqual(code, exp_code)
                self.assertEqual(stderr, "")
                report = json.loads(stdout)
                self.assertIs(report["nlp01_deepseek"]["key_env_present"], exp_present)
                self.assertIs(report["nlp01_deepseek"]["key_format_valid"], exp_valid)
                # Ensure ZERO key substring, prefix, hash, or exact length leaks
                if key_val:
                    key_hash = sha256(key_val.encode("utf-8")).hexdigest()
                    self.assertNotIn(key_hash, stdout)
                    if len(key_val) >= 6:
                        self.assertNotIn(key_val[:6], stdout)
                        self.assertNotIn(key_val[-6:], stdout)
                    if len(key_val) >= 1000:
                        self.assertNotIn(str(len(key_val)), stdout)
                for forbidden in (CANARY_WS_NAME, str(self.workspace), CANARY_VENDOR_ID, *SENTINEL_PRICES, *SENTINEL_PRICES_AFTER):
                    self.assertNotIn(forbidden, stdout)

        # Evidence JSON & Markdown must NEVER leak paths, vendor ID, OHLC prices, or key
        ev_args = (
            "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
            "--receipt-claim", str(claim), "--sample-after-file", str(after), "--now", NOW,
            *self._market_cli(scope),
        )
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=False)):
            c_json, out_json, err_json = self._run_cli(*ev_args, "--format", "json")
            c_md, out_md, err_md = self._run_cli(*ev_args, "--format", "markdown")
        self.assertEqual((c_json, err_json, c_md, err_md), (0, "", 0, ""))
        combined = out_json + "\n" + out_md
        for forbidden in (
            CANARY_WS_NAME, str(self.workspace), str(self.temp), CANARY_KEY_VALID,
            CANARY_VENDOR_ID, "qa-input-secret", "qa-out-secret",
            *SENTINEL_PRICES, *SENTINEL_PRICES_AFTER,
            "4123", "4199", "4011", "4156", "4223", "4299", "4111", "4256",
        ):
            self.assertNotIn(forbidden, combined)

    # ------------------------------------------------------------------
    # 6. Strict env isolation & zero network/socket calls
    # ------------------------------------------------------------------
    def test_strict_env_isolation_and_zero_network_calls(self):
        call_id = self._record_deepseek_call()
        claim = self._write_receipt_claim(call_id)
        scope = self._market_files("SZSE")
        after = self.workspace / "szse-after.json"
        after.write_bytes(_sample_with_prices(("20261008", "20261009"), symbol="399300.SZ", prices=SENTINEL_PRICES_AFTER))

        net_patches = (
            patch("socket.create_connection", side_effect=AssertionError("socket.create_connection forbidden")),
            patch("socket.socket", side_effect=AssertionError("socket.socket forbidden")),
            patch.object(http.client.HTTPSConnection, "connect", side_effect=AssertionError("HTTPSConnection forbidden")),
            patch.object(http.client.HTTPConnection, "connect", side_effect=AssertionError("HTTPConnection forbidden")),
            patch.object(urllib.request, "urlopen", side_effect=AssertionError("urlopen forbidden")),
            patch.object(DeepSeekTransport, "__call__", side_effect=AssertionError("DeepSeekTransport forbidden")),
        )
        for p in net_patches:
            self.enterContext(p)

        # 1) check_key_env=False (API & CLI) -> ZERO os.environ reads
        env = _StrictEnvGuard(CANARY_KEY_VALID, allow_key=False)
        with patch.object(os, "environ", env):
            preflight_external_gates(self.workspace, now_utc=NOW, check_key_env=False, **scope)
            code, _, stderr = self._run_cli(
                "gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, *self._market_cli(scope)
            )
            self.assertEqual((code, stderr), (2, ""))
            # 2) --skip-nlp01 --check-key-env -> still ZERO os.environ reads!
            preflight_external_gates(self.workspace, now_utc=NOW, evaluate_nlp01=False, check_key_env=True, **scope)
            code, _, stderr = self._run_cli(
                "gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW,
                "--skip-nlp01", "--check-key-env", *self._market_cli(scope),
            )
            self.assertEqual((code, stderr), (0, ""))
            # 3) assemble-gate-evidence (API & CLI JSON/Markdown) -> ZERO os.environ reads
            ev = assemble_external_gate_evidence(
                workspace=self.workspace, call_id=call_id, receipt_claim_file=claim,
                sample_after_file=after, now_utc=NOW, **scope,
            )
            render_external_gate_evidence_markdown(ev)
            for fmt in ("json", "markdown"):
                code, _, stderr = self._run_cli(
                    "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
                    "--receipt-claim", str(claim), "--sample-after-file", str(after),
                    "--now", NOW, "--format", fmt, *self._market_cli(scope),
                )
                self.assertEqual((code, stderr), (0, ""))
            # 4) --help -> ZERO os.environ reads
            for cmd in ("gate-readiness-preflight", "assemble-gate-evidence"):
                code, out, err = self._run_cli(cmd, "--help")
                self.assertEqual((code, err), (0, ""))
                self.assertIn(cmd, out)
        self.assertEqual(env.reads, [])

    # ------------------------------------------------------------------
    # 7. Strictly read-only & SQLite WAL/hot-journal/corrupt/schema/currency pre-check
    # ------------------------------------------------------------------
    def test_readonly_and_sqlite_wal_hot_journal_corrupt_schema_and_currency(self):
        call_id = self._record_deepseek_call()
        original_db = self.ledger.read_bytes()

        # Part A: Pre-open blocked cases — sqlite3.connect MUST NEVER BE CALLED
        precheck_cases = (
            ("wal_pragma", "unsupported_journal_mode", lambda: self._set_wal_mode()),
            ("wal_header_2_1", "unsupported_journal_mode", lambda: self._write_header_bytes(b"\x02\x01")),
            ("wal_header_1_2", "unsupported_journal_mode", lambda: self._write_header_bytes(b"\x01\x02")),
            ("bad_header_3_3", "binding_error", lambda: self._write_header_bytes(b"\x03\x03")),
            ("sidecar_wal", "unsupported_journal_mode", lambda: (self.workspace / "llm-state.db-wal").write_bytes(b"w")),
            ("sidecar_shm", "unsupported_journal_mode", lambda: (self.workspace / "llm-state.db-shm").write_bytes(b"s")),
            ("sidecar_journal", "unsupported_journal_mode", lambda: (self.workspace / "llm-state.db-journal").write_bytes(b"j")),
            ("empty_0_bytes", "binding_error", lambda: self.ledger.write_bytes(b"")),
            ("truncated_50_bytes", "binding_error", lambda: self.ledger.write_bytes(original_db[:50])),
            ("garbage_100_bytes", "binding_error", lambda: self.ledger.write_bytes(b"X" * 100)),
        )
        for label, expected_status, mutate in precheck_cases:
            with self.subTest(sqlite_precheck=label):
                self.ledger.write_bytes(original_db)
                for suffix in ("-wal", "-shm", "-journal"):
                    p = self.workspace / ("llm-state.db" + suffix)
                    if p.exists():
                        p.unlink()
                mutate()
                before = _snapshot_tree(self.workspace)
                with patch("sqlite3.connect", side_effect=AssertionError(f"sqlite3.connect called on {label}")):
                    preflight = preflight_external_gates(self.workspace, now_utc=NOW)
                    self.assertEqual(preflight["nlp01_deepseek"]["ledger_status"], expected_status)
                    self.assertIsNone(preflight["nlp01_deepseek"]["ledger_id"])
                    self._assert_cli_error("assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id, "--now", NOW)
                self.assertEqual(_snapshot_tree(self.workspace), before)

        # Restore clean DB & remove sidecars
        self.ledger.write_bytes(original_db)
        for suffix in ("-wal", "-shm", "-journal"):
            p = self.workspace / ("llm-state.db" + suffix)
            if p.exists():
                p.unlink()

        # Part B: Non-CNY day currency -> binding_error (while yesterday USD + clean today -> bound_ok)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            db.execute("UPDATE days SET currency='USD' WHERE day=?", (NOW[:10],))
        before = _snapshot_tree(self.workspace)
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            bad_ccy = preflight_external_gates(self.workspace, now_utc=NOW, check_key_env=True)["nlp01_deepseek"]
            next_day_ok = preflight_external_gates(self.workspace, now_utc="2026-11-11T00:00:00Z", check_key_env=True)["nlp01_deepseek"]
        self.assertEqual(bad_ccy["ledger_status"], "binding_error")
        self.assertIn("ledger_binding_error", bad_ccy["blocking_reasons"])
        self.assertEqual(next_day_ok["ledger_status"], "bound_ok")
        self.assertTrue(next_day_ok["ready_for_controlled_smoke"])
        self.assertEqual(_snapshot_tree(self.workspace), before)

        # Part C: Schema 1 and Schema 2 ledgers (unbound -> ledger_schema3_required; bound -> binding_error)
        binding_bytes = (self.workspace / "llm-binding.json").read_bytes()
        for version in (1, 2):
            with self.subTest(schema_version=version):
                self.ledger.write_bytes(original_db)
                with closing(sqlite3.connect(self.ledger)) as db, db:
                    db.execute("DROP TABLE ledger_identity")
                    db.execute(f"PRAGMA user_version={version}")
                # With binding file -> binding_error
                (self.workspace / "llm-binding.json").write_bytes(binding_bytes)
                before_bound = _snapshot_tree(self.workspace)
                bound_res = preflight_external_gates(self.workspace, now_utc=NOW)["nlp01_deepseek"]
                self.assertEqual(bound_res["ledger_status"], "binding_error")
                self._assert_cli_error("assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id, "--now", NOW)
                self.assertEqual(_snapshot_tree(self.workspace), before_bound)
                # Without binding file -> unbound + ledger_schema3_required
                (self.workspace / "llm-binding.json").unlink()
                before_unbound = _snapshot_tree(self.workspace)
                unbound_res = preflight_external_gates(self.workspace, now_utc=NOW)["nlp01_deepseek"]
                self.assertEqual(unbound_res["ledger_status"], "unbound")
                self.assertIsNone(unbound_res["ledger_id"])
                self.assertIn("ledger_schema3_required", unbound_res["blocking_reasons"])
                self.assertIn("ledger_unbound_adoption_required", unbound_res["blocking_reasons"])
                self.assertEqual(_snapshot_tree(self.workspace), before_unbound)

    def _set_wal_mode(self):
        with closing(sqlite3.connect(self.ledger)) as db:
            db.execute("PRAGMA journal_mode=WAL")

    def _write_header_bytes(self, two_bytes: bytes):
        data = bytearray(self.ledger.read_bytes())
        data[18:20] = two_bytes
        self.ledger.write_bytes(bytes(data))

    # ------------------------------------------------------------------
    # 8. Preflight budget math: mixed statuses, previous day ignored, token exhaustion
    # ------------------------------------------------------------------
    def test_preflight_budget_math_mixed_statuses_previous_day_and_token_exhaustion(self):
        ensure_workspace_ledger(self.workspace)
        # Previous day calls (succeeded + failed + pending) MUST be ignored for NOW[:10]
        prev_client = self._client(lambda *_: ModelResponse('{"label":"prev"}', 50, 20), clock=lambda: PREV_STAMP)
        prev_client.generate({"day": "prev-ok"}, **REQUEST)
        prev_client.transport = lambda *_: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(ModelError):
            prev_client.generate({"day": "prev-fail"}, **REQUEST)
        prev_client.transport = lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            prev_client.generate({"day": "prev-pend"}, **REQUEST)

        # Today: 2 succeeded (charged != reserved), 1 failed (uses reserved), 1 pending (uses reserved + blocks)
        today_client = self._client(lambda *_: ModelResponse('{"label":"s1"}', 20, 8), clock=lambda: STAMP)
        today_client.generate({"day": "today-s1"}, **REQUEST)
        today_client.transport = lambda *_: ModelResponse('{"label":"s2"}', 40, 12)
        today_client.generate({"day": "today-s2"}, **REQUEST)
        today_client.transport = lambda *_: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaises(ModelError):
            today_client.generate({"day": "today-fail"}, **REQUEST)
        today_client.transport = lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            today_client.generate({"day": "today-pend"}, **REQUEST)

        with closing(sqlite3.connect(self.ledger)) as db:
            rows = db.execute(
                "SELECT status, reserved_cost, charged_cost, reserved_tokens, charged_tokens FROM calls WHERE day=?",
                (NOW[:10],),
            ).fetchall()
        self.assertEqual(len(rows), 4)
        exp_cost = sum(r[2] if r[0] == "succeeded" else r[1] for r in rows)
        exp_tokens = sum(r[4] if r[0] == "succeeded" else r[3] for r in rows)
        # Verify succeeded calls actually had charged < reserved so math distinguishes them
        self.assertTrue(any(r[0] == "succeeded" and r[2] < r[1] and r[4] < r[3] for r in rows))

        before = _snapshot_tree(self.workspace)
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            res = preflight_external_gates(self.workspace, now_utc=NOW, check_key_env=True)["nlp01_deepseek"]
        self.assertEqual(_snapshot_tree(self.workspace), before)
        b = res["budget"]
        self.assertEqual(b["day_succeeded_calls"], 2)
        self.assertEqual(b["day_failed_calls"], 1)
        self.assertEqual(b["day_pending_calls"], 1)
        self.assertEqual(b["consumed_micro_units"], exp_cost)
        self.assertEqual(b["remaining_micro_units"], DAILY_CAP_MICRO_UNITS - exp_cost)
        self.assertEqual(b["consumed_tokens"], exp_tokens)
        self.assertEqual(b["remaining_tokens"], DAILY_TOKEN_CAP - exp_tokens)
        self.assertEqual(res["blocking_reasons"], ["pending_calls_present"])
        self.assertFalse(res["ready_for_controlled_smoke"])

        # Token-cap exhaustion with remaining_micro_units > 0
        ws2 = self.temp / "token-cap-ws"
        ws2.mkdir()
        ensure_workspace_ledger(ws2)
        tok_db = ws2 / "llm-state.db"
        tok_client = ModelClient(
            tok_db,
            Policy(
                enabled=True, max_retries=0,
                daily_tokens=DAILY_TOKEN_CAP, budget_currency="CNY", daily_micro_units=DAILY_CAP_MICRO_UNITS,
                input_micro_units_per_million_tokens=2_000_000, output_micro_units_per_million_tokens=8_000_000,
                max_input_tokens=16_384, max_output_tokens=50_000,
            ),
            lambda *_: (_ for _ in ()).throw(TimeoutError()),
            clock=lambda: STAMP,
        )
        with self.assertRaises(ModelError):
            tok_client.generate({"exhaust": "tokens-1"}, **REQUEST)
        with closing(sqlite3.connect(tok_db)) as db:
            used_tokens = db.execute("SELECT SUM(reserved_tokens) FROM calls WHERE day=?", (NOW[:10],)).fetchone()[0]
        # Reserve the exact remaining tokens with a second failed call (same small payload size)
        first_input_bound = used_tokens - 50_000
        tok_client2 = ModelClient(
            tok_db,
            Policy(
                enabled=True, max_retries=0,
                daily_tokens=DAILY_TOKEN_CAP, budget_currency="CNY", daily_micro_units=DAILY_CAP_MICRO_UNITS,
                input_micro_units_per_million_tokens=2_000_000, output_micro_units_per_million_tokens=8_000_000,
                max_input_tokens=16_384, max_output_tokens=DAILY_TOKEN_CAP - used_tokens - first_input_bound,
            ),
            lambda *_: (_ for _ in ()).throw(TimeoutError()),
            clock=lambda: STAMP,
        )
        with self.assertRaises(ModelError):
            tok_client2.generate({"exhaust": "tokens-2"}, **REQUEST)
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            code, stdout, stderr = self._run_cli(
                "gate-readiness-preflight", "--workspace", str(ws2), "--now", NOW, "--check-key-env"
            )
        self.assertEqual((code, stderr), (2, ""))
        tok_report = json.loads(stdout)["nlp01_deepseek"]
        self.assertGreater(tok_report["budget"]["remaining_micro_units"], 0)
        self.assertEqual(tok_report["budget"]["remaining_tokens"], 0)
        self.assertEqual(tok_report["blocking_reasons"], ["daily_budget_exhausted"])
        self.assertFalse(tok_report["ready_for_controlled_smoke"])

    # ------------------------------------------------------------------
    # 9. Evidence assembly edge states & currency mismatch receipt
    # ------------------------------------------------------------------
    def test_evidence_assembly_edge_states_and_currency_mismatch_receipt(self):
        ensure_workspace_ledger(self.workspace)
        # 1) Failed call with ObservedTransportError (failure_recorded)
        fail_hash = sha256(b"provider-failure-id-49").hexdigest()
        client = self._client(lambda *_: (_ for _ in ()).throw(ObservedTransportError("provider_rate_limited", fail_hash)))
        with self.assertRaises(ModelError):
            client.generate({"case": "observed-failure"}, **REQUEST)
        with closing(sqlite3.connect(self.ledger)) as db:
            fail_call_id = db.execute("SELECT call_id FROM calls WHERE status='failed'").fetchone()[0]

        # 2) Pending call (absent correlation, usage missing)
        client.transport = lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            client.generate({"case": "pending-call"}, **REQUEST)
        with closing(sqlite3.connect(self.ledger)) as db:
            pend_call_id = db.execute("SELECT call_id FROM calls WHERE status='pending'").fetchone()[0]

        # 3) Succeeded call with id_unavailable (response id missing)
        raw_no_id = json.dumps({
            "model": "deepseek-flash",
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": '{"label":"noid"}'}}],
            "usage": {"prompt_tokens": 15, "completion_tokens": 5, "total_tokens": 20},
        }).encode("utf-8")
        ds_client = self._client(
            DeepSeekTransport("offline-key", opener=FakeOpener(FakeResponse(raw_no_id))),
            provider="deepseek", model="deepseek-flash",
        )
        noid_call_id = ds_client.generate({"case": "id-unavailable"}, **REQUEST).call_id

        # 4) Succeeded call with recorded ID for currency-mismatch receipt claim
        ok_call_id = self._record_deepseek_call(text_tag="receipt-ccy-test")
        usd_claim = self._write_receipt_claim(ok_call_id, currency="USD", billed=999999, filename="usd-claim.json")
        diff_claim = self._write_receipt_claim(ok_call_id, currency="CNY", billed=999, input_tokens=21, filename="diff-claim.json")
        scope = self._market_files("SSE")

        before = _snapshot_tree(self.workspace)
        ev_fail = assemble_external_gate_evidence(workspace=self.workspace, call_id=fail_call_id, now_utc=NOW)
        self.assertEqual(ev_fail["nlp01_evidence"]["correlation_status"], "failure_recorded")
        self.assertEqual(ev_fail["nlp01_evidence"]["response_id_sha256"], fail_hash)
        self.assertEqual(ev_fail["nlp01_evidence"]["evidence_gaps"], ["supplier_receipt_missing", "usage_missing"])

        ev_pend = assemble_external_gate_evidence(workspace=self.workspace, call_id=pend_call_id, now_utc=NOW)
        self.assertEqual(ev_pend["nlp01_evidence"]["call_status"], "pending")
        self.assertIsNone(ev_pend["nlp01_evidence"]["finished_at"])
        self.assertEqual(ev_pend["nlp01_evidence"]["evidence_gaps"], ["response_hash_missing", "supplier_receipt_missing", "usage_missing"])

        ev_noid = assemble_external_gate_evidence(workspace=self.workspace, call_id=noid_call_id, now_utc=NOW)
        self.assertEqual(ev_noid["nlp01_evidence"]["correlation_status"], "id_unavailable")
        self.assertIsNone(ev_noid["nlp01_evidence"]["response_id_sha256"])
        self.assertEqual(ev_noid["nlp01_evidence"]["evidence_gaps"], ["response_hash_missing", "supplier_receipt_missing"])

        ev_usd = assemble_external_gate_evidence(workspace=self.workspace, call_id=ok_call_id, receipt_claim_file=usd_claim, now_utc=NOW)
        rc_usd = ev_usd["nlp01_evidence"]["receipt_comparison"]
        self.assertEqual(rc_usd["amount_comparison"], "not_comparable_currency_mismatch")
        self.assertIn("currency", rc_usd["mismatched_fields"])
        self.assertNotIn("billed_micro_units", rc_usd["mismatched_fields"])

        ev_diff = assemble_external_gate_evidence(workspace=self.workspace, call_id=ok_call_id, receipt_claim_file=diff_claim, now_utc=NOW)
        rc_diff = ev_diff["nlp01_evidence"]["receipt_comparison"]
        self.assertEqual(rc_diff["amount_comparison"], "configured_estimate_only")
        self.assertEqual(rc_diff["mismatched_fields"], ["billed_micro_units", "input_tokens"])

        # MKT-01 only without --workspace -> workspace_sha256 is None; with --workspace -> populated
        ev_mkt_no_ws = assemble_external_gate_evidence(now_utc=NOW, **scope)
        self.assertIsNone(ev_mkt_no_ws["workspace_sha256"])
        ev_mkt_ws = assemble_external_gate_evidence(workspace=self.workspace, now_utc=NOW, **scope)
        self.assertEqual(len(ev_mkt_ws["workspace_sha256"]), 64)
        self.assertEqual(_snapshot_tree(self.workspace), before)

    # ------------------------------------------------------------------
    # 10. Path safety: UNC & Windows NTFS junctions on EVERY target
    # ------------------------------------------------------------------
    def test_path_safety_unc_and_windows_ntfs_junctions_all_targets(self):
        call_id = self._record_deepseek_call()
        claim = self._write_receipt_claim(call_id)
        scope = self._market_files("SSE")
        after = self.workspace / "after.json"
        after.write_bytes(_sample_with_prices(("20261008", "20261009"), prices=SENTINEL_PRICES_AFTER))

        # UNC paths rejected on workspace, calendar, sample, sample-after, receipt-claim
        for unc in (rf"\\server\share\{CANARY_WS_NAME}", f"//server/share/{CANARY_WS_NAME}"):
            self._assert_cli_error("gate-readiness-preflight", "--workspace", unc, "--now", NOW, forbidden=(unc,))
            self._assert_cli_error("assemble-gate-evidence", "--workspace", unc, "--call-id", call_id, "--now", NOW, forbidden=(unc,))
            for flag in ("--calendar-file", "--sample-file"):
                bad_scope = dict(scope)
                bad_scope[flag.removeprefix("--").replace("-", "_")] = unc
                self._assert_cli_error(
                    "gate-readiness-preflight", "--workspace", str(self.workspace), "--skip-nlp01",
                    "--now", NOW, *self._market_cli(bad_scope), forbidden=(unc,),
                )
            self._assert_cli_error(
                "assemble-gate-evidence", "--now", NOW, "--sample-after-file", unc, *self._market_cli(scope), forbidden=(unc,),
            )
            self._assert_cli_error(
                "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
                "--receipt-claim", unc, "--now", NOW, forbidden=(unc,),
            )

        # Windows NTFS junctions on:
        # 1) workspace itself
        ws_junc = self.temp / "junc-ws"
        self._create_junction(ws_junc, self.workspace)
        self._assert_cli_error("gate-readiness-preflight", "--workspace", str(ws_junc), "--now", NOW)
        self._assert_cli_error("assemble-gate-evidence", "--workspace", str(ws_junc), "--call-id", call_id, "--now", NOW)

        # 2) ancestor of workspace
        nested_real = self.temp / "real-parent"
        nested_child = nested_real / "inner-ws"
        nested_child.mkdir(parents=True)
        ancestor_junc = self.temp / "junc-ancestor"
        self._create_junction(ancestor_junc, nested_real)
        self._assert_cli_error("gate-readiness-preflight", "--workspace", str(ancestor_junc / "inner-ws"), "--now", NOW)

        # 3) calendar, sample, sample-after, receipt-claim via junction ancestor
        junc_cal = ws_junc / scope["calendar_file"].name
        junc_sample = ws_junc / scope["sample_file"].name
        junc_after = ws_junc / after.name
        junc_claim = ws_junc / claim.name
        self._assert_cli_error(
            "gate-readiness-preflight", "--workspace", str(self.workspace), "--skip-nlp01", "--now", NOW,
            *self._market_cli({**scope, "calendar_file": junc_cal}),
        )
        self._assert_cli_error(
            "gate-readiness-preflight", "--workspace", str(self.workspace), "--skip-nlp01", "--now", NOW,
            *self._market_cli({**scope, "sample_file": junc_sample}),
        )
        self._assert_cli_error(
            "assemble-gate-evidence", "--now", NOW, "--sample-after-file", str(junc_after), *self._market_cli(scope),
        )
        self._assert_cli_error(
            "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
            "--receipt-claim", str(junc_claim), "--now", NOW,
        )

        # 4) ledger-backup-manifest.json as NTFS junction (live AND dangling) -> blocks with isolated_restore_not_live
        marker_target = self.temp / "marker-target"
        marker_target.mkdir()
        marker = self.workspace / "ledger-backup-manifest.json"
        self._create_junction(marker, marker_target)
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            code, stdout, stderr = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--check-key-env")
        self.assertEqual((code, stderr), (2, ""))
        self.assertTrue(json.loads(stdout)["nlp01_deepseek"]["isolated_backup_marker_present"])
        self.assertIn("isolated_restore_not_live", json.loads(stdout)["nlp01_deepseek"]["blocking_reasons"])
        # Dangling junction (remove target) still detected via _linked(marker)
        marker_target.rmdir()
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            code, stdout, stderr = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--check-key-env")
        self.assertEqual((code, stderr), (2, ""))
        self.assertTrue(json.loads(stdout)["nlp01_deepseek"]["isolated_backup_marker_present"])
        marker.rmdir()

        # 5) llm-binding.json as NTFS junction -> symlink_forbidden, ZERO sqlite3.connect
        ws_bind = self.temp / "ws-junc-binding"
        ws_bind.mkdir()
        ensure_workspace_ledger(ws_bind)
        (ws_bind / "llm-binding.json").unlink()
        bind_target = self.temp / "bind-target"
        bind_target.mkdir()
        self._create_junction(ws_bind / "llm-binding.json", bind_target)
        with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect on linked binding")):
            code, stdout, stderr = self._run_cli("gate-readiness-preflight", "--workspace", str(ws_bind), "--now", NOW)
            self.assertEqual((code, stderr), (2, ""))
            nlp = json.loads(stdout)["nlp01_deepseek"]
            self.assertEqual(nlp["ledger_status"], "symlink_forbidden")
            self.assertIn("ledger_symlink_forbidden", nlp["blocking_reasons"])
            self._assert_cli_error("assemble-gate-evidence", "--workspace", str(ws_bind), "--call-id", call_id, "--now", NOW)

        # 6) llm-state.db as NTFS junction -> symlink_forbidden, ZERO sqlite3.connect
        ws_db = self.temp / "ws-junc-db"
        ws_db.mkdir()
        db_target = self.temp / "db-target"
        db_target.mkdir()
        self._create_junction(ws_db / "llm-state.db", db_target)
        with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect on linked db")):
            code, stdout, stderr = self._run_cli("gate-readiness-preflight", "--workspace", str(ws_db), "--now", NOW)
            self.assertEqual((code, stderr), (2, ""))
            nlp = json.loads(stdout)["nlp01_deepseek"]
            self.assertEqual(nlp["ledger_status"], "symlink_forbidden")
            self.assertIn("ledger_symlink_forbidden", nlp["blocking_reasons"])
            self._assert_cli_error("assemble-gate-evidence", "--workspace", str(ws_db), "--call-id", call_id, "--now", NOW)

        # 7) llm-state.db-wal sidecar as NTFS junction -> symlink_forbidden, ZERO sqlite3.connect
        ws_wal_junc = self.temp / "ws-junc-wal"
        ws_wal_junc.mkdir()
        ensure_workspace_ledger(ws_wal_junc)
        wal_target = self.temp / "wal-target"
        wal_target.mkdir()
        self._create_junction(ws_wal_junc / "llm-state.db-wal", wal_target)
        with patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect on linked wal")):
            nlp = preflight_external_gates(ws_wal_junc, now_utc=NOW)["nlp01_deepseek"]
            self.assertEqual(nlp["ledger_status"], "symlink_forbidden")
            self._assert_cli_error("assemble-gate-evidence", "--workspace", str(ws_wal_junc), "--call-id", call_id, "--now", NOW)

        # 8) Oversized input files & invalid UTF-8 bytes
        oversized_sample = self.workspace / "huge-sample.json"
        oversized_sample.write_bytes(b" " * (256 * 1024 + 1))
        self._assert_cli_error(
            "gate-readiness-preflight", "--workspace", str(self.workspace), "--skip-nlp01", "--now", NOW,
            *self._market_cli({**scope, "sample_file": oversized_sample}),
        )
        oversized_claim = self.workspace / "huge-claim.json"
        oversized_claim.write_bytes(b" " * (16 * 1024 + 1))
        self._assert_cli_error(
            "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
            "--receipt-claim", str(oversized_claim), "--now", NOW,
        )
        bad_utf8 = self.workspace / "bad-utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe\xfd")
        res = preflight_external_gates(self.workspace, now_utc=NOW, evaluate_nlp01=False, **{**scope, "calendar_file": bad_utf8})
        self.assertEqual(res["mkt01_market"]["calendar_status"], "invalid")
        self._assert_cli_error(
            "assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id,
            "--receipt-claim", str(bad_utf8), "--now", NOW,
        )

    # ------------------------------------------------------------------
    # 11. Exact CLI exit codes & Markdown renderer contract + zero I/O
    # ------------------------------------------------------------------
    def test_cli_exit_codes_and_markdown_renderer_determinism_and_zero_io(self):
        call_id = self._record_deepseek_call()
        claim = self._write_receipt_claim(call_id)
        scope = self._market_files("SSE")
        after = self.workspace / "after-md.json"
        after.write_bytes(_sample_with_prices(("20261008", "20261009"), prices=SENTINEL_PRICES_AFTER))

        # Preflight exit 0 (ready): NLP-only, MKT-only, dual-track
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            c1, out1, err1 = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--check-key-env")
            c2, out2, err2 = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--check-key-env", *self._market_cli(scope))
        c3, out3, err3 = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--skip-nlp01", *self._market_cli(scope))
        self.assertEqual((c1, err1, c2, err2, c3, err3), (0, "", 0, "", 0, ""))
        self.assertTrue(json.loads(out1)["overall_ready"])
        self.assertTrue(json.loads(out2)["overall_ready"])
        self.assertTrue(json.loads(out3)["overall_ready"])

        # Preflight exit 2 (blocked): NLP blocked + MKT ready; NLP ready + MKT blocked
        c4, out4, err4 = self._run_cli("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, *self._market_cli(scope))
        self.assertEqual((c4, err4), (2, ""))
        self.assertFalse(json.loads(out4)["overall_ready"])
        incomplete_sample = self.workspace / "incomplete.json"
        incomplete_sample.write_bytes(_sample_with_prices(("20261009",)))
        with patch.object(os, "environ", _StrictEnvGuard(CANARY_KEY_VALID, allow_key=True)):
            c5, out5, err5 = self._run_cli(
                "gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, "--check-key-env",
                *self._market_cli({**scope, "sample_file": incomplete_sample}),
            )
        self.assertEqual((c5, err5), (2, ""))
        self.assertFalse(json.loads(out5)["overall_ready"])

        # Preflight exit 1 (invalid args / paths)
        file_as_ws = self.workspace / "not-a-dir.txt"
        file_as_ws.write_text("x", encoding="utf-8")
        for bad_args in (
            ("gate-readiness-preflight", "--workspace", str(file_as_ws), "--now", NOW),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--now"),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--check-key-env=1"),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "extra-positional"),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--skip-nlp01", "--now", NOW),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--market-exchange", "SSE", "--now", NOW),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, *self._market_cli({**scope, "symbol": "399300.SZ"})),
            ("gate-readiness-preflight", "--workspace", str(self.workspace), "--now", NOW, *self._market_cli({**scope, "start_date": "2026-10-09", "end_date": "2026-10-07"})),
            ("assemble-gate-evidence", "--now", NOW),
            ("assemble-gate-evidence", "--call-id", call_id, "--now", NOW),
            ("assemble-gate-evidence", "--workspace", str(self.workspace), "--receipt-claim", str(claim), "--now", NOW),
            ("assemble-gate-evidence", "--workspace", str(self.workspace), "--sample-after-file", str(after), "--now", NOW),
            ("assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", call_id, "--format", "xml", "--now", NOW),
            ("assemble-gate-evidence", "--workspace", str(self.workspace), "--call-id", "call_" + "0" * 32, "--now", NOW),
        ):
            with self.subTest(bad_cli=bad_args):
                self._assert_cli_error(*bad_args)

        # Markdown renderer: validates first, deterministic, zero I/O
        ev = assemble_external_gate_evidence(
            workspace=self.workspace, call_id=call_id, receipt_claim_file=claim,
            sample_after_file=after, now_utc=NOW, **scope,
        )
        with (
            patch("builtins.open", side_effect=AssertionError("open forbidden in renderer")),
            patch.object(Path, "open", side_effect=AssertionError("Path.open forbidden in renderer")),
            patch("sqlite3.connect", side_effect=AssertionError("sqlite3.connect forbidden in renderer")),
            patch.object(os, "environ", _StrictEnvGuard()),
            patch("socket.create_connection", side_effect=AssertionError("socket forbidden in renderer")),
        ):
            md1 = render_external_gate_evidence_markdown(ev)
            md2 = render_external_gate_evidence_markdown(ev)
            self.assertEqual(md1, md2)
            self.assertIn("## NLP-01 模型调用", md1)
            self.assertIn("## MKT-01 行情样本", md1)
            self.assertIn(call_id, md1)
            self.assertIn("2026-10-08", md1)
            self.assertIn("2026-10-09", md1)
            # Invalid payload rejected immediately
            broken = deepcopy(ev)
            broken["invoice_verified"] = True
            with self.assertRaises(ContractError):
                render_external_gate_evidence_markdown(broken)

    # ------------------------------------------------------------------
    # 12. Additional adversarial edge cases + real subprocess CLI checks
    # ------------------------------------------------------------------
    def test_additional_adversarial_edge_cases_and_subprocess_cli(self):
        ensure_workspace_ledger(self.workspace)
        # 1) Pending call + receipt-claim -> missing_local_fields populated, validator rejects overlap
        client = self._client(lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        with self.assertRaises(KeyboardInterrupt):
            client.generate({"case": "pending-with-claim"}, **REQUEST)
        with closing(sqlite3.connect(self.ledger)) as db:
            pend_id = db.execute("SELECT call_id FROM calls WHERE status='pending'").fetchone()[0]
        pend_claim = self._write_receipt_claim(pend_id, filename="pend-claim.json")
        ev_pend_claim = assemble_external_gate_evidence(
            workspace=self.workspace, call_id=pend_id, receipt_claim_file=pend_claim, now_utc=NOW
        )
        rc = ev_pend_claim["nlp01_evidence"]["receipt_comparison"]
        self.assertEqual(rc["missing_local_fields"], ["input_tokens", "output_tokens", "response_id_sha256"])
        self.assertNotIn("input_tokens", rc["mismatched_fields"])
        # Validator must reject overlapping missing_local_fields & mismatched_fields
        bad_overlap = deepcopy(ev_pend_claim)
        bad_overlap["nlp01_evidence"]["receipt_comparison"]["mismatched_fields"].append("input_tokens")
        with self.assertRaises(ContractError):
            validate_external_gate_evidence(bad_overlap)

        # 2) Sample without calendar in preflight -> calendar_status=not_evaluated, blockers=[calendar_invalid, sample_invalid]
        scope = self._market_files("SSE")
        no_cal = preflight_external_gates(
            self.workspace, now_utc=NOW, evaluate_nlp01=False,
            market_exchange="SSE", sample_file=scope["sample_file"],
            symbol="000300.SH", start_date="2026-10-07", end_date="2026-10-09",
        )["mkt01_market"]
        self.assertEqual(no_cal["calendar_status"], "not_evaluated")
        self.assertIsNone(no_cal["calendar_snapshot_sha256"])
        self.assertEqual(no_cal["sample_audit_status"], "invalid")
        self.assertEqual(no_cal["blocking_reasons"], ["calendar_invalid", "sample_invalid"])

        # 3) Holiday-only range (0 scheduled sessions) & cross-exchange calendar
        holiday_only = preflight_external_gates(
            self.workspace, now_utc=NOW, evaluate_nlp01=False,
            market_exchange="SSE", calendar_file=scope["calendar_file"],
            start_date="2026-10-01", end_date="2026-10-07",
        )["mkt01_market"]
        self.assertEqual(holiday_only["calendar_status"], "invalid")
        self.assertIsNone(holiday_only["calendar_snapshot_sha256"])
        self._assert_cli_error(
            "assemble-gate-evidence", "--now", NOW,
            *self._market_cli({**scope, "start_date": "2026-10-01", "end_date": "2026-10-07"}),
        )
        szse_scope = self._market_files("SZSE")
        cross_cal = preflight_external_gates(
            self.workspace, now_utc=NOW, evaluate_nlp01=False,
            **{**scope, "calendar_file": szse_scope["calendar_file"]},
        )["mkt01_market"]
        self.assertEqual(cross_cal["calendar_status"], "invalid")
        self.assertEqual(cross_cal["sample_audit_status"], "invalid")
        self._assert_cli_error(
            "assemble-gate-evidence", "--now", NOW,
            *self._market_cli({**scope, "calendar_file": szse_scope["calendar_file"]}),
        )

        # 4) Real subprocess CLI check with canary DEEPSEEK_API_KEY in env -> exit 2 (pending call) & zero leak
        env = {k: v for k, v in os.environ.items() if k != KEY_NAME}
        env[KEY_NAME] = CANARY_KEY_VALID
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        import sys
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", "gate-readiness-preflight",
             "--workspace", str(self.workspace), "--now", NOW, "--check-key-env"],
            capture_output=True, text=True, encoding="utf-8", env=env, check=False,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertNotIn(CANARY_KEY_VALID, proc.stdout)
        self.assertNotIn(CANARY_WS_NAME, proc.stdout)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["nlp01_deepseek"]["key_env_present"])
        self.assertTrue(parsed["nlp01_deepseek"]["key_format_valid"])
        self.assertEqual(parsed["nlp01_deepseek"]["blocking_reasons"], ["pending_calls_present"])


if __name__ == "__main__":
    unittest.main()
