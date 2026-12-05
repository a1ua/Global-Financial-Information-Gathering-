"""Independent adversarial QA tests for Batch58 NLP-03 (clustering, conflict, ledger, CLI)."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from fractions import Fraction
import argparse
import getopt
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.ops.candidate_snapshot import freeze_candidate_snapshot, replay_candidate_snapshot
from market_intel.pipeline.process import cluster as clu
from market_intel.pipeline.process.extract import run_extraction_candidates
from market_intel.review.protocol import validate_frozen_prediction
from market_intel import store as market_store

T0 = "2026-12-05T08:00:00Z"
T1 = "2026-12-05T09:00:00Z"
T2 = "2026-12-05T10:00:00Z"
T3 = "2026-12-05T11:00:00Z"
T4 = "2026-12-05T12:00:00Z"
CANARY = "CANARY_SECRET_TOKEN_B58_DO_NOT_ECHO"


class _StrictNoEnv(dict):
    def _boom(self, *a, **k):
        raise AssertionError("forbidden os.environ access")
    __getitem__ = __contains__ = get = keys = items = values = __iter__ = _boom


class _StrSub(str):
    pass


class _IntSub(int):
    pass


class _DictSub(dict):
    pass


class _ListSub(list):
    pass


def _rehash(payload, key):
    out = deepcopy(payload)
    out.pop(key, None)
    out[key] = payload_sha256(out)
    return out


def _bundle(
    tag, *, event_id=None, version=1, supersedes=None, raw_id=None, ev_id=None,
    title="Fed holds rate steady", body="Fed holds rate steady in December statement.",
    category="macro", markets=("US",), entities=None, relation="supports",
    is_synthetic=False, policy=None, avail=T1, ev_avail=None, evi_avail=None, norm="norm-v1",
):
    if policy is None:
        policy = "full_text_fixture" if is_synthetic else "full_text"
    if policy == "metadata_only":
        body = title
        relation = "reports"
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    eid = event_id or f"ev_{tag}"
    vid = f"evv_{tag}"
    rid = raw_id or f"raw_{tag}"
    evi = ev_id or f"evi_{tag}"
    ent = [{"name": "Federal Reserve", "code": "FED", "type": "institution"}] if entities is None else entities
    method = "fixture" if is_synthetic else "rule"
    quality = "metadata_only" if policy == "metadata_only" else ("validated_fixture" if is_synthetic else "structurally_valid")
    return {
        "raw": {
            "schema_version": "raw-item/0.1", "raw_item_id": rid, "supersedes_raw_item_id": None,
            "source_id": "fed_press", "source_config_version": "cfg_v1", "source_tier": "primary",
            "storage_policy": policy, "source_item_key": f"item-{tag}",
            "original_url": f"https://example.org/{tag}", "canonical_url": f"https://example.org/{tag}",
            "title": title, "normalized_text": body, "normalization_version": norm,
            "content_sha256": digest, "content_ref": f"raw/{digest}.txt",
            "source_time_text": "2026-12-05T07:55:00Z", "source_timezone": "UTC",
            "source_time_precision": "second", "time_parse_status": "parsed",
            "source_published_at": "2026-12-05T07:55:00Z", "source_published_date": "2026-12-05",
            "first_seen_at": avail, "fetched_at": avail, "persisted_at": avail, "available_at": avail,
            "is_synthetic": is_synthetic,
        },
        "event": {
            "schema_version": "event-version/0.1", "event_id": eid, "event_version_id": vid,
            "version": version, "supersedes_event_version_id": supersedes, "title": title,
            "fact_summary": body, "category": category, "markets": list(markets), "entities": ent,
            "extraction_method": method, "extraction_quality": quality, "extractor_version": "ext_v1",
            "processed_at": ev_avail or avail, "available_at": ev_avail or avail,
            "input_raw_item_ids": [rid], "evidence_ids": [evi], "is_synthetic": is_synthetic,
        },
        "evidence": {
            "schema_version": "evidence/0.1", "evidence_id": evi, "event_version_id": vid,
            "raw_item_id": rid, "relation": relation, "claim_key": "fact_summary",
            "quote": body, "normalization_version": norm,
            "locator": {"field": "normalized_text", "offset_unit": "unicode_code_point", "start": 0, "end": len(body)},
            "validation_status": "exact_quote_match", "available_at": evi_avail or avail,
            "is_synthetic": is_synthetic,
        },
    }


def _junction(link: Path, target: Path):
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"mklink /J failed: {res.stdout} {res.stderr}")


class TestBatch58NLP03QA(unittest.TestCase):
    def _sample_snapshot(self):
        b1 = _bundle("a1", title="Rate path", body="Body A1")
        b2 = _bundle("b1", title="Rate path", body="Body B1", relation="contradicts")
        adj = [{"event_version_ids": ["evv_b1", "evv_a1"], "decision": "same_event",
                "adjudicator": "human", "decided_at": T2}]
        return [b1, b2], adj, clu.build_event_cluster_snapshot(
            [b1, b2], cutoff=T2, cluster_version_id="clu_v1", adjudications=adj,
        )

    def test_01_exports_field_counts_and_strict_typing(self):
        for name in (
            "plan_synthetic_event_clusters", "evaluate_synthetic_event_clusters", "adjudicate_synthetic_event_clusters",
            "CLUSTER_SNAPSHOT_SCHEMA", "CLUSTER_RULES_VERSION", "ADJUDICATION_DECISIONS", "ADJUDICATOR_KINDS",
            "AMBIGUOUS_CANDIDATE_REASONS", "CLUSTER_EVALUATION_SCHEMA", "CLUSTER_RECORD_SCHEMA",
            "CLUSTER_LEDGER_VERIFICATION_SCHEMA", "CLUSTER_LEDGER_FILENAME",
            "validate_event_cluster_snapshot", "build_event_cluster_snapshot",
            "build_event_cluster_snapshot_from_extraction", "validate_cluster_evaluation_report",
            "evaluate_cluster_snapshot", "validate_cluster_snapshot_record", "validate_cluster_ledger_verification",
            "commit_cluster_snapshot", "verify_cluster_snapshot_ledger", "read_cluster_snapshot",
            "list_cluster_snapshot_chain",
        ):
            self.assertTrue(hasattr(clu, name), f"missing export {name}")
        bundles, adj, snap = self._sample_snapshot()
        b_copy, a_copy = deepcopy(bundles), deepcopy(adj)
        with patch.object(os, "environ", _StrictNoEnv()):
            snap2 = clu.build_event_cluster_snapshot(bundles, cutoff=T2, cluster_version_id="clu_v1", adjudications=adj)
            clu.validate_event_cluster_snapshot(snap2)
            ev = clu.evaluate_cluster_snapshot(snap2, [{"event_version_ids": ["evv_a1", "evv_b1"], "same_event": True}])
            clu.validate_cluster_evaluation_report(ev)
        self.assertEqual((bundles, adj), (b_copy, a_copy))
        self.assertEqual(len(snap), 25)
        self.assertEqual(len(snap["source_provenance"]), 4)
        self.assertEqual(len(snap["members"][0]), 14)
        self.assertEqual(len(snap["clusters"][0]), 14)
        self.assertEqual(len(snap["ambiguous_pairs"][0]), 3)
        self.assertEqual(len(snap["adjudications"][0]), 5)
        self.assertEqual(len(snap["conflicts"][0]), 7)
        self.assertEqual(len(ev), 13)
        self.assertEqual(len(ev["exact_rules_metrics"]), 10)
        self.assertEqual(len(ev["final_clusters_metrics"]), 10)
        self.assertEqual(len(ev["ambiguous_queue_coverage"]), 5)
        rec = {"schema_version": clu.CLUSTER_RECORD_SCHEMA, "cluster_version_id": snap["cluster_version_id"],
               "snapshot_sha256": snap["snapshot_sha256"], "idempotent_replay": False, "snapshot": snap}
        ver = {"schema_version": clu.CLUSTER_LEDGER_VERIFICATION_SCHEMA, "status": "verified", "read_only": True,
               "network_called": False, "model_called": False, "db_schema_version": 1, "snapshots_count": 1,
               "roots_count": 1, "revisions_count": 0, "total_clusters_count": 1, "total_conflicts_count": 1,
               "synthetic_snapshots_count": 0, "non_synthetic_snapshots_count": 1}
        self.assertEqual((len(rec), len(ver)), (5, 13))
        with patch.object(os, "environ", _StrictNoEnv()):
            clu.validate_cluster_snapshot_record(rec)
            clu.validate_cluster_ledger_verification(ver)
        for obj, fn, key in (
            (snap, clu.validate_event_cluster_snapshot, "snapshot_sha256"),
            (ev, clu.validate_cluster_evaluation_report, "report_sha256"),
            (rec, clu.validate_cluster_snapshot_record, None),
            (ver, clu.validate_cluster_ledger_verification, None),
        ):
            extra = deepcopy(obj); extra["extra"] = 1
            dropped = deepcopy(obj); dropped.pop(next(iter(dropped)))
            for bad in (extra, dropped, _DictSub(obj)):
                with self.assertRaises(ValueError) as ctx:
                    fn(bad)
                self.assertNotIn(CANARY, str(ctx.exception))
        # Strict typing: bool/IntSub/StrSub/ListSub/non-ASCII/lone surrogate/control char + zero canary echo
        for mutate in (
            lambda s: s.__setitem__("members_count", True),
            lambda s: s.__setitem__("members_count", _IntSub(s["members_count"])),
            lambda s: s.__setitem__("cluster_version_id", _StrSub(s["cluster_version_id"])),
            lambda s: s.__setitem__("cluster_version_id", f"{CANARY}_中文"),
            lambda s: s.__setitem__("cluster_version_id", "bad\ud800id"),
            lambda s: s.__setitem__("cutoff", "2026-12-05T10:00:0\u0660Z"),
            lambda s: s.__setitem__("members", _ListSub(s["members"])),
            lambda s: s["members"][0].__setitem__("event_id", "bad\x07id"),
        ):
            t = deepcopy(snap)
            mutate(t)
            with self.assertRaises(ValueError) as ctx:
                clu.validate_event_cluster_snapshot(t)
            self.assertEqual(str(ctx.exception), "cluster_snapshot_invalid")
            self.assertNotIn(CANARY, str(ctx.exception))
        # Also test strict typing on evaluation report & verification
        for bad_ev in (
            {**ev, "labeled_pairs_count": True},
            {**ev, "labeled_pairs_count": _IntSub(1)},
            {**ev, "cluster_version_id": _StrSub(ev["cluster_version_id"])},
            {**ev, "cutoff": _StrSub(ev["cutoff"])},
        ):
            with self.assertRaises(ValueError):
                clu.validate_cluster_evaluation_report(bad_ev)
        for bad_ver in ({**ver, "db_schema_version": True}, {**ver, "snapshots_count": _IntSub(1)}):
            with self.assertRaises(ValueError):
                clu.validate_cluster_ledger_verification(bad_ver)

    def test_02_bidirectional_contract_invariants(self):
        _, _, snap = self._sample_snapshot()
        # 1. Tamper snapshot_sha256 without rehash
        bad_hash = deepcopy(snap)
        bad_hash["snapshot_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            clu.validate_event_cluster_snapshot(bad_hash)

        # 2. Rehashed bidirectional tamper cases on event-cluster-snapshot/0.1
        def assert_rehash_rejected(mutator):
            t = deepcopy(snap)
            mutator(t)
            t = _rehash(t, "snapshot_sha256")
            with self.assertRaises(ValueError):
                clu.validate_event_cluster_snapshot(t)

        # cluster_id / event_family_id mismatch
        assert_rehash_rejected(lambda s: s["clusters"][0].__setitem__("cluster_id", "clu_" + "a" * 16))
        assert_rehash_rejected(lambda s: s["clusters"][0].__setitem__("event_family_id", "efam_" + "b" * 16))
        # members/clusters disjoint partition broken (drop member from cluster)
        assert_rehash_rejected(lambda s: s["clusters"][0].__setitem__("member_event_version_ids", ["evv_a1"]))
        # supporting/reporting/contradicting union broken
        assert_rehash_rejected(lambda s: s["clusters"][0].__setitem__("contradicting_evidence_ids", []))
        # has_conflict <=> conflicts broken
        assert_rehash_rejected(lambda s: (s["conflicts"].clear(), s.__setitem__("conflicts_count", 0)))
        assert_rehash_rejected(lambda s: s["clusters"][0].__setitem__("has_conflict", False))
        # exact_duplicate_links_count mismatch
        assert_rehash_rejected(lambda s: s.__setitem__("exact_duplicate_links_count", 1))
        # adjudications <-> ambiguous_pairs status mismatch
        assert_rehash_rejected(lambda s: s["ambiguous_pairs"][0].__setitem__("status", "unadjudicated"))
        # different_event forbidden in same cluster (tamper decision to different_event while keeping single cluster)
        assert_rehash_rejected(lambda s: (
            s["adjudications"][0].__setitem__("decision", "different_event"),
            s["ambiguous_pairs"][0].__setitem__("status", "different_event"),
            s["clusters"][0].__setitem__("adjudicated_same_event_links", []),
        ))
        # data_status <-> is_synthetic / mixed_test_data mismatch
        assert_rehash_rejected(lambda s: s.__setitem__("is_synthetic", True))
        assert_rehash_rejected(lambda s: s.__setitem__("mixed_test_data", True))
        assert_rehash_rejected(lambda s: s.__setitem__("data_status", "synthetic"))
        # source_provenance <-> source_mode mismatch
        assert_rehash_rejected(lambda s: s["source_provenance"].__setitem__("replay_sha256", "a" * 64))
        assert_rehash_rejected(lambda s: s.__setitem__("source_mode", "extraction_overlay"))
        assert_rehash_rejected(lambda s: s.__setitem__("excluded_not_accepted_count", 1))
        # same_event required in same cluster: tamper split clusters while keeping same_event
        b1 = _bundle("x1", title="Same T", body="B1")
        b2 = _bundle("x2", title="Same T", body="B2")
        s_unadj = clu.build_event_cluster_snapshot([b1, b2], cutoff=T2, cluster_version_id="clu_u")
        tampered_split = deepcopy(s_unadj)
        tampered_split["ambiguous_pairs"][0]["status"] = "same_event"
        tampered_split["adjudications"] = [{
            "event_version_ids": ["evv_x1", "evv_x2"], "decision": "same_event", "adjudicator": "human",
            "decided_at": T2, "member_bundle_sha256s": [m["bundle_sha256"] for m in tampered_split["members"]],
        }]
        tampered_split["adjudications_count"] = 1
        with self.assertRaises(ValueError):
            clu.validate_event_cluster_snapshot(_rehash(tampered_split, "snapshot_sha256"))

        # 3. Rehashed tamper on cluster-evaluation-report/0.1, record/0.1, ledger-verification/0.1
        ev = clu.evaluate_cluster_snapshot(snap, [{"event_version_ids": ["evv_a1", "evv_b1"], "same_event": True}])
        bad_ev = deepcopy(ev); bad_ev["report_sha256"] = "1" * 64
        with self.assertRaises(ValueError):
            clu.validate_cluster_evaluation_report(bad_ev)
        bad_cov = deepcopy(ev); bad_cov["ambiguous_queue_coverage"]["uncovered_exact_fn_count"] = 1
        with self.assertRaises(ValueError):
            clu.validate_cluster_evaluation_report(_rehash(bad_cov, "report_sha256"))
        bad_rec = {"schema_version": clu.CLUSTER_RECORD_SCHEMA, "cluster_version_id": "wrong_id",
                   "snapshot_sha256": snap["snapshot_sha256"], "idempotent_replay": False, "snapshot": snap}
        with self.assertRaises(ValueError):
            clu.validate_cluster_snapshot_record(bad_rec)
        for bad_ver in (
            {"schema_version": clu.CLUSTER_LEDGER_VERIFICATION_SCHEMA, "status": "verified", "read_only": True,
             "network_called": False, "model_called": False, "db_schema_version": 1, "snapshots_count": 2,
             "roots_count": 1, "revisions_count": 0, "total_clusters_count": 1, "total_conflicts_count": 0,
             "synthetic_snapshots_count": 0, "non_synthetic_snapshots_count": 2},
            {"schema_version": clu.CLUSTER_LEDGER_VERIFICATION_SCHEMA, "status": "verified", "read_only": True,
             "network_called": False, "model_called": False, "db_schema_version": 1, "snapshots_count": 1,
             "roots_count": 1, "revisions_count": 0, "total_clusters_count": 1, "total_conflicts_count": 2,
             "synthetic_snapshots_count": 0, "non_synthetic_snapshots_count": 1},
        ):
            with self.assertRaises(ValueError):
                clu.validate_cluster_ledger_verification(bad_ver)

    def test_03_exact_dedup_synthetic_isolation_and_ambiguous_candidates(self):
        # Exact dedup across distinct event_ids sharing (is_synthetic, category, sorted(markets), norm, content_sha256)
        r1 = _bundle("r1", title="CPI release", body="Exact CPI text", markets=("US", "GLOBAL"),
                     entities=[{"name": "BLS", "code": "BLS", "type": "institution"}])
        r2 = _bundle("r2", title="CPI copy", body="Exact CPI text", markets=("GLOBAL", "US"),
                     entities=[{"name": "BLS", "code": "BLS", "type": "institution"}])
        # Identical body/title/entities but synthetic -> MUST NEVER mix with r1/r2
        s1 = _bundle("s1", title="CPI release", body="Exact CPI text", markets=("US", "GLOBAL"),
                     entities=[{"name": "BLS", "code": "BLS", "type": "institution"}], is_synthetic=True)
        # Same title, different body, no shared entity -> identical_title_different_content
        r3 = _bundle("r3", title="CPI release", body="Different CPI text", markets=("US", "GLOBAL"),
                     entities=[{"name": "OtherOrg", "code": None, "type": "institution"}])
        # Different title, shared entity via fallback name (code=None) -> shared_entity_same_scope
        r4 = _bundle("r4", title="Another title", body="Fallback entity text", markets=("US", "GLOBAL"),
                     entities=[{"name": "OtherOrg", "code": None, "type": "institution"}])
        # Both title AND shared entity code with r1/r2 -> sorted both reasons
        r5 = _bundle("r5", title="CPI release", body="Both reasons body", markets=("US", "GLOBAL"),
                     entities=[{"name": "Bureau", "code": "BLS", "type": "institution"}])
        # After cutoff -> excluded_after_cutoff_count
        r_late = _bundle("late", title="CPI release", body="Late body", markets=("US", "GLOBAL"), avail=T3)
        bundles = [r5, r_late, s1, r2, r4, r3, r1]

        # include_synthetic=False skips s1
        real_only = clu.build_event_cluster_snapshot(bundles, cutoff=T2, cluster_version_id="clu_real")
        self.assertEqual(real_only["data_status"], "real")
        self.assertFalse(real_only["is_synthetic"])
        self.assertFalse(real_only["mixed_test_data"])
        self.assertEqual(real_only["excluded_synthetic_count"], 1)
        self.assertEqual(real_only["excluded_after_cutoff_count"], 1)
        self.assertEqual(real_only["exact_duplicate_links_count"], 1)
        # Deterministic regardless of input order
        real_rev = clu.build_event_cluster_snapshot(list(reversed(bundles)), cutoff=T2, cluster_version_id="clu_real")
        self.assertEqual(real_only, real_rev)

        # include_synthetic=True produces mixed snapshot with strict isolation
        mixed = clu.build_event_cluster_snapshot(bundles, cutoff=T2, cluster_version_id="clu_mix", include_synthetic=True)
        self.assertEqual(mixed["data_status"], "mixed")
        self.assertFalse(mixed["is_synthetic"])
        self.assertTrue(mixed["mixed_test_data"])
        self.assertEqual(mixed["excluded_synthetic_count"], 0)
        # s1 is isolated in its own synthetic cluster and never appears in any exact link or ambiguous pair with real
        s1_clusters = [c for c in mixed["clusters"] if "evv_s1" in c["member_event_version_ids"]]
        self.assertEqual(len(s1_clusters), 1)
        self.assertEqual(s1_clusters[0]["member_event_version_ids"], ["evv_s1"])
        self.assertTrue(s1_clusters[0]["is_synthetic"])
        amb_map = {tuple(p["event_version_ids"]): p["candidate_reasons"] for p in mixed["ambiguous_pairs"]}
        self.assertNotIn(("evv_r1", "evv_r2"), amb_map)  # exact-group pair excluded from ambiguous_pairs
        for pair in amb_map:
            self.assertNotIn("evv_s1", pair)
        self.assertEqual(amb_map[("evv_r1", "evv_r3")], ["identical_title_different_content"])
        self.assertEqual(amb_map[("evv_r3", "evv_r4")], ["shared_entity_same_scope"])
        self.assertEqual(amb_map[("evv_r1", "evv_r5")], ["identical_title_different_content", "shared_entity_same_scope"])

    def test_04_adjudication_anti_lookahead_progression_and_conflicts(self):
        # Multi-version same event_id (ev_m v1 + v2) + cross-event progression + conflict + needs_more_evidence
        m_v1 = _bundle("m_v1", event_id="ev_m", version=1, title="Rate move", body="Initial hike report",
                       relation="supports", avail=T1)
        m_v2 = _bundle("m_v2", event_id="ev_m", version=2, supersedes="evv_m_v1", title="Rate move",
                       body="Updated hike report", relation="reports", avail=T2)
        p1 = _bundle("p1", event_id="ev_p", title="Rate move", body="Followup confirmation",
                     relation="contradicts", avail=T2)
        u1 = _bundle("u1", event_id="ev_u", title="Rate move", body="Ambiguous rumor", relation="reports", avail=T2)
        c1 = _bundle("c1", event_id="ev_c", title="Rate move", body="Distinct meeting", relation="supports", avail=T2)
        bundles = [m_v1, m_v2, p1, u1, c1]

        # Valid adjudications: progression_followup + needs_more_evidence + different_event
        adjs = [
            {"event_version_ids": ["evv_p1", "evv_m_v1"], "decision": "progression_followup",
             "adjudicator": "human", "decided_at": T3},
            {"event_version_ids": ["evv_m_v2", "evv_u1"], "decision": "needs_more_evidence",
             "adjudicator": "adjudicator_offline", "decided_at": T3},
            {"event_version_ids": ["evv_m_v1", "evv_c1"], "decision": "different_event",
             "adjudicator": "rule_override", "decided_at": T3},
        ]
        snap = clu.build_event_cluster_snapshot(bundles, cutoff=T3, cluster_version_id="clu_adj1", adjudications=adjs)
        clu.validate_event_cluster_snapshot(snap)
        # Main cluster preserves ALL versions of ev_m AND ev_p + all 3 evidence relations + explicit conflict
        main = [c for c in snap["clusters"] if "evv_m_v1" in c["member_event_version_ids"]][0]
        self.assertEqual(main["member_event_version_ids"], ["evv_m_v1", "evv_m_v2", "evv_p1"])
        self.assertEqual(main["member_event_ids"], ["ev_m", "ev_p"])
        self.assertEqual(main["supporting_evidence_ids"], ["evi_m_v1"])
        self.assertEqual(main["reporting_evidence_ids"], ["evi_m_v2"])
        self.assertEqual(main["contradicting_evidence_ids"], ["evi_p1"])
        self.assertEqual(main["progression_links"], [["evv_m_v1", "evv_p1"]])
        self.assertTrue(main["has_conflict"])
        self.assertIn(["evv_m_v2", "evv_u1"], main["unresolved_ambiguous_links"])
        # u1 stays unmerged and also records unresolved link
        u_clu = [c for c in snap["clusters"] if "evv_u1" in c["member_event_version_ids"]][0]
        self.assertEqual(u_clu["member_event_version_ids"], ["evv_u1"])
        self.assertIn(["evv_m_v2", "evv_u1"], u_clu["unresolved_ambiguous_links"])
        # Top-level conflicts preserves unresolved contradiction
        self.assertEqual(snap["conflicts_count"], 1)
        self.assertEqual(snap["conflicts"][0]["resolution_status"], "preserved_unresolved")
        self.assertEqual(snap["conflicts"][0]["contradicting_evidence_ids"], ["evi_p1"])

        # Anti-lookahead & retro-time adjudication rejections
        for bad_adj in (
            [{"event_version_ids": ["evv_m_v1", "evv_p1"], "decision": "same_event",
              "adjudicator": "human", "decided_at": T4}],  # decided_at > cutoff(T3)
            [{"event_version_ids": ["evv_m_v1", "evv_p1"], "decision": "same_event",
              "adjudicator": "human", "decided_at": T1}],  # decided_at < max(avail(T1, T2))
            [{"event_version_ids": ["evv_m_v1", "evv_m_v2"], "decision": "same_event",
              "adjudicator": "human", "decided_at": T3}],  # same event_id (not ambiguous)
            [{"event_version_ids": ["evv_m_v1", "evv_p1"], "decision": "same_event",
              "adjudicator": "human", "decided_at": T3},
             {"event_version_ids": ["evv_p1", "evv_m_v1"], "decision": "same_event",
              "adjudicator": "human", "decided_at": T3}],  # duplicate pair
        ):
            with self.assertRaises(ValueError) as ctx:
                clu.build_event_cluster_snapshot(bundles, cutoff=T3, cluster_version_id="clu_bad", adjudications=bad_adj)
            self.assertEqual(str(ctx.exception), "cluster_snapshot_invalid")

        # Adjudicating an exact-group pair or non-ambiguous pair is rejected
        ex1 = _bundle("ex1", title="Same", body="Identical")
        ex2 = _bundle("ex2", title="Same", body="Identical")
        diff = _bundle("df1", title="Unrelated", body="Other", category="company",
                       entities=[{"name": "XYZ", "code": "XYZ", "type": "stock"}])
        for bad_pair in (["evv_ex1", "evv_ex2"], ["evv_ex1", "evv_df1"]):
            with self.assertRaises(ValueError) as ctx:
                clu.build_event_cluster_snapshot(
                    [ex1, ex2, diff], cutoff=T3, cluster_version_id="clu_nonamb",
                    adjudications=[{"event_version_ids": bad_pair, "decision": "same_event",
                                    "adjudicator": "human", "decided_at": T3}],
                )
            self.assertEqual(str(ctx.exception), "cluster_snapshot_invalid")

        # Transitive contradiction: A==B, B==C, A!=C => cluster_adjudication_contradiction
        a = _bundle("ta", title="Shared", body="Body A")
        b = _bundle("tb", title="Shared", body="Body B")
        c = _bundle("tc", title="Shared", body="Body C")
        contra = [
            {"event_version_ids": ["evv_ta", "evv_tb"], "decision": "same_event", "adjudicator": "human", "decided_at": T2},
            {"event_version_ids": ["evv_tb", "evv_tc"], "decision": "progression_followup", "adjudicator": "human", "decided_at": T2},
            {"event_version_ids": ["evv_ta", "evv_tc"], "decision": "different_event", "adjudicator": "human", "decided_at": T2},
        ]
        with self.assertRaises(ValueError) as ctx:
            clu.build_event_cluster_snapshot([a, b, c], cutoff=T2, cluster_version_id="clu_contra", adjudications=contra)
        self.assertEqual(str(ctx.exception), "cluster_adjudication_contradiction")

    def test_05_extraction_overlay_and_rev01_handoff(self):
        from datetime import datetime, timezone
        from market_intel.pipeline.process import extract as ext_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            db_path = ws / "market.db"
            b_real_acc = _bundle("r_acc", title="GDP beat", body="GDP grew 3.2 percent in Q3.", avail=T1)
            b_real_rej = _bundle("r_rej", title="CPI note", body="CPI rose 0.2 percent.", avail=T1)
            b_syn_acc = _bundle("s_acc", title="GDP beat", body="Synthetic GDP note.", is_synthetic=True, avail=T1)
            with closing(market_store.connect(db_path)) as db:
                for b in (b_real_acc, b_real_rej, b_syn_acc):
                    raw_file = ws / b["raw"]["content_ref"]
                    raw_file.parent.mkdir(parents=True, exist_ok=True)
                    raw_file.write_text(b["raw"]["normalized_text"], encoding="utf-8")
                    market_store.insert_immutable(db, "raw_items", "raw_item_id", b["raw"])
                    market_store.insert_immutable(db, "event_versions", "event_version_id", b["event"])
                    market_store.insert_immutable(db, "evidence", "evidence_id", b["evidence"])
                    db.execute("INSERT INTO availability_receipts VALUES (?,?)", (b["event"]["event_version_id"], T1))
                db.commit()
            snap_dir = root / "snap"
            replay_dir = root / "replay"
            freeze_candidate_snapshot(ws, snap_dir, cutoff=T2, max_candidates=5, include_synthetic=True)
            replay_candidate_snapshot(ws, snap_dir / "candidate-manifest.json", replay_dir)
            result_path = root / "extract-result.json"

            def offline_transport(request, timeout):
                if request["input"]["raw_item_id"] == "raw_r_rej":
                    wire = {
                        "abstain": True, "abstain_reason": "insufficient_evidence",
                        "title": "", "fact_summary": "", "quote": "",
                        "category": "other", "markets": [], "entities": [],
                        "relation": "reports", "claim_key": "fact_summary",
                    }
                    return ext_mod.ModelResponse(canonical_json(wire), 10, 5)
                return ext_mod._mock_response(request, timeout)

            run_extraction_candidates(
                replay_dir, ws, mode="mock", max_items=3, output_path=result_path,
                transport=offline_transport, clock=lambda: datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc),
                run_id="run_b58_qa",
            )
            # executed_at (T2) > cutoff (T1) -> anti-lookahead excludes all selected items
            early = clu.build_event_cluster_snapshot_from_extraction(
                replay_dir, result_path, cutoff=T1, cluster_version_id="clu_ext_early",
            )
            self.assertEqual(early["data_status"], "empty")
            self.assertEqual(early["members_count"], 0)
            self.assertEqual(early["excluded_after_cutoff_count"], 3)

            # cutoff == T2, include_synthetic=False -> 1 accepted real, 1 rejected, 1 synthetic skipped
            overlay = clu.build_event_cluster_snapshot_from_extraction(
                replay_dir, result_path, cutoff=T2, cluster_version_id="clu_ext_v1", include_synthetic=False,
            )
            clu.validate_event_cluster_snapshot(overlay)
            self.assertEqual(overlay["source_mode"], "extraction_overlay")
            self.assertEqual(overlay["members_count"], 1)
            self.assertEqual(overlay["excluded_not_accepted_count"], 1)
            self.assertEqual(overlay["excluded_synthetic_count"], 1)
            self.assertEqual(overlay["source_provenance"]["extraction_run_id"], "run_b58_qa")

            # Direct REV-01 handoff via validate_frozen_prediction
            cluster = overlay["clusters"][0]
            prediction = {
                "schema_version": "frozen-prediction/0.1", "rules_version": "rev01-prediction-freeze/0.1",
                "prediction_id": "pred_b58_1", "prediction_family_id": "pfam_b58_1",
                "event_family_id": cluster["event_family_id"], "cluster_version_id": overlay["cluster_version_id"],
                "supersedes_prediction_id": None, "evaluation_protocol_id": "proto_v1",
                "calendar_snapshot_id": "cal_v1", "model_call_id": None, "created_at": T3,
                "evidence_cutoff": overlay["cutoff"], "event_version_ids": cluster["member_event_version_ids"],
                "evidence_ids": cluster["member_evidence_ids"], "counter_evidence": cluster["contradicting_evidence_ids"],
                "target_instrument_id": "US_SPY", "benchmark_instrument_id": None,
                "direction_basis": "absolute_return", "direction": "positive", "judgment_confidence": "medium",
                "reasoning": "GDP upside surprise.", "abstention_reason": None,
                "evaluation_protocol_sha256": "a" * 64, "calendar_snapshot_sha256": "b" * 64,
                "input_manifest_sha256": overlay["source_provenance"]["input_manifest_sha256"],
                "is_synthetic": False,
            }
            validate_frozen_prediction(prediction)

    def test_06_exact_fraction_fp_fn_evaluation(self):
        # Construct 7 bundles in same scope:
        # e1, e2, e3, e4 share identical body -> exact group of 4 (6 unordered pairs: 1 TP + 5 FP!)
        # a1, a2 share title with e1 (ambiguous with e1..e4), different bodies; a3 is unrelated (uncovered FN)
        e = [_bundle(f"e{i}", title="Common T", body="Identical Body",
                     entities=[{"name": "OrgA", "code": "ORGA", "type": "institution"}]) for i in range(1, 5)]
        a1 = _bundle("a1", title="Common T", body="Body A1",
                     entities=[{"name": "OrgA", "code": "ORGA", "type": "institution"}])
        a2 = _bundle("a2", title="Common T", body="Body A2",
                     entities=[{"name": "OrgA", "code": "ORGA", "type": "institution"}])
        a3 = _bundle("a3", title="Different T", body="Body A3", category="company",
                     entities=[{"name": "OrgZ", "code": "ORGZ", "type": "stock"}])
        bundles = e + [a1, a2, a3]
        # Adjudicate (e1, a1) as same_event so final clusters resolve 1 exact FN!
        snap = clu.build_event_cluster_snapshot(
            bundles, cutoff=T2, cluster_version_id="clu_eval1",
            adjudications=[{"event_version_ids": ["evv_e1", "evv_a1"], "decision": "same_event",
                            "adjudicator": "human", "decided_at": T2}],
        )
        # Labels designed for exact_rules: tp=1, fp=5, fn=6 (4 covered by ambiguous queue + 2 uncovered) + 1 TN in queue
        labels = [
            # Exact group (6 pairs): 1 TP + 5 FP
            {"event_version_ids": ["evv_e1", "evv_e2"], "same_event": True},
            {"event_version_ids": ["evv_e1", "evv_e3"], "same_event": False},
            {"event_version_ids": ["evv_e1", "evv_e4"], "same_event": False},
            {"event_version_ids": ["evv_e2", "evv_e3"], "same_event": False},
            {"event_version_ids": ["evv_e2", "evv_e4"], "same_event": False},
            {"event_version_ids": ["evv_e3", "evv_e4"], "same_event": False},
            # Exact FN (6 pairs): 4 in ambiguous_pairs (e1-a1, e2-a1, e3-a1, e4-a1), 2 uncovered (e1-a3, e2-a3)
            {"event_version_ids": ["evv_e1", "evv_a1"], "same_event": True},
            {"event_version_ids": ["evv_e2", "evv_a1"], "same_event": True},
            {"event_version_ids": ["evv_e3", "evv_a1"], "same_event": True},
            {"event_version_ids": ["evv_e4", "evv_a1"], "same_event": True},
            {"event_version_ids": ["evv_e1", "evv_a3"], "same_event": True},
            {"event_version_ids": ["evv_e2", "evv_a3"], "same_event": True},
            # Exact TN in ambiguous_pairs (different_event_ambiguous_pairs_count == 1)
            {"event_version_ids": ["evv_e1", "evv_a2"], "same_event": False},
        ]
        rep = clu.evaluate_cluster_snapshot(snap, labels)
        clu.validate_cluster_evaluation_report(rep)
        ex = rep["exact_rules_metrics"]
        self.assertEqual((ex["true_positive"], ex["false_positive"], ex["false_negative"], ex["true_negative"]),
                         (1, 5, 6, 1))
        # Direct Fraction F1 (2/13 -> 1538) differs from harmonic mean of rounded P(1667) & R(1429) (= 1539)!
        self.assertEqual(ex["precision_bps"], round(Fraction(1, 6) * 10000))  # 1667
        self.assertEqual(ex["recall_bps"], round(Fraction(1, 7) * 10000))     # 1429
        self.assertEqual(ex["f1_bps"], 1538)
        self.assertEqual(len(ex["false_positive_pairs"]), 5)
        self.assertEqual(len(ex["false_negative_pairs"]), 6)
        # Final clusters merged a1 into exact group -> 4 FNs resolved (tp=5, fp=5, fn=2, tn=1)
        fnm = rep["final_clusters_metrics"]
        self.assertEqual((fnm["true_positive"], fnm["false_positive"], fnm["false_negative"], fnm["true_negative"]),
                         (5, 5, 2, 1))
        self.assertEqual(fnm["false_negative_pairs"], [["evv_a3", "evv_e1"], ["evv_a3", "evv_e2"]])
        cov = rep["ambiguous_queue_coverage"]
        self.assertEqual(cov["exact_fn_total"], 6)
        self.assertEqual(cov["covered_by_ambiguous_queue_count"], 4)
        self.assertEqual(cov["uncovered_exact_fn_count"], 2)
        self.assertEqual(cov["different_event_ambiguous_pairs_count"], 1)
        # No float values anywhere in report
        def assert_no_float(v):
            self.assertIsNot(type(v), float)
            if isinstance(v, dict):
                for x in v.values(): assert_no_float(x)
            elif isinstance(v, list):
                for x in v: assert_no_float(x)
        assert_no_float(rep)

        # Zero-denominator None (empty labels) + banker's rounding (.5 half-to-even check: 1/32 -> 312, 3/32 -> 938)
        empty_rep = clu.evaluate_cluster_snapshot(snap, [])
        clu.validate_cluster_evaluation_report(empty_rep)
        for m in (empty_rep["exact_rules_metrics"], empty_rep["final_clusters_metrics"]):
            self.assertIsNone(m["precision_bps"])
            self.assertIsNone(m["recall_bps"])
            self.assertIsNone(m["f1_bps"])
        self.assertEqual(clu._cluster_evaluation_bps(1, 31, 0)["precision_bps"], 312)
        self.assertEqual(clu._cluster_evaluation_bps(3, 29, 0)["precision_bps"], 938)

        # Invalid labels rejected: same event_id, unknown version, duplicate [a,b]/[b,a], non-bool same_event
        mv1 = _bundle("mv1", event_id="ev_same", version=1, title="T", body="B1")
        mv2 = _bundle("mv2", event_id="ev_same", version=2, supersedes="evv_mv1", title="T", body="B2")
        s_mv = clu.build_event_cluster_snapshot([mv1, mv2, a3], cutoff=T2, cluster_version_id="clu_mv")
        for bad_labels in (
            [{"event_version_ids": ["evv_mv1", "evv_mv2"], "same_event": True}],
            [{"event_version_ids": ["evv_mv1", "evv_unknown"], "same_event": True}],
            [{"event_version_ids": ["evv_mv1", "evv_a3"], "same_event": True},
             {"event_version_ids": ["evv_a3", "evv_mv1"], "same_event": False}],
            [{"event_version_ids": ["evv_mv1", "evv_a3"], "same_event": 1}],
        ):
            with self.assertRaises(ValueError) as ctx:
                clu.evaluate_cluster_snapshot(s_mv, bad_labels)
            self.assertEqual(str(ctx.exception), "cluster_evaluation_invalid")

    def test_07_append_only_ledger_triggers_pre_tx1_and_read_only_preflight(self):
        b1 = _bundle("l1", title="L1", body="Body L1", avail=T1)
        b2 = _bundle("l2", title="L1", body="Body L2", avail=T2, relation="contradicts")
        v1 = clu.build_event_cluster_snapshot([b1], cutoff=T1, cluster_version_id="clu_v1")
        v2 = clu.build_event_cluster_snapshot([b1, b2], cutoff=T2, cluster_version_id="clu_v2",
                                              supersedes_cluster_version_id="clu_v1")
        v3 = clu.build_event_cluster_snapshot([b1, b2], cutoff=T3, cluster_version_id="clu_v3",
                                              supersedes_cluster_version_id="clu_v2")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Pre-Tx1 zero-dirty-DB checks: invalid snapshot, UNC, real & dangling NTFS junction, missing predecessor
            missing_dir = root / "no_db_yet"
            with self.assertRaises(ValueError) as ctx:
                clu.commit_cluster_snapshot(missing_dir, {**v1, "snapshot_sha256": "0" * 64})
            self.assertEqual(str(ctx.exception), "cluster_commit_invalid")
            self.assertFalse(missing_dir.exists())
            with self.assertRaises(ValueError) as ctx:
                clu.commit_cluster_snapshot(missing_dir, v2)
            self.assertEqual(str(ctx.exception), "cluster_predecessor_invalid")
            self.assertFalse(missing_dir.exists())
            with self.assertRaises(ValueError):
                clu.commit_cluster_snapshot(r"\\localhost\share\bad", v1)
            j_target = root / "real_target"
            j_target.mkdir()
            j_real = root / "j_real"
            _junction(j_real, j_target)
            with self.assertRaises(ValueError):
                clu.commit_cluster_snapshot(j_real, v1)
            self.assertFalse((j_target / clu.CLUSTER_LEDGER_FILENAME).exists())
            j_dangling_target = root / "gone_target"
            j_dangling_target.mkdir()
            j_dangling = root / "j_dangling"
            _junction(j_dangling, j_dangling_target)
            j_dangling_target.rmdir()
            with self.assertRaises(ValueError):
                clu.commit_cluster_snapshot(j_dangling, v1)

            # Commit v1 -> idempotent replay -> conflict -> v2 -> cutoff regression -> fork -> v3
            cdir = root / "ledger"
            r1 = clu.commit_cluster_snapshot(cdir, v1)
            clu.validate_cluster_snapshot_record(r1)
            self.assertFalse(r1["idempotent_replay"])
            r1_dup = clu.commit_cluster_snapshot(cdir, v1)
            self.assertTrue(r1_dup["idempotent_replay"])
            v1_diff = clu.build_event_cluster_snapshot([b1, b2], cutoff=T2, cluster_version_id="clu_v1")
            with self.assertRaises(ValueError) as ctx:
                clu.commit_cluster_snapshot(cdir, v1_diff)
            self.assertEqual(str(ctx.exception), "cluster_version_id_conflict")
            clu.commit_cluster_snapshot(cdir, v2)
            v_regress = clu.build_event_cluster_snapshot([b1], cutoff=T1, cluster_version_id="clu_reg",
                                                         supersedes_cluster_version_id="clu_v2")
            with self.assertRaises(ValueError) as ctx:
                clu.commit_cluster_snapshot(cdir, v_regress)
            self.assertEqual(str(ctx.exception), "cluster_cutoff_regressed")
            v_fork = clu.build_event_cluster_snapshot([b1], cutoff=T2, cluster_version_id="clu_fork",
                                                      supersedes_cluster_version_id="clu_v1")
            with self.assertRaises(ValueError) as ctx:
                clu.commit_cluster_snapshot(cdir, v_fork)
            self.assertEqual(str(ctx.exception), "cluster_predecessor_invalid")
            clu.commit_cluster_snapshot(cdir, v3)

            # Read-only verification, zero byte/mtime_ns change, zero os.environ, 3-hop chain & read
            db_path = cdir / clu.CLUSTER_LEDGER_FILENAME
            before_bytes = db_path.read_bytes()
            before_mtime = db_path.stat().st_mtime_ns
            with patch.object(os, "environ", _StrictNoEnv()):
                ver = clu.verify_cluster_snapshot_ledger(cdir)
                clu.validate_cluster_ledger_verification(ver)
                chain = clu.list_cluster_snapshot_chain(cdir, "clu_v1")
                got = clu.read_cluster_snapshot(cdir, "clu_v2")
                self.assertIsNone(clu.read_cluster_snapshot(cdir, "clu_missing"))
                self.assertEqual(clu.list_cluster_snapshot_chain(cdir, "clu_v2"), [])
            self.assertEqual((ver["snapshots_count"], ver["roots_count"], ver["revisions_count"]), (3, 1, 2))
            self.assertEqual([r["cluster_version_id"] for r in chain], ["clu_v1", "clu_v2", "clu_v3"])
            self.assertEqual(got["snapshot"], v2)
            self.assertEqual(db_path.read_bytes(), before_bytes)
            self.assertEqual(db_path.stat().st_mtime_ns, before_mtime)

            # Direct SQL with PRAGMA recursive_triggers=OFF: UPDATE/DELETE/INSERT OR REPLACE/dup/fork/bad JSON/mismatch/self-ref
            with closing(sqlite3.connect(db_path)) as db:
                db.execute("PRAGMA recursive_triggers=OFF")
                v1_json = canonical_json(v1)
                for sql, params in (
                    ("UPDATE cluster_snapshots SET cutoff=? WHERE cluster_version_id='clu_v1'", (T3,)),
                    ("DELETE FROM cluster_snapshots WHERE cluster_version_id='clu_v1'", ()),
                    ("INSERT OR REPLACE INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_v1", None, T1, v1["data_status"], v1["snapshot_sha256"], v1_json)),
                    ("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_v1", None, T1, v1["data_status"], v1["snapshot_sha256"], v1_json)),
                    ("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_fk2", "clu_v1", T2, v2["data_status"], v2["snapshot_sha256"],
                      canonical_json({**v2, "cluster_version_id": "clu_fk2"}))),
                    ("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_badj", None, T1, "real", "a" * 64, "{not json")),
                    ("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_mis", None, T1, "synthetic", v1["snapshot_sha256"],
                      canonical_json({**v1, "cluster_version_id": "clu_mis"}))),
                    ("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)",
                     ("clu_self", "clu_self", T1, v1["data_status"], v1["snapshot_sha256"],
                      canonical_json({**v1, "cluster_version_id": "clu_self", "supersedes_cluster_version_id": "clu_self"}))),
                ):
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute(sql, params)

            # Preflight tampering tests: WAL header \x02\x02, dangling NTFS junction sidecar, 0-byte, schema-0, empty schema-1, DDL tamper
            d_wal = root / "wal_dir"; d_wal.mkdir()
            (d_wal / clu.CLUSTER_LEDGER_FILENAME).write_bytes(before_bytes)
            with closing(sqlite3.connect(d_wal / clu.CLUSTER_LEDGER_FILENAME)) as db:
                db.execute("PRAGMA journal_mode=WAL")
            # Even after clean close (no -wal/-shm files), header[18:20] == b"\x02\x02" is rejected
            with self.assertRaises(ValueError):
                clu.verify_cluster_snapshot_ledger(d_wal)

            d_side = root / "side_dir"; d_side.mkdir()
            (d_side / clu.CLUSTER_LEDGER_FILENAME).write_bytes(before_bytes)
            dead_t = root / "dead_side_target"; dead_t.mkdir()
            _junction(d_side / (clu.CLUSTER_LEDGER_FILENAME + "-wal"), dead_t)
            dead_t.rmdir()
            with self.assertRaises(ValueError):
                clu.verify_cluster_snapshot_ledger(d_side)

            d_zero = root / "zero_dir"; d_zero.mkdir()
            (d_zero / clu.CLUSTER_LEDGER_FILENAME).write_bytes(b"")
            with self.assertRaises(ValueError):
                clu.verify_cluster_snapshot_ledger(d_zero)

            d_s0 = root / "s0_dir"; d_s0.mkdir()
            with closing(sqlite3.connect(d_s0 / clu.CLUSTER_LEDGER_FILENAME)) as db:
                db.execute("CREATE TABLE t(x INT)")
            with self.assertRaises(ValueError):
                clu.verify_cluster_snapshot_ledger(d_s0)

            d_s1 = root / "s1_empty"; d_s1.mkdir()
            with closing(sqlite3.connect(d_s1 / clu.CLUSTER_LEDGER_FILENAME)) as db:
                clu._cluster_ledger_create_schema(db)
                db.commit()
            empty_ver = clu.verify_cluster_snapshot_ledger(d_s1)
            self.assertEqual(empty_ver["snapshots_count"], 0)

            d_ddl = root / "ddl_dir"; d_ddl.mkdir()
            (d_ddl / clu.CLUSTER_LEDGER_FILENAME).write_bytes(before_bytes)
            with closing(sqlite3.connect(d_ddl / clu.CLUSTER_LEDGER_FILENAME)) as db:
                db.execute("DROP TRIGGER cluster_snapshots_no_delete")
                db.commit()
            with self.assertRaises(ValueError):
                clu.verify_cluster_snapshot_ledger(d_ddl)

            # Tampered payload/hash and tampered cutoff regression (drop triggers, tamper row, restore exact triggers)
            for tag, new_snap in (
                ("tamper_hash", {**v1, "snapshot_sha256": "f" * 64}),
                ("tamper_cutoff_reg", clu.build_event_cluster_snapshot(
                    [b1], cutoff=T0, cluster_version_id="clu_v2", supersedes_cluster_version_id="clu_v1")),
            ):
                td = root / tag; td.mkdir()
                tdb = td / clu.CLUSTER_LEDGER_FILENAME
                tdb.write_bytes(before_bytes)
                with closing(sqlite3.connect(tdb)) as db:
                    trig_sqls = [r[0] for r in db.execute(
                        "SELECT sql FROM sqlite_schema WHERE type='trigger' ORDER BY name").fetchall()]
                    for tn in ("cluster_snapshots_no_update", "cluster_snapshots_no_delete", "cluster_snapshots_insert_guard"):
                        db.execute(f"DROP TRIGGER {tn}")
                    enc = canonical_json(new_snap)
                    db.execute(
                        "UPDATE cluster_snapshots SET cutoff=?, data_status=?, snapshot_sha256=?, payload=? WHERE cluster_version_id=?",
                        (new_snap["cutoff"], new_snap["data_status"], new_snap["snapshot_sha256"], enc, new_snap["cluster_version_id"]),
                    )
                    for sql in trig_sqls:
                        db.execute(sql)
                    db.commit()
                with self.assertRaises(ValueError):
                    clu.verify_cluster_snapshot_ledger(td)

    def test_08_zero_env_cli_and_subprocesses(self):
        b1 = _bundle("c1", title="CLI event", body="CLI body 1", avail=T1)
        b2 = _bundle("c2", title="CLI event", body="CLI body 2", avail=T1, relation="contradicts")
        adj = [{"event_version_ids": ["evv_c1", "evv_c2"], "decision": "same_event",
                "adjudicator": "human", "decided_at": T2}]
        labels = [{"event_version_ids": ["evv_c1", "evv_c2"], "same_event": True}]

        def run_cli(argv):
            out, err = io.StringIO(), io.StringIO()
            with (
                patch.object(os, "environ", _StrictNoEnv()),
                patch.object(argparse, "ArgumentParser", side_effect=AssertionError("argparse forbidden")),
                patch.object(getopt, "getopt", side_effect=AssertionError("getopt forbidden")),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                code = cli.main(argv)
            return code, out.getvalue(), err.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundles_path = root / "bundles.json"
            adj_path = root / "adj.json"
            snap_path = root / "snap.json"
            labels_path = root / "labels.json"
            cdir = root / "cluster_ledger"
            bundles_path.write_text(canonical_json([b1, b2]), encoding="utf-8")
            adj_path.write_text(canonical_json(adj), encoding="utf-8")
            labels_path.write_text(canonical_json(labels), encoding="utf-8")

            # 1. All 4 CLI commands happy path + --help / -h under zero env & blocked argparse/getopt
            for cmd in ("build-cluster-snapshot", "commit-cluster-snapshot", "verify-cluster-ledger",
                        "evaluate-cluster-snapshot"):
                for hflag in ("--help", "-h"):
                    code, out, err = run_cli([cmd, hflag])
                    self.assertEqual((code, err), (0, ""))
                    self.assertIn(cmd, out)

            code, out, err = run_cli([
                "build-cluster-snapshot", "--input", str(bundles_path), "--cutoff", T2,
                "--cluster-version-id", "clu_cli_v1", "--adjudications", str(adj_path),
            ])
            self.assertEqual((code, err), (0, ""))
            snap_obj = json.loads(out)
            clu.validate_event_cluster_snapshot(snap_obj)
            snap_path.write_text(out, encoding="utf-8")

            code, out, err = run_cli([
                "commit-cluster-snapshot", "--cluster-dir", str(cdir), "--snapshot", str(snap_path),
            ])
            self.assertEqual((code, err), (0, ""))
            clu.validate_cluster_snapshot_record(json.loads(out))

            code, out, err = run_cli(["verify-cluster-ledger", "--cluster-dir", str(cdir)])
            self.assertEqual((code, err), (0, ""))
            clu.validate_cluster_ledger_verification(json.loads(out))

            code, out, err = run_cli([
                "evaluate-cluster-snapshot", "--snapshot", str(snap_path), "--labels", str(labels_path),
            ])
            self.assertEqual((code, err), (0, ""))
            clu.validate_cluster_evaluation_report(json.loads(out))

            # 2. Exact 2 MiB accepted, 2 MiB + 1 byte rejected
            limit = 2 * 1024 * 1024
            exact_p = root / "exact_2m.json"
            over_p = root / "over_2m.json"
            pad = " " * (limit - 2)
            exact_p.write_bytes(("[" + pad + "]").encode("utf-8"))
            over_p.write_bytes(("[" + pad + " ]").encode("utf-8"))
            self.assertEqual(exact_p.stat().st_size, limit)
            self.assertEqual(over_p.stat().st_size, limit + 1)
            c_ok, o_ok, _ = run_cli([
                "build-cluster-snapshot", "--input", str(exact_p), "--cutoff", T2, "--cluster-version-id", "clu_2m",
            ])
            self.assertEqual(c_ok, 0)
            self.assertEqual(json.loads(o_ok)["data_status"], "empty")
            c_over, _, e_over = run_cli([
                "build-cluster-snapshot", "--input", str(over_p), "--cutoff", T2, "--cluster-version-id", "clu_2m1",
            ])
            self.assertEqual(c_over, 1)
            self.assertEqual(json.loads(e_over)["reason"], "cluster_snapshot_invalid")

            # 3. BOM / duplicate JSON key / NaN / Infinity rejected with zero canary/path echo
            for tag, raw_bytes in (
                ("bom", b"\xef\xbb\xbf[]"),
                ("dup", b'{"a":1,"a":2}'),
                ("nan", b'[{"x":NaN}]'),
                ("inf", b'[{"x":Infinity}]'),
            ):
                bad_f = root / f"{tag}_{CANARY}.json"
                bad_f.write_bytes(raw_bytes)
                code, _, err = run_cli([
                    "build-cluster-snapshot", "--input", str(bad_f), "--cutoff", T2, "--cluster-version-id", "clu_bad",
                ])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(err)["reason"], "cluster_snapshot_invalid")
                self.assertNotIn(CANARY, err)
                self.assertNotIn(str(root), err)

            # 4. Mutual exclusion, --cluster-dir overlap, malformed/dup/unknown flags
            overlap_snap = cdir / "inside.json"
            overlap_snap.write_text(snap_path.read_text(encoding="utf-8"), encoding="utf-8")
            for argv, expected_reason in (
                (["build-cluster-snapshot", "--input", str(bundles_path), "--replay-dir", str(root / "r"),
                  "--extraction-result", str(adj_path), "--cutoff", T2, "--cluster-version-id", "x"], "cluster_snapshot_invalid"),
                (["build-cluster-snapshot", "--replay-dir", str(root / "r"), "--cutoff", T2,
                  "--cluster-version-id", "x"], "cluster_snapshot_invalid"),
                (["build-cluster-snapshot", "--cutoff", T2, "--cluster-version-id", "x"], "cluster_snapshot_invalid"),
                (["build-cluster-snapshot", "--input", str(bundles_path), "--cutoff", T2, "--cutoff", T2,
                  "--cluster-version-id", "x"], "cluster_snapshot_invalid"),
                (["build-cluster-snapshot", "--input", str(bundles_path), "--cutoff", T2,
                  "--cluster-version-id", "x", "--include-synthetic=true"], "cluster_snapshot_invalid"),
                (["build-cluster-snapshot", "--input", str(bundles_path), "--cutoff", T2,
                  "--cluster-version-id", "x", "--unknown-flag", CANARY], "cluster_snapshot_invalid"),
                (["commit-cluster-snapshot", "--cluster-dir", str(cdir), "--snapshot", str(overlap_snap)],
                 "cluster_commit_invalid"),
                (["evaluate-cluster-snapshot", "--snapshot", str(snap_path), "--labels", str(snap_path)],
                 "cluster_evaluation_invalid"),
                (["verify-cluster-ledger", "--cluster-dir", str(root / f"missing_{CANARY}")], "cluster_ledger_invalid"),
            ):
                code, _, err = run_cli(argv)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(err)["reason"], expected_reason)
                self.assertNotIn(CANARY, err)
                self.assertNotIn(str(root), err)

            # 5. Real subprocess exit codes 0 & 1 (python -X utf8 -m market_intel)
            env = {k: v for k, v in os.environ.items() if k != "DEEPSEEK_API_KEY"}
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            ok_proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "market_intel", "verify-cluster-ledger",
                 "--cluster-dir", str(cdir)],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(ok_proc.returncode, 0)
            clu.validate_cluster_ledger_verification(json.loads(ok_proc.stdout))
            fail_proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "market_intel", "verify-cluster-ledger",
                 "--cluster-dir", str(root / f"nope_{CANARY}")],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(fail_proc.returncode, 1)
            self.assertEqual(json.loads(fail_proc.stderr)["reason"], "cluster_ledger_invalid")
            self.assertNotIn(CANARY, fail_proc.stderr)


if __name__ == "__main__":
    unittest.main()
