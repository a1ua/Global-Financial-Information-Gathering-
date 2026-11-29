"""Independent adversarial QA tests for Batch47 (B47-SESSION-CONFLICT-VIEW)."""

import builtins
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel.cli import main as cli_main
from market_intel.contracts import ContractError
from market_intel.contracts.candidate_snapshot import payload_sha256
from market_intel.contracts.session_brief_conflicts import (
    SCHEMA_VERSION,
    derive_reason_codes,
    validate_session_brief_conflicts_report,
)
from market_intel.offline import ingest_bundle
from market_intel.report.conflicts import (
    inspect_session_brief_conflicts,
    render_session_brief_conflicts_markdown,
)
from market_intel.report.session_brief import render_session_brief
from market_intel.store import connect

CUTOFF = "2026-11-06T00:30:00Z"
BEFORE_CUTOFF = "2026-11-06T00:10:00Z"
AFTER_CUTOFF_1US = "2026-11-06T00:30:00.000001Z"


def _sha256_text(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _make_bundle(
    suffix: str,
    *,
    event_id: str | None = None,
    version: int = 1,
    supersedes: str | None = None,
    raw_available_at: str = BEFORE_CUTOFF,
    event_available_at: str | None = None,
    evidence_available_at: str | None = None,
    category: str = "policy",
    markets: list[str] | None = None,
    title: str = "合成测试标题",
    text: str = "合成测试正文内容：用于离线冲突与谱系审计。",
    fact_summary: str | None = None,
    quote: str | None = None,
    relation: str = "supports",
    is_synthetic: bool = True,
    storage_policy: str | None = None,
    normalization_version: str = "norm/0.1",
    entity_name: str = "测试主体",
    source_id: str = "fixture_official",
):
    event_at = raw_available_at if event_available_at is None else event_available_at
    evidence_at = raw_available_at if evidence_available_at is None else evidence_available_at
    policy = storage_policy or ("full_text_fixture" if is_synthetic else "excerpt_metadata")
    if policy == "metadata_only":
        text = title
        fact_summary = title
        quote = title
        relation = "reports"
    summary_val = text if fact_summary is None else fact_summary
    quote_val = text if quote is None else quote
    start = text.index(quote_val)
    end = start + len(quote_val)
    digest = _sha256_text(text)
    logical_id = event_id or f"event_{suffix}"
    version_id = f"ev_{suffix}_v{version}"
    raw_id = f"raw_{suffix}_v{version}"
    evidence_id = f"evidence_{suffix}_v{version}"
    markets_val = ["A"] if markets is None else list(markets)

    raw = {
        "schema_version": "raw-item/0.1",
        "raw_item_id": raw_id,
        "source_id": source_id,
        "source_config_version": "sources-demo-1",
        "source_item_key": f"key-{suffix}-v{version}",
        "original_url": f"https://example.org/items/{suffix}/v{version}",
        "canonical_url": f"https://example.org/items/{suffix}/v{version}",
        "source_tier": "primary",
        "title": title,
        "source_time_text": "2026-11-06 08:00",
        "source_timezone": "Asia/Shanghai",
        "source_time_precision": "minute",
        "time_parse_status": "parsed",
        "source_published_at": "2026-11-06T00:00:00Z",
        "source_published_date": "2026-11-06",
        "first_seen_at": raw_available_at,
        "fetched_at": raw_available_at,
        "persisted_at": raw_available_at,
        "available_at": raw_available_at,
        "storage_policy": policy,
        "content_ref": f"raw/{digest}.txt",
        "content_sha256": digest,
        "normalized_text": text,
        "normalization_version": normalization_version,
        "supersedes_raw_item_id": None,
        "is_synthetic": is_synthetic,
    }
    event = {
        "schema_version": "event-version/0.1",
        "event_id": logical_id,
        "event_version_id": version_id,
        "version": version,
        "title": title,
        "fact_summary": summary_val,
        "category": category,
        "markets": markets_val,
        "entities": [{"name": entity_name, "code": None, "type": "institution"}],
        "evidence_ids": [evidence_id],
        "input_raw_item_ids": [raw_id],
        "extraction_method": "fixture" if is_synthetic else "rule",
        "extractor_version": "qa-b47/0.1",
        "extraction_quality": (
            "validated_fixture"
            if is_synthetic
            else ("metadata_only" if policy == "metadata_only" else "structurally_valid")
        ),
        "processed_at": event_at,
        "available_at": event_at,
        "supersedes_event_version_id": supersedes,
        "is_synthetic": is_synthetic,
    }
    evidence = {
        "schema_version": "evidence/0.1",
        "evidence_id": evidence_id,
        "event_version_id": version_id,
        "raw_item_id": raw_id,
        "relation": relation,
        "claim_key": "fact_summary",
        "normalization_version": normalization_version,
        "locator": {
            "field": "normalized_text",
            "offset_unit": "unicode_code_point",
            "start": start,
            "end": end,
        },
        "quote": quote_val,
        "validation_status": "exact_quote_match",
        "available_at": evidence_at,
        "is_synthetic": is_synthetic,
    }
    return {"raw": raw, "event": event, "evidence": evidence}


def _valid_base_report():
    """Minimal valid conflict report with rich sections for systematic mutation tests."""
    h1 = "1" * 64
    h2 = "2" * 64
    h3 = "3" * 64
    h4 = "4" * 64
    counts = {
        "published_events": 4,
        "direct_contradictions": 2,
        "published_contradictions": 1,
        "prior_revision_contradictions": 1,
        "events_with_revision_chains": 1,
        "cross_event_same_title_groups": 1,
        "cross_event_exact_duplicate_groups": 1,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "report_id": "pre_20261106_v1",
        "report_type": "pre_market",
        "market_session_date": "2026-11-06",
        "information_cutoff": CUTOFF,
        "input_manifest_sha256": "a" * 64,
        "read_only": True,
        "is_synthetic": True,
        "counts": counts,
        "relation_breakdown": {"supports": 2, "reports": 1, "contradicts": 1},
        "direct_contradictions": [
            {
                "scope": "prior_visible_revision",
                "event_id": "event_alpha",
                "event_version_id": "ev_alpha_v1",
                "version": 1,
                "raw_item_id": "raw_alpha_v1",
                "evidence_id": "evidence_alpha_v1",
                "relation": "contradicts",
                "storage_policy": "full_text_fixture",
                "supersedes_event_version_id": None,
                "available_at": BEFORE_CUTOFF,
                "bundle_sha256": h1,
                "is_synthetic": True,
            },
            {
                "scope": "published_version",
                "event_id": "event_beta",
                "event_version_id": "ev_beta_v1",
                "version": 1,
                "raw_item_id": "raw_beta_v1",
                "evidence_id": "evidence_beta_v1",
                "relation": "contradicts",
                "storage_policy": "full_text_fixture",
                "supersedes_event_version_id": None,
                "available_at": CUTOFF,
                "bundle_sha256": h2,
                "is_synthetic": True,
            },
        ],
        "revision_chains": [
            {
                "event_id": "event_alpha",
                "published_event_version_id": "ev_alpha_v2",
                "visible_version_count": 2,
                "has_contradiction_in_chain": True,
                "versions": [
                    {
                        "event_version_id": "ev_alpha_v1",
                        "version": 1,
                        "raw_item_id": "raw_alpha_v1",
                        "evidence_id": "evidence_alpha_v1",
                        "relation": "contradicts",
                        "supersedes_event_version_id": None,
                        "available_at": BEFORE_CUTOFF,
                        "bundle_sha256": h1,
                    },
                    {
                        "event_version_id": "ev_alpha_v2",
                        "version": 2,
                        "raw_item_id": "raw_alpha_v2",
                        "evidence_id": "evidence_alpha_v2",
                        "relation": "supports",
                        "supersedes_event_version_id": "ev_alpha_v1",
                        "available_at": CUTOFF,
                        "bundle_sha256": h3,
                    },
                ],
            }
        ],
        "cross_event_same_title_groups": [
            {
                "category": "policy",
                "markets": ["A", "US"],
                "member_event_version_ids": ["ev_beta_v1", "ev_gamma_v1"],
                "has_contradiction": True,
                "relation_summary": {"supports": 1, "reports": 0, "contradicts": 1},
            }
        ],
        "cross_event_exact_duplicate_groups": [
            {
                "category": "macro",
                "markets": ["GLOBAL"],
                "normalization_version": "norm/0.1",
                "content_sha256": h4,
                "member_event_version_ids": ["ev_alpha_v2", "ev_delta_v1"],
                "has_contradiction": False,
            }
        ],
        "reason_codes": derive_reason_codes(counts, True),
    }


def _run_cli(*args: str):
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main(list(args))
    return code, out.getvalue(), err.getvalue()


def _workspace_snapshot(root: Path):
    items = {}
    for path in (root, *sorted(root.rglob("*"))):
        rel = str(path.relative_to(root))
        st = path.lstat()
        items[rel] = (st.st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return items


class Batch47ContractValidationQATests(unittest.TestCase):
    """Exhaustive contract schema, invariant, ordering, and non-mutation tests."""

    def test_valid_rich_report_passes_without_mutating_input(self):
        report = _valid_base_report()
        before = deepcopy(report)
        validate_session_brief_conflicts_report(report)
        self.assertEqual(report, before)

    def test_reason_codes_all_combinations(self):
        # 1. Empty published events (synthetic=False and synthetic=True)
        for is_syn in (False, True):
            r = _valid_base_report()
            r["is_synthetic"] = is_syn
            r["counts"] = {k: 0 for k in r["counts"]}
            r["relation_breakdown"] = {"supports": 0, "reports": 0, "contradicts": 0}
            r["direct_contradictions"] = []
            r["revision_chains"] = []
            r["cross_event_same_title_groups"] = []
            r["cross_event_exact_duplicate_groups"] = []
            expected = ["read_only_audit", "no_published_events", "no_direct_contradictions"]
            if is_syn:
                expected.append("synthetic_fixture")
            r["reason_codes"] = list(expected)
            validate_session_brief_conflicts_report(r)
            self.assertEqual(derive_reason_codes(r["counts"], is_syn), expected)
            # Must reject contradictions_present when published_events == 0
            bad = deepcopy(r)
            bad["reason_codes"].append("contradictions_present")
            with self.assertRaises(ContractError):
                validate_session_brief_conflicts_report(bad)

        # 2. Clean non-empty report (no contradictions, no chains, no groups)
        for is_syn in (False, True):
            r = _valid_base_report()
            r["is_synthetic"] = is_syn
            r["counts"] = {
                "published_events": 1,
                "direct_contradictions": 0,
                "published_contradictions": 0,
                "prior_revision_contradictions": 0,
                "events_with_revision_chains": 0,
                "cross_event_same_title_groups": 0,
                "cross_event_exact_duplicate_groups": 0,
            }
            r["relation_breakdown"] = {"supports": 1, "reports": 0, "contradicts": 0}
            r["direct_contradictions"] = []
            r["revision_chains"] = []
            r["cross_event_same_title_groups"] = []
            r["cross_event_exact_duplicate_groups"] = []
            expected = ["read_only_audit", "no_direct_contradictions"]
            if is_syn:
                expected.append("synthetic_fixture")
            r["reason_codes"] = list(expected)
            validate_session_brief_conflicts_report(r)

        # 3. Revision history WITHOUT any contradiction
        r = _valid_base_report()
        r["is_synthetic"] = False
        r["counts"] = {
            "published_events": 1,
            "direct_contradictions": 0,
            "published_contradictions": 0,
            "prior_revision_contradictions": 0,
            "events_with_revision_chains": 1,
            "cross_event_same_title_groups": 0,
            "cross_event_exact_duplicate_groups": 0,
        }
        r["relation_breakdown"] = {"supports": 1, "reports": 0, "contradicts": 0}
        r["direct_contradictions"] = []
        r["revision_chains"][0]["has_contradiction_in_chain"] = False
        r["revision_chains"][0]["versions"][0]["relation"] = "reports"
        r["cross_event_same_title_groups"] = []
        r["cross_event_exact_duplicate_groups"] = []
        r["reason_codes"] = ["read_only_audit", "no_direct_contradictions", "revision_history_present"]
        validate_session_brief_conflicts_report(r)

        # 4. Published contradiction ONLY (no prior contradiction, no chains, no groups)
        r = _valid_base_report()
        r["is_synthetic"] = False
        r["counts"] = {
            "published_events": 1,
            "direct_contradictions": 1,
            "published_contradictions": 1,
            "prior_revision_contradictions": 0,
            "events_with_revision_chains": 0,
            "cross_event_same_title_groups": 0,
            "cross_event_exact_duplicate_groups": 0,
        }
        r["relation_breakdown"] = {"supports": 0, "reports": 0, "contradicts": 1}
        r["direct_contradictions"] = [r["direct_contradictions"][1]]
        r["revision_chains"] = []
        r["cross_event_same_title_groups"] = []
        r["cross_event_exact_duplicate_groups"] = []
        r["reason_codes"] = ["read_only_audit", "contradictions_present"]
        validate_session_brief_conflicts_report(r)

        # 5. All flags active simultaneously (base report)
        r = _valid_base_report()
        self.assertEqual(
            r["reason_codes"],
            [
                "read_only_audit",
                "contradictions_present",
                "superseded_contradiction_preserved",
                "revision_history_present",
                "ambiguous_title_overlap_present",
                "exact_duplicate_overlap_present",
                "synthetic_fixture",
            ],
        )
        validate_session_brief_conflicts_report(r)

    def test_rejects_bool_as_int_in_all_numeric_fields(self):
        base = _valid_base_report()
        # Every count field with True and False
        for key in list(base["counts"]):
            for bad_bool in (True, False):
                candidate = deepcopy(base)
                candidate["counts"][key] = bad_bool
                with self.assertRaises(ContractError, msg=f"counts.{key}={bad_bool}"):
                    validate_session_brief_conflicts_report(candidate)

        # relation_breakdown
        for rel in ("supports", "reports", "contradicts"):
            candidate = deepcopy(base)
            candidate["relation_breakdown"][rel] = True
            with self.assertRaises(ContractError, msg=f"relation_breakdown.{rel}=True"):
                validate_session_brief_conflicts_report(candidate)

        # version in direct_contradictions
        candidate = deepcopy(base)
        candidate["direct_contradictions"][0]["version"] = True
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(candidate)

        # version in revision_chains.versions
        candidate = deepcopy(base)
        candidate["revision_chains"][0]["versions"][0]["version"] = True
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(candidate)

        # visible_version_count
        candidate = deepcopy(base)
        candidate["revision_chains"][0]["visible_version_count"] = True
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(candidate)

        # relation_summary in cross_event_same_title_groups
        candidate = deepcopy(base)
        candidate["cross_event_same_title_groups"][0]["relation_summary"]["contradicts"] = True
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(candidate)

    def test_rejects_invalid_dates_timestamps_and_top_level_fields(self):
        base = _valid_base_report()
        mutations = [
            ("non_dict", lambda _: []),
            ("missing_top_field", lambda r: r.pop("reason_codes")),
            ("extra_top_field", lambda r: r.update(extra_field="CANARY_LEAK")),
            ("bad_schema_version", lambda r: r.update(schema_version="session-brief-conflicts/0.2")),
            ("bad_report_id_traversal", lambda r: r.update(report_id="../escape")),
            ("bad_report_type", lambda r: r.update(report_type="midday")),
            ("non_ascii_date_month", lambda r: r.update(market_session_date="2026-１１-06")),
            ("non_ascii_date_year", lambda r: r.update(market_session_date="２０２６-11-06")),
            ("invalid_leap_day", lambda r: r.update(market_session_date="2026-02-29")),
            ("invalid_april_31", lambda r: r.update(market_session_date="2026-04-31")),
            ("date_trailing_newline", lambda r: r.update(market_session_date="2026-11-06\n")),
            ("cutoff_non_utc_offset", lambda r: r.update(information_cutoff="2026-11-06T08:30:00+08:00")),
            ("cutoff_non_ascii_digits", lambda r: r.update(information_cutoff="2026-１１-06T00:30:00Z")),
            ("uppercase_manifest_sha", lambda r: r.update(input_manifest_sha256="A" * 64)),
            ("read_only_false", lambda r: r.update(read_only=False)),
            ("read_only_int_1", lambda r: r.update(read_only=1)),
            ("is_synthetic_int_1", lambda r: r.update(is_synthetic=1)),
            ("counts_extra_key", lambda r: r["counts"].update(extra=0)),
            ("counts_negative", lambda r: r["counts"].update(published_events=-1)),
            ("relation_extra_key", lambda r: r["relation_breakdown"].update(neutral=0)),
        ]
        for name, mutate in mutations:
            candidate = deepcopy(base)
            result = mutate(candidate)
            target = candidate if result is None or name != "non_dict" else result
            with self.assertRaises(ContractError, msg=name) as cm:
                validate_session_brief_conflicts_report(target)
            self.assertNotIn("CANARY_LEAK", str(cm.exception))

    def test_rejects_arithmetic_invariant_violations(self):
        base = _valid_base_report()
        # 1. sum(relation_breakdown) != published_events
        c1 = deepcopy(base)
        c1["relation_breakdown"]["supports"] = 9
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c1)

        # 2. published_contradictions != relation_breakdown["contradicts"]
        c2 = deepcopy(base)
        c2["relation_breakdown"] = {"supports": 3, "reports": 1, "contradicts": 0}
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c2)

        # 3. published_contradictions + prior_revision_contradictions != direct_contradictions
        c3 = deepcopy(base)
        c3["counts"]["prior_revision_contradictions"] = 2
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c3)

        # 4. events_with_revision_chains > published_events
        c4 = deepcopy(base)
        c4["counts"]["published_events"] = 0
        c4["counts"]["direct_contradictions"] = 0
        c4["counts"]["published_contradictions"] = 0
        c4["counts"]["prior_revision_contradictions"] = 0
        c4["relation_breakdown"] = {"supports": 0, "reports": 0, "contradicts": 0}
        c4["direct_contradictions"] = []
        c4["reason_codes"] = derive_reason_codes(c4["counts"], True)
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c4)

        # 5. published_events == 0 but prior_revision_contradictions == 1
        c5 = deepcopy(base)
        c5["counts"] = {
            "published_events": 0,
            "direct_contradictions": 1,
            "published_contradictions": 0,
            "prior_revision_contradictions": 1,
            "events_with_revision_chains": 0,
            "cross_event_same_title_groups": 0,
            "cross_event_exact_duplicate_groups": 0,
        }
        c5["relation_breakdown"] = {"supports": 0, "reports": 0, "contradicts": 0}
        c5["direct_contradictions"] = [c5["direct_contradictions"][0]]
        c5["revision_chains"] = []
        c5["cross_event_same_title_groups"] = []
        c5["cross_event_exact_duplicate_groups"] = []
        c5["reason_codes"] = derive_reason_codes(c5["counts"], True)
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c5)

    def test_rejects_unsorted_duplicates_self_ref_after_cutoff_and_chain_group_mismatches(self):
        base = _valid_base_report()

        # Unsorted direct_contradictions
        c = deepcopy(base)
        c["direct_contradictions"].reverse()
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # Duplicate event_version_id in direct_contradictions
        c = deepcopy(base)
        c["direct_contradictions"][1]["event_version_id"] = c["direct_contradictions"][0]["event_version_id"]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # Self-referencing supersedes_event_version_id in direct_contradictions
        c = deepcopy(base)
        c["direct_contradictions"][0]["supersedes_event_version_id"] = c["direct_contradictions"][0]["event_version_id"]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # direct_contradictions relation != "contradicts"
        c = deepcopy(base)
        c["direct_contradictions"][0]["relation"] = "supports"
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # available_at > cutoff in direct_contradictions and in revision_chains.versions
        c = deepcopy(base)
        c["direct_contradictions"][0]["available_at"] = AFTER_CUTOFF_1US
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        c = deepcopy(base)
        c["revision_chains"][0]["versions"][1]["available_at"] = AFTER_CUTOFF_1US
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: published_event_version_id != versions[-1]
        c = deepcopy(base)
        c["revision_chains"][0]["published_event_version_id"] = "ev_alpha_v1"
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: visible_version_count < 2
        c = deepcopy(base)
        c["revision_chains"][0]["visible_version_count"] = 1
        c["revision_chains"][0]["versions"] = [c["revision_chains"][0]["versions"][1]]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: unsorted versions (v2 before v1)
        c = deepcopy(base)
        c["revision_chains"][0]["versions"].reverse()
        c["revision_chains"][0]["published_event_version_id"] = "ev_alpha_v1"
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: duplicate event_version_id with distinct version numbers
        c = deepcopy(base)
        c["revision_chains"][0]["versions"][0]["event_version_id"] = "ev_alpha_v2"
        c["revision_chains"][0]["versions"][1]["supersedes_event_version_id"] = None
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: self-reference in versions
        c = deepcopy(base)
        c["revision_chains"][0]["versions"][1]["supersedes_event_version_id"] = "ev_alpha_v2"
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: has_contradiction_in_chain mismatch
        c = deepcopy(base)
        c["revision_chains"][0]["has_contradiction_in_chain"] = False
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # revision_chains: unsorted event_id across chains
        c = deepcopy(base)
        chain2 = deepcopy(c["revision_chains"][0])
        chain2["event_id"] = "event_aaa"
        c["revision_chains"].append(chain2)  # event_alpha then event_aaa (unsorted)
        c["counts"]["events_with_revision_chains"] = 2
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: unsorted markets
        c = deepcopy(base)
        c["cross_event_same_title_groups"][0]["markets"] = ["US", "A"]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: unsorted member_event_version_ids
        c = deepcopy(base)
        c["cross_event_same_title_groups"][0]["member_event_version_ids"] = ["ev_gamma_v1", "ev_beta_v1"]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: duplicate member_event_version_ids
        c = deepcopy(base)
        c["cross_event_same_title_groups"][0]["member_event_version_ids"] = ["ev_beta_v1", "ev_beta_v1"]
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: has_contradiction mismatch
        c = deepcopy(base)
        c["cross_event_same_title_groups"][0]["has_contradiction"] = False
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: relation_summary sum mismatch
        c = deepcopy(base)
        c["cross_event_same_title_groups"][0]["relation_summary"] = {"supports": 2, "reports": 0, "contradicts": 1}
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_same_title_groups: unsorted groups
        c = deepcopy(base)
        g2 = deepcopy(c["cross_event_same_title_groups"][0])
        g2["member_event_version_ids"] = ["ev_aaa_v1", "ev_aab_v1"]
        c["cross_event_same_title_groups"].append(g2)
        c["counts"]["cross_event_same_title_groups"] = 2
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_exact_duplicate_groups: unsorted groups
        c = deepcopy(base)
        g2 = deepcopy(c["cross_event_exact_duplicate_groups"][0])
        g2["member_event_version_ids"] = ["ev_aaa_v1", "ev_aab_v1"]
        c["cross_event_exact_duplicate_groups"].append(g2)
        c["counts"]["cross_event_exact_duplicate_groups"] = 2
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)

        # cross_event_exact_duplicate_groups: duplicate groups
        c = deepcopy(base)
        c["cross_event_exact_duplicate_groups"].append(deepcopy(c["cross_event_exact_duplicate_groups"][0]))
        c["counts"]["cross_event_exact_duplicate_groups"] = 2
        with self.assertRaises(ContractError):
            validate_session_brief_conflicts_report(c)


class Batch47AntiLookaheadAndLineageQATests(unittest.TestCase):
    """Adversarial anti-lookahead, revision lineage, corruption, overlap, and privacy tests."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name) / "CANARY_WS_PATH_SECRET"
        self.workspace.mkdir()
        self.db = connect(self.workspace / "market.db")
        self.addCleanup(self.db.close)

    def _add(self, suffix, *, receipt=None, **kwargs):
        bundle = _make_bundle(suffix, **kwargs)
        with patch("market_intel.offline.record_visibility"):
            ingest_bundle(self.db, bundle, self.workspace)
        if receipt is not None:
            with self.db:
                self.db.execute(
                    "INSERT INTO availability_receipts VALUES (?, ?)",
                    (bundle["event"]["event_version_id"], receipt),
                )
        return bundle

    def _publish(self, report_id="pre_qa_v1", *, report_type="pre_market", supersedes=None, default_synthetic=True):
        return render_session_brief(
            self.db,
            self.workspace,
            cutoff=CUTOFF,
            report_id=report_id,
            report_type=report_type,
            market_session_date="2026-11-06",
            supersedes_report_id=supersedes,
            default_synthetic=default_synthetic,
        )

    def test_anti_lookahead_1us_across_all_timestamps_and_backfilled_higher_version(self):
        # Publish v2 (supports) superseding v1 (contradicts) for logical event_rev
        v1 = self._add("rev_v1", event_id="event_rev", version=1, relation="contradicts", text="正文一")
        v2 = self._add(
            "rev_v2",
            event_id="event_rev",
            version=2,
            supersedes=v1["event"]["event_version_id"],
            relation="supports",
            text="正文二",
        )
        self._publish("pre_lookahead_v1")
        baseline = inspect_session_brief_conflicts(self.db, self.workspace, "pre_lookahead_v1")

        # 1. Add v3 with raw/event/evidence 1us after cutoff (contradicts)
        self._add(
            "rev_v3_late_raw",
            event_id="event_rev",
            version=3,
            supersedes=v2["event"]["event_version_id"],
            raw_available_at=AFTER_CUTOFF_1US,
            relation="contradicts",
            text="正文三-晚1微秒raw",
        )
        # 2. Add v4 with event 1us after cutoff (raw <= cutoff, contradicts)
        self._add(
            "rev_v4_late_ev",
            event_id="event_rev",
            version=4,
            raw_available_at=BEFORE_CUTOFF,
            event_available_at=AFTER_CUTOFF_1US,
            evidence_available_at=BEFORE_CUTOFF,
            relation="contradicts",
            text="正文四-晚1微秒event",
        )
        # 3. Add v5 with evidence 1us after cutoff (contradicts)
        self._add(
            "rev_v5_late_evid",
            event_id="event_rev",
            version=5,
            raw_available_at=BEFORE_CUTOFF,
            event_available_at=BEFORE_CUTOFF,
            evidence_available_at=AFTER_CUTOFF_1US,
            relation="contradicts",
            text="正文五-晚1微秒evidence",
        )
        # 4. Backfill v6 > published_version with ALL timestamps <= cutoff (contradicts)!
        self._add(
            "rev_v6_backfill",
            event_id="event_rev",
            version=6,
            raw_available_at=BEFORE_CUTOFF,
            relation="contradicts",
            text="正文六-回填高版本",
        )
        # 5. Add completely new logical event 1us after cutoff (contradicts)
        self._add(
            "new_late",
            raw_available_at=AFTER_CUTOFF_1US,
            relation="contradicts",
            text="新事件-晚1微秒",
        )

        after = inspect_session_brief_conflicts(self.db, self.workspace, "pre_lookahead_v1")
        self.assertEqual(after, baseline)
        self.assertEqual(after["counts"]["published_events"], 1)
        self.assertEqual(after["counts"]["direct_contradictions"], 1)
        self.assertEqual(after["counts"]["published_contradictions"], 0)
        self.assertEqual(after["counts"]["prior_revision_contradictions"], 1)
        self.assertEqual(after["direct_contradictions"][0]["scope"], "prior_visible_revision")
        self.assertEqual(after["direct_contradictions"][0]["event_version_id"], v1["event"]["event_version_id"])
        self.assertEqual(after["direct_contradictions"][0]["bundle_sha256"], payload_sha256(v1))
        self.assertEqual(len(after["revision_chains"]), 1)
        self.assertTrue(after["revision_chains"][0]["has_contradiction_in_chain"])
        self.assertEqual([v["version"] for v in after["revision_chains"][0]["versions"]], [1, 2])
        self.assertIn("superseded_contradiction_preserved", after["reason_codes"])

    def test_prior_version_below_published_excluded_when_any_timestamp_1us_after_cutoff(self):
        # Published version is v4 (<= cutoff). Earlier version numbers v1, v2, v3 have
        # timestamps 1us after cutoff on evidence, event, and raw respectively, all contradicts.
        self._add(
            "pv_v1_late_evid",
            event_id="event_pv",
            version=1,
            raw_available_at=BEFORE_CUTOFF,
            event_available_at=BEFORE_CUTOFF,
            evidence_available_at=AFTER_CUTOFF_1US,
            relation="contradicts",
            text="早期v1-evidence晚1微秒",
        )
        self._add(
            "pv_v2_late_ev",
            event_id="event_pv",
            version=2,
            raw_available_at=BEFORE_CUTOFF,
            event_available_at=AFTER_CUTOFF_1US,
            evidence_available_at=BEFORE_CUTOFF,
            relation="contradicts",
            text="早期v2-event晚1微秒",
        )
        self._add(
            "pv_v3_late_raw",
            event_id="event_pv",
            version=3,
            raw_available_at=AFTER_CUTOFF_1US,
            event_available_at=AFTER_CUTOFF_1US,
            evidence_available_at=AFTER_CUTOFF_1US,
            relation="contradicts",
            text="早期v3-raw晚1微秒",
        )
        self._add(
            "pv_v4_pub",
            event_id="event_pv",
            version=4,
            raw_available_at=BEFORE_CUTOFF,
            relation="supports",
            text="发布v4-截点前",
        )
        self._publish("pre_prior_late_v1")
        report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_prior_late_v1")
        self.assertEqual(report["counts"]["published_events"], 1)
        self.assertEqual(report["counts"]["direct_contradictions"], 0)
        self.assertEqual(report["counts"]["events_with_revision_chains"], 0)
        self.assertEqual(report["direct_contradictions"], [])
        self.assertEqual(report["revision_chains"], [])
        self.assertIn("no_direct_contradictions", report["reason_codes"])
        self.assertNotIn("superseded_contradiction_preserved", report["reason_codes"])

    def test_duplicate_prior_version_number_fails_closed(self):
        v1a = self._add("dup_v1a", event_id="event_dupv", version=1, relation="contradicts", text="版本1A")
        self._add(
            "dup_v2",
            event_id="event_dupv",
            version=2,
            supersedes=v1a["event"]["event_version_id"],
            relation="supports",
            text="版本2发布",
        )
        self._publish("pre_dup_ver")
        # Drop unique index & insert a second version=1 row for event_dupv
        v1b = _make_bundle("dup_v1b", event_id="event_dupv", version=1, relation="reports", text="版本1B")
        raw_path = self.workspace / v1b["raw"]["content_ref"]
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(v1b["raw"]["normalized_text"], encoding="utf-8")
        with self.db:
            self.db.execute("DROP INDEX event_logical_version")
            self.db.execute("DROP TRIGGER event_versions_no_replace")
            self.db.execute("INSERT INTO raw_items VALUES (?, ?)", (v1b["raw"]["raw_item_id"], json.dumps(v1b["raw"])))
            self.db.execute("INSERT INTO event_versions VALUES (?, ?)", (v1b["event"]["event_version_id"], json.dumps(v1b["event"])))
            self.db.execute(
                "INSERT INTO evidence VALUES (?, ?, ?, ?)",
                (
                    v1b["evidence"]["evidence_id"],
                    json.dumps(v1b["evidence"]),
                    v1b["raw"]["raw_item_id"],
                    v1b["event"]["event_version_id"],
                ),
            )
        with self.assertRaises(ContractError):
            inspect_session_brief_conflicts(self.db, self.workspace, "pre_dup_ver")

    def test_api_rejects_active_transaction_without_rollback(self):
        self._add("tx_item")
        self._publish("pre_tx_v1")
        self.db.execute("BEGIN")
        try:
            with self.assertRaises(ValueError):
                inspect_session_brief_conflicts(self.db, self.workspace, "pre_tx_v1")
            self.assertTrue(self.db.in_transaction)
        finally:
            self.db.rollback()

    def test_non_synthetic_prior_revision_contradicts_gated_by_receipt(self):
        # Non-synthetic event with excerpt_metadata so relation="contradicts" is valid.
        # v1: no receipt (contradicts) -> MUST be excluded
        self._add(
            "ns_v1",
            event_id="event_ns",
            version=1,
            is_synthetic=False,
            storage_policy="excerpt_metadata",
            relation="contradicts",
            text="非合成缺失回执",
            receipt=None,
        )
        # v2: receipt 1us after cutoff (contradicts) -> MUST be excluded
        self._add(
            "ns_v2",
            event_id="event_ns",
            version=2,
            is_synthetic=False,
            storage_policy="excerpt_metadata",
            relation="contradicts",
            text="非合成晚回执",
            receipt=AFTER_CUTOFF_1US,
        )
        # v3: receipt exact cutoff (contradicts) -> MUST be included!
        v3 = self._add(
            "ns_v3",
            event_id="event_ns",
            version=3,
            is_synthetic=False,
            storage_policy="excerpt_metadata",
            relation="contradicts",
            text="非合成截点回执冲突",
            receipt=CUTOFF,
        )
        # v4: published version (supports, receipt at cutoff)
        v4 = self._add(
            "ns_v4",
            event_id="event_ns",
            version=4,
            supersedes=v3["event"]["event_version_id"],
            is_synthetic=False,
            storage_policy="excerpt_metadata",
            relation="supports",
            text="非合成发布版支持",
            receipt=CUTOFF,
        )
        self._publish("pre_ns_v1", default_synthetic=False)
        report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_ns_v1")
        self.assertFalse(report["is_synthetic"])
        self.assertEqual(report["counts"]["prior_revision_contradictions"], 1)
        self.assertEqual(report["counts"]["published_contradictions"], 0)
        self.assertEqual([c["event_version_id"] for c in report["direct_contradictions"]], [v3["event"]["event_version_id"]])
        self.assertFalse(report["direct_contradictions"][0]["is_synthetic"])
        self.assertEqual(report["direct_contradictions"][0]["storage_policy"], "excerpt_metadata")
        self.assertEqual(
            [v["event_version_id"] for v in report["revision_chains"][0]["versions"]],
            [v3["event"]["event_version_id"], v4["event"]["event_version_id"]],
        )
        self.assertIn("superseded_contradiction_preserved", report["reason_codes"])
        self.assertNotIn("synthetic_fixture", report["reason_codes"])

    def test_corrupt_or_missing_prior_visible_revision_fails_closed(self):
        v1 = self._add("corrupt_v1", event_id="event_c", version=1, relation="contradicts", text="早期版本唯一正文")
        self._add(
            "corrupt_v2",
            event_id="event_c",
            version=2,
            supersedes=v1["event"]["event_version_id"],
            relation="supports",
            text="发布版本不同正文",
        )
        self._publish("pre_corrupt_prior")

        # Sanity: intact passes
        ok_report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_corrupt_prior")
        self.assertEqual(ok_report["counts"]["prior_revision_contradictions"], 1)

        # Case 1: Tamper v1's raw content file -> MUST fail closed (NOT silently skipped!)
        v1_raw_path = self.workspace / v1["raw"]["content_ref"]
        original_bytes = v1_raw_path.read_bytes()
        v1_raw_path.write_bytes(original_bytes + b"TAMPERED")
        with self.assertRaisesRegex(ValueError, "session_brief_conflicts_content_corrupt"):
            inspect_session_brief_conflicts(self.db, self.workspace, "pre_corrupt_prior")

        # Case 2: Delete v1's raw content file -> MUST fail closed!
        v1_raw_path.unlink()
        with self.assertRaisesRegex(ValueError, "report_file_missing"):
            inspect_session_brief_conflicts(self.db, self.workspace, "pre_corrupt_prior")

        # Restore v1 raw file, then break v1's bundle in DB (evidence quote mismatch)
        v1_raw_path.write_bytes(original_bytes)
        bad_ev = deepcopy(v1["evidence"])
        bad_ev["quote"] = "MISMATCHED"
        with self.db:
            self.db.execute("DROP TRIGGER evidence_no_update")
            self.db.execute(
                "UPDATE evidence SET payload=? WHERE id=?",
                (json.dumps(bad_ev, ensure_ascii=False), bad_ev["evidence_id"]),
            )
        with self.assertRaises(ContractError):
            inspect_session_brief_conflicts(self.db, self.workspace, "pre_corrupt_prior")

    def test_cross_event_overlap_boundaries_and_prior_revision_isolation(self):
        # e1 & e2: same category="macro", same markets in different input order (["US","A"] vs ["A","US"]),
        # same title, DIFFERENT content -> cross_event_same_title_groups
        self._add("e1", category="macro", markets=["US", "A"], title="SHARED-TITLE", text="CONTENT-1", relation="supports")
        self._add("e2", category="macro", markets=["A", "US"], title="SHARED-TITLE", text="CONTENT-2", relation="contradicts")
        # e3: same category/markets/title AND SAME content as e1 -> joins same_title AND forms exact_duplicate with e1!
        self._add("e3", category="macro", markets=["A", "US"], title="SHARED-TITLE", text="CONTENT-1", relation="reports")
        # e4: same title, DIFFERENT category ("policy") -> MUST NOT group with e1/e2/e3
        self._add("e4", category="policy", markets=["A", "US"], title="SHARED-TITLE", text="CONTENT-4", relation="supports")
        # e5: same title, same category ("macro"), DIFFERENT markets (["A"]) -> MUST NOT group with e1/e2/e3
        self._add("e5", category="macro", markets=["A"], title="SHARED-TITLE", text="CONTENT-5", relation="supports")
        # e6 & e7: exact duplicate pair (same title AND same content) -> ONLY in exact_duplicate, NOT in same_title!
        self._add("e6", category="company", markets=["A"], title="EXACT-ONLY-TITLE", text="EXACT-ONLY-TEXT", relation="supports")
        self._add("e7", category="company", markets=["A"], title="EXACT-ONLY-TITLE", text="EXACT-ONLY-TEXT", relation="reports")
        # e8: same content & category/markets as e6/e7 but DIFFERENT normalization_version -> NOT in exact_duplicate!
        self._add(
            "e8",
            category="company",
            markets=["A"],
            title="OTHER-NORM-TITLE",
            text="EXACT-ONLY-TEXT",
            normalization_version="norm/0.2",
        )
        # e9: prior v1 had SHARED-TITLE, but published v2 changed title -> prior v1 MUST NOT pollute cross-event groups!
        e9_v1 = self._add("e9_v1", event_id="event_e9", version=1, category="macro", markets=["A", "US"], title="SHARED-TITLE", text="CONTENT-9-OLD")
        self._add(
            "e9_v2",
            event_id="event_e9",
            version=2,
            supersedes=e9_v1["event"]["event_version_id"],
            category="macro",
            markets=["A", "US"],
            title="UNIQUE-PUBLISHED-TITLE",
            text="CONTENT-9-NEW",
        )

        self._publish("pre_overlap_v1")
        report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_overlap_v1")

        # Exactly 1 same-title group: [ev_e1_v1, ev_e2_v1, ev_e3_v1]
        self.assertEqual(len(report["cross_event_same_title_groups"]), 1)
        st = report["cross_event_same_title_groups"][0]
        self.assertEqual(st["category"], "macro")
        self.assertEqual(st["markets"], ["A", "US"])
        self.assertEqual(st["member_event_version_ids"], ["ev_e1_v1", "ev_e2_v1", "ev_e3_v1"])
        self.assertTrue(st["has_contradiction"])
        self.assertEqual(st["relation_summary"], {"supports": 1, "reports": 1, "contradicts": 1})

        # Exactly 2 exact-duplicate groups: [ev_e1_v1, ev_e3_v1] and [ev_e6_v1, ev_e7_v1]
        self.assertEqual(len(report["cross_event_exact_duplicate_groups"]), 2)
        dup_members = [g["member_event_version_ids"] for g in report["cross_event_exact_duplicate_groups"]]
        self.assertEqual(dup_members, [["ev_e1_v1", "ev_e3_v1"], ["ev_e6_v1", "ev_e7_v1"]])
        self.assertFalse(report["cross_event_exact_duplicate_groups"][0]["has_contradiction"])
        self.assertFalse(report["cross_event_exact_duplicate_groups"][1]["has_contradiction"])
        self.assertEqual(report["cross_event_exact_duplicate_groups"][1]["content_sha256"], _sha256_text("EXACT-ONLY-TEXT"))

    def test_privacy_zero_raw_text_or_path_leak_and_markdown_zero_io_determinism(self):
        canaries = [
            "CANARY_RAW_TITLE_991",
            "CANARY_FACT_SUMMARY_992",
            "CANARY_QUOTE_TEXT_993",
            "CANARY_BODY_TEXT_994",
            "CANARY_ENTITY_NAME_995",
            "CANARY_WS_PATH_SECRET",
            str(self.workspace),
            "example.org",
        ]
        self._add(
            "priv1",
            title="CANARY_RAW_TITLE_991",
            text="CANARY_BODY_TEXT_994 CANARY_QUOTE_TEXT_993",
            fact_summary="CANARY_FACT_SUMMARY_992",
            quote="CANARY_QUOTE_TEXT_993",
            entity_name="CANARY_ENTITY_NAME_995",
            relation="contradicts",
        )
        self._add(
            "priv2",
            title="CANARY_RAW_TITLE_991",
            text="CANARY_BODY_TEXT_994 DIFFERENT_SUFFIX",
            fact_summary="CANARY_FACT_SUMMARY_992",
            quote="DIFFERENT_SUFFIX",
            entity_name="CANARY_ENTITY_NAME_995",
            relation="supports",
        )
        self._publish("pre_privacy_v1")
        report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_privacy_v1")
        json_text = json.dumps(report, ensure_ascii=False)

        # Markdown renderer must perform ZERO filesystem or SQLite I/O and be 100% deterministic
        with patch.object(builtins, "open", side_effect=AssertionError("unexpected_file_io")), \
                patch.object(Path, "open", side_effect=AssertionError("unexpected_path_io")), \
                patch("sqlite3.connect", side_effect=AssertionError("unexpected_db_io")):
            md1 = render_session_brief_conflicts_markdown(report)
            md2 = render_session_brief_conflicts_markdown(report)
            # Even with permuted reason_codes order, Markdown output is identical
            permuted = deepcopy(report)
            permuted["reason_codes"] = list(reversed(permuted["reason_codes"]))
            md3 = render_session_brief_conflicts_markdown(permuted)

        self.assertEqual(md1, md2)
        self.assertEqual(md1, md3)

        for canary in canaries:
            self.assertNotIn(canary, json_text, f"JSON leaked {canary}")
            self.assertNotIn(canary, md1, f"Markdown leaked {canary}")

        # Renderer must reject invalid report
        bad = deepcopy(report)
        bad["read_only"] = False
        with self.assertRaises(ContractError):
            render_session_brief_conflicts_markdown(bad)

    def test_mixed_test_data_report_supported(self):
        self._add("mix_syn", is_synthetic=True, relation="contradicts", text="混合合成冲突")
        self._add(
            "mix_real",
            is_synthetic=False,
            storage_policy="metadata_only",
            title="混合真实元数据",
            receipt=CUTOFF,
        )
        self._publish("pre_mixed_v1", default_synthetic=False)
        report = inspect_session_brief_conflicts(self.db, self.workspace, "pre_mixed_v1")
        self.assertFalse(report["is_synthetic"])
        self.assertEqual(report["counts"]["published_events"], 2)
        self.assertEqual(report["counts"]["published_contradictions"], 1)
        self.assertTrue(report["direct_contradictions"][0]["is_synthetic"])
        self.assertNotIn("synthetic_fixture", report["reason_codes"])


class Batch47ReadOnlyTamperWalAndPathSafetyQATests(unittest.TestCase):
    """CLI read-only guarantee, workspace compatibility, tamper chain, WAL, UNC, and NTFS junction tests."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _prepare_workspace(self, name="ws"):
        ws = self.root / name
        ws.mkdir(parents=True, exist_ok=True)
        db = connect(ws / "market.db")
        try:
            v1 = _make_bundle("w1", event_id="event_w", version=1, relation="contradicts", text="冲突一")
            v2 = _make_bundle(
                "w2",
                event_id="event_w",
                version=2,
                supersedes=v1["event"]["event_version_id"],
                relation="supports",
                text="支持二",
            )
            with patch("market_intel.offline.record_visibility"):
                ingest_bundle(db, v1, ws)
                ingest_bundle(db, v2, ws)
            render_session_brief(
                db,
                ws,
                cutoff=CUTOFF,
                report_id="post_20261106_v1",
                report_type="post_market",
                market_session_date="2026-11-06",
                default_synthetic=True,
            )
        finally:
            db.close()
        return ws

    def test_works_on_demo_session_brief_and_ops_run_session_brief_workspaces_read_only(self):
        # 1. demo + session-brief workspace
        demo_ws = self.root / "demo_ws"
        code, out, err = _run_cli("demo", "--workspace", str(demo_ws))
        self.assertEqual((code, err), (0, ""))

        # Legacy demo_A_pre_v3 is NOT a session-brief-manifest/0.1 -> MUST fail closed
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(demo_ws), "--report-id", "demo_A_pre_v3")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

        # Publish a dual-template session-brief in demo_ws via CLI
        code, out, err = _run_cli(
            "session-brief",
            "--workspace", str(demo_ws),
            "--report-type", "pre_market",
            "--session-date", "2026-11-06",
            "--cutoff", CUTOFF,
            "--report-id", "pre_demo_v1",
        )
        self.assertEqual((code, err), (0, ""))

        snap_before = _workspace_snapshot(demo_ws)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(demo_ws), "--report-id", "pre_demo_v1")
        self.assertEqual((code, err), (0, ""))
        parsed = json.loads(out)
        validate_session_brief_conflicts_report(parsed)
        self.assertEqual(parsed["report_id"], "pre_demo_v1")

        code_md, out_md, err_md = _run_cli(
            "inspect-session-brief-conflicts", "--workspace", str(demo_ws), "--report-id", "pre_demo_v1", "--format", "markdown"
        )
        self.assertEqual((code_md, err_md), (0, ""))
        self.assertIn("# 简报冲突与修订审计", out_md)
        self.assertEqual(_workspace_snapshot(demo_ws), snap_before)
        for sidecar in ("market.db-wal", "market.db-shm", "market.db-journal"):
            self.assertFalse((demo_ws / sidecar).exists())

        # 2. ops-run-session-brief workspace
        code, out, err = _run_cli(
            "ops-run-session-brief",
            "--workspace", str(demo_ws),
            "--report-type", "post_market",
            "--session-date", "2026-11-06",
            "--cutoff", CUTOFF,
            "--report-id", "post_ops_v1",
            "--run-id", "run_ops_b47_1",
            "--now", "2026-11-06T00:35:00Z",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "degraded")

        snap_before_ops = _workspace_snapshot(demo_ws)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(demo_ws), "--report-id", "post_ops_v1")
        self.assertEqual((code, err), (0, ""))
        ops_conflict = json.loads(out)
        validate_session_brief_conflicts_report(ops_conflict)
        self.assertEqual(ops_conflict["report_type"], "post_market")
        self.assertEqual(_workspace_snapshot(demo_ws), snap_before_ops)

    def test_workspace_path_with_spaces_and_hash_works(self):
        ws = self._prepare_workspace("ws with space #1")
        snap = _workspace_snapshot(ws)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws), "--report-id", "post_20261106_v1")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["counts"]["prior_revision_contradictions"], 1)
        self.assertEqual(_workspace_snapshot(ws), snap)

    def test_wal_and_corrupt_header_and_hot_journal_fail_closed_without_sidecars(self):
        ws = self._prepare_workspace("ws_wal")
        # Switch to WAL mode
        db = sqlite3.connect(ws / "market.db")
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            db.close()

        snap_wal = _workspace_snapshot(ws)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err), {"status": "failed", "error_type": "ValueError", "reason": "session_brief_conflicts_invalid"})
        self.assertEqual(_workspace_snapshot(ws), snap_wal)
        self.assertFalse((ws / "market.db-shm").exists())
        self.assertFalse((ws / "market.db-wal").exists())

        # Switching back to DELETE restores normal rollback mode -> succeeds
        db = sqlite3.connect(ws / "market.db")
        try:
            self.assertEqual(db.execute("PRAGMA journal_mode=DELETE").fetchone()[0], "delete")
        finally:
            db.close()
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws), "--report-id", "post_20261106_v1")
        self.assertEqual((code, err), (0, ""))

        # Truncated/empty market.db fails closed
        ws_empty = self._prepare_workspace("ws_empty_db")
        (ws_empty / "market.db").write_bytes(b"")
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_empty), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

        # Hot rollback journal present -> read-only open fails closed without mutating files
        ws_hot = self._prepare_workspace("ws_hot_journal")
        journal = ws_hot / "market.db-journal"
        # SQLite rollback journal magic header (28 bytes) + non-empty payload
        journal.write_bytes(b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7" + b"\x00" * 512)
        snap_hot = _workspace_snapshot(ws_hot)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_hot), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")
        self.assertEqual(_workspace_snapshot(ws_hot), snap_hot)

        # Missing workspace or missing market.db fails closed without creating any directory/file
        missing_ws = self.root / "does_not_exist_ws"
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(missing_ws), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")
        self.assertFalse(missing_ws.exists())

    def test_tampering_html_md_manifest_or_superseded_report_fails_closed(self):
        ws = self._prepare_workspace("ws_chain")
        db = connect(ws / "market.db")
        try:
            render_session_brief(
                db,
                ws,
                cutoff=CUTOFF,
                report_id="post_20261106_v2",
                report_type="post_market",
                market_session_date="2026-11-06",
                supersedes_report_id="post_20261106_v1",
                default_synthetic=True,
            )
        finally:
            db.close()

        # Sanity: intact supplement passes
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws), "--report-id", "post_20261106_v2")
        self.assertEqual((code, err), (0, ""))

        for rel_target in (
            "reports/post_20261106_v2/brief.html",
            "reports/post_20261106_v2/brief.md",
            "reports/post_20261106_v2/manifest.json",
            "reports/post_20261106_v1/brief.html",
            "reports/post_20261106_v1/brief.md",
            "reports/post_20261106_v1/manifest.json",
        ):
            ws_copy = self.root / ("tamper_" + rel_target.replace("/", "_").replace(".", "_"))
            shutil.copytree(ws, ws_copy)
            target = ws_copy / rel_target
            target.write_bytes(target.read_bytes() + b"TAMPER")
            code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_copy), "--report-id", "post_20261106_v2")
            self.assertEqual((code, out), (1, ""), msg=rel_target)
            self.assertEqual(
                json.loads(err),
                {"status": "failed", "error_type": "ValueError", "reason": "session_brief_conflicts_invalid"},
                msg=rel_target,
            )

    def test_unc_paths_and_report_id_traversal_rejected_cleanly(self):
        for unc in (r"\\server\share\ws", r"\\?\C:\Temp\ws"):
            code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", unc, "--report-id", "post_20261106_v1")
            self.assertEqual((code, out), (1, ""), msg=unc)
            self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")
            self.assertNotIn("server", err)

        ws = self._prepare_workspace("ws_trav")
        for bad_id in ("../other", "a/b", "a\\b", "", "bad id"):
            code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws), "--report-id", bad_id)
            self.assertEqual((code, out), (1, ""), msg=repr(bad_id))
            self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_windows_ntfs_junctions_rejected_cleanly(self):
        def make_junction(link: Path, target: Path):
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        real_ws = self._prepare_workspace("real_ws_for_junc")

        # 1. Workspace itself is an NTFS junction
        j_ws = self.root / "junc_ws"
        make_junction(j_ws, real_ws)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(j_ws), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

        # 2. reports/ directory is an NTFS junction
        ws_j_rep = self.root / "ws_junc_reports"
        shutil.copytree(real_ws, ws_j_rep)
        ext_reports = self.root / "ext_reports"
        shutil.move(str(ws_j_rep / "reports"), str(ext_reports))
        make_junction(ws_j_rep / "reports", ext_reports)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_j_rep), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

        # 3. raw/ directory is an NTFS junction (raw file behind junction)
        ws_j_raw = self.root / "ws_junc_raw"
        shutil.copytree(real_ws, ws_j_raw)
        ext_raw = self.root / "ext_raw"
        shutil.move(str(ws_j_raw / "raw"), str(ext_raw))
        make_junction(ws_j_raw / "raw", ext_raw)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_j_raw), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")

        # 4. market.db replaced by an NTFS junction
        ws_j_db = self.root / "ws_junc_db"
        shutil.copytree(real_ws, ws_j_db)
        (ws_j_db / "market.db").unlink()
        dummy_dir = self.root / "dummy_db_target"
        dummy_dir.mkdir()
        make_junction(ws_j_db / "market.db", dummy_dir)
        code, out, err = _run_cli("inspect-session-brief-conflicts", "--workspace", str(ws_j_db), "--report-id", "post_20261106_v1")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "session_brief_conflicts_invalid")


if __name__ == "__main__":
    unittest.main()
