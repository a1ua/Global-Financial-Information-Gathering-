"""Independent adversarial QA suite for Batch52 (QA-B52 / RPT-01)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from evaluation import test_extraction_evaluation as evaluation_fixtures
from market_intel.cli import main
from market_intel.contracts import ContractError, instant
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.contracts.report_selection import (
    CITATION_VIOLATION_CODES,
    INTERPRETATION_BASIS_TYPES,
    REPORT_CITATION_GATE_RULES_VERSION,
    REPORT_SELECTION_RULES_VERSION,
    WATCH_CODE_SEVERITIES,
    derive_content_support_check,
    derive_draft_data_status,
    derive_draft_reason_codes,
    derive_gate_reason_codes,
    derive_source_manifest,
    derive_watch_counts,
    validate_report_citation_gate,
    validate_report_selection_draft,
)
from market_intel.ops.candidate_snapshot import replay_candidate_snapshot, freeze_candidate_snapshot
from market_intel.pipeline.process.extract import run_extraction_candidates
from market_intel.report import selection, validation
from market_intel.store import connect, insert_immutable
from test_deepseek import FakeResponse, completion
import test_extraction_runner as extraction_fixtures
from test_session_brief import _make_bundle


_CANARY = "QA_B52_SECRET_CANARY_DO_NOT_ECHO_9981"
_T0800 = "2026-11-06T00:00:00Z"
_T0810 = "2026-11-06T00:10:00Z"
_T0830 = "2026-11-06T00:30:00Z"
_T0900 = "2026-11-06T01:00:00Z"
_T1000 = "2026-11-06T02:00:00Z"
_T1005 = "2026-11-06T02:05:00Z"
_LATE_CUTOFF = "2026-11-30T00:00:00Z"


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

    __getitem__ = get = __contains__ = __iter__ = keys = items = values = copy = _boom


def _snapshot_tree(root):
    root = Path(root)
    state = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        st = item.lstat()
        state[rel] = (st.st_mode, st.st_size, st.st_mtime_ns,
                      sha256(item.read_bytes()).hexdigest() if item.is_file() and not item.is_symlink() else None)
    return state


def _is_reparse(path):
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except OSError:
        return False


def _make_junction(link, target):
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(f"mklink /J failed: {proc.stderr}")
        return lambda: link.rmdir() if link.exists() or link.is_symlink() or _is_reparse(link) else None
    link.symlink_to(target, target_is_directory=True)
    return lambda: link.unlink(missing_ok=True)


def _rebuild_derived(draft):
    """Recompute all derived draft fields consistently after mutating facts/excluded/interpretations."""
    facts = draft["facts"]
    manifest = derive_source_manifest(facts)
    status, synthetic, mixed = derive_draft_data_status(facts)
    draft["input_manifest"] = manifest
    draft["input_manifest_sha256"] = payload_sha256(manifest)
    draft["data_status"] = status
    draft["is_synthetic"] = synthetic
    draft["mixed_test_data"] = mixed
    draft["content_support_check"] = derive_content_support_check(draft)
    draft["watch_items"] = [
        {
            "watch_id": code,
            "code": code,
            "severity": WATCH_CODE_SEVERITIES[code],
            "count": count,
            "summary": f"观察项 {code}",
        }
        for code, count in derive_watch_counts(draft).items()
    ]
    draft["section_counts"] = {
        "facts_count": len(facts),
        "interpretations_count": len(draft["interpretations"]),
        "watch_items_count": len(draft["watch_items"]),
    }
    draft["categories_present"] = sorted({fact["category"] for fact in facts})
    draft["reason_codes"] = derive_draft_reason_codes(draft)
    return draft


class Batch52RPT01QATests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(prefix="qa b52 # 报告 ")))
        self.workspace = self.temp / "ws # 证据"
        with closing(connect(self.workspace / "market.db")):
            pass
        self.overlay_count = 0
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("real network call forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def _bundle(
        self,
        suffix,
        *,
        at=_T0810,
        synthetic=False,
        metadata=False,
        title="正式公告标题",
        text="前文😀正式公告标题，包含关键数字。",
        quote=None,
        claim_key="fact_summary",
        relation="supports",
        category="macro",
        markets=None,
        published_at=_T0800,
        first_seen_at=None,
    ):
        bundle = _make_bundle(
            suffix=suffix,
            available_at=at,
            is_synthetic=synthetic,
            title=title,
            text=text,
            storage_policy="metadata_only" if metadata else "full_text_fixture" if synthetic else "full_text",
        )
        bundle["event"]["category"] = category
        if markets is not None:
            bundle["event"]["markets"] = list(markets)
        if published_at is None:
            bundle["raw"].update(
                source_published_at=None,
                source_published_date=None,
                source_time_text=None,
                source_timezone=None,
                source_time_precision="unknown",
                time_parse_status="missing",
            )
        else:
            bundle["raw"]["source_published_at"] = published_at
        if first_seen_at is not None:
            bundle["raw"]["first_seen_at"] = first_seen_at
        if metadata:
            bundle["event"]["extraction_quality"] = "metadata_only"
            bundle["evidence"].update(relation="reports", claim_key=claim_key)
        else:
            if not synthetic:
                bundle["event"]["extraction_quality"] = "structurally_valid"
            bundle["evidence"].update(relation=relation, claim_key=claim_key)
            if quote is not None:
                start = bundle["raw"]["normalized_text"].index(quote)
                bundle["evidence"]["quote"] = quote
                bundle["evidence"]["locator"] = {
                    "field": "normalized_text",
                    "offset_unit": "unicode_code_point",
                    "start": start,
                    "end": start + len(quote),
                }
        return bundle

    def _insert(self, bundle, *, receipt=None, workspace=None):
        ws = self.workspace if workspace is None else workspace
        raw = bundle["raw"]
        raw_path = ws / raw["content_ref"]
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_bytes(raw["normalized_text"].encode("utf-8"))
        with closing(connect(ws / "market.db")) as db, db:
            for key, table, identity in (
                ("raw", "raw_items", "raw_item_id"),
                ("event", "event_versions", "event_version_id"),
                ("evidence", "evidence", "evidence_id"),
            ):
                insert_immutable(db, table, identity, bundle[key])
            if receipt is not None:
                db.execute(
                    "INSERT INTO availability_receipts VALUES (?,?)",
                    (bundle["event"]["event_version_id"], receipt),
                )

    def _overlay(self, statuses=("accepted",), *, synthetic=()):
        holder = SimpleNamespace(
            temp=self.temp,
            case_number=self.overlay_count,
            assertEqual=self.assertEqual,
        )
        evaluation_fixtures.ExtractionEvaluationTests.prepare(holder, statuses, synthetic=synthetic)
        self.overlay_count = holder.case_number
        return holder

    def _review(self, fixture, verdicts, *, reviewed_at=None):
        payload = evaluation_fixtures.ExtractionEvaluationTests.review(fixture, verdicts)
        if reviewed_at is not None:
            payload["reviewed_at"] = reviewed_at
            fixture.review_file.write_bytes(canonical_json(payload).encode("utf-8"))
        return fixture.review_file

    def _cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(os, "environ", _StrictNoEnv()):
            code = main([str(arg) for arg in argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def _assert_contract_rejects_no_canary(self, validator, payload, canary=_CANARY):
        before = deepcopy(payload)
        with self.assertRaises(ContractError) as ctx:
            validator(payload)
        self.assertEqual(payload, before, "validator must not mutate input")
        self.assertNotIn(canary, str(ctx.exception), "ContractError must not echo untrusted canary")

    # ------------------------------------------------------------------
    # 1. Pure contract constants, exact field counts & strict types
    # ------------------------------------------------------------------

    def test_contract_constants_and_exact_field_counts(self):
        self.assertEqual(REPORT_SELECTION_RULES_VERSION, "rpt01-strict-cutoff/0.1")
        self.assertEqual(REPORT_CITATION_GATE_RULES_VERSION, "rpt01-citation-gate/0.1")
        self.assertEqual(INTERPRETATION_BASIS_TYPES, ("conflict_note", "model_interpretation", "analyst_note"))
        self.assertEqual(
            WATCH_CODE_SEVERITIES,
            {
                "content_support_not_reviewed": "warning",
                "extraction_conflict_or_contradiction": "warning",
                "extraction_not_accepted_items_present": "warning",
                "late_items_excluded_after_cutoff": "info",
                "missing_receipt_items_excluded": "warning",
                "mixed_test_data": "blocking",
                "no_eligible_facts_before_cutoff": "info",
                "source_metadata_only": "warning",
                "synthetic_fixture_present": "warning",
                "unsupported_or_contradicted_proposal_excluded": "warning",
            },
        )
        self.assertEqual(
            CITATION_VIOLATION_CODES,
            frozenset({
                "draft_schema_invalid", "manifest_hash_mismatch", "source_provenance_mismatch",
                "after_cutoff_input", "missing_or_late_receipt", "dangling_citation",
                "content_hash_mismatch", "quote_mismatch", "metadata_only_violation",
                "ungrounded_interpretation", "rejected_proposal_in_facts",
            }),
        )

        self._insert(self._bundle("counts"), receipt=_T0810)
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        draft["interpretations"].append({
            "interpretation_id": "interp_1",
            "basis_type": "analyst_note",
            "fact_ids": [draft["facts"][0]["fact_id"]],
            "statement": "审慎观察说明。",
            "uncertainty_note": "尚待后续数据确认。",
        })
        _rebuild_derived(draft)
        validate_report_selection_draft(draft)

        self.assertEqual(len(draft), 23)
        self.assertEqual(len(draft["source_provenance"]), 6)
        self.assertEqual(len(draft["input_manifest"]), 4)
        self.assertEqual(len(draft["excluded_counts"]), 6)
        self.assertEqual(len(draft["section_counts"]), 3)
        self.assertEqual(len(draft["facts"][0]), 22)
        self.assertEqual(len(draft["facts"][0]["timestamps"]), 4)
        self.assertEqual(len(draft["facts"][0]["citations"]), 1)
        self.assertEqual(len(draft["facts"][0]["citations"][0]), 5)
        self.assertEqual(len(draft["facts"][0]["citations"][0]["locator"]), 4)
        self.assertEqual(len(draft["interpretations"][0]), 5)
        self.assertEqual(len(draft["watch_items"][0]), 5)

        gate = validation.validate_report_draft_for_publication(draft, workspace=self.workspace)
        validate_report_citation_gate(gate)
        self.assertEqual(len(gate), 17)
        self.assertTrue(gate["publication_allowed"])
        self.assertEqual(gate["checked_interpretations_count"], 1)

        bad_draft = deepcopy(draft)
        bad_draft["input_manifest_sha256"] = "0" * 64
        blocked = validation.validate_report_draft_for_publication(bad_draft, workspace=self.workspace)
        validate_report_citation_gate(blocked)
        self.assertEqual(len(blocked), 17)
        self.assertEqual(len(blocked["violations"][0]), 4)

    def test_pure_validators_reject_strict_types_subclasses_surrogates_controls_and_canary_echo(self):
        self._insert(self._bundle("strict"), receipt=_T0810)
        base_draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        base_draft["interpretations"].append({
            "interpretation_id": "interp_1",
            "basis_type": "conflict_note",
            "fact_ids": [base_draft["facts"][0]["fact_id"]],
            "statement": "解释语句。",
            "uncertainty_note": "不确定性说明。",
        })
        _rebuild_derived(base_draft)
        validate_report_selection_draft(base_draft)

        # Subclass rejections (dict, list, str, int, dict key subclass)
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, _DictSub(base_draft))
        d = deepcopy(base_draft)
        d[_StrSub("schema_version")] = d.pop("schema_version")
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(base_draft)
        d["facts"] = _ListSub(d["facts"])
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(base_draft)
        d["facts"][0]["title"] = _StrSub(d["facts"][0]["title"])
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(base_draft)
        d["facts"][0]["version"] = _IntSub(1)
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(base_draft)
        d["categories_present"] = [_StrSub(d["categories_present"][0])]
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # bool as int / int as bool
        for field in ("read_only", "include_synthetic", "is_synthetic", "mixed_test_data", "empty_topics_omitted"):
            d = deepcopy(base_draft)
            d[field] = 1 if d[field] else 0
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        for field in ("network_called", "model_called"):
            d = deepcopy(base_draft)
            d[field] = 0
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        for mut in (
            lambda x: x["facts"][0].__setitem__("version", True),
            lambda x: x["facts"][0].__setitem__("is_synthetic", 0),
            lambda x: x["facts"][0]["citations"][0]["locator"].__setitem__("start", False),
            lambda x: x["excluded_counts"].__setitem__("after_cutoff", False),
            lambda x: x["section_counts"].__setitem__("facts_count", True),
            lambda x: x["watch_items"][0].__setitem__("count", True),
        ):
            d = deepcopy(base_draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # Uppercase hex, non-ASCII timestamp, non-UTC offset, surrogate, control chars, canary isolation
        for mut in (
            lambda x: x.__setitem__("input_manifest_sha256", x["input_manifest_sha256"].upper()),
            lambda x: x.__setitem__("information_cutoff", "٢٠٢٦-11-06T00:30:00Z"),
            lambda x: x.__setitem__("information_cutoff", "2026-11-06T08:30:00+08:00"),
            lambda x: x.__setitem__("information_cutoff", "2026-02-30T00:30:00Z"),
            lambda x: x["facts"][0].__setitem__("title", _CANARY + "\ud800"),
            lambda x: x["facts"][0].__setitem__("title", _CANARY + "\nnewline"),
            lambda x: x["facts"][0].__setitem__("fact_summary", _CANARY + "\x00nul"),
            lambda x: x["facts"][0].__setitem__("fact_summary", _CANARY + "\x7fdel"),
            lambda x: x["interpretations"][0].__setitem__("statement", _CANARY + "\tbad"),
            lambda x: x["interpretations"][0].__setitem__("uncertainty_note", _CANARY + "\rbad"),
            lambda x: x["watch_items"][0].__setitem__("summary", _CANARY + "\nline"),
            lambda x: x["facts"][0].__setitem__("title", "a" * 301),
            lambda x: x["facts"][0].__setitem__("fact_summary", "b" * 601),
            lambda x: x.__setitem__("schema_version", _CANARY),
            lambda x: x.__setitem__("extra_key", _CANARY),
        ):
            d = deepcopy(base_draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # Gate validator strict types, subclasses, detail_code & canary isolation
        gate = validation.validate_report_draft_for_publication(base_draft, workspace=self.workspace)
        self._assert_contract_rejects_no_canary(validate_report_citation_gate, _DictSub(gate))
        for mut in (
            lambda g: g.__setitem__("read_only", 1),
            lambda g: g.__setitem__("network_called", 0),
            lambda g: g.__setitem__("model_called", 0),
            lambda g: g.__setitem__("publication_allowed", 1),
            lambda g: g.__setitem__("checked_facts_count", True),
            lambda g: g.__setitem__("checked_citations_count", True),
            lambda g: g.__setitem__("checked_interpretations_count", True),
            lambda g: g.__setitem__("violation_count", False),
            lambda g: g.__setitem__("draft_sha256", g["draft_sha256"].upper()),
            lambda g: g.__setitem__("information_cutoff", "٢٠٢٦-11-06T00:30:00Z"),
            lambda g: g.__setitem__("violations", _ListSub([])),
            lambda g: g.__setitem__("reason_codes", [_StrSub("citation_gate_passed")]),
            lambda g: g.__setitem__("schema_version", _CANARY),
            lambda g: g.update(
                publication_allowed=False,
                citation_check="failed",
                violation_count=1,
                violations=[{"code": "quote_mismatch", "fact_id": None, "event_version_id": None,
                             "detail_code": "BadUpper_" + _CANARY}],
                reason_codes=["publication_blocked_invalid_citation", "quote_mismatch"],
            ),
            lambda g: g.update(
                publication_allowed=False,
                citation_check="failed",
                violation_count=1,
                violations=[{"code": "quote_mismatch", "fact_id": None, "event_version_id": None,
                             "detail_code": "a" * 81}],
                reason_codes=["publication_blocked_invalid_citation", "quote_mismatch"],
            ),
            lambda g: g.update(
                publication_allowed=False,
                citation_check="failed",
                violation_count=1,
                violations=[{"code": "unknown_code", "fact_id": None, "event_version_id": None,
                             "detail_code": "valid_code"}],
                reason_codes=["publication_blocked_invalid_citation", "unknown_code"],
            ),
        ):
            g = deepcopy(gate)
            mut(g)
            self._assert_contract_rejects_no_canary(validate_report_citation_gate, g)

    def test_pure_validator_bidirectional_cross_field_invariants(self):
        # Create two real facts at different times (including microsecond precision)
        b1 = self._bundle("f1", at="2026-11-06T00:10:00.5Z", category="macro", text="文本甲😀内容。")
        b2 = self._bundle("f2", at="2026-11-06T00:10:00.500001Z", category="policy", text="文本乙内容。")
        self._insert(b1, receipt="2026-11-06T00:10:00.500000Z")
        self._insert(b2, receipt="2026-11-06T00:10:00.500001Z")
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        validate_report_selection_draft(draft)
        self.assertEqual(len(draft["facts"]), 2)

        # 1. Fact ordering: reverse facts must fail (even with 1 microsecond difference!)
        d = deepcopy(draft)
        d["facts"].reverse()
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 2. Duplicate fact_id / event_id / event_version_id
        for key in ("fact_id", "event_id", "event_version_id"):
            d = deepcopy(draft)
            d["facts"][1][key] = d["facts"][0][key]
            _rebuild_derived(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 3. Store mode provenance / excluded / call_id / support_verdict / source_origin violations
        for mut in (
            lambda x: x["source_provenance"].__setitem__("replay_sha256", "a" * 64),
            lambda x: x["source_provenance"].__setitem__("support_review_sha256", "a" * 64),
            lambda x: x["excluded_counts"].__setitem__("extraction_not_accepted", 1),
            lambda x: x["excluded_counts"].__setitem__("rejected_by_support_review", 1),
            lambda x: x["facts"][0].__setitem__("source_origin", "extraction_proposal"),
            lambda x: x["facts"][0].__setitem__("extraction_call_id", "call_" + "a" * 32),
            lambda x: x["facts"][0].__setitem__("support_verdict", "supported"),
        ):
            d = deepcopy(draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 4. Cutoff & receipt invariants
        for mut in (
            lambda x: x["facts"][0]["timestamps"].__setitem__("first_seen_at", "2026-11-06T00:10:00.600000Z"),
            lambda x: x["facts"][1]["timestamps"].__setitem__("effective_available_at", "2026-11-06T00:30:00.000001Z"),
            lambda x: x["facts"][0]["timestamps"].__setitem__("receipt_committed_at", None),
            lambda x: x["facts"][0]["timestamps"].__setitem__("receipt_committed_at", "2026-11-06T00:10:00.500001Z"),
            lambda x: x["facts"][0].__setitem__("storage_policy", "full_text_fixture"),
            lambda x: x["facts"][0].__setitem__("extraction_quality", "validated_fixture"),
            lambda x: x["facts"][0].__setitem__("is_synthetic", True),
        ):
            d = deepcopy(draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 5. Synthetic with include_synthetic=True but non-null receipt_committed_at -> reject
        d = deepcopy(draft)
        d["include_synthetic"] = True
        d["facts"][0]["is_synthetic"] = True
        _rebuild_derived(d)
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 6. metadata_only 7-way invariants
        meta_ws = self.temp / "meta_ws"
        with closing(connect(meta_ws / "market.db")):
            pass
        self._insert(self._bundle("m1", metadata=True, claim_key="title"), receipt=_T0810, workspace=meta_ws)
        meta_draft = selection.select_report_inputs_from_store(meta_ws, _T0830)
        validate_report_selection_draft(meta_draft)
        for mut in (
            lambda x: x["facts"][0].__setitem__("extraction_quality", "structurally_valid"),
            lambda x: x["facts"][0].__setitem__("storage_policy", "full_text"),
            lambda x: x["facts"][0].__setitem__("fact_summary", "不同摘要"),
            lambda x: x["facts"][0].__setitem__("relation", "supports"),
            lambda x: x["facts"][0].__setitem__("claim_key", "fact_summary"),
            lambda x: x["facts"][0]["citations"][0]["locator"].__setitem__("start", 1),
        ):
            d = deepcopy(meta_draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 7. Citation length (Unicode code point!) & quote_sha256 & single citation
        d = deepcopy(draft)
        d["facts"][0]["citations"][0]["locator"]["end"] += 1
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(draft)
        d["facts"][0]["citations"][0]["quote_sha256"] = "0" * 64
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)
        d = deepcopy(draft)
        d["facts"][0]["citations"].append(deepcopy(d["facts"][0]["citations"][0]))
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 8. Mixed data_status requires >= 2 facts (cannot claim mixed with 1 fact!)
        d = deepcopy(meta_draft)
        d["data_status"] = "mixed"
        d["mixed_test_data"] = True
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 9. Interpretations when facts == [] or referencing unknown/duplicate fact_id
        empty_ws = self.temp / "empty_ws"
        with closing(connect(empty_ws / "market.db")):
            pass
        empty_draft = selection.select_report_inputs_from_store(empty_ws, _T0830)
        validate_report_selection_draft(empty_draft)
        d = deepcopy(empty_draft)
        d["interpretations"].append({
            "interpretation_id": "i1",
            "basis_type": "analyst_note",
            "fact_ids": ["nonexistent_fact"],
            "statement": "空事实不应有解释。",
            "uncertainty_note": "无事实支撑。",
        })
        d["section_counts"]["interpretations_count"] = 1
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        d = deepcopy(draft)
        fid = d["facts"][0]["fact_id"]
        d["interpretations"].append({
            "interpretation_id": "i_dup",
            "basis_type": "analyst_note",
            "fact_ids": [fid, fid],
            "statement": "重复引用同一事实。",
            "uncertainty_note": "说明。",
        })
        d["section_counts"]["interpretations_count"] = 1
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # 10. Extraction overlay invariants (without/with support_review)
        overlay = self._overlay(("accepted", "accepted"))
        ov_draft = selection.select_report_inputs_from_extraction(overlay.replay, overlay.result_file, _LATE_CUTOFF)
        validate_report_selection_draft(ov_draft)
        for mut in (
            lambda x: x["source_provenance"].__setitem__("workspace_sha256", "a" * 64),
            lambda x: x["source_provenance"].__setitem__("replay_sha256", None),
            lambda x: x["excluded_counts"].__setitem__("missing_receipt", 1),
            lambda x: x["excluded_counts"].__setitem__("superseded_older_versions", 1),
            lambda x: x["excluded_counts"].__setitem__("rejected_by_support_review", 1),
            lambda x: x["facts"][0].__setitem__("source_origin", "store_bundle"),
            lambda x: x["facts"][0].__setitem__("extraction_call_id", None),
            lambda x: x["facts"][0].__setitem__("support_verdict", "supported"),
        ):
            d = deepcopy(ov_draft)
            mut(d)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

        # Partial review state: 1 reviewed supported, 1 unreviewed -> partial_reviewed
        self._review(overlay, {1: "supported"})
        partial = selection.select_report_inputs_from_extraction(
            overlay.replay, overlay.result_file, _LATE_CUTOFF, support_review_path=overlay.review_file,
        )
        validate_report_selection_draft(partial)
        self.assertEqual(partial["content_support_check"], "partial_reviewed")
        self.assertEqual(
            {w["code"]: w["count"] for w in partial["watch_items"]},
            {"content_support_not_reviewed": 1},
        )
        d = deepcopy(partial)
        d["content_support_check"] = "all_reviewed_supported"
        self._assert_contract_rejects_no_canary(validate_report_selection_draft, d)

    # ------------------------------------------------------------------
    # 2. Contract §2.1 compliance: multi-line quote (\n) in full-text evidence
    # ------------------------------------------------------------------

    def test_multiline_quote_allowed_by_contract_in_store_mode(self):
        """Per docs/contracts/rpt01-selection-validation-v0.1.md §2.1, quote allows newlines like Batch50 (store)."""
        multiline_text = "第一段公告内容。\n第二段核心数据增长5%。\n结尾说明。"
        multiline_quote = "第一段公告内容。\n第二段核心数据增长5%。"

        ws = self.temp / "multiline_store"
        with closing(connect(ws / "market.db")):
            pass
        bundle = self._bundle("ml", at=_T0810, title="多行公告标题", text=multiline_text, quote=multiline_quote)
        bundle["event"]["fact_summary"] = "多行公告的合法单行摘要。"
        self._insert(bundle, receipt=_T0810, workspace=ws)

        draft = selection.select_report_inputs_from_store(ws, _T0830)
        validate_report_selection_draft(draft)
        self.assertEqual(draft["facts"][0]["quote"], multiline_quote)

        gate = validation.validate_report_draft_for_publication(draft, workspace=ws)
        validate_report_citation_gate(gate)
        self.assertTrue(gate["publication_allowed"])

        md = selection.render_report_selection_markdown(draft)
        self.assertNotIn("\n第二段核心数据增长5%。\n", md)
        self.assertIn("第一段公告内容。", md)

        # Round-2 boundary guards: quote still rejects surrogates, whitespace-only, >1000 chars;
        # normalization_version still rejects control chars; metadata_only still rejects \n in quote.
        for mutate in (
            lambda d: d["facts"][0].__setitem__("quote", "\n\t  "),
            lambda d: d["facts"][0].__setitem__("quote", "坏引文\ud800" + _CANARY),
            lambda d: d["facts"][0].__setitem__("quote", "x" * 1001),
            lambda d: d["facts"][0].__setitem__("normalization_version", "norm/0.1\n"),
        ):
            bad = deepcopy(draft)
            mutate(bad)
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, bad)

        meta_ws = self.temp / "multiline_meta_guard"
        with closing(connect(meta_ws / "market.db")):
            pass
        self._insert(self._bundle("mlm", at=_T0810, metadata=True, title="单行标题"), receipt=_T0810, workspace=meta_ws)
        meta_draft = selection.select_report_inputs_from_store(meta_ws, _T0830)
        for bad_meta_quote in (True, False):
            bad = deepcopy(meta_draft)
            q = "第一行\n第二行"
            bad["facts"][0]["quote"] = q
            if bad_meta_quote:
                bad["facts"][0]["title"] = q
                bad["facts"][0]["fact_summary"] = q
            bad["facts"][0]["citations"][0]["locator"] = {
                "field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": len(q),
            }
            bad["facts"][0]["citations"][0]["quote_sha256"] = sha256(q.encode("utf-8")).hexdigest()
            self._assert_contract_rejects_no_canary(validate_report_selection_draft, bad)

    def test_multiline_quote_allowed_by_contract_in_extraction_overlay_mode(self):
        """Per docs/contracts/rpt01-selection-validation-v0.1.md §2.1, quote allows newlines like Batch50 (overlay)."""
        multiline_text = "第一段公告内容。\n第二段核心数据增长5%。\n结尾说明。"
        multiline_quote = "第一段公告内容。\n第二段核心数据增长5%。"

        ws = self.temp / "multiline_overlay_ws"
        with closing(connect(ws / "market.db")):
            pass
        bundle = self._bundle("mlov", at=_T0810, title="多行公告标题", text=multiline_text, quote=multiline_quote)
        bundle["event"]["fact_summary"] = "多行公告的合法单行摘要。"
        self._insert(bundle, receipt=_T0810, workspace=ws)

        snap_dir = self.temp / "ml_snap"
        replay_dir = self.temp / "ml_replay"
        run_ws = self.temp / "ml_run_ws"
        result_file = self.temp / "ml_result.json"
        freeze_candidate_snapshot(ws, snap_dir, _T0830, max_candidates=5)
        replay_candidate_snapshot(ws, snap_dir / "candidate-manifest.json", replay_dir)
        wire = extraction_fixtures._wire(
            multiline_quote,
            title="多行抽取标题",
            fact_summary="多行抽取摘要",
            category="macro",
            markets=["A"],
            relation="supports",
        )
        run_extraction_candidates(
            replay_dir, run_ws, mode="mock", max_items=5, output_path=result_file,
            transport=lambda _req, _timeout: extraction_fixtures._response(wire),
        )
        res_payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(res_payload["results"][0]["status"], "accepted")
        res_payload["executed_at"] = "2026-11-29T12:00:00Z"
        result_file.write_bytes(canonical_json(res_payload).encode("utf-8"))

        ov_draft = selection.select_report_inputs_from_extraction(replay_dir, result_file, _LATE_CUTOFF)
        validate_report_selection_draft(ov_draft)
        self.assertEqual(ov_draft["facts"][0]["quote"], multiline_quote)

        ov_gate = validation.validate_report_draft_for_publication(
            ov_draft, replay_dir=replay_dir, result_path=result_file,
        )
        validate_report_citation_gate(ov_gate)
        self.assertTrue(ov_gate["publication_allowed"])

    # ------------------------------------------------------------------
    # 3. Store & Overlay Selection: R01/R02/R03, historical metadata_only,
    #    schema 4/5, WAL/junctions, zero-env, Markdown sanitization
    # ------------------------------------------------------------------

    def test_store_r01_r02_r03_microsecond_boundary_and_historical_metadata_only(self):
        # R01: published 08:00, first_seen 09:00 -> excluded at 08:30, included at 09:00
        r01 = self._bundle("r01", at=_T0900, published_at=_T0800, first_seen_at=_T0900)
        r01["raw"].update(fetched_at=_T0900, persisted_at=_T0900, available_at=_T0900)
        self._insert(r01, receipt=_T0900)

        # Microsecond boundary: 08:30:00.000001Z excluded at 08:30:00Z; 08:30:00.000000Z included
        exact = self._bundle("exact", at="2026-11-06T00:30:00.000000Z")
        late_us = self._bundle("late_us", at="2026-11-06T00:30:00.000001Z")
        self._insert(exact, receipt="2026-11-06T00:30:00.000000Z")
        self._insert(late_us, receipt="2026-11-06T00:30:00.000001Z")

        # Historical metadata_only RSS row using claim_key="fact_summary"
        hist_meta = self._bundle("hist_meta", at=_T0810, metadata=True, claim_key="fact_summary", title="历史标题")
        self._insert(hist_meta, receipt=_T0810)

        # R02/R03: v1 at 08:10, then add v2 at 10:00 and v3 at 10:05
        v1 = self._bundle("ver1", at=_T0810, text="版本一内容。")
        self._insert(v1, receipt=_T0810)

        d_early_before = selection.select_report_inputs_from_store(self.workspace, _T0830)
        ids_before = [f["event_version_id"] for f in d_early_before["facts"]]
        self.assertEqual(set(ids_before), {
            exact["event"]["event_version_id"],
            hist_meta["event"]["event_version_id"],
            v1["event"]["event_version_id"],
        })
        meta_fact = next(f for f in d_early_before["facts"] if f["event_version_id"] == hist_meta["event"]["event_version_id"])
        self.assertEqual(meta_fact["claim_key"], "title")
        self.assertTrue(validation.validate_report_draft_for_publication(d_early_before, workspace=self.workspace)["publication_allowed"])

        # Tampering metadata_only claim_key back to "fact_summary" must be caught (not masked!)
        tampered_meta = deepcopy(d_early_before)
        for fact in tampered_meta["facts"]:
            if fact["event_version_id"] == hist_meta["event"]["event_version_id"]:
                fact["claim_key"] = "fact_summary"
        gate_tampered = validation.validate_report_draft_for_publication(tampered_meta, workspace=self.workspace)
        self.assertFalse(gate_tampered["publication_allowed"])
        self.assertIn("metadata_only_violation", {v["code"] for v in gate_tampered["violations"]})

        # Add v2 and v3 after 08:30 -> R03: 08:30 facts & manifest unchanged
        v2 = self._bundle("ver2", at=_T1000, text="版本二内容。")
        v2["event"].update(event_id=v1["event"]["event_id"], version=2,
                           supersedes_event_version_id=v1["event"]["event_version_id"])
        v3 = self._bundle("ver3", at=_T1005, text="版本三内容。")
        v3["event"].update(event_id=v1["event"]["event_id"], version=3,
                           supersedes_event_version_id=v2["event"]["event_version_id"])
        self._insert(v2, receipt=_T1000)
        self._insert(v3, receipt=_T1005)

        d_early_after = selection.select_report_inputs_from_store(self.workspace, _T0830)
        self.assertEqual(d_early_after["facts"], d_early_before["facts"])
        self.assertEqual(d_early_after["input_manifest_sha256"], d_early_before["input_manifest_sha256"])

        d_t1005 = selection.select_report_inputs_from_store(self.workspace, _T1005)
        self.assertEqual(d_t1005["excluded_counts"]["superseded_older_versions"], 2)
        ver_fact = next(f for f in d_t1005["facts"] if f["event_id"] == v1["event"]["event_id"])
        self.assertEqual(ver_fact["version"], 3)
        r01_fact = next(f for f in d_t1005["facts"] if f["event_id"] == r01["event"]["event_id"])
        self.assertEqual(r01_fact["timestamps"]["source_published_at"], _T0800)
        self.assertEqual(r01_fact["timestamps"]["first_seen_at"], _T0900)

        # Late receipt on an earlier event (effective=08:10, receipt=10:00 -> excluded at 08:30)
        late_rcpt = self._bundle("late_rcpt", at=_T0810, text="回执滞后事件。")
        self._insert(late_rcpt, receipt=_T1000)
        d_rcpt_early = selection.select_report_inputs_from_store(self.workspace, _T0830)
        self.assertNotIn(late_rcpt["event"]["event_version_id"], {f["event_version_id"] for f in d_rcpt_early["facts"]})
        d_rcpt_late = selection.select_report_inputs_from_store(self.workspace, _T1000)
        self.assertIn(late_rcpt["event"]["event_version_id"], {f["event_version_id"] for f in d_rcpt_late["facts"]})

    def test_store_schema_version_4_accepted_and_3_or_6_rejected(self):
        self._insert(self._bundle("v4"), receipt=_T0810)
        db_path = self.workspace / "market.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("PRAGMA user_version = 4")
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        self.assertEqual(len(draft["facts"]), 1)
        self.assertTrue(validation.validate_report_draft_for_publication(draft, workspace=self.workspace)["publication_allowed"])

        for bad_ver in (3, 6):
            with closing(sqlite3.connect(db_path)) as db, db:
                db.execute(f"PRAGMA user_version = {bad_ver}")
            with self.assertRaisesRegex(ValueError, "report_selection_invalid"):
                selection.select_report_inputs_from_store(self.workspace, _T0830)
            with self.assertRaisesRegex(ValueError, "report_citation_validation_invalid"):
                validation.validate_report_draft_for_publication(draft, workspace=self.workspace)

    def test_store_readonly_rejects_raw_junction_wal_sidecars_and_unc(self):
        self._insert(self._bundle("safe"), receipt=_T0810)

        # UNC paths rejected
        for unc in (r"\\server\share\ws", "//server/share/ws"):
            with self.assertRaisesRegex(ValueError, "report_selection_invalid"):
                selection.select_report_inputs_from_store(unc, _T0830)

        # raw/ directory as NTFS junction rejected
        real_raw = self.temp / "real_raw_target"
        (self.workspace / "raw").rename(real_raw)
        cleanup = _make_junction(self.workspace / "raw", real_raw)
        try:
            with self.assertRaisesRegex(ValueError, "report_selection_invalid"):
                selection.select_report_inputs_from_store(self.workspace, _T0830)
        finally:
            cleanup()
            real_raw.rename(self.workspace / "raw")

        # Every sidecar (-wal, -shm, -journal) including dangling junction rejected before sqlite3.connect
        for suffix in ("-wal", "-shm", "-journal"):
            target = self.temp / f"dangling_{suffix}"
            target.mkdir()
            sidecar = self.workspace / ("market.db" + suffix)
            unmake = _make_junction(sidecar, target)
            target.rmdir()
            try:
                before = _snapshot_tree(self.workspace)
                with patch.object(sqlite3, "connect", side_effect=AssertionError("must not open sqlite")):
                    with self.assertRaisesRegex(ValueError, "report_selection_invalid"):
                        selection.select_report_inputs_from_store(self.workspace, _T0830)
                self.assertEqual(_snapshot_tree(self.workspace), before)
            finally:
                unmake()

        # WAL header bytes \x02\x02 rejected before sqlite3.connect
        db_path = self.workspace / "market.db"
        raw_bytes = bytearray(db_path.read_bytes())
        raw_bytes[18:20] = b"\x02\x02"
        db_path.write_bytes(bytes(raw_bytes))
        before = _snapshot_tree(self.workspace)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("must not open sqlite")):
            with self.assertRaisesRegex(ValueError, "report_selection_invalid"):
                selection.select_report_inputs_from_store(self.workspace, _T0830)
        self.assertEqual(_snapshot_tree(self.workspace), before)

    def test_overlay_synthetic_filter_late_cutoff_and_late_review(self):
        # Synthetic overlay proposals excluded when include_synthetic=False, included when True
        synth_ov = self._overlay(("accepted",), synthetic=(True,))
        excluded_draft = selection.select_report_inputs_from_extraction(
            synth_ov.replay, synth_ov.result_file, _LATE_CUTOFF, include_synthetic=False,
        )
        validate_report_selection_draft(excluded_draft)
        self.assertEqual(excluded_draft["facts"], [])
        self.assertEqual(excluded_draft["excluded_counts"]["excluded_synthetic"], 1)
        self.assertEqual(excluded_draft["data_status"], "empty")

        included_draft = selection.select_report_inputs_from_extraction(
            synth_ov.replay, synth_ov.result_file, _LATE_CUTOFF, include_synthetic=True,
        )
        validate_report_selection_draft(included_draft)
        self.assertEqual(len(included_draft["facts"]), 1)
        self.assertEqual(included_draft["data_status"], "synthetic")
        self.assertIn("synthetic_fixture_present", included_draft["reason_codes"])

        # Flipping include_synthetic=False while keeping synthetic fact -> gate blocks (exit 2)
        forged = deepcopy(included_draft)
        forged["include_synthetic"] = False
        gate = validation.validate_report_draft_for_publication(
            forged, replay_dir=synth_ov.replay, result_path=synth_ov.result_file,
        )
        self.assertFalse(gate["publication_allowed"])
        self.assertIn("source_provenance_mismatch", {v["code"] for v in gate["violations"]})

        # Late review (reviewed_at > cutoff) rejected in selection and blocked in gate
        real_ov = self._overlay(("accepted",))
        self._review(real_ov, {1: "supported"}, reviewed_at="2026-11-30T01:00:00Z")
        with self.assertRaisesRegex(ValueError, "report_selection_review_after_cutoff"):
            selection.select_report_inputs_from_extraction(
                real_ov.replay, real_ov.result_file, _LATE_CUTOFF, support_review_path=real_ov.review_file,
            )
        unreviewed_draft = selection.select_report_inputs_from_extraction(
            real_ov.replay, real_ov.result_file, _LATE_CUTOFF,
        )
        late_gate = validation.validate_report_draft_for_publication(
            unreviewed_draft, replay_dir=real_ov.replay, result_path=real_ov.result_file,
            support_review_path=real_ov.review_file,
        )
        self.assertFalse(late_gate["publication_allowed"])
        self.assertIn("after_cutoff_input", {v["code"] for v in late_gate["violations"]})

    def test_markdown_renderer_neutralizes_injections_hides_paths_and_omits_empty_topics(self):
        # Empty draft omits empty topics and has zero I/O / zero env
        empty = selection.select_report_inputs_from_store(self.workspace, _T0830)
        with patch.object(os, "environ", _StrictNoEnv()), patch.object(Path, "open", side_effect=AssertionError):
            empty_md = selection.render_report_selection_markdown(empty)
        self.assertIn("## 事实", empty_md)
        self.assertIn("## 解释", empty_md)
        self.assertIn("## 观察事项", empty_md)
        for cat in ("macro", "policy", "company", "fund_flow", "geopolitics", "sentiment", "calendar"):
            self.assertNotIn(cat, empty_md)

        # Injection & host path redaction
        bundle = self._bundle(
            "inj",
            at=_T0810,
            title="C:\\Users\\alice\\secret.txt <script>x</script> | # * _ ~ `",
            text="见 [click](javascript:alert(1)) 与 \\\\srv\\share\\f 和 /etc/passwd 与 https://example.com/a\u2028行",
        )
        self._insert(bundle, receipt=_T0810)
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        before = deepcopy(draft)
        with patch.object(os, "environ", _StrictNoEnv()), patch.object(Path, "open", side_effect=AssertionError):
            md = selection.render_report_selection_markdown(draft)
        self.assertEqual(draft, before)
        for forbidden in ("<script>", "[click](javascript:", "C:\\Users\\alice", "\\\\srv\\share", "/etc/passwd", "\u2028", str(self.workspace)):
            self.assertNotIn(forbidden, md)
        self.assertIn("本地路径已隐藏", md)
        self.assertIn("https\\:\\/\\/example\\.com\\/a", md)

        # Invalid draft rejected by render_report_selection_markdown
        bad = deepcopy(draft)
        bad["read_only"] = False
        with self.assertRaises(ContractError):
            selection.render_report_selection_markdown(bad)

    # ------------------------------------------------------------------
    # 4. Fail-Closed Citation Gate: all 11 violation codes in BOTH modes,
    #    field tampering, cross-mode forgery, exit 0/2/1 boundary
    # ------------------------------------------------------------------

    def test_gate_catches_every_fact_field_tampering_and_cross_mode_forgery(self):
        b1 = self._bundle("tamp", at=_T0810, category="macro", markets=["A", "US"])
        self._insert(b1, receipt=_T0810)
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        self.assertTrue(validation.validate_report_draft_for_publication(draft, workspace=self.workspace)["publication_allowed"])

        # Cross-mode forgery: store draft checked against extraction_overlay and vice versa
        overlay = self._overlay(("accepted",))
        ov_draft = selection.select_report_inputs_from_extraction(overlay.replay, overlay.result_file, _LATE_CUTOFF)

        cross1 = validation.validate_report_draft_for_publication(
            draft, replay_dir=overlay.replay, result_path=overlay.result_file,
        )
        validate_report_citation_gate(cross1)
        self.assertEqual(cross1["source_mode"], "extraction_overlay")
        self.assertFalse(cross1["publication_allowed"])
        self.assertIn("source_provenance_mismatch", {v["code"] for v in cross1["violations"]})

        cross2 = validation.validate_report_draft_for_publication(ov_draft, workspace=self.workspace)
        validate_report_citation_gate(cross2)
        self.assertEqual(cross2["source_mode"], "store")
        self.assertFalse(cross2["publication_allowed"])
        self.assertIn("source_provenance_mismatch", {v["code"] for v in cross2["violations"]})

        # Tampering every individual immutable fact field must be blocked!
        field_mutations = [
            ("title", lambda f: f.__setitem__("title", "被篡改标题")),
            ("fact_summary", lambda f: f.__setitem__("fact_summary", "被篡改摘要")),
            ("category", lambda f: f.__setitem__("category", "policy")),
            ("markets", lambda f: f.__setitem__("markets", ["GLOBAL"])),
            ("relation", lambda f: f.__setitem__("relation", "contradicts")),
            ("claim_key", lambda f: f.__setitem__("claim_key", "title")),
            ("source_tier", lambda f: f.__setitem__("source_tier", "secondary")),
            ("first_seen_at", lambda f: f["timestamps"].__setitem__("first_seen_at", "2026-11-06T00:01:00Z")),
            ("source_published_at", lambda f: f["timestamps"].__setitem__("source_published_at", None)),
            ("effective_available_at", lambda f: f["timestamps"].__setitem__("effective_available_at", _T0830)),
            ("raw_item_id", lambda f: f["citations"][0].__setitem__("raw_item_id", "wrong_raw_id")),
            ("content_sha256", lambda f: f["citations"][0].__setitem__("content_sha256", "0" * 64)),
        ]
        for label, mutate in field_mutations:
            with self.subTest(tampered=label):
                forged = deepcopy(draft)
                mutate(forged["facts"][0])
                _rebuild_derived(forged)
                gate = validation.validate_report_draft_for_publication(forged, workspace=self.workspace)
                validate_report_citation_gate(gate)
                self.assertFalse(gate["publication_allowed"])

        # Overlay: tampering extraction_call_id or support_verdict must be blocked!
        self._review(overlay, {1: "supported"})
        ov_reviewed = selection.select_report_inputs_from_extraction(
            overlay.replay, overlay.result_file, _LATE_CUTOFF, support_review_path=overlay.review_file,
        )
        for label, mutate in (
            ("extraction_call_id", lambda f: f.__setitem__("extraction_call_id", "call_" + "f" * 32)),
            ("support_verdict", lambda f: f.__setitem__("support_verdict", "partially_supported")),
        ):
            with self.subTest(overlay_tampered=label):
                forged = deepcopy(ov_reviewed)
                mutate(forged["facts"][0])
                _rebuild_derived(forged)
                gate = validation.validate_report_draft_for_publication(
                    forged, replay_dir=overlay.replay, result_path=overlay.result_file,
                    support_review_path=overlay.review_file,
                )
                validate_report_citation_gate(gate)
                self.assertFalse(gate["publication_allowed"])
                self.assertIn("source_provenance_mismatch", {v["code"] for v in gate["violations"]})

    def test_gate_blocks_all_overlay_nonaccepted_and_late_and_superseded_forgeries(self):
        # 1. Superseded v1 cited at T1000 (when v2 is visible) -> blocked!
        v1 = self._bundle("sup1", at=_T0810, text="旧版文本。")
        v2 = self._bundle("sup2", at=_T1000, text="新版文本。")
        v2["event"].update(event_id=v1["event"]["event_id"], version=2,
                           supersedes_event_version_id=v1["event"]["event_version_id"])
        self._insert(v1, receipt=_T0810)
        draft_v1 = selection.select_report_inputs_from_store(self.workspace, _T0830)
        self._insert(v2, receipt=_T1000)
        draft_v1_stale = deepcopy(draft_v1)
        draft_v1_stale["information_cutoff"] = _T1000
        gate_stale = validation.validate_report_draft_for_publication(draft_v1_stale, workspace=self.workspace)
        self.assertFalse(gate_stale["publication_allowed"])
        self.assertIn("source_provenance_mismatch", {v["code"] for v in gate_stale["violations"]})

        # 2. Missing raw/*.txt file in store -> dangling_citation (exit 2)
        raw_file = self.workspace / v1["raw"]["content_ref"]
        saved = raw_file.read_bytes()
        raw_file.unlink()
        try:
            gate_missing_raw = validation.validate_report_draft_for_publication(draft_v1, workspace=self.workspace)
            self.assertFalse(gate_missing_raw["publication_allowed"])
            self.assertIn("dangling_citation", {v["code"] for v in gate_missing_raw["violations"]})
        finally:
            raw_file.write_bytes(saved)

        # 3. Late receipt in store (committed_at > cutoff) -> missing_or_late_receipt + after_cutoff_input
        late_b = self._bundle("latercpt", at=_T0810, text="晚回执事实。")
        self._insert(late_b, receipt=_T1000)
        d_ok = selection.select_report_inputs_from_store(self.workspace, _T1000)
        d_forged_cutoff = deepcopy(d_ok)
        d_forged_cutoff["information_cutoff"] = _T0830
        gate_late = validation.validate_report_draft_for_publication(d_forged_cutoff, workspace=self.workspace)
        codes = {v["code"] for v in gate_late["violations"]}
        self.assertFalse(gate_late["publication_allowed"])
        self.assertIn("missing_or_late_receipt", codes)
        self.assertIn("after_cutoff_input", codes)

        # 4. Overlay: abstained / quarantined / contradicted_or_hallucinated forced into facts
        ov = self._overlay(("accepted", "abstained", "quarantined"))
        self._review(ov, {1: "contradicted_or_hallucinated"})
        draft_ok = selection.select_report_inputs_from_extraction(ov.replay, ov.result_file, _LATE_CUTOFF)
        # Item 1 is contradicted_or_hallucinated under review
        gate_contra = validation.validate_report_draft_for_publication(
            draft_ok, replay_dir=ov.replay, result_path=ov.result_file, support_review_path=ov.review_file,
        )
        self.assertFalse(gate_contra["publication_allowed"])
        self.assertIn("rejected_proposal_in_facts", {v["code"] for v in gate_contra["violations"]})

        # Force abstained event_version_id into facts (even with cutoff before executed_at -> both codes!)
        forged_abstain = deepcopy(draft_ok)
        forged_abstain["facts"][0]["event_version_id"] = ov.result["results"][1]["event_version_id"]
        forged_abstain["information_cutoff"] = "2026-11-29T11:59:59Z"
        gate_abstain = validation.validate_report_draft_for_publication(
            forged_abstain, replay_dir=ov.replay, result_path=ov.result_file,
        )
        abstain_codes = {v["code"] for v in gate_abstain["violations"]}
        self.assertFalse(gate_abstain["publication_allowed"])
        self.assertIn("rejected_proposal_in_facts", abstain_codes)
        self.assertIn("after_cutoff_input", abstain_codes)

    def test_gate_all_11_violation_codes_in_extraction_overlay_mode(self):
        # Build an overlay containing one metadata_only bundle so metadata_only_violation is also exercised in overlay mode.
        ws = self.temp / "ov11_ws"
        with closing(connect(ws / "market.db")):
            pass
        meta_b = self._bundle("ov11", at=_T0810, metadata=True, title="抽取元数据标题")
        self._insert(meta_b, receipt=_T0810, workspace=ws)
        snap = self.temp / "ov11_snap"
        replay = self.temp / "ov11_replay"
        run_ws = self.temp / "ov11_run_ws"
        result_file = self.temp / "ov11_result.json"
        freeze_candidate_snapshot(ws, snap, _T0830, max_candidates=5)
        replay_candidate_snapshot(ws, snap / "candidate-manifest.json", replay)
        wire = extraction_fixtures._wire(
            "抽取元数据标题",
            title="抽取元数据标题",
            fact_summary="抽取元数据标题",
            category="macro",
            markets=["A"],
            relation="reports",
            claim_key="title",
        )
        run_extraction_candidates(
            replay, run_ws, mode="mock", max_items=5, output_path=result_file,
            transport=lambda _req, _timeout: extraction_fixtures._response(wire),
        )

        # Normalize executed_at to a deterministic instant so cutoff tests are clear
        res_payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(res_payload["results"][0]["status"], "accepted")
        res_payload["executed_at"] = "2026-11-29T12:00:00Z"
        result_file.write_bytes(canonical_json(res_payload).encode("utf-8"))

        draft = selection.select_report_inputs_from_extraction(replay, result_file, _LATE_CUTOFF)
        self.assertTrue(validation.validate_report_draft_for_publication(
            draft, replay_dir=replay, result_path=result_file,
        )["publication_allowed"])

        def bad_quote(d):
            f = d["facts"][0]
            q = "Z" * len(f["quote"])
            f.update(title=q, fact_summary=q, quote=q)
            f["citations"][0]["quote_sha256"] = sha256(q.encode("utf-8")).hexdigest()

        cases = (
            ("draft_schema_invalid", lambda d: d.update(extra="bad")),
            ("manifest_hash_mismatch", lambda d: d.update(input_manifest_sha256="0" * 64)),
            ("source_provenance_mismatch", lambda d: d["source_provenance"].update(replay_sha256="0" * 64)),
            ("after_cutoff_input", lambda d: d.update(information_cutoff="2026-11-29T11:59:59Z")),
            ("missing_or_late_receipt", lambda d: d["facts"][0]["timestamps"].update(receipt_committed_at=None)),
            ("dangling_citation", lambda d: d["facts"][0].update(event_version_id="missing_event_version")),
            ("content_hash_mismatch", lambda d: d["facts"][0]["citations"][0].update(content_sha256="0" * 64)),
            ("quote_mismatch", bad_quote),
            ("metadata_only_violation", lambda d: d["facts"][0].update(fact_summary="越界正文摘要")),
            ("ungrounded_interpretation", lambda d: d["interpretations"].append({
                "interpretation_id": "interp_bad", "basis_type": "model_interpretation",
                "fact_ids": ["unknown_fact"], "statement": "无依托解释。", "uncertainty_note": "待核查。",
            })),
        )
        seen = set()
        for expected, mutate in cases:
            with self.subTest(overlay_code=expected):
                forged = deepcopy(draft)
                mutate(forged)
                gate = validation.validate_report_draft_for_publication(
                    forged, replay_dir=replay, result_path=result_file,
                )
                validate_report_citation_gate(gate)
                self.assertFalse(gate["publication_allowed"])
                self.assertIn(expected, {v["code"] for v in gate["violations"]})
                seen.add(expected)

        # 11th code: rejected_proposal_in_facts via support review verdict "unsupported"
        item = res_payload["results"][0]
        review_file = self.temp / "ov11_review.json"
        review_payload = {
            "schema_version": "extraction-support-review-input/0.1",
            "review_id": "rev_ov11",
            "reviewer_id": "qa_reviewer",
            "reviewed_at": "2026-11-29T12:00:00Z",
            "run_id": res_payload["run_id"],
            "result_sha256": sha256(result_file.read_bytes()).hexdigest(),
            "reviews": [{
                "index": 1,
                "event_id": item["event_id"],
                "event_version_id": item["event_version_id"],
                "raw_item_id": item["raw_item_id"],
                "content_sha256": item["content_sha256"],
                "locator_start": item["proposal"]["locator"]["start"],
                "locator_end": item["proposal"]["locator"]["end"],
                "quote_sha256": sha256(item["proposal"]["quote"].encode("utf-8")).hexdigest(),
                "verdict": "unsupported",
                "review_note": "QA rejection test",
            }],
        }
        review_file.write_bytes(canonical_json(review_payload).encode("utf-8"))
        gate_rej = validation.validate_report_draft_for_publication(
            draft, replay_dir=replay, result_path=result_file, support_review_path=review_file,
        )
        validate_report_citation_gate(gate_rej)
        self.assertFalse(gate_rej["publication_allowed"])
        self.assertIn("rejected_proposal_in_facts", {v["code"] for v in gate_rej["violations"]})
        seen.add("rejected_proposal_in_facts")
        self.assertEqual(seen, set(CITATION_VIOLATION_CODES))

    def test_gate_exit2_vs_exit1_boundaries_and_size_limit(self):
        self._insert(self._bundle("bdy"), receipt=_T0810)
        draft_file = self.temp / "draft.json"

        # Exit 2: minimal valid header (dict + UTC Z cutoff + 64-hex manifest sha) with broken body
        minimal_bad = {
            "information_cutoff": _T0830,
            "input_manifest_sha256": "0" * 64,
            "facts": "not-a-list",
            "interpretations": 123,
        }
        draft_file.write_bytes(json.dumps(minimal_bad).encode("utf-8"))
        code, out, err = self._cli("validate-report-citations", "--draft", draft_file, "--workspace", self.workspace)
        self.assertEqual((code, err), (2, ""))
        receipt = json.loads(out)
        validate_report_citation_gate(receipt)
        self.assertFalse(receipt["publication_allowed"])
        self.assertIn("draft_schema_invalid", {v["code"] for v in receipt["violations"]})

        # Exit 1: malformed inputs, non-finite numbers, duplicate keys, invalid UTF-8, missing header, > 8 MiB
        bad_payloads = [
            b'{"a":1,"a":2}',
            b'{"information_cutoff":"2026-11-06T00:30:00Z","input_manifest_sha256":"' + b'0' * 64 + b'","x":NaN}',
            b'{"information_cutoff":"2026-11-06T00:30:00Z","input_manifest_sha256":"' + b'0' * 64 + b'","x":Infinity}',
            b'{"information_cutoff":"2026-11-06T00:30:00Z","input_manifest_sha256":"' + b'0' * 64 + b'","x":1e309}',
            b'\xff\xfeinvalid-utf8',
            b'{"information_cutoff":"2026-11-06T00:30:00Z"}',
            b'{"input_manifest_sha256":"' + b'0' * 64 + b'"}',
            b'{"information_cutoff":"2026-11-06T00:30:00Z","input_manifest_sha256":"' + b'A' * 64 + b'"}',
            b'[]',
            b'"string"',
        ]
        for raw in bad_payloads:
            draft_file.write_bytes(raw)
            code, out, err = self._cli("validate-report-citations", "--draft", draft_file, "--workspace", self.workspace)
            self.assertEqual((code, out), (1, ""))
            self.assertEqual(json.loads(err), {
                "status": "failed",
                "error_type": "ValueError",
                "reason": "report_citation_validation_invalid",
            })

        # File > 8 MiB -> exit 1
        oversized = self.temp / "oversized.json"
        oversized.write_bytes(b" " * (8 * 1024 * 1024 + 1))
        code, out, err = self._cli("validate-report-citations", "--draft", oversized, "--workspace", self.workspace)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "report_citation_validation_invalid")

        # Missing draft file -> exit 1
        code, out, err = self._cli("validate-report-citations", "--draft", self.temp / "nope.json", "--workspace", self.workspace)
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "report_citation_validation_invalid")

    # ------------------------------------------------------------------
    # 5. Pure-Python CLI parser edge cases under strict zero-os.environ
    # ------------------------------------------------------------------

    def test_cli_parser_edge_cases_and_zero_writes_zero_env(self):
        self._insert(self._bundle("cli"), receipt=_T0810)
        draft = selection.select_report_inputs_from_store(self.workspace, _T0830)
        draft_file = self.temp / "valid-draft.json"
        draft_file.write_bytes(canonical_json(draft).encode("utf-8"))

        # Valid markdown CLI output + zero file changes
        before = _snapshot_tree(self.workspace)
        code, out, err = self._cli(
            "select-report-inputs",
            f"--cutoff={_T0830}",
            f"--workspace={self.workspace}",
            "--format=markdown",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# 报告输入选择", out)
        self.assertEqual(_snapshot_tree(self.workspace), before)

        # Duplicate valid flag (last wins) & duplicate invalid flag (last fails)
        code, out, err = self._cli(
            "select-report-inputs", f"--cutoff={_T0830}", f"--workspace={self.workspace}",
            "--format=json", "--format=markdown",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("# 报告输入选择", out)
        code, out, err = self._cli(
            "select-report-inputs", f"--cutoff={_T0830}", f"--workspace={self.workspace}",
            "--format=json", "--format=" + _CANARY,
        )
        self.assertEqual((code, out), (1, ""))
        self.assertNotIn(_CANARY, err)
        self.assertEqual(json.loads(err)["reason"], "report_selection_invalid")

        # Direct Python API zero os.environ + zero draft dict mutation
        before_draft = deepcopy(draft)
        with patch.object(os, "environ", _StrictNoEnv()):
            d_api = selection.select_report_inputs_from_store(self.workspace, _T0830)
            g_api = validation.validate_report_draft_for_publication(draft, workspace=self.workspace)
        self.assertEqual(draft, before_draft)
        self.assertTrue(g_api["publication_allowed"])
        self.assertEqual(d_api["input_manifest_sha256"], draft["input_manifest_sha256"])

        # Help flags
        for cmd in ("select-report-inputs", "validate-report-citations"):
            for flag in ("-h", "--help"):
                code, out, err = self._cli(cmd, flag)
                self.assertEqual((code, err), (0, ""))
                self.assertIn(cmd, out)

        # Exhaustive invalid CLI combinations for select-report-inputs
        select_bad = [
            (),
            ("--cutoff", _T0830),
            ("--workspace", self.workspace),
            ("--cutoff", _T0830, "--workspace", self.workspace, "--format", "xml"),
            ("--cutoff", _T0830, "--workspace", self.workspace, "--include-synthetic=true"),
            ("--cutoff", _T0830, "--workspace", ""),
            ("--cutoff=", "--workspace", self.workspace),
            ("--workspace", "--help"),
            ("--help", "--unknown"),
            ("-x",),
            ("--replay", self.temp, "--cutoff", _T0830),
            ("--result", draft_file, "--cutoff", _T0830),
            ("--workspace", self.workspace, "--replay", self.temp, "--cutoff", _T0830),
            ("--workspace", self.workspace, "--support-review", draft_file, "--cutoff", _T0830),
        ]
        for args in select_bad:
            with self.subTest(cmd="select-report-inputs", args=args):
                code, out, err = self._cli("select-report-inputs", *args)
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(json.loads(err), {
                    "status": "failed",
                    "error_type": "ValueError",
                    "reason": "report_selection_invalid",
                })

        # Exhaustive invalid CLI combinations for validate-report-citations
        validate_bad = [
            (),
            ("--draft", draft_file),
            ("--workspace", self.workspace),
            ("--draft", draft_file, "--workspace", self.workspace, "--include-synthetic"),
            ("--draft", draft_file, "--workspace", self.workspace, "--format", "json"),
            ("--draft", draft_file, "--workspace", self.workspace, "--replay", self.temp),
            ("--draft", draft_file, "--workspace", self.workspace, "--result", draft_file),
            ("--draft", draft_file, "--workspace", self.workspace, "--support-review", draft_file),
            ("--draft", draft_file, "--replay", self.temp),
            ("--draft", "", "--workspace", self.workspace),
            ("--draft", "--help"),
            ("--help", "--bogus"),
            ("-z",),
        ]
        for args in validate_bad:
            with self.subTest(cmd="validate-report-citations", args=args):
                code, out, err = self._cli("validate-report-citations", *args)
                self.assertEqual((code, out), (1, ""))
                self.assertEqual(json.loads(err), {
                    "status": "failed",
                    "error_type": "ValueError",
                    "reason": "report_citation_validation_invalid",
                })


if __name__ == "__main__":
    unittest.main()
