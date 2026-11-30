"""Independent adversarial QA suite for Batch53 (QA-B53 / RPT-02)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_intel.cli import main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.report_render import (
    ALL_MANIFEST_REASON_CODES,
    DEGRADATION_CODES,
    DUAL_REPORT_ARTIFACT_REFS,
    DUAL_REPORT_RENDERER_VERSION,
    DUAL_REPORT_RULES_VERSION,
    DUAL_REPORT_SCHEMA_VERSION,
    DUAL_REPORT_TEMPLATE_VERSION,
    DUAL_REPORT_VERIFICATION_SCHEMA_VERSION,
    NON_DEGRADATION_AUDIT_CODES,
    validate_dual_report_manifest,
    validate_dual_report_verification,
)
from market_intel.ops.candidate_snapshot import INPUTS_FILE
from market_intel.report.render import publish_dual_report, verify_published_dual_report
from market_intel.report.selection import (
    select_report_inputs_from_extraction,
    select_report_inputs_from_store,
)
from market_intel.report.templates.html_template import render_dual_report_html
from market_intel.report.templates.markdown_template import render_dual_report_markdown
from market_intel.store import connect, insert_immutable
import test_extraction_runner as extraction_fixtures
from test_session_brief import _make_bundle


_CANARY = "QA_B53_SECRET_CANARY_DO_NOT_ECHO_7741"
_T0800 = "2026-11-06T00:00:00Z"
_T0810 = "2026-11-06T00:10:00Z"
_T0830 = "2026-11-06T00:30:00Z"
_T0830_PLUS_1US = "2026-11-06T00:30:00.000001Z"
_T0830_ZERO_US = "2026-11-06T00:30:00.000000Z"
_T0900 = "2026-11-06T01:00:00Z"
_T1000 = "2026-11-06T02:00:00Z"
_LATE_CUTOFF = "2026-11-30T00:00:00Z"
_FIVE_FILES = frozenset({"manifest.json", "draft.json", "citation-gate.json", "brief.html", "brief.md"})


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
    if not root.exists():
        return None
    state = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        st = item.lstat()
        reparse = bool(getattr(st, "st_file_attributes", 0) & 0x400)
        digest = (
            sha256(item.read_bytes()).hexdigest()
            if item.is_file() and not item.is_symlink() and not reparse
            else None
        )
        state[rel] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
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


def _valid_manifest(**overrides):
    base = {
        "schema_version": DUAL_REPORT_SCHEMA_VERSION,
        "rules_version": DUAL_REPORT_RULES_VERSION,
        "renderer_version": DUAL_REPORT_RENDERER_VERSION,
        "template_version": DUAL_REPORT_TEMPLATE_VERSION,
        "canonical_json_version": "python-json-sorted-utf8/0.1",
        "report_id": "rpt-20261106-pre-01",
        "run_id": "run-20261106-01",
        "report_type": "pre_market",
        "market_session_date": "2026-11-06",
        "display_timezone": "Asia/Shanghai",
        "information_cutoff": _T0830,
        "generated_at": _T1000,
        "market_data_as_of": _T0830,
        "source_mode": "extraction_overlay",
        "status": "published",
        "retrospective": False,
        "data_status": "real",
        "is_synthetic": False,
        "mixed_test_data": False,
        "citation_check": "passed",
        "content_support_check": "all_reviewed_supported",
        "input_manifest_sha256": "a" * 64,
        "section_counts": {
            "facts_count": 1,
            "interpretations_count": 0,
            "watch_items_count": 0,
        },
        "artifact_refs": list(DUAL_REPORT_ARTIFACT_REFS),
        "artifact_sha256": {
            "brief.html": "1" * 64,
            "brief.md": "2" * 64,
            "citation-gate.json": "3" * 64,
            "draft.json": "4" * 64,
        },
        "supersedes_report_id": None,
        "reason_codes": [],
    }
    base.update(overrides)
    return base


def _valid_verification(**overrides):
    base = {
        "schema_version": DUAL_REPORT_VERIFICATION_SCHEMA_VERSION,
        "status": "verified",
        "read_only": True,
        "network_called": False,
        "model_called": False,
        "report_id": "rpt-20261106-pre-01",
        "run_id": "run-20261106-01",
        "report_status": "published",
        "source_mode": "extraction_overlay",
        "information_cutoff": _T0830,
        "market_data_as_of": _T0830,
        "supersedes_report_id": None,
        "input_manifest_sha256": "a" * 64,
        "source_reverified": False,
        "artifact_sha256": {
            "brief.html": "1" * 64,
            "brief.md": "2" * 64,
            "citation-gate.json": "3" * 64,
            "draft.json": "4" * 64,
        },
    }
    base.update(overrides)
    return base


class Batch53RPT02QATests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory(prefix="qa b53 # 报告 ")))
        self.workspace = self.temp / "ws # 证据"
        self.archive = self.temp / "archive # 归档"
        with closing(connect(self.workspace / "market.db")):
            pass
        self.overlay_seq = 0
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("real network call forbidden"),
        ))
        self.addCleanup(network.assert_not_called)

    def _run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(os, "environ", _StrictNoEnv()), redirect_stdout(out), redirect_stderr(err):
            code = main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def _insert_bundle(
        self,
        suffix,
        *,
        at=_T0810,
        synthetic=False,
        metadata=False,
        title="正式公告标题",
        text="前文内容，正式公告标题，包含关键数字。",
        relation="supports",
        category="macro",
        receipt=_T0810,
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
        if "\n" in text and not metadata:
            bundle["event"]["fact_summary"] = "单行事实摘要"
        if metadata:
            bundle["event"]["extraction_quality"] = "metadata_only"
            bundle["evidence"].update(relation="reports", claim_key="title")
        else:
            if not synthetic:
                bundle["event"]["extraction_quality"] = "structurally_valid"
            bundle["evidence"].update(relation=relation)
        raw = bundle["raw"]
        content = self.workspace / raw["content_ref"]
        content.parent.mkdir(exist_ok=True)
        content.write_bytes(raw["normalized_text"].encode("utf-8"))
        with closing(connect(self.workspace / "market.db")) as db, db:
            for key, table, identity in (
                ("raw", "raw_items", "raw_item_id"),
                ("event", "event_versions", "event_version_id"),
                ("evidence", "evidence", "evidence_id"),
            ):
                insert_immutable(db, table, identity, bundle[key])
            if receipt is not None and not synthetic:
                db.execute(
                    "INSERT INTO availability_receipts (event_version_id, committed_at) VALUES (?, ?)",
                    (bundle["event"]["event_version_id"], receipt),
                )
        return bundle

    def _make_overlay(self, items):
        """Create a real extraction overlay fixture with configurable per-item statuses/relations/policies.

        Each item is a dict supporting keys:
          outcome: 'accepted' | 'abstained' | 'quarantined' (default 'accepted')
          relation: 'supports' | 'reports' | 'contradicts' (default 'supports')
          metadata: bool (default False)
          synthetic: bool (default False)
          title: str
          text: str
          available_at: str (default '2026-11-06T00:10:00Z')
        """
        self.overlay_seq += 1
        root = self.temp / f"overlay-{self.overlay_seq}"
        fixture = SimpleNamespace(
            root=root,
            source=root / "source",
            workspace=root / "workspace",
            replay=root / "replay",
            result_file=root / "result.json",
            review_file=root / "review.json",
        )
        runner = extraction_fixtures.ExtractionRunnerTests
        bundles = []
        replies = []
        for idx, spec in enumerate(items, start=1):
            outcome = spec.get("outcome", "accepted")
            metadata = spec.get("metadata", False)
            synthetic = spec.get("synthetic", False)
            relation = "reports" if metadata else spec.get("relation", "supports")
            title = spec.get("title", f"真实来源标题{idx}")
            text = title if metadata else spec.get("text", f"正文第{idx}条：{title}。")
            bundle = runner.bundle(
                fixture,
                f"item{idx}",
                text=text,
                metadata=metadata,
                synthetic=synthetic,
            )
            bundles.append(bundle)
            if outcome == "accepted":
                quote = title if metadata else text
                wire = extraction_fixtures._wire(
                    quote,
                    title=title,
                    fact_summary=title if metadata else f"摘要{idx}",
                    relation=relation,
                    claim_key="title" if metadata else "fact_summary",
                )
            elif outcome == "abstained":
                wire = extraction_fixtures._wire(abstain=True, abstain_reason="insufficient_evidence")
            else:
                wire = extraction_fixtures._wire("不存在于原文的伪造引文")
            replies.append(extraction_fixtures._response(wire))

        runner.make_replay(fixture, *bundles)
        reply_iter = iter(replies)
        fixture.result = runner.run_extract(
            fixture,
            run_id=f"extract-run-{self.overlay_seq}",
            mode="mock",
            max_items=max(len(items), 1),
            output_path=fixture.result_file,
            transport=lambda *_: next(reply_iter),
        )
        return fixture

    def _write_review(self, fixture, verdicts, *, reviewed_at="2026-11-29T12:00:00Z"):
        identity = ("index", "event_id", "event_version_id", "raw_item_id", "content_sha256")
        rows = []
        for item in fixture.result["results"]:
            idx = item["index"]
            if idx not in verdicts:
                continue
            proposal = item["proposal"]
            rows.append({
                **{key: item[key] for key in identity},
                "locator_start": proposal["locator"]["start"],
                "locator_end": proposal["locator"]["end"],
                "quote_sha256": sha256(proposal["quote"].encode("utf-8")).hexdigest(),
                "verdict": verdicts[idx],
                "review_note": "人工抽检核验结论",
            })
        payload = {
            "schema_version": "extraction-support-review-input/0.1",
            "review_id": f"review_{self.overlay_seq}_{len(rows)}",
            "reviewer_id": "qa_reviewer_53",
            "reviewed_at": reviewed_at,
            "run_id": fixture.result["run_id"],
            "result_sha256": sha256(fixture.result_file.read_bytes()).hexdigest(),
            "reviews": rows,
        }
        fixture.review_file.write_bytes(canonical_json(payload).encode("utf-8"))
        return fixture.review_file

    # ------------------------------------------------------------------
    # 1. Pure Contract Validators (contracts/report_render.py)
    # ------------------------------------------------------------------

    def test_01_frozen_constants_and_exact_field_counts(self):
        self.assertEqual(DUAL_REPORT_SCHEMA_VERSION, "dual-report-manifest/0.1")
        self.assertEqual(DUAL_REPORT_RULES_VERSION, "rpt02-dual-archive/0.1")
        self.assertEqual(DUAL_REPORT_RENDERER_VERSION, "rpt02-renderer/0.1")
        self.assertEqual(DUAL_REPORT_TEMPLATE_VERSION, "rpt02-dual-templates/0.1")
        self.assertEqual(DUAL_REPORT_VERIFICATION_SCHEMA_VERSION, "dual-report-verification/0.1")
        self.assertEqual(
            DUAL_REPORT_ARTIFACT_REFS,
            ["brief.html", "brief.md", "citation-gate.json", "draft.json"],
        )
        self.assertEqual(
            DEGRADATION_CODES,
            frozenset({
                "market_data_unavailable",
                "model_unavailable",
                "retrospective",
                "no_eligible_facts_before_cutoff",
                "source_metadata_only",
                "content_support_not_reviewed",
                "synthetic_fixture_present",
                "mixed_test_data",
                "extraction_not_accepted_items_present",
                "unsupported_or_contradicted_proposal_excluded",
            }),
        )
        self.assertEqual(
            NON_DEGRADATION_AUDIT_CODES,
            frozenset({
                "supplement_revision",
                "late_items_excluded_after_cutoff",
                "missing_receipt_items_excluded",
                "extraction_conflict_or_contradiction",
            }),
        )
        self.assertEqual(len(DEGRADATION_CODES), 10)
        self.assertEqual(len(NON_DEGRADATION_AUDIT_CODES), 4)
        self.assertEqual(len(ALL_MANIFEST_REASON_CODES), 14)
        self.assertFalse(DEGRADATION_CODES & NON_DEGRADATION_AUDIT_CODES)
        self.assertEqual(ALL_MANIFEST_REASON_CODES, DEGRADATION_CODES | NON_DEGRADATION_AUDIT_CODES)

        manifest = _valid_manifest()
        self.assertEqual(len(manifest), 27)
        self.assertEqual(len(manifest["section_counts"]), 3)
        self.assertEqual(len(manifest["artifact_refs"]), 4)
        self.assertEqual(len(manifest["artifact_sha256"]), 4)
        snapshot = deepcopy(manifest)
        validate_dual_report_manifest(manifest, expected_report_id=manifest["report_id"])
        self.assertEqual(manifest, snapshot)

        verification = _valid_verification()
        self.assertEqual(len(verification), 15)
        self.assertEqual(len(verification["artifact_sha256"]), 4)
        v_snapshot = deepcopy(verification)
        validate_dual_report_verification(verification)
        self.assertEqual(verification, v_snapshot)

        # Missing or extra key rejected on both schemas
        for key in list(manifest):
            trimmed = deepcopy(manifest)
            del trimmed[key]
            with self.subTest(missing_manifest_key=key), self.assertRaises(ContractError):
                validate_dual_report_manifest(trimmed)
        with self.assertRaises(ContractError):
            validate_dual_report_manifest({**manifest, "extra_field": 1})

        for key in list(verification):
            trimmed = deepcopy(verification)
            del trimmed[key]
            with self.subTest(missing_verification_key=key), self.assertRaises(ContractError):
                validate_dual_report_verification(trimmed)
        with self.assertRaises(ContractError):
            validate_dual_report_verification({**verification, "extra_field": 1})

    def test_02_strict_types_unicode_dates_hashes_and_no_canary_echo(self):
        manifest = _valid_manifest()
        verification = _valid_verification()

        # Valid boundary cases: leap day, 128-char ID, equal cutoff with .000000Z
        validate_dual_report_manifest(_valid_manifest(
            report_id="A" * 128,
            run_id="r" * 128,
            market_session_date="2024-02-29",
            market_data_as_of=_T0830_ZERO_US,
            display_timezone="UTC",
        ))
        validate_dual_report_manifest(_valid_manifest(display_timezone="America/New_York"))

        bad_manifests = [
            # Subclass rejections
            _DictSub(manifest),
            {**manifest, "section_counts": _DictSub(manifest["section_counts"])},
            {**manifest, "artifact_sha256": _DictSub(manifest["artifact_sha256"])},
            {**manifest, "artifact_refs": _ListSub(manifest["artifact_refs"])},
            {**manifest, "reason_codes": _ListSub(manifest["reason_codes"])},
            {_StrSub(k) if k == "report_id" else k: v for k, v in manifest.items()},
            {**manifest, "report_id": _StrSub("rpt-01")},
            {**manifest, "status": _StrSub("published")},
            {**manifest, "artifact_refs": [_StrSub("brief.html"), "brief.md", "citation-gate.json", "draft.json"]},
            {**manifest, "section_counts": {**manifest["section_counts"], "facts_count": _IntSub(1)}},
            # bool as int & int as bool
            {**manifest, "section_counts": {**manifest["section_counts"], "facts_count": True}},
            {**manifest, "section_counts": {**manifest["section_counts"], "interpretations_count": False}},
            {**manifest, "section_counts": {**manifest["section_counts"], "watch_items_count": -1}},
            {**manifest, "retrospective": 0},
            {**manifest, "retrospective": 1},
            {**manifest, "is_synthetic": 0},
            {**manifest, "mixed_test_data": 0},
            # Non-ASCII digits / chars / whitespace / surrogates / lengths
            {**manifest, "report_id": ""},
            {**manifest, "report_id": "A" * 129},
            {**manifest, "report_id": "rpt-01\n"},
            {**manifest, "report_id": f"{_CANARY}\ud800"},
            {**manifest, "run_id": f"run-{_CANARY}-中文"},
            {**manifest, "market_session_date": "2026-02-29"},
            {**manifest, "market_session_date": "2026-02-30"},
            {**manifest, "market_session_date": "٢٠٢٦-11-06"},
            {**manifest, "market_session_date": "2026-11-06\n"},
            {**manifest, "display_timezone": "UTC "},
            {**manifest, "display_timezone": " Asia/Shanghai"},
            {**manifest, "display_timezone": "Asia/Shanghai\n"},
            {**manifest, "display_timezone": "Asia/.."},
            {**manifest, "display_timezone": f"Invalid/{_CANARY}"},
            {**manifest, "information_cutoff": "٢٠٢٦-11-06T00:30:00Z"},
            {**manifest, "information_cutoff": "2026-11-06T00:30:00+00:00"},
            {**manifest, "generated_at": "2026-11-06T02:00:00Z\n"},
            {**manifest, "market_data_as_of": "٢٠٢٦-11-06T00:30:00Z"},
            # Uppercase / malformed SHA-256
            {**manifest, "input_manifest_sha256": "A" * 64},
            {**manifest, "input_manifest_sha256": "a" * 63},
            {**manifest, "artifact_sha256": {**manifest["artifact_sha256"], "brief.html": "A" * 64}},
            {**manifest, "artifact_sha256": {**manifest["artifact_sha256"], "brief.md": f"{_CANARY}"}},
            # Artifact refs ordering & extras
            {**manifest, "artifact_refs": ["brief.md", "brief.html", "citation-gate.json", "draft.json"]},
            {**manifest, "artifact_refs": ["brief.html", "brief.md", "citation-gate.json"]},
            {**manifest, "artifact_refs": [*DUAL_REPORT_ARTIFACT_REFS, "manifest.json"]},
            # Reason codes unsorted / duplicate / unknown / str-subclass
            {**manifest, "reason_codes": ["supplement_revision", "late_items_excluded_after_cutoff"],
             "supersedes_report_id": "old-01"},
            {**manifest, "reason_codes": ["late_items_excluded_after_cutoff", "late_items_excluded_after_cutoff"]},
            {**manifest, "reason_codes": ["strict_cutoff_enforced"]},
            {**manifest, "reason_codes": [_CANARY]},
            {**manifest, "reason_codes": [_StrSub("late_items_excluded_after_cutoff")]},
        ]
        for idx, candidate in enumerate(bad_manifests):
            before = deepcopy(candidate)
            with self.subTest(bad_manifest_index=idx):
                with self.assertRaises(ContractError) as ctx:
                    validate_dual_report_manifest(candidate)
                self.assertNotIn(_CANARY, str(ctx.exception))
                self.assertEqual(candidate, before)

        bad_verifications = [
            _DictSub(verification),
            {**verification, "read_only": 1},
            {**verification, "read_only": False},
            {**verification, "network_called": 0},
            {**verification, "network_called": True},
            {**verification, "model_called": 0},
            {**verification, "model_called": True},
            {**verification, "source_reverified": 0},
            {**verification, "source_reverified": 1},
            {**verification, "supersedes_report_id": verification["report_id"]},
            {**verification, "market_data_as_of": _T0830_PLUS_1US},
            {**verification, "input_manifest_sha256": "A" * 64},
            {**verification, "artifact_sha256": _DictSub(verification["artifact_sha256"])},
            {**verification, "report_id": f"{_CANARY}\ud800"},
        ]
        for idx, candidate in enumerate(bad_verifications):
            before = deepcopy(candidate)
            with self.subTest(bad_verification_index=idx):
                with self.assertRaises(ContractError) as ctx:
                    validate_dual_report_verification(candidate)
                self.assertNotIn(_CANARY, str(ctx.exception))
                self.assertEqual(candidate, before)

    def test_03_all_ten_bidirectional_cross_field_invariants(self):
        # Invariant 1: expected_report_id mismatch & self-reference
        m = _valid_manifest()
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(m, expected_report_id="other-id")
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(m, expected_report_id=_StrSub(m["report_id"]))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                supersedes_report_id=m["report_id"], reason_codes=["supplement_revision"],
            ))

        # Invariant 2: market_data_as_of > information_cutoff by 1 microsecond
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(market_data_as_of=_T0830_PLUS_1US))

        # Invariant 3: market_data_as_of is None <=> "market_data_unavailable"
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(market_data_as_of=None, status="published", reason_codes=[]))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                market_data_as_of=_T0830, status="degraded", reason_codes=["market_data_unavailable"],
            ))

        # Invariant 4: store <=> model_unavailable + store forbids non-not_performed & extraction-only codes
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                source_mode="store", content_support_check="not_performed",
                status="degraded", reason_codes=["content_support_not_reviewed"],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                source_mode="extraction_overlay", status="degraded", reason_codes=["model_unavailable"],
            ))
        for bad_support in ("partial_reviewed", "all_reviewed_supported", "reviewed_with_rejections"):
            codes = ["model_unavailable"]
            if bad_support == "partial_reviewed":
                codes.insert(0, "content_support_not_reviewed")
            elif bad_support == "reviewed_with_rejections":
                codes.append("unsupported_or_contradicted_proposal_excluded")
            with self.subTest(store_bad_support=bad_support), self.assertRaises(ContractError):
                validate_dual_report_manifest(_valid_manifest(
                    source_mode="store", content_support_check=bad_support,
                    status="degraded", reason_codes=sorted(codes),
                ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                source_mode="store", content_support_check="not_performed", status="degraded",
                reason_codes=["content_support_not_reviewed", "extraction_not_accepted_items_present", "model_unavailable"],
            ))

        # Invariant 5: retrospective <=> "retrospective"
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(retrospective=True, status="published", reason_codes=[]))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                retrospective=False, status="degraded", reason_codes=["retrospective"],
            ))

        # Invariant 6: supersedes_report_id is not None <=> "supplement_revision"
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(supersedes_report_id="old-01", reason_codes=[]))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                supersedes_report_id=None, reason_codes=["supplement_revision"],
            ))

        # Invariant 7: data_status / is_synthetic / mixed_test_data / facts_count
        # empty <=> facts_count == 0
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(data_status="empty"))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="real", content_support_check="not_performed",
                section_counts={"facts_count": 0, "interpretations_count": 0, "watch_items_count": 1},
                status="degraded", reason_codes=["no_eligible_facts_before_cutoff"],
            ))
        # mixed => facts_count >= 2
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="mixed", mixed_test_data=True,
                section_counts={"facts_count": 1, "interpretations_count": 0, "watch_items_count": 1},
                status="degraded", reason_codes=["mixed_test_data"],
            ))
        validate_dual_report_manifest(_valid_manifest(
            data_status="mixed", mixed_test_data=True,
            section_counts={"facts_count": 2, "interpretations_count": 0, "watch_items_count": 1},
            status="degraded", reason_codes=["mixed_test_data"],
        ))
        # facts_count == 0 <=> no_eligible_facts_before_cutoff
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="empty", content_support_check="not_performed",
                section_counts={"facts_count": 0, "interpretations_count": 0, "watch_items_count": 0},
                status="published", reason_codes=[],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                status="degraded", reason_codes=["no_eligible_facts_before_cutoff"],
            ))
        # is_synthetic <=> synthetic_fixture_present
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="synthetic", is_synthetic=True, status="published", reason_codes=[],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="real", is_synthetic=False, status="degraded",
                reason_codes=["synthetic_fixture_present"],
            ))
        # mixed_test_data <=> mixed_test_data reason
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="mixed", mixed_test_data=True,
                section_counts={"facts_count": 2, "interpretations_count": 0, "watch_items_count": 0},
                status="published", reason_codes=[],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                data_status="real", mixed_test_data=False,
                section_counts={"facts_count": 2, "interpretations_count": 0, "watch_items_count": 1},
                status="degraded", reason_codes=["mixed_test_data"],
            ))

        # Invariant 8: facts_count == 0 prohibitions
        empty_base = _valid_manifest(
            data_status="empty",
            content_support_check="not_performed",
            section_counts={"facts_count": 0, "interpretations_count": 0, "watch_items_count": 1},
            status="degraded",
            reason_codes=["no_eligible_facts_before_cutoff"],
        )
        validate_dual_report_manifest(empty_base)
        # Allowed when all overlay proposals were rejected by review:
        validate_dual_report_manifest({
            **empty_base,
            "content_support_check": "reviewed_with_rejections",
            "reason_codes": ["no_eligible_facts_before_cutoff", "unsupported_or_contradicted_proposal_excluded"],
        })
        for bad_empty in (
            {**empty_base, "section_counts": {"facts_count": 0, "interpretations_count": 1, "watch_items_count": 1}},
            {**empty_base, "reason_codes": ["no_eligible_facts_before_cutoff", "source_metadata_only"]},
            {**empty_base, "reason_codes": ["content_support_not_reviewed", "no_eligible_facts_before_cutoff"]},
            {**empty_base, "reason_codes": ["extraction_conflict_or_contradiction", "no_eligible_facts_before_cutoff"]},
            {**empty_base, "content_support_check": "partial_reviewed"},
            {**empty_base, "content_support_check": "all_reviewed_supported"},
        ):
            with self.subTest(bad_empty=bad_empty["reason_codes"], sc=bad_empty["content_support_check"]):
                with self.assertRaises(ContractError):
                    validate_dual_report_manifest(bad_empty)

        # Invariant 9: all 4 content_support_check values vs reason_codes & facts_count
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                content_support_check="all_reviewed_supported",
                status="degraded", reason_codes=["content_support_not_reviewed"],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                content_support_check="all_reviewed_supported",
                status="degraded", reason_codes=["unsupported_or_contradicted_proposal_excluded"],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                content_support_check="not_performed", status="published", reason_codes=[],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                content_support_check="partial_reviewed", status="published", reason_codes=[],
            ))
        with self.assertRaises(ContractError):
            validate_dual_report_manifest(_valid_manifest(
                content_support_check="reviewed_with_rejections", status="published", reason_codes=[],
            ))
        # reviewed_with_rejections + partial unreviewed remaining fact is valid!
        validate_dual_report_manifest(_valid_manifest(
            content_support_check="reviewed_with_rejections",
            status="degraded",
            reason_codes=["content_support_not_reviewed", "unsupported_or_contradicted_proposal_excluded"],
        ))

        # Invariant 10: status == "published" <=> zero DEGRADATION_CODES
        # Every single non-degradation audit code individually preserves "published":
        for code in sorted(NON_DEGRADATION_AUDIT_CODES):
            kwargs = {"reason_codes": [code], "status": "published"}
            if code == "supplement_revision":
                kwargs["supersedes_report_id"] = "prev-01"
            validate_dual_report_manifest(_valid_manifest(**kwargs))
            with self.subTest(audit_code_must_not_be_degraded=code), self.assertRaises(ContractError):
                validate_dual_report_manifest(_valid_manifest(**{**kwargs, "status": "degraded"}))

        # Every single degradation code individually forces "degraded" and rejects "published":
        degradation_samples = {
            "market_data_unavailable": {"market_data_as_of": None, "reason_codes": ["market_data_unavailable"]},
            "model_unavailable": {
                "source_mode": "store", "content_support_check": "not_performed",
                "reason_codes": ["content_support_not_reviewed", "model_unavailable"],
            },
            "retrospective": {"retrospective": True, "reason_codes": ["retrospective"]},
            "no_eligible_facts_before_cutoff": {
                "data_status": "empty", "content_support_check": "not_performed",
                "section_counts": {"facts_count": 0, "interpretations_count": 0, "watch_items_count": 1},
                "reason_codes": ["no_eligible_facts_before_cutoff"],
            },
            "source_metadata_only": {"reason_codes": ["source_metadata_only"]},
            "content_support_not_reviewed": {
                "content_support_check": "partial_reviewed", "reason_codes": ["content_support_not_reviewed"],
            },
            "synthetic_fixture_present": {
                "data_status": "synthetic", "is_synthetic": True, "reason_codes": ["synthetic_fixture_present"],
            },
            "mixed_test_data": {
                "data_status": "mixed", "mixed_test_data": True,
                "section_counts": {"facts_count": 2, "interpretations_count": 0, "watch_items_count": 1},
                "reason_codes": ["mixed_test_data"],
            },
            "extraction_not_accepted_items_present": {"reason_codes": ["extraction_not_accepted_items_present"]},
            "unsupported_or_contradicted_proposal_excluded": {
                "content_support_check": "reviewed_with_rejections",
                "reason_codes": ["unsupported_or_contradicted_proposal_excluded"],
            },
        }
        self.assertEqual(set(degradation_samples), DEGRADATION_CODES)
        for code, overrides in degradation_samples.items():
            with self.subTest(degradation_code=code):
                validate_dual_report_manifest(_valid_manifest(status="degraded", **overrides))
                with self.assertRaises(ContractError):
                    validate_dual_report_manifest(_valid_manifest(status="published", **overrides))

    # ------------------------------------------------------------------
    # 2. Dual Templates: Purity, Disclosure, Sanitization, No Leakage
    # ------------------------------------------------------------------

    def test_04_templates_pure_deterministic_validate_inputs_and_disclose_all_fields(self):
        self._insert_bundle("real1", category="policy", title="央行公告", text="第一行引文。\r\n第二行引文。")
        manifest = publish_dual_report(
            self.archive,
            report_id="tpl-01",
            run_id="run-tpl-01",
            report_type="post_market",
            market_session_date="2026-11-06",
            cutoff=_T0830,
            display_timezone="America/New_York",
            market_data_as_of=_T0810,
            generated_at=_T1000,
            workspace=self.workspace,
        )
        draft = json.loads((self.archive / "tpl-01" / "draft.json").read_bytes())

        manifest_copy = deepcopy(manifest)
        draft_copy = deepcopy(draft)
        with patch.object(os, "environ", _StrictNoEnv()):
            html1 = render_dual_report_html(manifest, draft)
            html2 = render_dual_report_html(manifest, draft)
            md1 = render_dual_report_markdown(manifest, draft)
            md2 = render_dual_report_markdown(manifest, draft)
        self.assertEqual(html1, html2)
        self.assertEqual(md1, md2)
        self.assertEqual(manifest, manifest_copy)
        self.assertEqual(draft, draft_copy)

        # Verify full metadata disclosure in BOTH HTML & Markdown
        for name, rendered in (("html", html1), ("md", md1)):
            with self.subTest(template=name):
                for expected in (
                    "tpl-01", "run-tpl-01", "post_market", "2026-11-06",
                    "America/New_York", _T0830, "2026-11-05T19:30:00-05:00",
                    _T0810, "degraded", "model_unavailable", "store", "passed", "not_performed",
                    "事实", "解释", "观察与风险事项", "无解释",
                ):
                    self.assertIn(expected, rendered)
                # Empty categories omitted ("无主题不强填")
                self.assertIn("policy", rendered)
                for absent_cat in ("macro", "geopolitics", "company", "fund_flow", "sentiment", "calendar"):
                    self.assertNotIn(absent_cat, rendered)
                # supersedes_report_id omitted when None
                self.assertNotIn("supersedes_report_id", rendered)

        # Multi-line quote formatting: <br> in HTML, single-line safe blockquote in MD
        self.assertIn("第一行引文。<br>\n第二行引文。", html1)
        self.assertNotIn("\r", html1)
        self.assertNotIn("\r", md1)
        self.assertIn("> 第一行引文。  第二行引文。", md1)

        # Tampered draft & tampered manifest rejected by BOTH templates
        bad_draft = deepcopy(draft)
        bad_draft["facts"][0]["quote"] = "篡改引文"
        bad_manifest = deepcopy(manifest)
        bad_manifest["status"] = "published"
        for fn in (render_dual_report_html, render_dual_report_markdown):
            with self.assertRaises(ContractError):
                fn(manifest, bad_draft)
            with self.assertRaises(ContractError):
                fn(bad_manifest, draft)

    def test_05_adversarial_html_markdown_injection_and_path_secret_redaction(self):
        win_path = "C:\\Users\\alice\\private\\keys.txt"
        win_slash = "C:/Users/bob/report.csv"
        unc_path = "\\\\fileserver\\secret\\dump.bin"
        fwd_unc = "//fileserver/secret/other.bin"
        posix_path = "/etc/shadow"
        sk_key = "sk-adversarial1234567890"
        bearer = "Bearer eyJhbGciOiJIUzI1NiJ9.payload"
        url_cred = "https://admin:TopSecret99@internal.example.com/feed"
        attack_text = (
            "<script>alert(1)</script> <img src=x onerror=\"alert(2)\"> "
            "[click](javascript:alert(3)) | col1 | col2 |\n"
            "# injected heading\n"
            "**bold** _italic_ ~~strike~~ `code` "
            f"{win_path} {win_slash} {unc_path} {fwd_unc} {posix_path} "
            f"{sk_key} DEEPSEEK_API_KEY=sk-short {bearer} {url_cred}\u2028lineA\u2029lineB"
        )
        self._insert_bundle(
            "inj1",
            title="<img src=x onerror=alert(9)>标题|表头#井号",
            text=attack_text,
        )
        draft = select_report_inputs_from_store(self.workspace, _T0830)
        draft["interpretations"] = [{
            "interpretation_id": "interp-1",
            "basis_type": "analyst_note",
            "fact_ids": [draft["facts"][0]["fact_id"]],
            "statement": "<svg onload=alert(1)>[jump](javascript:alert(1)) " + win_path,
            "uncertainty_note": "<script>x</script> | 风险 " + sk_key,
        }]
        draft["section_counts"]["interpretations_count"] = 1

        manifest = publish_dual_report(
            self.archive,
            report_id="inj-01",
            run_id="run-inj-01",
            report_type="pre_market",
            market_session_date="2026-11-06",
            cutoff=_T0830,
            generated_at=_T1000,
            workspace=self.workspace,
            draft_or_path=draft,
        )
        html_out = (self.archive / "inj-01" / "brief.html").read_text(encoding="utf-8")
        md_out = (self.archive / "inj-01" / "brief.md").read_text(encoding="utf-8")

        for name, content in (("brief.html", html_out), ("brief.md", md_out)):
            with self.subTest(artifact=name):
                for forbidden in (
                    "<script", "<img", "<svg",
                    win_path, win_slash, unc_path, fwd_unc, posix_path,
                    sk_key, "sk-short", "eyJhbGciOiJIUzI1NiJ9", "TopSecret99",
                    "\u2028", "\u2029", str(self.temp), str(self.workspace), str(self.archive),
                ):
                    self.assertNotIn(forbidden, content)
                self.assertIn("本地路径已隐藏", content)
                self.assertIn("凭证已隐藏", content)

        # Parse brief.html structurally to verify zero injected tags or event-handler attributes
        seen_tags, seen_attrs = set(), set()

        class _AuditParser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                seen_tags.add(tag.lower())
                for k, _ in attrs:
                    seen_attrs.add(k.lower())

        _AuditParser().feed(html_out)
        self.assertFalse(seen_tags & {"script", "img", "svg", "iframe", "a"})
        self.assertFalse(any(attr.startswith("on") for attr in seen_attrs))

        # Markdown-specific: no unescaped link/heading/table/code injection
        self.assertNotIn("[click](javascript:", md_out)
        self.assertNotIn("[jump](javascript:", md_out)
        self.assertNotIn("\n# injected heading", md_out)
        self.assertIn("\\# injected heading", md_out)
        self.assertIn("\\| col1 \\| col2 \\|", md_out)
        # Manifest & gate also leak zero host paths
        for meta_name in ("manifest.json", "citation-gate.json"):
            meta_text = (self.archive / "inj-01" / meta_name).read_text(encoding="utf-8")
            self.assertNotIn(str(self.temp), meta_text)
            self.assertNotIn(str(self.workspace), meta_text)
            self.assertNotIn(str(self.archive), meta_text)

    # ------------------------------------------------------------------
    # 3. Publisher, Citation Gate, Published vs Degraded, Atomic Archive
    # ------------------------------------------------------------------

    def test_06_citation_gate_blocks_zero_dirs_and_pretty_draft_alignment(self):
        bundle = self._insert_bundle("real1")
        draft = select_report_inputs_from_store(self.workspace, _T0830)

        # (a) Tampered quote -> blocked (exit 2), ZERO archive_root / staging / manifest created
        tampered_quote = deepcopy(draft)
        tampered_quote["facts"][0]["quote"] = "伪造的引文。"
        bad_file = self.temp / "bad-quote.json"
        bad_file.write_bytes(json.dumps(tampered_quote, ensure_ascii=False, indent=2).encode("utf-8"))

        before_root = _snapshot_tree(self.temp)
        with patch.object(Path, "mkdir", side_effect=AssertionError("mkdir forbidden before gate")):
            code, out, err = self._run_cli(
                "publish-dual-report", "--archive", self.archive, "--report-id", "blk-1",
                "--run-id", "run-1", "--report-type", "pre_market", "--session-date", "2026-11-06",
                "--cutoff", _T0830, "--workspace", self.workspace, "--draft", bad_file,
            )
        self.assertEqual((code, err), (2, ""))
        blocked = json.loads(out)
        self.assertEqual(blocked["schema_version"], "dual-report-publish-blocked/0.1")
        self.assertEqual(blocked["status"], "blocked_by_citation_gate")
        self.assertIs(blocked["published"], False)
        self.assertEqual(blocked["report_id"], "blk-1")
        self.assertIs(blocked["gate"]["publication_allowed"], False)
        self.assertFalse(self.archive.exists())
        self.assertEqual(_snapshot_tree(self.temp), before_root)

        # (b) Dangling citation (missing raw file) -> blocked, zero dirs
        raw_file = self.workspace / bundle["raw"]["content_ref"]
        raw_backup = raw_file.read_bytes()
        raw_file.unlink()
        try:
            res = publish_dual_report(
                self.archive, report_id="blk-2", run_id="run-1", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
                draft_or_path=draft,
            )
            self.assertEqual(res["schema_version"], "dual-report-publish-blocked/0.1")
            self.assertIn("dangling_citation", res["gate"]["reason_codes"])
            self.assertFalse(self.archive.exists())
        finally:
            raw_file.write_bytes(raw_backup)

        # (c) Ungrounded interpretation -> blocked, zero dirs
        ungrounded = deepcopy(draft)
        ungrounded["interpretations"] = [{
            "interpretation_id": "bad-interp", "basis_type": "analyst_note",
            "fact_ids": ["nonexistent-fact-id"], "statement": "无根据解释", "uncertainty_note": "高风险",
        }]
        ungrounded["section_counts"]["interpretations_count"] = 1
        res = publish_dual_report(
            self.archive, report_id="blk-3", run_id="run-1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
            draft_or_path=ungrounded,
        )
        self.assertIs(res["published"], False)
        self.assertIn("ungrounded_interpretation", res["gate"]["reason_codes"])
        self.assertFalse(self.archive.exists())

        # (d) Mismatched cutoff in --draft -> exit 1 (not 2!), zero dirs
        wrong_cutoff = self.temp / "wrong-cutoff.json"
        wrong_cutoff.write_bytes(canonical_json(draft).encode("utf-8"))
        code, out, err = self._run_cli(
            "publish-dual-report", "--archive", self.archive, "--report-id", "blk-4",
            "--run-id", "run-1", "--report-type", "pre_market", "--session-date", "2026-11-06",
            "--cutoff", _T0900, "--workspace", self.workspace, "--draft", wrong_cutoff,
        )
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "dual_report_publish_invalid")
        self.assertFalse(self.archive.exists())

        # (e) Oversized / non-UTF8 / malformed JSON --draft -> exit 1, zero dirs
        for fname, payload in (
            ("nonutf8.json", b"\xff\xfe\xfd"),
            ("badjson.json", b"{not valid json"),
            ("huge.json", b" " * (8 * 1024 * 1024 + 2)),
        ):
            p = self.temp / fname
            p.write_bytes(payload)
            with self.subTest(bad_draft_file=fname):
                with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                    publish_dual_report(
                        self.archive, report_id="blk-bad", run_id="run-1", report_type="pre_market",
                        market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
                        draft_or_path=p,
                    )
                self.assertFalse(self.archive.exists())

        # (f) Pretty-printed valid --draft aligns canonical draft.json SHA-256 with gate["draft_sha256"]
        pretty_file = self.temp / "pretty-draft.json"
        pretty_bytes = json.dumps(draft, ensure_ascii=False, indent=4).encode("utf-8") + b"\r\n"
        pretty_file.write_bytes(pretty_bytes)
        manifest = publish_dual_report(
            self.archive, report_id="pretty-01", run_id="run-1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
            workspace=self.workspace, draft_or_path=pretty_file,
        )
        gate = json.loads((self.archive / "pretty-01" / "citation-gate.json").read_bytes())
        stored_draft = (self.archive / "pretty-01" / "draft.json").read_bytes()
        self.assertEqual(gate["draft_sha256"], manifest["artifact_sha256"]["draft.json"])
        self.assertEqual(gate["draft_sha256"], sha256(stored_draft).hexdigest())
        self.assertNotEqual(gate["draft_sha256"], sha256(pretty_bytes).hexdigest())
        receipt = verify_published_dual_report(self.archive, "pretty-01", workspace=self.workspace)
        self.assertEqual(receipt["status"], "verified")
        self.assertTrue(receipt["source_reverified"])

    def test_07_published_and_degraded_status_matrix_end_to_end(self):
        # 1) Full formal "published" via extraction_overlay
        ov_clean = self._make_overlay([{"outcome": "accepted", "relation": "supports"}])
        self._write_review(ov_clean, {1: "supported"})
        pub = publish_dual_report(
            self.archive, report_id="pub-01", run_id="run-pub", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            generated_at=_LATE_CUTOFF,
            replay_dir=ov_clean.replay, result_path=ov_clean.result_file,
            support_review_path=ov_clean.review_file,
        )
        self.assertEqual((pub["status"], pub["reason_codes"]), ("published", []))
        self.assertEqual(pub["content_support_check"], "all_reviewed_supported")
        # Supplement on top of formal published still stays "published" (supplement_revision is non-degradation!)
        sup_pub = publish_dual_report(
            self.archive, report_id="pub-02", run_id="run-pub-2", report_type="post_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            supersedes_report_id="pub-01", generated_at=_LATE_CUTOFF,
            replay_dir=ov_clean.replay, result_path=ov_clean.result_file,
            support_review_path=ov_clean.review_file,
        )
        self.assertEqual((sup_pub["status"], sup_pub["reason_codes"]), ("published", ["supplement_revision"]))
        self.assertEqual(
            verify_published_dual_report(
                self.archive, "pub-02",
                replay_dir=ov_clean.replay, result_path=ov_clean.result_file,
                support_review_path=ov_clean.review_file,
            )["report_status"],
            "published",
        )

        # 2) Formal "published" with non-degradation audit code extraction_conflict_or_contradiction
        ov_conflict = self._make_overlay([{"outcome": "accepted", "relation": "contradicts"}])
        self._write_review(ov_conflict, {1: "supported"})
        pub_conflict = publish_dual_report(
            self.archive, report_id="pub-conflict", run_id="run-c", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            generated_at=_LATE_CUTOFF,
            replay_dir=ov_conflict.replay, result_path=ov_conflict.result_file,
            support_review_path=ov_conflict.review_file,
        )
        self.assertEqual(
            (pub_conflict["status"], pub_conflict["reason_codes"]),
            ("published", ["extraction_conflict_or_contradiction"]),
        )

        # 3) Degraded due to extraction_not_accepted_items_present (even with market_data & 100% review of accepted)
        ov_quar = self._make_overlay([
            {"outcome": "accepted"},
            {"outcome": "quarantined"},
        ])
        self._write_review(ov_quar, {1: "supported"})
        deg_quar = publish_dual_report(
            self.archive, report_id="deg-quar", run_id="run-q", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            generated_at=_LATE_CUTOFF,
            replay_dir=ov_quar.replay, result_path=ov_quar.result_file,
            support_review_path=ov_quar.review_file,
        )
        self.assertEqual(
            (deg_quar["status"], deg_quar["reason_codes"]),
            ("degraded", ["extraction_not_accepted_items_present"]),
        )

        # 4) Degraded when ALL overlay proposals are rejected (facts_count == 0 & reviewed_with_rejections)
        self._write_review(ov_clean, {1: "contradicted_or_hallucinated"})
        deg_all_rej = publish_dual_report(
            self.archive, report_id="deg-all-rej", run_id="run-rej", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            generated_at=_LATE_CUTOFF,
            replay_dir=ov_clean.replay, result_path=ov_clean.result_file,
            support_review_path=ov_clean.review_file,
        )
        self.assertEqual(deg_all_rej["status"], "degraded")
        self.assertEqual(deg_all_rej["section_counts"]["facts_count"], 0)
        self.assertEqual(deg_all_rej["content_support_check"], "reviewed_with_rejections")
        self.assertEqual(
            deg_all_rej["reason_codes"],
            ["no_eligible_facts_before_cutoff", "unsupported_or_contradicted_proposal_excluded"],
        )
        self.assertEqual(
            verify_published_dual_report(
                self.archive, "deg-all-rej",
                replay_dir=ov_clean.replay, result_path=ov_clean.result_file,
                support_review_path=ov_clean.review_file,
            )["status"],
            "verified",
        )

        # 5) Store mixed_test_data (1 real + 1 synthetic with include_synthetic=True)
        self._insert_bundle("real-mix", synthetic=False)
        self._insert_bundle("syn-mix", synthetic=True)
        deg_mix = publish_dual_report(
            self.archive, report_id="deg-mix", run_id="run-m", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, include_synthetic=True,
            generated_at=_T1000, workspace=self.workspace,
        )
        self.assertEqual(deg_mix["status"], "degraded")
        self.assertEqual(deg_mix["data_status"], "mixed")
        self.assertFalse(deg_mix["is_synthetic"])
        self.assertTrue(deg_mix["mixed_test_data"])
        self.assertEqual(deg_mix["section_counts"]["facts_count"], 2)
        self.assertIn("mixed_test_data", deg_mix["reason_codes"])
        self.assertNotIn("synthetic_fixture_present", deg_mix["reason_codes"])

    def test_08_overwrite_crash_race_and_supplement_chain_protection(self):
        self._insert_bundle("real1")
        publish_dual_report(
            self.archive, report_id="v1", run_id="run-1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
            workspace=self.workspace,
        )
        v1_dir = self.archive / "v1"
        v1_before = _snapshot_tree(v1_dir)

        # Duplicate report_id rejected (exact case and uppercase on Windows)
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            publish_dual_report(
                self.archive, report_id="v1", run_id="run-2", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                workspace=self.workspace,
            )
        if os.name == "nt":
            with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
                publish_dual_report(
                    self.archive, report_id="V1", run_id="run-2", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                    workspace=self.workspace,
                )
        self.assertEqual(_snapshot_tree(v1_dir), v1_before)

        # Pre-existing regular file at archive / report_id rejected
        (self.archive / "file-collision").write_bytes(b"occupied")
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            publish_dual_report(
                self.archive, report_id="file-collision", run_id="run-2", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                workspace=self.workspace,
            )

        # Pre-existing real junction AND dangling junction at archive / report_id rejected
        jtarget = self.temp / "j-target"
        jtarget.mkdir()
        jpath = self.archive / "j-collision"
        cleanup_j = _make_junction(jpath, jtarget)
        self.addCleanup(cleanup_j)
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            publish_dual_report(
                self.archive, report_id="j-collision", run_id="run-2", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                workspace=self.workspace,
            )
        jtarget.rmdir()
        with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
            publish_dual_report(
                self.archive, report_id="j-collision", run_id="run-2", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                workspace=self.workspace,
            )
        cleanup_j()
        (self.archive / "file-collision").unlink()

        # Fault injection during fsync and during os.rename (including concurrent race)
        def race_rename(src, dst):
            Path(dst).mkdir()
            raise OSError("concurrent winner")

        with patch.object(os, "fsync", side_effect=[None, None, OSError("disk full")]):
            with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                publish_dual_report(
                    self.archive, report_id="fault-fsync", run_id="run-f", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                    workspace=self.workspace,
                )
        with patch.object(os, "rename", side_effect=race_rename):
            with self.assertRaisesRegex(ValueError, "^dual_report_already_exists$"):
                publish_dual_report(
                    self.archive, report_id="race-win", run_id="run-r", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
                    workspace=self.workspace,
                )
        (self.archive / "race-win").rmdir()
        self.assertEqual({p.name for p in self.archive.iterdir()}, {"v1"})
        self.assertEqual(_snapshot_tree(v1_dir), v1_before)

        # Multi-hop supplement chain v1 -> v2 -> v3 preserves v1 & v2 bytes and mtime_ns
        publish_dual_report(
            self.archive, report_id="v2", run_id="run-2", report_type="post_market",
            market_session_date="2026-11-06", cutoff=_T0830, supersedes_report_id="v1",
            generated_at=_T1000, workspace=self.workspace,
        )
        v2_before = _snapshot_tree(self.archive / "v2")
        publish_dual_report(
            self.archive, report_id="v3", run_id="run-3", report_type="post_market",
            market_session_date="2026-11-06", cutoff=_T0830, supersedes_report_id="v2",
            generated_at=_T1000, workspace=self.workspace,
        )
        self.assertEqual(_snapshot_tree(v1_dir), v1_before)
        self.assertEqual(_snapshot_tree(self.archive / "v2"), v2_before)
        self.assertEqual(verify_published_dual_report(self.archive, "v3")["supersedes_report_id"], "v2")

        # Self-reference, missing predecessor, and 1-byte tampered predecessor brief.html all rejected
        for bad_pred in ("v4", "does-not-exist"):
            with self.subTest(bad_pred=bad_pred):
                with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                    publish_dual_report(
                        self.archive, report_id="v4", run_id="run-4", report_type="pre_market",
                        market_session_date="2026-11-06", cutoff=_T0830, supersedes_report_id=bad_pred,
                        generated_at=_T1000, workspace=self.workspace,
                    )
        v1_html = v1_dir / "brief.html"
        good_html = v1_html.read_bytes()
        v1_html.write_bytes(good_html[:-1] + (b"X" if good_html[-1:] != b"X" else b"Y"))
        try:
            with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                publish_dual_report(
                    self.archive, report_id="v4", run_id="run-4", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, supersedes_report_id="v1",
                    generated_at=_T1000, workspace=self.workspace,
                )
            self.assertFalse((self.archive / "v4").exists())
        finally:
            v1_html.write_bytes(good_html)

    # ------------------------------------------------------------------
    # 4. Verifier Tamper Detection, Re-Render Parity & Source Reverify
    # ------------------------------------------------------------------

    def test_09_verifier_detects_every_tamper_rehash_cycle_and_source_drift(self):
        ov = self._make_overlay([{"outcome": "accepted"}])
        self._write_review(ov, {1: "supported"})
        publish_dual_report(
            self.archive, report_id="v1", run_id="run-1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            generated_at=_LATE_CUTOFF,
            replay_dir=ov.replay, result_path=ov.result_file, support_review_path=ov.review_file,
        )
        publish_dual_report(
            self.archive, report_id="v2", run_id="run-2", report_type="post_market",
            market_session_date="2026-11-06", cutoff=_LATE_CUTOFF, market_data_as_of=_LATE_CUTOFF,
            supersedes_report_id="v1", generated_at=_LATE_CUTOFF,
            replay_dir=ov.replay, result_path=ov.result_file, support_review_path=ov.review_file,
        )

        # Read-only guarantee & zero os.environ
        arch_before = _snapshot_tree(self.archive)
        ov_before = _snapshot_tree(ov.root)
        with patch.object(os, "environ", _StrictNoEnv()):
            r1 = verify_published_dual_report(self.archive, "v2")
            r2 = verify_published_dual_report(
                self.archive, "v2",
                replay_dir=ov.replay, result_path=ov.result_file, support_review_path=ov.review_file,
            )
        self.assertFalse(r1["source_reverified"])
        self.assertTrue(r2["source_reverified"])
        self.assertEqual(_snapshot_tree(self.archive), arch_before)
        self.assertEqual(_snapshot_tree(ov.root), ov_before)

        target = self.archive / "v2"
        # Missing any of the 5 files
        for name in sorted(_FIVE_FILES):
            p = target / name
            saved = p.read_bytes()
            p.unlink()
            try:
                with self.subTest(missing=name), self.assertRaisesRegex(ValueError, "^dual_report_verification_invalid$"):
                    verify_published_dual_report(self.archive, "v2")
            finally:
                p.write_bytes(saved)

        # Extra file and extra subdirectory
        extra_file = target / "stray.txt"
        extra_file.write_bytes(b"stray")
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            extra_file.unlink()

        extra_dir = target / "stray_dir"
        extra_dir.mkdir()
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            extra_dir.rmdir()

        # 1-byte tamper on every file
        for name in sorted(_FIVE_FILES):
            p = target / name
            saved = p.read_bytes()
            flipped = bytes([saved[0] ^ 0x01]) + saved[1:]
            p.write_bytes(flipped)
            try:
                with self.subTest(one_byte_tamper=name), self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "v2")
            finally:
                p.write_bytes(saved)

        # Simultaneous tamper of brief.html / brief.md + manifest.json artifact_sha256 -> caught by re-render!
        m_path = target / "manifest.json"
        orig_manifest_bytes = m_path.read_bytes()
        for doc_name in ("brief.html", "brief.md"):
            doc_path = target / doc_name
            orig_doc = doc_path.read_bytes()
            forged_doc = orig_doc + b"<!-- tamper -->"
            doc_path.write_bytes(forged_doc)
            m_obj = json.loads(orig_manifest_bytes)
            m_obj["artifact_sha256"][doc_name] = sha256(forged_doc).hexdigest()
            m_path.write_bytes(canonical_json(m_obj).encode("utf-8"))
            try:
                with self.subTest(rehashed_render=doc_name), self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "v2")
            finally:
                doc_path.write_bytes(orig_doc)
                m_path.write_bytes(orig_manifest_bytes)

        # Non-canonical draft.json / citation-gate.json (pretty-printed + re-hashed in manifest) -> rejected!
        for json_name in ("draft.json", "citation-gate.json"):
            jp = target / json_name
            orig_j = jp.read_bytes()
            pretty_j = json.dumps(json.loads(orig_j), ensure_ascii=False, indent=2).encode("utf-8")
            jp.write_bytes(pretty_j)
            m_obj = json.loads(orig_manifest_bytes)
            m_obj["artifact_sha256"][json_name] = sha256(pretty_j).hexdigest()
            m_path.write_bytes(canonical_json(m_obj).encode("utf-8"))
            try:
                with self.subTest(non_canonical=json_name), self.assertRaises(ValueError):
                    verify_published_dual_report(self.archive, "v2")
            finally:
                jp.write_bytes(orig_j)
                m_path.write_bytes(orig_manifest_bytes)

        # Tampered manifest metadata (display_timezone) without re-render -> caught!
        m_obj = json.loads(orig_manifest_bytes)
        m_obj["display_timezone"] = "UTC"
        m_path.write_bytes(canonical_json(m_obj).encode("utf-8"))
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            m_path.write_bytes(orig_manifest_bytes)

        # Broken predecessor manifest.json -> verifying v2 fails!
        v1_m_path = self.archive / "v1" / "manifest.json"
        v1_orig_m = v1_m_path.read_bytes()
        v1_m_path.write_bytes(b"corrupt")
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            v1_m_path.write_bytes(v1_orig_m)

        # Cycle in supplement chain (v1 -> v2 -> v1) -> verifying v2 fails!
        v1_m_obj = json.loads(v1_orig_m)
        v1_m_obj["supersedes_report_id"] = "v2"
        v1_m_obj["reason_codes"] = ["supplement_revision"]
        v1_m_path.write_bytes(canonical_json(v1_m_obj).encode("utf-8"))
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            v1_m_path.write_bytes(v1_orig_m)

        # Wrong case report_id on Windows fails manifest expected_report_id check
        if os.name == "nt":
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "V2")

        # Source reverification rejects: missing support_review, wrong source mode, tampered replay/result/review
        with self.assertRaises(ValueError):
            verify_published_dual_report(self.archive, "v2", replay_dir=ov.replay, result_path=ov.result_file)
        with self.assertRaises(ValueError):
            verify_published_dual_report(self.archive, "v2", workspace=self.workspace)

        for src_path in (ov.replay / INPUTS_FILE, ov.result_file, ov.review_file):
            saved = src_path.read_bytes()
            src_path.write_bytes(saved + b" ")
            try:
                with self.subTest(tampered_source=src_path.name), self.assertRaises(ValueError):
                    verify_published_dual_report(
                        self.archive, "v2",
                        replay_dir=ov.replay, result_path=ov.result_file, support_review_path=ov.review_file,
                    )
            finally:
                src_path.write_bytes(saved)

        # Tampered citation-gate.json publication_allowed=False + re-hashed manifest -> rejected!
        gate_path = target / "citation-gate.json"
        orig_gate = gate_path.read_bytes()
        forged_gate_obj = json.loads(orig_gate)
        forged_gate_obj.update(
            publication_allowed=False,
            citation_check="failed",
            violation_count=1,
            violations=[{
                "code": "quote_mismatch",
                "fact_id": None,
                "event_version_id": None,
                "detail_code": "source_quote_binding_invalid",
            }],
            reason_codes=["publication_blocked_invalid_citation", "quote_mismatch"],
        )
        forged_gate_bytes = canonical_json(forged_gate_obj).encode("utf-8")
        gate_path.write_bytes(forged_gate_bytes)
        m_obj = json.loads(orig_manifest_bytes)
        m_obj["artifact_sha256"]["citation-gate.json"] = sha256(forged_gate_bytes).hexdigest()
        m_path.write_bytes(canonical_json(m_obj).encode("utf-8"))
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "v2")
        finally:
            gate_path.write_bytes(orig_gate)
            m_path.write_bytes(orig_manifest_bytes)

        # Workspace source reverification detects underlying raw file tamper
        b_store = self._insert_bundle("store-reverify")
        publish_dual_report(
            self.archive, report_id="store-v1", run_id="run-s1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, generated_at=_T1000,
            workspace=self.workspace,
        )
        self.assertTrue(
            verify_published_dual_report(self.archive, "store-v1", workspace=self.workspace)["source_reverified"]
        )
        raw_path = self.workspace / b_store["raw"]["content_ref"]
        orig_raw = raw_path.read_bytes()
        raw_path.write_bytes(orig_raw + b"!")
        try:
            with self.assertRaises(ValueError):
                verify_published_dual_report(self.archive, "store-v1", workspace=self.workspace)
        finally:
            raw_path.write_bytes(orig_raw)

    # ------------------------------------------------------------------
    # 5. Path Security (UNC, Junctions, Overlaps, WAL)
    # ------------------------------------------------------------------

    def test_10_path_security_unc_junctions_overlaps_and_wal(self):
        self._insert_bundle("real1")
        ov = self._make_overlay([{"outcome": "accepted"}])
        self._write_review(ov, {1: "supported"})

        # UNC paths on archive / workspace / replay / result / review / draft
        for unc in ("\\\\server\\share\\dir", "//server/share/dir"):
            with self.subTest(unc=unc):
                with self.assertRaises(ValueError):
                    publish_dual_report(
                        unc, report_id="u1", run_id="r1", report_type="pre_market",
                        market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
                    )
                with self.assertRaises(ValueError):
                    publish_dual_report(
                        self.archive, report_id="u2", run_id="r1", report_type="pre_market",
                        market_session_date="2026-11-06", cutoff=_T0830, workspace=unc,
                    )

        # Overlaps: archive == workspace, archive inside workspace, workspace inside archive,
        # archive inside replay, archive containing result_path/review_path/draft_path
        draft_file = self.temp / "draft.json"
        draft_file.write_bytes(canonical_json(select_report_inputs_from_store(self.workspace, _T0830)).encode("utf-8"))
        overlap_cases = [
            {"archive_root": self.workspace, "workspace": self.workspace},
            {"archive_root": self.workspace / "nested", "workspace": self.workspace},
            {"archive_root": self.temp, "workspace": self.workspace},
            {"archive_root": self.temp, "workspace": self.workspace, "draft_or_path": draft_file},
            {"archive_root": ov.replay / "nested", "replay_dir": ov.replay, "result_path": ov.result_file},
            {"archive_root": ov.root, "replay_dir": ov.replay, "result_path": ov.result_file,
             "support_review_path": ov.review_file},
        ]
        for idx, case in enumerate(overlap_cases):
            arch_arg = case.pop("archive_root")
            with self.subTest(overlap=idx), self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                publish_dual_report(
                    arch_arg, report_id=f"ov-{idx}", run_id="r1", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, **case,
                )

        # Real & dangling NTFS junctions on archive_root, workspace, replay_dir, result/review/draft parent
        for role in ("archive", "workspace", "replay", "result", "review", "draft"):
            j_dir = self.temp / f"junction-{role}"
            target_dir = {
                "archive": self.temp / "real-arch-dir",
                "workspace": self.workspace,
                "replay": ov.replay,
                "result": ov.root,
                "review": ov.root,
                "draft": self.temp,
            }[role]
            if role == "archive":
                target_dir.mkdir(exist_ok=True)
            cleanup = _make_junction(j_dir, target_dir)
            self.addCleanup(cleanup)
            with self.subTest(junction_role=role):
                if role == "archive":
                    kwargs = {"archive_root": j_dir, "workspace": self.workspace}
                elif role == "workspace":
                    kwargs = {"archive_root": self.archive, "workspace": j_dir}
                elif role == "replay":
                    kwargs = {"archive_root": self.archive, "replay_dir": j_dir,
                              "result_path": ov.result_file, "cutoff": _LATE_CUTOFF}
                elif role == "result":
                    kwargs = {"archive_root": self.archive, "replay_dir": ov.replay,
                              "result_path": j_dir / ov.result_file.name, "cutoff": _LATE_CUTOFF}
                elif role == "review":
                    kwargs = {"archive_root": self.archive, "replay_dir": ov.replay,
                              "result_path": ov.result_file, "support_review_path": j_dir / ov.review_file.name,
                              "cutoff": _LATE_CUTOFF}
                else:
                    kwargs = {"archive_root": self.archive, "workspace": self.workspace,
                              "draft_or_path": j_dir / draft_file.name}
                arch_arg = kwargs.pop("archive_root")
                cutoff_arg = kwargs.pop("cutoff", _T0830)
                with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                    publish_dual_report(
                        arch_arg, report_id=f"j-{role}", run_id="r1", report_type="pre_market",
                        market_session_date="2026-11-06", cutoff=cutoff_arg, **kwargs,
                    )
            cleanup()

        # Dangling NTFS junctions on archive_root & workspace + regular file as archive_root
        dangling_target = self.temp / "vanishing-dir"
        dangling_target.mkdir()
        dangling_link = self.temp / "dangling-junction"
        cleanup_dangling = _make_junction(dangling_link, dangling_target)
        self.addCleanup(cleanup_dangling)
        dangling_target.rmdir()
        with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
            publish_dual_report(
                dangling_link, report_id="dj-1", run_id="r1", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
            )
        with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
            publish_dual_report(
                self.archive, report_id="dj-2", run_id="r1", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, workspace=dangling_link,
            )
        cleanup_dangling()

        file_as_archive = self.temp / "archive-is-file"
        file_as_archive.write_bytes(b"not-a-dir")
        with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
            publish_dual_report(
                file_as_archive, report_id="fa-1", run_id="r1", report_type="pre_market",
                market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
            )

        # WAL mode & sidecar rejected BEFORE sqlite3.connect on both publish and verify
        publish_dual_report(
            self.archive, report_id="pre-wal", run_id="r1", report_type="pre_market",
            market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
        )
        with closing(sqlite3.connect(self.workspace / "market.db")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        with patch.object(sqlite3, "connect", side_effect=AssertionError("WAL must fail before sqlite3.connect")):
            with self.assertRaisesRegex(ValueError, "^dual_report_publish_invalid$"):
                publish_dual_report(
                    self.archive, report_id="wal-pub", run_id="r1", report_type="pre_market",
                    market_session_date="2026-11-06", cutoff=_T0830, workspace=self.workspace,
                )
            with self.assertRaisesRegex(ValueError, "^dual_report_verification_invalid$"):
                verify_published_dual_report(self.archive, "pre-wal", workspace=self.workspace)

    # ------------------------------------------------------------------
    # 6. Pure-Python CLI Parser & Subprocess Exit Codes (0 / 2 / 1)
    # ------------------------------------------------------------------

    def test_11_cli_parser_edge_cases_strict_no_env_and_subprocess_exit_codes(self):
        self._insert_bundle("real1")
        base_pub = [
            "publish-dual-report",
            "--archive", str(self.archive),
            "--report-id=cli-01",
            "--run-id", "run-cli-01",
            "--report-type=pre_market",
            "--session-date", "2026-11-06",
            "--cutoff", _T0830,
            "--workspace", str(self.workspace),
        ]

        # Help paths under _StrictNoEnv
        for help_args in (
            ("publish-dual-report", "--help"),
            ("publish-dual-report", "-h"),
            ("verify-dual-report", "--help"),
            ("verify-dual-report", "-h"),
        ):
            code, out, err = self._run_cli(*help_args)
            self.assertEqual((code, err), (0, ""))
            self.assertIn("usage: market-intel", out)

        # Adversarial CLI flag parsing failures under _StrictNoEnv (zero canary echo!)
        bad_cli_cases = [
            # Missing value / empty value / flag as value
            [*base_pub, "--display-timezone"],
            [*base_pub, "--display-timezone="],
            [*base_pub, "--draft", "--help"],
            ["publish-dual-report", "--help=1"],
            ["publish-dual-report", "-h=1"],
            ["publish-dual-report", "--"],
            ["publish-dual-report", ""],
            [*base_pub, "positional-junk"],
            # Switches with =value
            [*base_pub, "--include-synthetic=1"],
            [*base_pub, "--retrospective=1"],
            # Unknown short/long flags with canary
            [*base_pub, "-x", _CANARY],
            [*base_pub, f"--unknown={_CANARY}"],
            # Mixing --workspace with --replay / --result / --support-review
            [*base_pub, "--replay", str(self.temp / "r"), "--result", str(self.temp / "res.json")],
            [*base_pub, "--support-review", str(self.temp / "rev.json")],
            # Missing required flag
            ["publish-dual-report", "--archive", str(self.archive), "--report-id", "x",
             "--run-id", "r", "--report-type", "pre_market", "--session-date", "2026-11-06",
             "--workspace", str(self.workspace)],
            # verify-dual-report bad flag combos
            ["verify-dual-report", "--archive", str(self.archive), "--report-id", "cli-01",
             "--replay", str(self.temp / "r")],
            ["verify-dual-report", "--archive", str(self.archive), "--report-id", "cli-01",
             "--support-review", str(self.temp / "rev.json")],
            ["verify-dual-report", "--archive", str(self.archive), "--report-id", "cli-01",
             "--workspace", str(self.workspace), "--replay", str(self.temp / "r"),
             "--result", str(self.temp / "res.json")],
            ["verify-dual-report", "--archive", str(self.archive)],
            ["verify-dual-report", "--archive", "--help"],
            ["verify-dual-report", "--help", f"--{_CANARY}"],
        ]
        for idx, argv in enumerate(bad_cli_cases):
            with self.subTest(bad_cli=idx, argv=argv[:3]):
                code, out, err = self._run_cli(*argv)
                self.assertEqual((code, out), (1, ""))
                self.assertNotIn(_CANARY, err)
                payload = json.loads(err)
                expected_reason = (
                    "dual_report_publish_invalid"
                    if argv[0] == "publish-dual-report"
                    else "dual_report_verification_invalid"
                )
                self.assertEqual(
                    payload,
                    {"status": "failed", "error_type": "ValueError", "reason": expected_reason},
                )

        # Subprocess end-to-end exit codes 0 / 2 / 1 with DEEPSEEK_API_KEY stripped
        env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

        def run_sub(*args):
            return subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "market_intel", *(str(a) for a in args)],
                capture_output=True, text=True, encoding="utf-8", env=env,
            )

        # Exit 2: citation gate blocked via subprocess
        draft = select_report_inputs_from_store(self.workspace, _T0830)
        draft["facts"][0]["quote"] = "被篡改的引文"
        bad_draft = self.temp / "sub-bad-draft.json"
        bad_draft.write_bytes(canonical_json(draft).encode("utf-8"))
        proc_blk = run_sub(*base_pub, "--draft", bad_draft)
        self.assertEqual((proc_blk.returncode, proc_blk.stderr), (2, ""))
        self.assertEqual(json.loads(proc_blk.stdout)["status"], "blocked_by_citation_gate")
        self.assertFalse(self.archive.exists())

        # Exit 0: publish & verify via subprocess
        proc_pub = run_sub(*base_pub, "--generated-at", _T1000)
        self.assertEqual((proc_pub.returncode, proc_pub.stderr), (0, ""))
        pub_manifest = json.loads(proc_pub.stdout)
        validate_dual_report_manifest(pub_manifest, expected_report_id="cli-01")

        proc_ver = run_sub(
            "verify-dual-report", "--archive", self.archive, "--report-id", "cli-01",
            "--workspace", self.workspace,
        )
        self.assertEqual((proc_ver.returncode, proc_ver.stderr), (0, ""))
        ver_receipt = json.loads(proc_ver.stdout)
        validate_dual_report_verification(ver_receipt)
        self.assertTrue(ver_receipt["source_reverified"])

        # Exit 1: duplicate publish via subprocess
        proc_dup = run_sub(*base_pub)
        self.assertEqual((proc_dup.returncode, proc_dup.stdout), (1, ""))
        self.assertEqual(
            json.loads(proc_dup.stderr),
            {"status": "failed", "error_type": "ValueError", "reason": "dual_report_publish_invalid"},
        )


if __name__ == "__main__":
    unittest.main()
