from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import sqlite3
import unittest
from unittest.mock import patch

from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import canonical_json
from market_intel.contracts.report_selection import (
    CITATION_VIOLATION_CODES,
    validate_report_citation_gate,
    validate_report_selection_draft,
)
from market_intel.report import selection
from market_intel.report.validation import validate_report_draft_for_publication
from test_extraction_runner import _snapshot

from .test_selection import LATE_CUTOFF, T0830, T1000, ReportFixture


class ReportCitationTests(ReportFixture, unittest.TestCase):
    def gate(self, draft):
        return validate_report_draft_for_publication(draft, workspace=self.workspace)

    def assert_blocked(self, result, expected):
        validate_report_citation_gate(result)
        self.assertEqual((result["publication_allowed"], result["citation_check"]), (False, "failed"))
        self.assertNotIn(str(self.workspace), canonical_json(result))
        codes = {violation["code"] for violation in result["violations"]}
        self.assertIn(expected, codes)
        return codes

    def test_all_citation_violation_codes_fail_closed(self):
        item = self.make_bundle("meta", at=T1000, metadata=True)
        self.insert(item, receipt=T1000)
        draft = selection.select_report_inputs_from_store(self.workspace, T1000)
        self.assertTrue(self.gate(draft)["publication_allowed"])
        self.assertEqual(len(CITATION_VIOLATION_CODES), 11)

        def wrong_quote(value):
            fact = value["facts"][0]
            quote = "X" * len(fact["quote"])
            fact.update(title=quote, fact_summary=quote, quote=quote)
            fact["citations"][0]["quote_sha256"] = sha256(quote.encode()).hexdigest()

        cases = (
            ("draft_schema_invalid", lambda d: d.update(extra="PRIVATE_FIELD")),
            ("manifest_hash_mismatch", lambda d: d.update(input_manifest_sha256="0" * 64)),
            ("source_provenance_mismatch", lambda d: d["source_provenance"].update(workspace_sha256="0" * 64)),
            ("after_cutoff_input", lambda d: d.update(information_cutoff=T0830)),
            ("dangling_citation", lambda d: d["facts"][0]["citations"][0].update(evidence_id="missing_evidence")),
            ("quote_mismatch", wrong_quote),
            ("metadata_only_violation", lambda d: d["facts"][0].update(fact_summary="未引用正文")),
            ("ungrounded_interpretation", lambda d: d["interpretations"].append({
                "interpretation_id": "interp_unbound", "basis_type": "analyst_note", "fact_ids": ["unknown_fact"],
                "statement": "未经核验观察", "uncertainty_note": "须复核",
            })),
        )
        tested = set()
        for expected, mutate in cases:
            with self.subTest(code=expected):
                altered = deepcopy(draft)
                mutate(altered)
                self.assert_blocked(self.gate(altered), expected)
                tested.add(expected)

        content = self.workspace / item["raw"]["content_ref"]
        original_data = content.read_bytes()
        content.write_bytes(original_data + b"bad")
        self.assert_blocked(self.gate(draft), "content_hash_mismatch")
        tested.add("content_hash_mismatch")
        content.write_bytes(original_data)
        with closing(sqlite3.connect(self.workspace / "market.db")) as db, db:
            db.execute("DROP TRIGGER receipts_no_delete")
            db.execute("DELETE FROM availability_receipts")
        self.assert_blocked(self.gate(draft), "missing_or_late_receipt")
        tested.add("missing_or_late_receipt")

        overlay = self.overlay()
        unreviewed = selection.select_report_inputs_from_extraction(overlay.replay, overlay.result_file, LATE_CUTOFF)
        self.review(overlay, {1: "unsupported"})
        overlay_gate = validate_report_draft_for_publication(unreviewed, replay_dir=overlay.replay,
                                                           result_path=overlay.result_file,
                                                           support_review_path=overlay.review_file)
        self.assert_blocked(overlay_gate, "rejected_proposal_in_facts")
        tested.add("rejected_proposal_in_facts")
        self.assertEqual(tested, set(CITATION_VIOLATION_CODES))

    def test_gate_cli_hashes_file_bytes_and_returns_all_three_exit_codes_without_writes(self):
        quote = "第一行证据。\n第二行证据。"
        item = self.make_bundle("good", text=quote)
        item["event"]["fact_summary"] = "证据摘要"
        self.insert(item, receipt=T0830)
        draft = selection.select_report_inputs_from_store(self.workspace, T0830)
        fact, = draft["facts"]
        self.assertEqual(fact["quote"], quote)
        self.assertEqual(fact["citations"][0]["quote_sha256"], sha256(quote.encode("utf-8")).hexdigest())
        path = self.root / "draft.json"
        data = json.dumps(draft, ensure_ascii=False, indent=2).encode() + b"\n"
        path.write_bytes(data)
        before = _snapshot(self.root)
        code, out, error = self.cli("validate-report-citations", "--draft", path, f"--workspace={self.workspace}")
        self.assertEqual((code, error), (0, ""))
        receipt = json.loads(out)
        self.assertTrue(receipt["publication_allowed"])
        self.assertEqual((receipt["draft_sha256"], receipt["checked_facts_count"], receipt["checked_citations_count"]),
                         (sha256(data).hexdigest(), 1, 1))
        self.assertEqual(_snapshot(self.root), before)
        draft["input_manifest_sha256"] = "0" * 64
        path.write_bytes(canonical_json(draft).encode())
        code, out, error = self.cli("validate-report-citations", "--draft", path, "--workspace", self.workspace)
        self.assertEqual((code, error), (2, ""))
        self.assert_blocked(json.loads(out), "manifest_hash_mismatch")
        malformed = (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"information_cutoff":"not-utc"}', b'[]')
        for data in malformed:
            path.write_bytes(data)
            code, out, error = self.cli("validate-report-citations", "--draft", path, "--workspace", self.workspace)
            self.assertEqual((code, out), (1, ""))
            self.assertEqual(json.loads(error), {"status": "failed", "error_type": "ValueError",
                                                "reason": "report_citation_validation_invalid"})
        self.assertEqual(self.cli("validate-report-citations", "--help", "--unknown")[0], 1)
        self.assertEqual(self.cli("validate-report-citations", "--help")[0], 0)

    def test_overlay_reopen_rejects_result_changed_after_batch50_verification(self):
        overlay = self.overlay()
        draft = selection.select_report_inputs_from_extraction(overlay.replay, overlay.result_file, LATE_CUTOFF)
        result_bytes = overlay.result_file.read_bytes()
        verify = selection.verify_extraction_run_file

        def tamper(*args, **kwargs):
            receipt = verify(*args, **kwargs)
            overlay.result_file.write_bytes(result_bytes + b"\n")
            return receipt

        try:
            with patch.object(selection, "verify_extraction_run_file", side_effect=tamper), self.assertRaises(ValueError):
                validate_report_draft_for_publication(draft, replay_dir=overlay.replay, result_path=overlay.result_file)
        finally:
            overlay.result_file.write_bytes(result_bytes)

    def test_verified_overlay_cli_roundtrip_leaves_inputs_unchanged(self):
        overlay = self.overlay()
        self.review(overlay, {1: "supported"})
        source = ("--replay", overlay.replay, "--result", overlay.result_file,
                  "--support-review", overlay.review_file)
        before = _snapshot(self.root)
        code, out, error = self.cli("select-report-inputs", "--cutoff", LATE_CUTOFF, *source)
        self.assertEqual((code, error), (0, ""))
        draft = json.loads(out)
        validate_report_selection_draft(draft)
        self.assertEqual(draft["content_support_check"], "all_reviewed_supported")
        self.assertEqual(_snapshot(self.root), before)
        path = self.root / "overlay-draft.json"
        path.write_bytes(out.encode("utf-8"))
        before = _snapshot(self.root)
        code, out, error = self.cli("validate-report-citations", "--draft", path, *source)
        self.assertEqual((code, error), (0, ""))
        receipt = json.loads(out)
        self.assertEqual((receipt["source_mode"], receipt["checked_facts_count"], receipt["violation_count"]),
                         ("extraction_overlay", 1, 0))
        self.assertEqual(_snapshot(self.root), before)

        draft["facts"][0]["title"] = "\ud800"
        invalid = validate_report_draft_for_publication(draft, replay_dir=overlay.replay,
                                                       result_path=overlay.result_file,
                                                       support_review_path=overlay.review_file)
        self.assert_blocked(invalid, "draft_schema_invalid")

    def test_schema_derived_states_and_strict_types_reject_bypasses(self):
        self.insert(self.make_bundle("real"), receipt=T0830)
        draft = selection.select_report_inputs_from_store(self.workspace, T0830)
        gate = self.gate(draft)
        for obj, check, cases in (
            (draft, validate_report_selection_draft, (
                {"read_only": 1}, {"source_mode": "extraction_overlay"}, {"is_synthetic": True},
                {"mixed_test_data": True}, {"content_support_check": "partial_reviewed"},
                {"section_counts": {**draft["section_counts"], "facts_count": True}},
                {"watch_items": []}, {"input_manifest_sha256": "0" * 64},
                {"reason_codes": list(reversed(draft["reason_codes"]))},
                {"categories_present": []}, {"information_cutoff": "٢٠٢٦-11-06T00:30:00Z"},
            )),
            (gate, validate_report_citation_gate, (
                {"publication_allowed": 1}, {"violation_count": True}, {"citation_check": "failed"},
                {"publication_allowed": False}, {"reason_codes": []}, {"checked_facts_count": False},
            )),
        ):
            original = deepcopy(obj)
            check(obj)
            self.assertEqual(obj, original)
            for change in cases:
                with self.subTest(contract=check.__name__, keys=sorted(change)), self.assertRaises(ContractError):
                    check({**obj, **change})
