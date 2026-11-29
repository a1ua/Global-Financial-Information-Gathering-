"""Independent adversarial QA tests for Batch50 (B50-NLP02-EXTRACTION-RUNNER)."""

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
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.request

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.extraction_runner import (
    EXTRACTION_MODELS,
    EXTRACTION_PROMPT_VERSION,
    EXTRACTION_RULES_VERSION,
    EXTRACTION_WIRE_OUTPUT_SCHEMA,
    EXTRACTION_WIRE_SCHEMA_VERSION,
    EXTRACTOR_VERSION,
    MAX_EXTRACTION_ITEMS,
    MAX_INPUT_TEXT_CHARS,
    MAX_INPUT_TEXT_UTF8_BYTES,
    QUARANTINE_REASON_CODES,
    derive_extraction_reason_codes,
    validate_extraction_proposal,
    validate_extraction_run_result,
    validate_extraction_verification,
)
from market_intel.llm import ModelError, ModelResponse
from market_intel.llm.deepseek import DeepSeekTransport
from market_intel.ops.candidate_snapshot import (
    INPUTS_FILE,
    MANIFEST_FILE,
    freeze_candidate_snapshot,
    replay_candidate_snapshot,
)
from market_intel.pipeline.process.evidence import (
    bind_extraction_output,
    render_extraction_run_markdown,
    truncate_source_text,
    verify_extraction_run_file,
)
from market_intel.pipeline.process.extract import run_extraction_candidates
from market_intel.store import connect, insert_immutable
from test_deepseek import FakeOpener, FakeResponse, completion
from test_evidence_candidates import CUTOFF, fixture


STAMP = datetime(2026, 11, 29, 14, 30, 0, tzinfo=timezone.utc)
CANARY_KEY = "sk-qa-b50-secret-canary-99887766"
CANARY_VALUE = "UNTRUSTED_SECRET_VALUE_QA_B50_7766"
CONTROL_CHARS = ("\x00", "\x07", "\x08", "\t", "\n", "\r", "\x1f", "\x7f")


class _StrictEnvGuard(dict):
    def _fail(self, *_args, **_kwargs):
        raise AssertionError("forbidden os.environ access")

    __getitem__ = _fail
    __contains__ = _fail
    get = _fail
    keys = _fail
    items = _fail
    values = _fail
    __iter__ = _fail
    copy = _fail


class _StrSubclass(str):
    pass


class _DictSubclass(dict):
    pass


class _ListSubclass(list):
    pass


def _wire(quote="中央指数上涨", **changes):
    return {
        "abstain": False,
        "abstain_reason": "",
        "title": "模型标题",
        "fact_summary": "模型事实摘要",
        "category": "macro",
        "markets": ["A"],
        "entities": [],
        "relation": "reports",
        "claim_key": "fact_summary",
        "quote": quote,
        **changes,
    }


def _response(value):
    return ModelResponse(json.dumps(value, ensure_ascii=False), 80, 30)


def _snapshot_tree(root):
    items = {}
    for path in sorted([root, *root.rglob("*")], key=lambda p: str(p)):
        rel = str(path.relative_to(root))
        st = path.lstat()
        items[rel] = (st.st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return items


def _create_link(link_path, target_dir):
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(f"mklink /J failed: {proc.stderr}")
        return lambda: link_path.rmdir() if (link_path.exists() or link_path.lstat()) else None
    link_path.symlink_to(target_dir, target_is_directory=True)
    return lambda: link_path.unlink() if link_path.is_symlink() else None


def _remove_link(link_path):
    try:
        if os.name == "nt":
            link_path.rmdir()
        else:
            link_path.unlink()
    except OSError:
        pass


def _valid_proposal(**overrides):
    quote = overrides.get("quote", "中央指数上涨")
    proposal = {
        "schema_version": "extraction-proposal/0.1",
        "is_synthetic": False,
        "raw_item_id": "raw_a_1",
        "source_id": "fed_press",
        "storage_policy": "full_text",
        "content_sha256": "a" * 64,
        "normalization_version": "norm/0.1",
        "title": "标题",
        "fact_summary": "事实摘要",
        "category": "macro",
        "markets": ["A", "US"],
        "entities": [{"name": "中央指数", "code": "000300", "type": "index"}],
        "relation": "supports",
        "claim_key": "fact_summary",
        "locator": {
            "field": "normalized_text",
            "offset_unit": "unicode_code_point",
            "start": 2,
            "end": 2 + len(quote),
        },
        "quote": quote,
        "validation_status": "exact_quote_match",
        "extraction_method": "model",
        "extractor_version": EXTRACTOR_VERSION,
        "extraction_quality": "structurally_valid",
        "content_support_reviewed": False,
    }
    proposal.update(overrides)
    return proposal


def _valid_item(index=1, *, status="accepted", synthetic=False, cache_hit=False, **overrides):
    proposal = _valid_proposal(
        is_synthetic=synthetic,
        raw_item_id=f"raw_{index}",
        source_id="fed_press",
        storage_policy="full_text",
        content_sha256=f"{index:064x}",
    ) if status == "accepted" else None
    reason_map = {
        "accepted": None,
        "abstained": "model_abstained_missing_evidence",
        "quarantined": "quote_not_found",
        "model_failed": "transport_timeout",
        "not_attempted": "stopped_after_prior_model_error",
    }
    has_call = status in {"accepted", "abstained", "quarantined"}
    item = {
        "index": index,
        "event_id": f"evt_{index}",
        "event_version_id": f"ev_{index}",
        "raw_item_id": f"raw_{index}",
        "source_id": "fed_press",
        "storage_policy": "full_text",
        "content_sha256": f"{index:064x}",
        "is_synthetic": synthetic,
        "input_truncated": False,
        "input_char_count": 20,
        "status": status,
        "call_id": f"call_{index:032x}" if has_call else None,
        "cache_hit": cache_hit if has_call else None,
        "reason_code": reason_map[status],
        "proposal": proposal,
    }
    item.update(overrides)
    return item


def _valid_run_result(*, items=None, mode="mock", max_items=5, replay_candidate_count=None, **overrides):
    if items is None:
        items = [_valid_item(1)]
    if replay_candidate_count is None:
        replay_candidate_count = len(items)
    provider, model = EXTRACTION_MODELS[mode]
    counts = {s: 0 for s in ("accepted", "abstained", "quarantined", "model_failed", "not_attempted")}
    for item in items:
        counts[item["status"]] += 1
    flags = [item["is_synthetic"] for item in items]
    if not flags:
        data_status, is_syn, mixed = "empty", False, False
    elif all(flags):
        data_status, is_syn, mixed = "synthetic", True, False
    elif not any(flags):
        data_status, is_syn, mixed = "real", False, False
    else:
        data_status, is_syn, mixed = "mixed", False, True
    attempted = len(items) - counts["not_attempted"]
    live_called = mode == "live" and any(
        item["status"] != "not_attempted" and item["cache_hit"] is not True for item in items
    )
    payload = {
        "schema_version": "extraction-run-result/0.1",
        "run_id": "run_qa_001",
        "executed_at": "2026-11-29T14:30:00.000000Z",
        "mode": mode,
        "provider": provider,
        "model": model,
        "prompt_version": EXTRACTION_PROMPT_VERSION,
        "rules_version": EXTRACTION_RULES_VERSION,
        "wire_schema_version": EXTRACTION_WIRE_SCHEMA_VERSION,
        "live_called": live_called,
        "model_called": attempted > 0,
        "written_to_production_db": False,
        "content_support_reviewed": False,
        "workspace_sha256": "b" * 64,
        "replay_sha256": "c" * 64,
        "input_manifest_sha256": "d" * 64,
        "ledger_id": ("ledger_" + "e" * 32) if attempted > 0 else None,
        "data_status": data_status,
        "is_synthetic": is_syn,
        "mixed_test_data": mixed,
        "max_items": max_items,
        "replay_candidate_count": replay_candidate_count,
        "selected_count": len(items),
        "counts": counts,
        "status": "stopped" if counts["model_failed"] == 1 else "completed",
        "results": items,
    }
    payload["reason_codes"] = derive_extraction_reason_codes(payload)
    payload.update(overrides)
    return payload


def _valid_verification(**overrides):
    payload = {
        "schema_version": "extraction-run-verification/0.1",
        "status": "verified",
        "read_only": True,
        "network_called": False,
        "model_called": False,
        "content_support_reviewed": False,
        "run_id": "run_qa_001",
        "mode": "mock",
        "input_manifest_sha256": "a" * 64,
        "replay_sha256": "b" * 64,
        "result_sha256": "c" * 64,
        "selected_count": 2,
        "verified_proposals_count": 1,
        "abstained_count": 1,
        "quarantined_count": 0,
        "model_failed_count": 0,
        "not_attempted_count": 0,
        "data_status": "real",
        "is_synthetic": False,
        "mixed_test_data": False,
    }
    payload.update(overrides)
    return payload


class _BaseQATestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="qa-b50-")))
        self.source = self.root / "source"
        self.replay = self.root / "replay"
        self.workspace = self.root / "workspace 秘密 # %25"
        self.output = self.root / "result.json"
        for target in (
            "market_intel.llm.deepseek._NetworkOpener.open",
            "socket.create_connection",
            "urllib.request.urlopen",
            "http.client.HTTPSConnection.connect",
        ):
            mocked = self.enterContext(patch(target, side_effect=AssertionError(f"network forbidden: {target}")))
            self.addCleanup(mocked.assert_not_called)

    def make_bundle(self, name="a", *, text="起点😀中央指数上涨 000300，收盘。", synthetic=False, metadata=False, title=None):
        bundle = fixture(name, synthetic=synthetic)
        raw, event, evidence = bundle["raw"], bundle["event"], bundle["evidence"]
        digest = sha256(text.encode("utf-8")).hexdigest()
        raw.update(normalized_text=text, content_sha256=digest, content_ref=f"raw/{digest}.txt")
        if title is not None:
            raw["title"] = title
        event["fact_summary"] = text[:60]
        evidence["quote"] = text[:60]
        evidence["locator"]["end"] = len(evidence["quote"])
        if metadata:
            raw.update(title=text, storage_policy="metadata_only")
            event.update(title=text, fact_summary=text, extraction_quality="metadata_only")
            evidence.update(quote=text, relation="reports", claim_key="title")
            evidence["locator"]["end"] = len(text)
        return bundle

    def make_replay(self, *bundles, replay_dir=None, source_dir=None, receipt_at="2026-11-09T00:00:01Z"):
        src = source_dir or self.source
        dst = replay_dir or self.replay
        with closing(connect(src / "market.db")) as db, db:
            for bundle in bundles:
                for key, table, pk in (
                    ("raw", "raw_items", "raw_item_id"),
                    ("event", "event_versions", "event_version_id"),
                    ("evidence", "evidence", "evidence_id"),
                ):
                    insert_immutable(db, table, pk, bundle[key])
                raw = bundle["raw"]
                raw_path = src / raw["content_ref"]
                raw_path.parent.mkdir(parents=True, exist_ok=True)
                raw_path.write_bytes(raw["normalized_text"].encode("utf-8"))
                if not raw["is_synthetic"]:
                    db.execute(
                        "INSERT INTO availability_receipts VALUES (?,?)",
                        (bundle["event"]["event_version_id"], receipt_at),
                    )
        manifest_dir = self.root / f"frozen-{len(list(self.root.iterdir()))}-{dst.name}"
        freeze_candidate_snapshot(src, manifest_dir, CUTOFF, max_candidates=10, include_synthetic=True)
        replay_candidate_snapshot(src, manifest_dir / MANIFEST_FILE, dst)

    def run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main([str(a) for a in argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def make_fake_deepseek(self, responses, *, key=CANARY_KEY):
        if not isinstance(responses, list):
            responses = [responses]
        fake_resps = []
        for item in responses:
            if isinstance(item, FakeResponse):
                fake_resps.append(item)
            else:
                content = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
                fake_resps.append(
                    FakeResponse(
                        completion(
                            choices=[{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]
                        )
                    )
                )
        opener = FakeOpener(*fake_resps)
        return DeepSeekTransport(key, opener=opener), opener


class ContractValidatorsAdversarialTests(unittest.TestCase):
    def assert_rejects_without_echo(self, validator, payload, canary=CANARY_VALUE):
        before = deepcopy(payload)
        with self.assertRaises(ContractError) as ctx:
            validator(payload)
        self.assertEqual(payload, before, "validator mutated input on failure")
        self.assertNotIn(canary, str(ctx.exception))
        self.assertNotIn(CANARY_KEY, str(ctx.exception))

    def test_frozen_constants_and_schema_shape(self):
        self.assertEqual(EXTRACTION_PROMPT_VERSION, "nlp02-extraction/0.1")
        self.assertEqual(EXTRACTION_RULES_VERSION, "nlp02-evidence-binding/0.1")
        self.assertEqual(EXTRACTION_WIRE_SCHEMA_VERSION, "nlp02-extraction-wire/0.1")
        self.assertEqual(EXTRACTOR_VERSION, "nlp02-extraction-runner/0.1")
        self.assertEqual(MAX_EXTRACTION_ITEMS, 10)
        self.assertEqual(MAX_INPUT_TEXT_CHARS, 1500)
        self.assertEqual(MAX_INPUT_TEXT_UTF8_BYTES, 3000)
        self.assertEqual(len(QUARANTINE_REASON_CODES), 10)
        self.assertEqual(len(EXTRACTION_WIRE_OUTPUT_SCHEMA["required"]), 10)
        self.assertIs(EXTRACTION_WIRE_OUTPUT_SCHEMA["additionalProperties"], False)

    def test_proposal_validator_exact_keys_types_bounds_and_invariants(self):
        base = _valid_proposal()
        self.assertEqual(len(base), 21)
        before = deepcopy(base)
        validate_extraction_proposal(base)
        self.assertEqual(base, before)

        # Missing & extra keys on proposal, locator, entity
        for key in list(base.keys()):
            missing = deepcopy(base)
            del missing[key]
            self.assert_rejects_without_echo(validate_extraction_proposal, missing)
        self.assert_rejects_without_echo(validate_extraction_proposal, {**base, "extra": CANARY_VALUE})
        self.assert_rejects_without_echo(validate_extraction_proposal, _DictSubclass(base))

        for loc_key in ("field", "offset_unit", "start", "end"):
            loc = deepcopy(base["locator"])
            del loc[loc_key]
            self.assert_rejects_without_echo(validate_extraction_proposal, {**base, "locator": loc})
        self.assert_rejects_without_echo(
            validate_extraction_proposal, {**base, "locator": {**base["locator"], "extra": 1}}
        )
        for ent_key in ("name", "code", "type"):
            ent = deepcopy(base["entities"][0])
            del ent[ent_key]
            self.assert_rejects_without_echo(validate_extraction_proposal, {**base, "entities": [ent]})
        self.assert_rejects_without_echo(
            validate_extraction_proposal, {**base, "entities": [{**base["entities"][0], "extra": 1}]}
        )

        # Bool masquerading as int, int masquerading as bool, subclasses, surrogates, controls, trailing whitespace
        mutations = [
            {"is_synthetic": 0},
            {"is_synthetic": 1},
            {"content_support_reviewed": 0},
            {"content_support_reviewed": True},
            {"locator": {**base["locator"], "start": True, "end": 7}},
            {"locator": {**base["locator"], "start": False, "end": 6}},
            {"locator": {**base["locator"], "start": 0, "end": True}},
            {"locator": {**base["locator"], "start": -1, "end": 5}},
            {"locator": {**base["locator"], "start": 2, "end": 2}},
            {"locator": {**base["locator"], "start": 2, "end": 9}},  # end - start != len(quote)
            {"locator": {**base["locator"], "field": "title"}},
            {"locator": {**base["locator"], "offset_unit": "utf8_byte"}},
            {"storage_policy": "full_text_fixture", "is_synthetic": False},
            {"raw_item_id": "raw_a_1\n"},
            {"source_id": CANARY_VALUE + " bad"},
            {"content_sha256": "A" * 64},
            {"content_sha256": "a" * 64 + "\n"},
            {"content_sha256": CANARY_VALUE},
            {"normalization_version": ""},
            {"normalization_version": "   "},
            {"normalization_version": "\ud800"},
            {"title": ""},
            {"title": "   "},
            {"title": "x" * 301},
            {"title": _StrSubclass("标题")},
            {"title": "bad\ud800title"},
            {"fact_summary": "x" * 601},
            {"quote": "x" * 1001, "locator": {**base["locator"], "start": 0, "end": 1001}},
            {"quote": "   ", "locator": {**base["locator"], "start": 0, "end": 3}},
            {"quote": "\ud800", "locator": {**base["locator"], "start": 0, "end": 1}},
            {"markets": []},
            {"markets": ["A", "A"]},
            {"markets": ["A", "US", "GLOBAL", "A"]},
            {"markets": _ListSubclass(["A"])},
            {"entities": _ListSubclass(base["entities"])},
            {"entities": [{"name": f"e{i}", "code": None, "type": "other"} for i in range(11)]},
            {"entities": [{"name": " ", "code": None, "type": "other"}]},
            {"entities": [{"name": "a" * 121, "code": None, "type": "other"}]},
            {"entities": [{"name": "ok", "code": "", "type": "other"}]},
            {"entities": [{"name": "ok", "code": "   ", "type": "other"}]},
            {"entities": [{"name": "ok", "code": "c" * 33, "type": "other"}]},
            {"entities": [{"name": "dup", "code": None, "type": "stock"}, {"name": "dup", "code": None, "type": "stock"}]},
            {"extraction_quality": "metadata_only"},
            {"schema_version": CANARY_VALUE},
            {"validation_status": CANARY_VALUE},
            {"extraction_method": "rule"},
            {"extractor_version": "other/0.1"},
        ]
        for ctrl in CONTROL_CHARS:
            mutations.extend([
                {"title": f"ok{ctrl}bad"},
                {"fact_summary": f"ok{ctrl}bad"},
                {"entities": [{"name": f"ok{ctrl}bad", "code": None, "type": "other"}]},
                {"entities": [{"name": "ok", "code": f"C{ctrl}1", "type": "other"}]},
            ])
        for change in mutations:
            with self.subTest(change=change):
                self.assert_rejects_without_echo(validate_extraction_proposal, {**base, **change})

        # metadata_only bidirectional invariants
        meta = _valid_proposal(
            storage_policy="metadata_only",
            extraction_quality="metadata_only",
            title="精确标题",
            fact_summary="精确标题",
            quote="精确标题",
            relation="reports",
            claim_key="title",
            locator={"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": 4},
        )
        validate_extraction_proposal(meta)
        for bad_meta in (
            {"extraction_quality": "structurally_valid"},
            {"title": "改标题"},
            {"fact_summary": "改摘要"},
            {"quote": "改引文", "locator": {**meta["locator"], "start": 0, "end": 3}},
            {"relation": "supports"},
            {"relation": "contradicts"},
            {"claim_key": "fact_summary"},
            {"locator": {"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 1, "end": 5}},
        ):
            with self.subTest(bad_meta=bad_meta):
                self.assert_rejects_without_echo(validate_extraction_proposal, {**meta, **bad_meta})

        # Synthetic full_text_fixture IS allowed
        validate_extraction_proposal(_valid_proposal(is_synthetic=True, storage_policy="full_text_fixture"))

    def test_run_result_validator_all_27_plus_15_fields_and_bidirectional_invariants(self):
        base = _valid_run_result()
        self.assertEqual(len(base), 27)
        self.assertEqual(len(base["results"][0]), 15)
        before = deepcopy(base)
        validate_extraction_run_result(base)
        self.assertEqual(base, before)

        # Missing/extra top-level & item & counts keys
        for key in list(base.keys()):
            missing = deepcopy(base)
            del missing[key]
            self.assert_rejects_without_echo(validate_extraction_run_result, missing)
        self.assert_rejects_without_echo(validate_extraction_run_result, {**base, "extra": CANARY_VALUE})
        for key in list(base["results"][0].keys()):
            item = deepcopy(base["results"][0])
            del item[key]
            self.assert_rejects_without_echo(validate_extraction_run_result, {**base, "results": [item]})
        self.assert_rejects_without_echo(
            validate_extraction_run_result, {**base, "results": [{**base["results"][0], "extra": 1}]}
        )
        for key in list(base["counts"].keys()):
            counts = deepcopy(base["counts"])
            del counts[key]
            self.assert_rejects_without_echo(validate_extraction_run_result, {**base, "counts": counts})

        # Mode / provider / model / live_called matrix
        live_cached = _valid_run_result(items=[_valid_item(1, cache_hit=True)], mode="live")
        self.assertFalse(live_cached["live_called"])
        validate_extraction_run_result(live_cached)
        self.assert_rejects_without_echo(validate_extraction_run_result, {**live_cached, "live_called": True})

        live_miss = _valid_run_result(items=[_valid_item(1, cache_hit=False)], mode="live")
        self.assertTrue(live_miss["live_called"])
        validate_extraction_run_result(live_miss)
        self.assert_rejects_without_echo(validate_extraction_run_result, {**live_miss, "live_called": False})

        live_failed = _valid_run_result(
            items=[_valid_item(1, cache_hit=True), _valid_item(2, status="model_failed"), _valid_item(3, status="not_attempted")],
            mode="live",
        )
        self.assertTrue(live_failed["live_called"])
        validate_extraction_run_result(live_failed)
        self.assert_rejects_without_echo(validate_extraction_run_result, {**live_failed, "live_called": False})

        live_empty = _valid_run_result(items=[], mode="live", replay_candidate_count=0)
        self.assertFalse(live_empty["live_called"])
        self.assertFalse(live_empty["model_called"])
        self.assertIsNone(live_empty["ledger_id"])
        validate_extraction_run_result(live_empty)
        self.assert_rejects_without_echo(validate_extraction_run_result, {**live_empty, "live_called": True})
        self.assert_rejects_without_echo(validate_extraction_run_result, {**live_empty, "model_called": True})
        self.assert_rejects_without_echo(
            validate_extraction_run_result, {**live_empty, "ledger_id": "ledger_" + "a" * 32}
        )

        # Cross-field tampering cases
        bad_results = [
            {**base, "provider": "deepseek"},
            {**base, "model": "deepseek-flash"},
            {**base, "mode": "live", "provider": "deepseek", "model": "deepseek-flash", "live_called": False},
            {**base, "executed_at": "٢٠٢٦-١١-٢٩T١٢:٠٠:٠٠Z"},
            {**base, "executed_at": "2026-11-29T14:30:00+00:00"},
            {**base, "executed_at": "2026-11-29T14:30:00Z\n"},
            {**base, "run_id": CANARY_VALUE + " bad"},
            {**base, "ledger_id": "ledger_" + "A" * 32},
            {**base, "ledger_id": "ledger_" + "a" * 32 + "\n"},
            {**base, "written_to_production_db": True},
            {**base, "written_to_production_db": 0},
            {**base, "content_support_reviewed": True},
            {**base, "max_items": True},
            {**base, "max_items": 0},
            {**base, "max_items": 11},
            {**base, "replay_candidate_count": True},
            {**base, "replay_candidate_count": 0},  # selected_count != min(0, 5)
            {**base, "replay_candidate_count": 3},  # selected_count 1 != min(3, 5)
            {**base, "selected_count": True},
            {**base, "selected_count": 2},
            {**base, "counts": {**base["counts"], "accepted": True}},
            {**base, "counts": {**base["counts"], "accepted": 0, "abstained": 1}},
            {**base, "reason_codes": list(reversed(base["reason_codes"]))},
            {**base, "reason_codes": base["reason_codes"] + [base["reason_codes"][0]]},
            {**base, "reason_codes": base["reason_codes"][:-1]},
            {**base, "reason_codes": sorted(base["reason_codes"] + ["spurious_code"])},
            {**base, "results": [{**base["results"][0], "index": True}]},
            {**base, "results": [{**base["results"][0], "input_char_count": True}]},
            {**base, "results": [{**base["results"][0], "input_char_count": 0}]},
            {**base, "results": [{**base["results"][0], "input_char_count": 1501}]},
            {**base, "results": [{**base["results"][0], "input_char_count": 3}]},  # proposal.locator.end > input_char_count
            {**base, "results": [{**base["results"][0], "is_synthetic": False, "storage_policy": "full_text_fixture"}]},
        ]
        # Proposal binding mismatch on EACH of the 5 parent fields
        for field, bad_val in (
            ("raw_item_id", "raw_other"),
            ("source_id", "other_src"),
            ("storage_policy", "excerpt_metadata"),
            ("content_sha256", "f" * 64),
            ("is_synthetic", True),
        ):
            tampered_item = deepcopy(base["results"][0])
            tampered_item["proposal"][field] = bad_val
            bad_results.append({**base, "results": [tampered_item]})

        # Early-stop sequence violations
        two_failed = _valid_run_result(items=[_valid_item(1, status="model_failed"), _valid_item(2, status="model_failed")])
        bad_results.append(two_failed)
        not_attempted_first = _valid_run_result(
            items=[_valid_item(1, status="not_attempted"), _valid_item(2, status="model_failed")]
        )
        bad_results.append(not_attempted_first)
        accepted_after_failed = _valid_run_result(
            items=[_valid_item(1, status="model_failed"), _valid_item(2, status="accepted")]
        )
        bad_results.append(accepted_after_failed)
        not_attempted_when_completed = _valid_run_result(
            items=[_valid_item(1, status="accepted"), _valid_item(2, status="not_attempted")],
            status="completed",
        )
        bad_results.append(not_attempted_when_completed)

        # Duplicate event_id / event_version_id
        dup_event = _valid_run_result(items=[_valid_item(1), _valid_item(2, event_id="evt_1")])
        bad_results.append(dup_event)
        dup_ev = _valid_run_result(items=[_valid_item(1), _valid_item(2, event_version_id="ev_1")])
        bad_results.append(dup_ev)

        # Status-specific metadata violations
        bad_results.extend([
            _valid_run_result(items=[_valid_item(1, status="accepted", reason_code="quote_not_found")]),
            _valid_run_result(items=[_valid_item(1, status="accepted", proposal=None)]),
            _valid_run_result(items=[_valid_item(1, status="accepted", call_id=None)]),
            _valid_run_result(items=[_valid_item(1, status="accepted", cache_hit=1)]),
            _valid_run_result(items=[_valid_item(1, status="abstained", reason_code="quote_not_found")]),
            _valid_run_result(items=[_valid_item(1, status="abstained", proposal=_valid_proposal())]),
            _valid_run_result(items=[_valid_item(1, status="quarantined", reason_code="not_a_quarantine_code")]),
            _valid_run_result(items=[{**_valid_item(1, status="model_failed"), "call_id": "call_" + "a" * 32}]),
            _valid_run_result(items=[{**_valid_item(1, status="model_failed"), "cache_hit": False}]),
            _valid_run_result(items=[{**_valid_item(1, status="model_failed"), "cache_hit": True}]),
            _valid_run_result(items=[_valid_item(1, status="model_failed", reason_code="UPPER_BAD")]),
            _valid_run_result(items=[_valid_item(1, status="model_failed", reason_code=CANARY_VALUE)]),
            _valid_run_result(
                items=[
                    _valid_item(1, status="model_failed"),
                    _valid_item(2, status="not_attempted", reason_code="other_reason"),
                ]
            ),
            _valid_run_result(
                items=[
                    _valid_item(1, status="model_failed"),
                    {**_valid_item(2, status="not_attempted"), "call_id": "call_" + "a" * 32},
                ]
            ),
            _valid_run_result(
                items=[
                    _valid_item(1, status="model_failed"),
                    {**_valid_item(2, status="not_attempted"), "cache_hit": False},
                ]
            ),
        ])

        for candidate in bad_results:
            with self.subTest(keys=sorted(candidate.keys())):
                self.assert_rejects_without_echo(validate_extraction_run_result, candidate)

        # Verify mixed data_status and bounded_by_max_items and input_text_truncated reason_codes
        mixed = _valid_run_result(
            items=[
                _valid_item(1, synthetic=False, input_truncated=True),
                _valid_item(2, synthetic=True, status="abstained"),
                _valid_item(3, synthetic=False, status="quarantined"),
            ],
            max_items=3,
            replay_candidate_count=5,
        )
        validate_extraction_run_result(mixed)
        for required_code in (
            "bounded_by_max_items",
            "content_support_not_reviewed",
            "has_abstained_items",
            "has_accepted_proposals",
            "has_quarantined_items",
            "input_text_truncated",
            "mixed_synthetic_and_real_inputs",
            "mock_mode",
            "not_written_to_production_db",
        ):
            self.assertIn(required_code, mixed["reason_codes"])
            dropped = [c for c in mixed["reason_codes"] if c != required_code]
            self.assert_rejects_without_echo(validate_extraction_run_result, {**mixed, "reason_codes": dropped})

    def test_verification_validator_exact_20_fields_and_invariants(self):
        base = _valid_verification()
        self.assertEqual(len(base), 20)
        before = deepcopy(base)
        validate_extraction_verification(base)
        self.assertEqual(base, before)

        for key in list(base.keys()):
            missing = deepcopy(base)
            del missing[key]
            self.assert_rejects_without_echo(validate_extraction_verification, missing)
        self.assert_rejects_without_echo(validate_extraction_verification, {**base, "extra": CANARY_VALUE})

        # Valid empty, synthetic, mixed, stopped
        validate_extraction_verification(
            _valid_verification(
                selected_count=0,
                verified_proposals_count=0,
                abstained_count=0,
                data_status="empty",
                is_synthetic=False,
                mixed_test_data=False,
            )
        )
        validate_extraction_verification(
            _valid_verification(data_status="synthetic", is_synthetic=True, mixed_test_data=False)
        )
        validate_extraction_verification(
            _valid_verification(data_status="mixed", is_synthetic=False, mixed_test_data=True)
        )
        validate_extraction_verification(
            _valid_verification(
                selected_count=3,
                verified_proposals_count=1,
                abstained_count=0,
                quarantined_count=0,
                model_failed_count=1,
                not_attempted_count=1,
            )
        )

        # Invalid cases including mixed with selected_count == 1, bool as int, fixed flags
        invalid = [
            {"read_only": False},
            {"read_only": 1},
            {"network_called": True},
            {"model_called": True},
            {"content_support_reviewed": True},
            {"selected_count": True},
            {"selected_count": 11, "verified_proposals_count": 10},
            {"verified_proposals_count": True},
            {"abstained_count": False},
            {"quarantined_count": False},
            {"model_failed_count": False},
            {"not_attempted_count": False},
            {"selected_count": 3},  # sum != selected_count
            {"model_failed_count": 2, "selected_count": 4},
            {"model_failed_count": 0, "not_attempted_count": 1, "selected_count": 3},
            {"selected_count": 1, "verified_proposals_count": 1, "abstained_count": 0, "data_status": "mixed", "mixed_test_data": True},
            {"selected_count": 0, "verified_proposals_count": 0, "abstained_count": 0, "data_status": "synthetic", "is_synthetic": True},
            {"selected_count": 0, "verified_proposals_count": 0, "abstained_count": 0, "data_status": "real"},
            {"data_status": "mixed", "is_synthetic": True, "mixed_test_data": True},
            {"data_status": "empty"},
            {"result_sha256": "C" * 64},
            {"run_id": CANARY_VALUE + " bad"},
        ]
        for change in invalid:
            with self.subTest(change=change):
                self.assert_rejects_without_echo(validate_extraction_verification, {**base, **change})


class EvidenceBindingAndVerifierAdversarialTests(_BaseQATestCase):
    def test_truncate_source_text_exact_ascii_cjk_emoji_mixed_and_invalid(self):
        self.assertEqual(truncate_source_text("a" * 1500), ("a" * 1500, False))
        self.assertEqual(truncate_source_text("a" * 1501), ("a" * 1500, True))
        self.assertEqual(truncate_source_text("中" * 1000), ("中" * 1000, False))
        self.assertEqual(truncate_source_text("中" * 1001), ("中" * 1000, True))
        self.assertEqual(truncate_source_text("😀" * 750), ("😀" * 750, False))
        self.assertEqual(truncate_source_text("😀" * 751), ("😀" * 750, True))

        # 749*4 + 3 + 1 = 3000 bytes (no truncation); 749*4 + 3 + 2 = 3001 bytes (truncates to 750 chars / 2999 bytes)
        exact_mixed = "😀" * 749 + "中" + "a"
        self.assertEqual(len(exact_mixed.encode("utf-8")), 3000)
        self.assertEqual(truncate_source_text(exact_mixed), (exact_mixed, False))
        over_mixed = "😀" * 749 + "中" + "é"
        self.assertEqual(len(over_mixed.encode("utf-8")), 3001)
        prefix, truncated = truncate_source_text(over_mixed)
        self.assertTrue(truncated)
        self.assertEqual(prefix, "😀" * 749 + "中")
        self.assertEqual(len(prefix.encode("utf-8")), 2999)

        # Surrogate and non-string rejected
        for bad in (123, None, b"abc", "ok\ud800bad"):
            with self.assertRaisesRegex(ValueError, "extraction_source_text_invalid"):
                truncate_source_text(bad)

        # Zero offset drift on emoji + CJK + ASCII text
        full = "😀中文" + "a" * 5 + "唯一片段XYZ" + "甲" * 1100
        source_text, is_trunc = truncate_source_text(full)
        self.assertTrue(is_trunc)
        raw = self.make_bundle(text=full)["raw"]
        status, reason, proposal = bind_extraction_output(raw, source_text, _wire("唯一片段XYZ"))
        self.assertEqual((status, reason), ("accepted", None))
        start, end = proposal["locator"]["start"], proposal["locator"]["end"]
        self.assertEqual(full[start:end], "唯一片段XYZ")
        self.assertEqual(source_text[start:end], "唯一片段XYZ")

    def test_quarantine_strict_deterministic_precedence_with_stacked_violations(self):
        ordinary = self.make_bundle(text="ababa 😀中央指数 AB12")["raw"]
        meta = self.make_bundle("m", text="唯一标题", metadata=True)["raw"]
        ent_ok = {"name": "中央指数", "code": "AB12", "type": "index"}

        # Every case intentionally stacks ALL lower-priority violations too!
        stacked = [
            # 1a. abstain=True with inconsistent fields + control chars + duplicate markets + ungrounded entities + bad quote
            (
                ordinary,
                _wire(
                    abstain=True,
                    abstain_reason="reason\x00",
                    title="t\x00",
                    fact_summary=" ",
                    markets=["A", "A"],
                    entities=[{"name": "ghost", "code": "NOPE", "type": "stock"}],
                    quote="missing",
                ),
                "inconsistent_abstain_payload",
            ),
            # 1b. abstain=False with whitespace-only abstain_reason beats missing_required_fields
            (ordinary, _wire(abstain=False, abstain_reason=" ", title="", markets=[]), "inconsistent_abstain_payload"),
            # 2. missing_required_fields beats invalid_control_chars + duplicate_market + metadata_only
            (
                meta,
                _wire(title="t\x00", fact_summary="   ", markets=["A", "A"], quote="missing"),
                "missing_required_fields",
            ),
            # 3. invalid_control_chars (title/fact_summary) beats duplicate_market + metadata_only
            (
                meta,
                _wire(title="t\x1f", fact_summary="f", markets=["A", "A"], quote="missing"),
                "invalid_control_chars",
            ),
            # 4. duplicate_market beats metadata_only + entity errors + quote errors
            (
                meta,
                _wire(
                    title="forged",
                    fact_summary="forged",
                    markets=["US", "US"],
                    entities=[{"name": "ghost", "code": "NOPE", "type": "other"}],
                    quote="missing",
                ),
                "duplicate_market",
            ),
            # 5. metadata_only_body_fact_forbidden beats entity errors + quote errors
            (
                meta,
                _wire(
                    title="唯一标题",
                    fact_summary="唯一标题",
                    quote="唯一标题",
                    relation="contradicts",
                    claim_key="title",
                    entities=[{"name": "ghost", "code": "NOPE", "type": "other"}],
                ),
                "metadata_only_body_fact_forbidden",
            ),
            # 6a. entity invalid_control_chars beats ungrounded_entity_name + quote_not_found
            (
                ordinary,
                _wire(
                    entities=[{"name": "ghost\n", "code": "NOPE", "type": "other"}],
                    quote="missing",
                ),
                "invalid_control_chars",
            ),
            # 6b. ungrounded_entity_name beats ungrounded_entity_code + duplicate_entity + quote_not_found
            (
                ordinary,
                _wire(
                    entities=[{"name": "ghost", "code": "NOPE", "type": "other"}, {"name": "ghost", "code": "NOPE", "type": "other"}],
                    quote="missing",
                ),
                "ungrounded_entity_name",
            ),
            # 6c. ungrounded_entity_code beats duplicate_entity + quote_not_found
            (
                ordinary,
                _wire(
                    entities=[{"name": "中央指数", "code": "NOPE", "type": "index"}, ent_ok],
                    quote="missing",
                ),
                "ungrounded_entity_code",
            ),
            # 6d. duplicate_entity (after "" and "   " normalize to None!) beats quote_not_found
            (
                ordinary,
                _wire(
                    entities=[
                        {"name": "中央指数", "code": "", "type": "index"},
                        {"name": "中央指数", "code": "   ", "type": "index"},
                    ],
                    quote="missing",
                ),
                "duplicate_entity",
            ),
            # 7a. quote_not_found
            (ordinary, _wire(entities=[ent_ok], quote="does_not_exist"), "quote_not_found"),
            # 7b. overlapping quote_ambiguous ("aba" in "ababa")
            (ordinary, _wire(entities=[ent_ok], quote="aba"), "quote_ambiguous"),
        ]
        for raw, wire, expected in stacked:
            with self.subTest(expected=expected):
                self.assertEqual(
                    bind_extraction_output(raw, raw["normalized_text"], wire),
                    ("quarantined", expected, None),
                )

    def test_overlapping_ambiguity_case_insensitive_entities_and_all_controls(self):
        raw = self.make_bundle(text="aaa 😀😀😀 Apple AAPL rise")["raw"]
        text = raw["normalized_text"]
        for amb in ("aa", "😀😀"):
            self.assertEqual(bind_extraction_output(raw, text, _wire(amb)), ("quarantined", "quote_ambiguous", None))

        # Case-insensitive entity name and code grounding
        status, reason, proposal = bind_extraction_output(
            raw,
            text,
            _wire("Apple AAPL rise", entities=[{"name": "apple", "code": "aapl", "type": "stock"}]),
        )
        self.assertEqual((status, reason), ("accepted", None))
        self.assertEqual(proposal["entities"], [{"name": "apple", "code": "aapl", "type": "stock"}])

        # Control chars in every controlled field
        for ctrl in CONTROL_CHARS:
            self.assertEqual(
                bind_extraction_output(
                    raw, text, _wire("", abstain=True, abstain_reason=f"r{ctrl}x", title="", fact_summary="", markets=[])
                ),
                ("quarantined", "inconsistent_abstain_payload", None),
            )
            self.assertEqual(
                bind_extraction_output(raw, text, _wire("Apple AAPL rise", title=f"t{ctrl}x")),
                ("quarantined", "invalid_control_chars", None),
            )
            self.assertEqual(
                bind_extraction_output(raw, text, _wire("Apple AAPL rise", fact_summary=f"f{ctrl}x")),
                ("quarantined", "invalid_control_chars", None),
            )
            self.assertEqual(
                bind_extraction_output(
                    raw, text, _wire("Apple AAPL rise", entities=[{"name": f"a{ctrl}b", "code": "", "type": "stock"}])
                ),
                ("quarantined", "invalid_control_chars", None),
            )
            self.assertEqual(
                bind_extraction_output(
                    raw, text, _wire("Apple AAPL rise", entities=[{"name": "Apple", "code": f"A{ctrl}", "type": "stock"}])
                ),
                ("quarantined", "invalid_control_chars", None),
            )

    def test_markdown_renderer_validates_first_zero_io_and_neutralizes_injections(self):
        # Must reject invalid result dict before rendering
        bad_result = _valid_run_result(written_to_production_db=True)
        with self.assertRaises(ContractError):
            render_extraction_run_markdown(bad_result)

        evil_quote = "<script>alert(1)</script> [x](javascript:alert(1)) | # * _ ~ `\r\n## injected"
        evil_item = _valid_item(
            1,
            input_char_count=200,
            proposal=_valid_proposal(
                raw_item_id="raw_1",
                content_sha256=f"{1:064x}",
                title="<img src=x> [click](javascript:1) | *b* _i_ ~s~ `c` #h",
                fact_summary="a & b > c < d | [y](https://evil.example)",
                quote=evil_quote,
                locator={"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": len(evil_quote)},
                entities=[{"name": "<ent>*name*|", "code": "[c]`1`#2", "type": "other"}],
            ),
        )
        mixed_statuses = _valid_run_result(
            items=[
                evil_item,
                _valid_item(2, status="abstained"),
                _valid_item(3, status="quarantined"),
                _valid_item(4, status="model_failed"),
                _valid_item(5, status="not_attempted"),
            ]
        )
        before = deepcopy(mixed_statuses)
        with (
            patch.object(os, "environ", _StrictEnvGuard()),
            patch("builtins.open", side_effect=AssertionError("open forbidden")),
            patch.object(Path, "open", side_effect=AssertionError("Path.open forbidden")),
            patch.object(sqlite3, "connect", side_effect=AssertionError("sqlite3 forbidden")),
        ):
            md = render_extraction_run_markdown(mixed_statuses)
            self.assertEqual(render_extraction_run_markdown(mixed_statuses), md)
        self.assertEqual(mixed_statuses, before)
        for dangerous in (
            "<script>",
            "<img",
            "[x](javascript:",
            "[click](javascript:",
            "\n## injected",
            "\r",
            "<ent>",
            "*name*",
        ):
            self.assertNotIn(dangerous, md)
        self.assertIn("&lt;script&gt;", md)
        self.assertIn("stopped_after_prior_model_error", md)

    def test_verifier_read_only_size_limit_strict_json_and_every_tamper_vector(self):
        b1 = self.make_bundle("a", text="唯一标题完整内容", metadata=True)
        b2 = self.make_bundle("b", text="重复重复 唯一片段X Apple AAPL 结束")
        b3 = self.make_bundle("c", text="第三条唯一事件文本")
        self.make_replay(b1, b2, b3)

        replies = iter([
            _response(
                _wire(
                    "唯一标题完整内容",
                    title="唯一标题完整内容",
                    fact_summary="唯一标题完整内容",
                    relation="reports",
                    claim_key="title",
                )
            ),
            _response(
                _wire(
                    "唯一片段X",
                    entities=[{"name": "Apple", "code": "AAPL", "type": "stock"}],
                )
            ),
            _response(_wire("第三条唯一事件文本")),
        ])
        result = run_extraction_candidates(
            self.replay,
            self.workspace,
            transport=lambda *_: next(replies),
            clock=lambda: STAMP,
            output_path=self.output,
        )
        before_root = _snapshot_tree(self.root)
        with patch.object(os, "environ", _StrictEnvGuard()):
            summary = verify_extraction_run_file(self.replay, self.output)
        self.assertEqual(summary["verified_proposals_count"], 3)
        self.assertEqual(_snapshot_tree(self.root), before_root)

        # > 8 MiB file rejected
        oversized = self.root / "oversized.json"
        oversized.write_bytes(b" " * (8 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
            verify_extraction_run_file(self.replay, oversized)

        # Duplicate JSON keys, NaN, Infinity, -Infinity rejected
        raw_text = self.output.read_text(encoding="utf-8")
        for bad_json in (
            raw_text[:-1] + ',"run_id":"dup"}',
            raw_text.replace('"max_items":5', '"max_items":NaN'),
            raw_text.replace('"max_items":5', '"max_items":Infinity'),
            raw_text.replace('"max_items":5', '"max_items":-Infinity'),
        ):
            bad_file = self.root / "bad-json.json"
            bad_file.write_text(bad_json, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                verify_extraction_run_file(self.replay, bad_file)

        # UNC paths rejected
        for unc in (r"\\server\share\result.json", "//server/share/result.json", r"\/server/share/result.json"):
            with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                verify_extraction_run_file(self.replay, unc)
            with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                verify_extraction_run_file(unc, self.output)

        # Every bound-field tamper vector caught by verifier (even ones that pass schema validation!)
        def _tamper_metadata_substring(r):
            p = r["results"][0]["proposal"]
            sub = "唯一标题"
            p.update(
                title=sub,
                fact_summary=sub,
                quote=sub,
                locator={"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": len(sub)},
            )

        def _tamper_ambiguous_quote(r):
            p = r["results"][1]["proposal"]
            p.update(
                quote="重复",
                locator={"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": 2},
            )

        def _tamper_reorder(r):
            r["results"][0], r["results"][1] = r["results"][1], r["results"][0]
            r["results"][0]["index"] = 1
            r["results"][1]["index"] = 2

        def _tamper_truncate_results(r):
            r["results"] = r["results"][:2]
            r["selected_count"] = 2
            r["counts"]["accepted"] = 2
            r["reason_codes"] = derive_extraction_reason_codes(r)

        def _tamper_input_truncated(r):
            r["results"][1]["input_truncated"] = True
            r["reason_codes"] = derive_extraction_reason_codes(r)

        tamper_fns = [
            _tamper_metadata_substring,
            _tamper_ambiguous_quote,
            _tamper_reorder,
            _tamper_truncate_results,
            _tamper_input_truncated,
            lambda r: r["results"][1]["proposal"].update(normalization_version="other/9.9"),
            lambda r: r["results"][1]["proposal"].update(entities=[{"name": "Apple", "code": "BAD", "type": "stock"}]),
            lambda r: r["results"][1]["proposal"].update(entities=[{"name": "NoSuchCo", "code": None, "type": "stock"}]),
            lambda r: r["results"][1].update(input_char_count=len(b2["raw"]["normalized_text"]) - 1),
            lambda r: r.update(replay_sha256="0" * 64),
            lambda r: r.update(input_manifest_sha256="0" * 64),
        ]
        for idx, fn in enumerate(tamper_fns):
            with self.subTest(tamper_index=idx):
                forged = deepcopy(result)
                fn(forged)
                tampered_path = self.root / f"tampered-{idx}.json"
                tampered_path.write_text(canonical_json(forged), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                    verify_extraction_run_file(self.replay, tampered_path)

        # Verifier MUST accept a valid stopped run (accepted + model_failed + not_attempted)
        calls = {"n": 0}

        def fail_second(*_):
            calls["n"] += 1
            if calls["n"] == 1:
                return _response(
                    _wire(
                        "唯一标题完整内容",
                        title="唯一标题完整内容",
                        fact_summary="唯一标题完整内容",
                        relation="reports",
                        claim_key="title",
                    )
                )
            raise TimeoutError("boom")

        stopped_out = self.root / "stopped.json"
        stopped = run_extraction_candidates(
            self.replay,
            self.root / "ws-stopped",
            transport=fail_second,
            clock=lambda: STAMP,
            output_path=stopped_out,
        )
        self.assertEqual(stopped["status"], "stopped")
        verified_stopped = verify_extraction_run_file(self.replay, stopped_out)
        self.assertEqual(
            (
                verified_stopped["verified_proposals_count"],
                verified_stopped["model_failed_count"],
                verified_stopped["not_attempted_count"],
            ),
            (1, 1, 1),
        )


class RunnerLiveSafetyAndCliAdversarialTests(_BaseQATestCase):
    def test_mock_mode_and_verify_cli_never_touch_environ(self):
        self.make_replay(self.make_bundle("a"))
        with patch.object(os, "environ", _StrictEnvGuard()):
            self.assertEqual(self.run_cli("run-extraction-candidates", "--help")[0], 0)
            self.assertEqual(self.run_cli("verify-extraction-run", "--help")[0], 0)
            code, out, err = self.run_cli(
                "run-extraction-candidates",
                "--replay",
                self.replay,
                "--workspace",
                self.workspace,
                "--output",
                self.output,
            )
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["status"], "completed")

            vcode, vout, verr = self.run_cli(
                "verify-extraction-run",
                "--replay",
                self.replay,
                "--input",
                self.output,
            )
            self.assertEqual((vcode, verr), (0, ""))
            self.assertEqual(json.loads(vout)["status"], "verified")

            # Also check CLI error path in mock mode never reads os.environ
            ecode, eout, eerr = self.run_cli("run-extraction-candidates", "--replay", self.replay, "--live")
            self.assertEqual((ecode, eout), (1, ""))
            self.assertEqual(json.loads(eerr)["status"], "failed")

    def test_mock_mode_rejects_live_flags_bad_types_and_deepseek_transport(self):
        self.make_replay(self.make_bundle("a"))
        transport, _ = self.make_fake_deepseek(_wire())
        with patch.object(os, "environ", _StrictEnvGuard()):
            with self.assertRaisesRegex(ModelError, "extraction_mock_live_flags_forbidden"):
                run_extraction_candidates(self.replay, self.workspace, mode="mock", allow_live=True)
            with self.assertRaisesRegex(ModelError, "extraction_mock_live_flags_forbidden"):
                run_extraction_candidates(self.replay, self.workspace, mode="mock", allow_synthetic_live=True)
            with self.assertRaisesRegex(ModelError, "extraction_mock_transport_required"):
                run_extraction_candidates(self.replay, self.workspace, mode="mock", transport=transport)
            for bad_max in (True, False, 0, 11, -1, "5", 1.5):
                with self.assertRaisesRegex(ValueError, "extraction_max_items_invalid"):
                    run_extraction_candidates(self.replay, self.workspace, max_items=bad_max)
            for bad_flag in (1, 0, "true", None):
                with self.assertRaisesRegex(ValueError, "extraction_live_flags_invalid"):
                    run_extraction_candidates(self.replay, self.workspace, allow_live=bad_flag)
                with self.assertRaisesRegex(ValueError, "extraction_live_flags_invalid"):
                    run_extraction_candidates(self.replay, self.workspace, allow_synthetic_live=bad_flag)

    def test_live_mode_enforces_all_guards_even_on_empty_replay(self):
        self.make_replay()  # Empty replay!
        transport, opener = self.make_fake_deepseek(_wire())

        # Missing allow_live
        with self.assertRaisesRegex(ModelError, "explicit_live_flag_required"):
            run_extraction_candidates(self.replay, self.workspace, mode="live", transport=transport)

        # Non-DeepSeekTransport injected
        with self.assertRaisesRegex(ModelError, "extraction_live_transport_required"):
            run_extraction_candidates(
                self.replay, self.workspace, mode="live", allow_live=True, transport=lambda *_: _response(_wire())
            )

        # Missing or invalid DEEPSEEK_API_KEY
        for env, expected in (
            ({}, "deepseek_key_not_configured"),
            ({"DEEPSEEK_API_KEY": ""}, "deepseek_key_not_configured"),
            ({"DEEPSEEK_API_KEY": "   "}, "deepseek_invalid_key"),
            ({"DEEPSEEK_API_KEY": CANARY_KEY + "\n"}, "deepseek_invalid_key"),
            ({"DEEPSEEK_API_KEY": CANARY_KEY + " 中文"}, "deepseek_invalid_key"),
        ):
            with patch.object(os, "environ", env):
                with self.assertRaisesRegex(ModelError, expected) as ctx:
                    run_extraction_candidates(self.replay, self.workspace, mode="live", allow_live=True)
                self.assertNotIn(CANARY_KEY, str(ctx.exception))

        # Regular isolated marker file blocked even on empty replay
        iso_file_ws = self.root / "iso-file"
        iso_file_ws.mkdir()
        (iso_file_ws / "ledger-backup-manifest.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ModelError, "isolated_ledger_not_live"):
            run_extraction_candidates(self.replay, iso_file_ws, mode="live", allow_live=True, transport=transport)

        # Valid empty live run succeeds with zero workspace creation, zero network calls
        empty_ws = self.root / "empty-live-ws"
        res = run_extraction_candidates(
            self.replay, empty_ws, mode="live", allow_live=True, transport=transport, clock=lambda: STAMP
        )
        self.assertEqual((res["status"], res["selected_count"], res["live_called"], res["model_called"]), ("completed", 0, False, False))
        self.assertIsNone(res["ledger_id"])
        self.assertFalse(empty_ws.exists())
        self.assertEqual(opener.requests, [])

    def test_live_mode_rejects_dangling_ntfs_junction_isolated_ledger_marker(self):
        """A dangling junction at workspace/ledger-backup-manifest.json must trigger isolated_ledger_not_live."""
        self.make_replay(self.make_bundle("a", synthetic=False))
        iso_ws = self.root / "iso-dangling-junc"
        iso_ws.mkdir()
        target = self.root / "ephemeral-target"
        target.mkdir()
        marker = iso_ws / "ledger-backup-manifest.json"
        _create_link(marker, target)
        self.addCleanup(_remove_link, marker)
        target.rmdir()  # Now marker is a dangling link/junction

        transport, opener = self.make_fake_deepseek(_wire())
        with self.assertRaisesRegex(ModelError, "isolated_ledger_not_live"):
            run_extraction_candidates(
                self.replay, iso_ws, mode="live", allow_live=True, transport=transport, clock=lambda: STAMP
            )
        self.assertEqual(opener.requests, [])
        self.assertFalse((iso_ws / "llm-state.db").exists())

        # Also verify via CLI (must fail with ModelError isolated_ledger_not_live before reading env key)
        with patch.object(os, "environ", _StrictEnvGuard()):
            code, stdout, stderr = self.run_cli(
                "run-extraction-candidates",
                "--replay",
                self.replay,
                "--workspace",
                iso_ws,
                "--mode",
                "live",
                "--live",
            )
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(
            json.loads(stderr),
            {"status": "failed", "error_type": "ModelError", "reason": "isolated_ledger_not_live"},
        )

    def test_cli_max_items_strict_ascii_digits_and_bounds(self):
        self.make_replay(self.make_bundle("a"), self.make_bundle("b"))
        bad_values = ("٥", "1_0", " 5 ", "5\n", "+5", "-1", "", "0", "11", "1.0", "True", "9" * 5000)
        with patch.object(os, "environ", _StrictEnvGuard()):
            for bad in bad_values:
                with self.subTest(max_items=bad if len(bad) <= 20 else f"len={len(bad)}"):
                    code, stdout, stderr = self.run_cli(
                        "run-extraction-candidates",
                        "--replay",
                        self.replay,
                        "--workspace",
                        self.workspace,
                        "--max-items",
                        bad,
                    )
                    self.assertEqual((code, stdout), (1, ""))
                    self.assertEqual(
                        json.loads(stderr),
                        {"status": "failed", "error_type": "ValueError", "reason": "extraction_run_invalid"},
                    )
            self.assertFalse(self.workspace.exists())

            # Valid ASCII boundary values "1" and "10" succeed without touching os.environ
            for idx, good in enumerate(("1", "10")):
                code, stdout, stderr = self.run_cli(
                    "run-extraction-candidates",
                    "--replay",
                    self.replay,
                    "--workspace",
                    self.root / f"ws-good-{idx}",
                    "--max-items",
                    good,
                )
                self.assertEqual((code, stderr), (0, ""))
                parsed = json.loads(stdout)
                self.assertEqual(parsed["max_items"], int(good))
                self.assertEqual(parsed["selected_count"], min(2, int(good)))

    def test_live_mode_synthetic_and_mixed_selection_gate_before_any_api_call(self):
        # Ensure real item sorts BEFORE synthetic item (same timestamp, "a" < "b")
        real_bundle = self.make_bundle("a", synthetic=False)
        syn_bundle = self.make_bundle("b", synthetic=True)
        self.make_replay(real_bundle, syn_bundle, receipt_at=real_bundle["event"]["available_at"])
        transport, opener = self.make_fake_deepseek(_wire())

        # Selecting both (mixed) MUST block BEFORE calling Item 1!
        with self.assertRaisesRegex(ValueError, "synthetic_replay_requires_explicit_live_opt_in"):
            run_extraction_candidates(
                self.replay, self.workspace, mode="live", allow_live=True, max_items=2, transport=transport, clock=lambda: STAMP
            )
        self.assertEqual(opener.requests, [])
        self.assertFalse(self.workspace.exists())

        # Selecting only Item 1 (real) succeeds without allow_synthetic_live, without modifying replay or market.db
        self.workspace.mkdir()
        with closing(connect(self.workspace / "market.db")):
            pass
        market_db = self.workspace / "market.db"
        market_before = (market_db.read_bytes(), market_db.stat().st_mtime_ns)
        replay_before = _snapshot_tree(self.replay)

        res = run_extraction_candidates(
            self.replay, self.workspace, mode="live", allow_live=True, max_items=1, transport=transport, clock=lambda: STAMP
        )
        self.assertEqual((res["status"], res["data_status"], res["live_called"]), ("completed", "real", True))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual((market_db.read_bytes(), market_db.stat().st_mtime_ns), market_before)
        self.assertEqual(_snapshot_tree(self.replay), replay_before)

    def test_canary_key_echoed_literally_or_json_escaped_never_leaks_anywhere(self):
        self.make_replay(self.make_bundle("a", synthetic=False))
        escaped_key = "".join(f"\\u{ord(c):04x}" for c in CANARY_KEY)
        cases = (
            ("literal_title", json.dumps(_wire(title=CANARY_KEY), ensure_ascii=False)),
            ("literal_abstain", json.dumps(_wire("", abstain=True, abstain_reason=CANARY_KEY, title="", fact_summary="", markets=[]), ensure_ascii=False)),
            ("unicode_escaped_json", '{"abstain":false,"abstain_reason":"","title":"' + escaped_key + '","fact_summary":"f","category":"macro","markets":["A"],"entities":[],"relation":"reports","claim_key":"fact_summary","quote":"中央指数上涨"}'),
        )
        for label, payload_str in cases:
            with self.subTest(case=label):
                ws = self.root / f"echo-{label}"
                out_file = self.root / f"echo-{label}.json"
                transport, opener = self.make_fake_deepseek(payload_str, key=CANARY_KEY)
                with (
                    patch.object(os, "environ", {"DEEPSEEK_API_KEY": CANARY_KEY}),
                    patch(
                        "market_intel.cli.run_extraction_candidates",
                        wraps=lambda replay, workspace, **kw: run_extraction_candidates(
                            replay, workspace, transport=transport, clock=lambda: STAMP, **kw
                        ),
                    ),
                ):
                    code, stdout, stderr = self.run_cli(
                        "run-extraction-candidates",
                        "--replay",
                        self.replay,
                        "--workspace",
                        ws,
                        "--mode",
                        "live",
                        "--live",
                        "--output",
                        out_file,
                    )
                self.assertEqual(len(opener.requests), 1)
                self.assertEqual((code, stderr), (2, ""))
                parsed = json.loads(stdout)
                self.assertEqual((parsed["status"], parsed["counts"]["model_failed"]), ("stopped", 1))
                md = render_extraction_run_markdown(parsed)
                for blob in (stdout, stderr, md, out_file.read_text(encoding="utf-8")):
                    self.assertNotIn(CANARY_KEY, blob)
                    self.assertNotIn(str(self.root), blob)
                db_bytes = (ws / "llm-state.db").read_bytes()
                self.assertNotIn(CANARY_KEY.encode("utf-8"), db_bytes)
                self.assertNotIn(escaped_key.encode("utf-8"), db_bytes)

    def test_output_exclusive_atomic_publish_overlap_and_no_stray_temp_files(self):
        self.make_replay(self.make_bundle("a"))
        # Existing file is never overwritten
        self.output.write_bytes(b"PROTECTED")
        with self.assertRaisesRegex(ValueError, "extraction_output_exists"):
            run_extraction_candidates(self.replay, self.workspace, output_path=self.output, clock=lambda: STAMP)
        self.assertEqual(self.output.read_bytes(), b"PROTECTED")
        self.output.unlink()

        # Ancestor / equal / child overlaps with workspace or replay
        nested_ws = self.root / "nested" / "ws"
        nested_replay = self.root / "nested" / "replay"
        self.make_replay(self.make_bundle("a"), replay_dir=nested_replay, source_dir=self.root / "src2")
        for bad_out in (
            nested_ws,
            nested_ws / "out.json",
            nested_replay,
            nested_replay / "out.json",
            self.root / "nested",
        ):
            with self.subTest(bad_out=str(bad_out)):
                with self.assertRaises(ValueError):
                    run_extraction_candidates(nested_replay, nested_ws, output_path=bad_out, clock=lambda: STAMP)

        # Missing parent dir rejected cleanly
        with self.assertRaisesRegex(ValueError, "extraction_output_parent_missing"):
            run_extraction_candidates(
                self.replay, self.workspace, output_path=self.root / "no-such-dir" / "out.json", clock=lambda: STAMP
            )

        # Race collision at os.link leaves no stray .tmp files and preserves pre-existing target
        race_dir = self.root / "race"
        race_dir.mkdir()
        race_target = race_dir / "race.json"

        def fail_link(src, dst):
            Path(dst).write_bytes(b"WINNER")
            raise FileExistsError("already exists")

        with patch("market_intel.pipeline.process.extract.os.link", side_effect=fail_link):
            with self.assertRaisesRegex(ValueError, "extraction_output_publish_failed"):
                run_extraction_candidates(self.replay, self.workspace, output_path=race_target, clock=lambda: STAMP)
        self.assertEqual([p.name for p in race_dir.iterdir()], ["race.json"])
        self.assertEqual(race_target.read_bytes(), b"WINNER")

    def test_ntfs_junctions_live_and_dangling_rejected_for_replay_workspace_output_and_verifier(self):
        self.make_replay(self.make_bundle("a"))
        run_extraction_candidates(self.replay, self.workspace, clock=lambda: STAMP, output_path=self.output)

        # Live NTFS junction to replay & workspace & output parent
        live_target = self.root / "junc-target"
        live_target.mkdir()
        live_junc = self.root / "live-junc"
        _create_link(live_junc, live_target)
        self.addCleanup(_remove_link, live_junc)

        # Dangling NTFS junction
        dead_target = self.root / "dead-target"
        dead_target.mkdir()
        dead_junc = self.root / "dead-junc"
        _create_link(dead_junc, dead_target)
        self.addCleanup(_remove_link, dead_junc)
        dead_target.rmdir()

        for bad_link in (live_junc, dead_junc):
            with self.assertRaisesRegex(ValueError, "extraction_path_invalid"):
                run_extraction_candidates(bad_link, self.root / "ws-x", clock=lambda: STAMP)
            with self.assertRaisesRegex(ValueError, "extraction_path_invalid"):
                run_extraction_candidates(self.replay, bad_link, clock=lambda: STAMP)
            with self.assertRaisesRegex(ValueError, "extraction_path_invalid"):
                run_extraction_candidates(
                    self.replay, self.root / "ws-y", output_path=bad_link / "out.json", clock=lambda: STAMP
                )
            with self.assertRaisesRegex(ValueError, "extraction_path_invalid"):
                run_extraction_candidates(self.replay, self.root / "ws-z", output_path=bad_link, clock=lambda: STAMP)
            with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                verify_extraction_run_file(bad_link, self.output)
            with self.assertRaisesRegex(ValueError, "extraction_verification_invalid"):
                verify_extraction_run_file(self.replay, bad_link / "result.json")

        # Live junction at ledger-backup-manifest.json IS rejected (unlike dangling junction!)
        iso_live = self.root / "iso-live-junc"
        iso_live.mkdir()
        iso_marker = iso_live / "ledger-backup-manifest.json"
        _create_link(iso_marker, live_target)
        self.addCleanup(_remove_link, iso_marker)
        transport, opener = self.make_fake_deepseek(_wire())
        with self.assertRaisesRegex(ModelError, "isolated_ledger_not_live"):
            run_extraction_candidates(
                self.replay, iso_live, mode="live", allow_live=True, transport=transport, clock=lambda: STAMP
            )
        self.assertEqual(opener.requests, [])

    def test_real_subprocess_cli_zero_key_leak_and_exit_codes(self):
        self.make_replay(self.make_bundle("a", synthetic=False))
        env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

        # 1. Completed mock run via real subprocess -> exit 0
        proc = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "market_intel",
                "run-extraction-candidates",
                "--replay",
                str(self.replay),
                "--workspace",
                str(self.workspace),
                "--output",
                str(self.output),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(json.loads(proc.stdout)["status"], "completed")

        # 2. Live run with malformed canary key in subprocess -> exit 1, empty stdout, zero key leak
        bad_env = {**env, "DEEPSEEK_API_KEY": CANARY_KEY + " \tbad"}
        proc_bad = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "market_intel",
                "run-extraction-candidates",
                "--replay",
                str(self.replay),
                "--workspace",
                str(self.root / "sub-live"),
                "--mode",
                "live",
                "--live",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=bad_env,
            check=False,
        )
        self.assertEqual(proc_bad.returncode, 1)
        self.assertEqual(proc_bad.stdout, "")
        self.assertEqual(
            json.loads(proc_bad.stderr),
            {"status": "failed", "error_type": "ModelError", "reason": "deepseek_invalid_key"},
        )
        self.assertNotIn(CANARY_KEY, proc_bad.stderr)
        self.assertNotIn(str(self.root), proc_bad.stderr)

        # 3. Verify via real subprocess -> exit 0
        proc_v = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "market_intel",
                "verify-extraction-run",
                "--replay",
                str(self.replay),
                "--input",
                str(self.output),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=bad_env,
            check=False,
        )
        self.assertEqual(proc_v.returncode, 0, proc_v.stderr)
        self.assertEqual(proc_v.stderr, "")
        self.assertEqual(json.loads(proc_v.stdout)["status"], "verified")
        self.assertNotIn(CANARY_KEY, proc_v.stdout)


if __name__ == "__main__":
    unittest.main()
