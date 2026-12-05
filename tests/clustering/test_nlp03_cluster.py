"""Developer regression tests for the frozen NLP-03 clustering contract."""

from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from market_intel import cli
from market_intel.contracts.candidate_snapshot import canonical_json, payload_sha256
from market_intel.ops.candidate_snapshot import (
    MANIFEST_FILE,
    freeze_candidate_snapshot,
    replay_candidate_snapshot,
)
from market_intel.pipeline.process import cluster
from market_intel.pipeline.process.extract import run_extraction_candidates
from market_intel.store import connect, insert_immutable
from tests.test_evidence_candidates import fixture


_CUTOFF = "2026-11-09T12:00:00Z"
_LATER = "2026-11-09T12:00:00.000001Z"
_EARLIER = "2026-11-09T11:59:59.999999Z"
_CANARY = "B58-untrusted-sentinel"
_REPO = Path(__file__).resolve().parents[2]


class _NoEnvironment(dict):
    def _fail(self, *args, **kwargs):
        raise AssertionError("unexpected environment access")

    __getitem__ = __contains__ = __iter__ = get = keys = items = values = copy = _fail


def _bundle(key, *, text="Same text.", title="Shared title", relation="supports",
            version=1, event_id=None, synthetic=True, markets=("A", "US"), entities=()):
    bundle = fixture(key, version=version, event_id=event_id, synthetic=synthetic)
    raw, event, evidence = (bundle[part] for part in ("raw", "event", "evidence"))
    digest = sha256(text.encode("utf-8")).hexdigest()
    raw.update(normalized_text=text, content_sha256=digest, content_ref=f"raw/{digest}.txt")
    event.update(title=title, markets=list(markets), entities=list(entities))
    evidence.update(quote=text, relation=relation)
    evidence["locator"]["end"] = len(text)
    return bundle


def _adjudicate(left, right, decision, *, decided_at=_CUTOFF):
    return {"event_version_ids": [left, right], "decision": decision,
            "adjudicator": "human", "decided_at": decided_at}


def _label(left, right, same_event):
    return {"event_version_ids": [left, right], "same_event": same_event}


def _build(bundles=(), **options):
    return cluster.build_event_cluster_snapshot(
        list(bundles), **{"cutoff": _CUTOFF, "cluster_version_id": "snapshot_v1",
                          "include_synthetic": True, **options},
    )


def _rehash(value, key):
    value[key] = payload_sha256({name: data for name, data in value.items() if name != key})


def _write_json(path, value):
    path.write_text(canonical_json(value), encoding="utf-8")
    return path


def _file_state(path):
    return path.read_bytes(), path.stat().st_mtime_ns


class NLP03ClusterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="b58-cluster-")))
        self.ledger = self.root / "ledger"
        self.db_path = self.ledger / cluster.CLUSTER_LEDGER_FILENAME
        network = self.enterContext(patch(
            "market_intel.llm.deepseek._NetworkOpener.open",
            side_effect=AssertionError("unexpected network request"),
        ))
        self.addCleanup(network.assert_not_called)

    def _cli(self, *argv):
        stdout, stderr = StringIO(), StringIO()
        with (
            patch.object(os, "environ", _NoEnvironment()),
            patch("argparse.ArgumentParser", side_effect=AssertionError("unexpected argparse")),
            patch("getopt.getopt", side_effect=AssertionError("unexpected getopt")),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main([str(argument) for argument in argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def _assert_cli_error(self, reason, *argv):
        code, stdout, stderr = self._cli(*argv)
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(json.loads(stderr)["reason"], reason)
        self.assertNotIn(str(self.root), stderr)
        self.assertNotIn(_CANARY, stderr)

    def _junction(self, path, target):
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(target)],
                check=False, capture_output=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(path.rmdir)
        else:
            path.symlink_to(target, target_is_directory=True)
            self.addCleanup(path.unlink)
        return path

    def test_exact_then_adjudication_preserves_history_conflict_and_scope(self):
        entity = {"name": "Index name", "code": "000300", "type": "index"}
        older = _bundle("a", entities=(entity,))
        newer = _bundle("a", version=2, text="Updated statement.", relation="reports")
        newer["event"]["supersedes_event_version_id"] = "event_a_1"
        duplicate = _bundle("b", relation="contradicts", markets=("US", "A"))
        similar = _bundle("c", text="New detail.", relation="reports", entities=(entity,))
        real = _bundle("real", synthetic=False)
        isolated = _bundle("d", text="Unconfirmed.")
        unresolved = _adjudicate("event_c_1", "event_d_1", "needs_more_evidence")
        progression = _adjudicate("event_c_1", "event_a_1", "progression_followup")
        bundles = [older, newer, duplicate, similar, real, isolated]
        original = deepcopy(bundles)
        snapshot = _build(bundles, adjudications=[unresolved, progression])
        self.assertEqual(snapshot, _build(reversed(bundles), adjudications=[progression, unresolved]))
        self.assertEqual(bundles, original)
        self.assertEqual(snapshot["data_status"], "mixed")
        self.assertIs(snapshot["is_synthetic"], False)
        self.assertIs(snapshot["mixed_test_data"], True)
        self.assertEqual(snapshot["exact_duplicate_links_count"], 1)
        merged = next(entry for entry in snapshot["clusters"] if entry["has_conflict"])
        versions = ["event_a_1", "event_a_2", "event_b_1", "event_c_1"]
        self.assertEqual(merged["member_event_version_ids"], versions)
        self.assertEqual(merged["cluster_id"], f"clu_{payload_sha256(versions)[:16]}")
        self.assertEqual(merged["event_family_id"],
                         f"efam_{payload_sha256(['event_a', 'event_b', 'event_c'])[:16]}")
        self.assertEqual(merged["exact_rule_links"], [["event_a_1", "event_b_1"]])
        self.assertEqual(merged["progression_links"], [["event_a_1", "event_c_1"]])
        self.assertEqual(merged["supporting_evidence_ids"], ["evidence_a_1"])
        self.assertEqual(merged["reporting_evidence_ids"], ["evidence_a_2", "evidence_c_1"])
        self.assertEqual(merged["contradicting_evidence_ids"], ["evidence_b_1"])
        self.assertEqual(len(snapshot["conflicts"]), 1)
        self.assertEqual(snapshot["conflicts"][0]["resolution_status"], "preserved_unresolved")
        self.assertEqual(snapshot["conflicts"][0]["contradicting_evidence_ids"], ["evidence_b_1"])
        candidates = {tuple(pair["event_version_ids"]): pair for pair in snapshot["ambiguous_pairs"]}
        self.assertEqual(candidates[("event_a_1", "event_c_1")]["candidate_reasons"],
                         ["identical_title_different_content", "shared_entity_same_scope"])
        self.assertEqual(candidates[("event_c_1", "event_d_1")]["status"], "needs_more_evidence")
        self.assertFalse(any("event_real_1" in pair for pair in candidates))
        self.assertEqual(_build(bundles, include_synthetic=False)["excluded_synthetic_count"], 5)
        output = canonical_json(snapshot)
        for text in ("Shared title", "Updated statement.", "example.com"):
            self.assertNotIn(text, output)

    def test_entity_only_candidate_and_transitive_different_event(self):
        entity = {"name": "Shared", "code": None, "type": "institution"}
        one = _bundle("a", text="a", title="title a", entities=(entity,))
        two = _bundle("b", text="b", title="title b", entities=(entity,))
        three = _bundle("c", text="c", title="title c", entities=(entity,))
        bundles = [one, two, three]
        snapshot = _build(bundles, adjudications=[
            _adjudicate("event_b_1", "event_a_1", "different_event"),
            _adjudicate("event_b_1", "event_c_1", "same_event"),
        ])
        self.assertEqual(snapshot["ambiguous_pairs"][0]["candidate_reasons"], ["shared_entity_same_scope"])
        self.assertEqual(snapshot["ambiguous_pairs"][0]["status"], "different_event")
        self.assertEqual(snapshot["clusters_count"], 2)
        with self.assertRaisesRegex(ValueError, "^cluster_adjudication_contradiction$"):
            _build(bundles, adjudications=[
                _adjudicate("event_a_1", "event_c_1", "different_event"),
                _adjudicate("event_a_1", "event_b_1", "same_event"),
                _adjudicate("event_b_1", "event_c_1", "progression_followup"),
            ])

    def test_entire_batch_is_validated_and_cutoff_and_decisions_are_inclusive(self):
        one = _bundle("a")
        two = _bundle("b", text="Different content.")
        future = _bundle("c", relation="contradicts")
        two["evidence"]["available_at"] = _CUTOFF
        future["evidence"]["available_at"] = _LATER
        snapshot = _build([one, two, future], adjudications=[
            _adjudicate("event_a_1", "event_b_1", "same_event"),
        ])
        self.assertEqual((snapshot["members_count"], snapshot["excluded_after_cutoff_count"]), (2, 1))
        self.assertEqual(snapshot["clusters_count"], 1)
        self.assertEqual(snapshot["conflicts"], [])

        bad_future = deepcopy(future)
        bad_future["evidence"]["quote"] = _CANARY
        for bundles, decisions in (
            ([one, bad_future], None),
            ([one, future, future], None),
            ([one, two], [_adjudicate("event_a_1", "event_b_1", "same_event", decided_at=_LATER)]),
            ([one, two], [_adjudicate("event_a_1", "event_b_1", "same_event", decided_at=_EARLIER)]),
            ([one, future], [_adjudicate("event_a_1", "event_c_1", "same_event")]),
            ([one, two], [
                _adjudicate("event_a_1", "event_b_1", "different_event"),
                _adjudicate("event_b_1", "event_a_1", "different_event"),
            ]),
        ):
            with self.subTest(case=decisions), self.assertRaisesRegex(ValueError, "^cluster_snapshot_invalid$"):
                _build(bundles, adjudications=decisions)

    def test_bundle_mode_accepts_each_storage_policy_without_inventing_facts(self):
        metadata = _bundle("metadata", text="Only headline.", title="Only headline.",
                           relation="reports", synthetic=False)
        metadata["raw"].update(title="Only headline.", storage_policy="metadata_only")
        metadata["event"].update(fact_summary="Only headline.", extraction_quality="metadata_only")
        metadata["evidence"]["claim_key"] = "title"
        excerpt = _bundle("excerpt", text="Excerpt.", synthetic=False)
        excerpt["raw"]["storage_policy"] = "excerpt_metadata"
        bundles = [metadata, excerpt, _bundle("full", synthetic=False), _bundle("fixture")]
        snapshot = _build(bundles)
        self.assertEqual({row["storage_policy"] for row in snapshot["members"]},
                         {"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"})
        member = next(row for row in snapshot["members"] if row["storage_policy"] == "metadata_only")
        self.assertEqual(member["relation"], "reports")
        self.assertEqual(member["bundle_sha256"], payload_sha256(metadata))
        self.assertNotIn("Only headline.", canonical_json(snapshot))

    def test_snapshot_validator_recomputes_partition_conflict_and_identity(self):
        bundles = [_bundle("a"), _bundle("b", relation="contradicts")]
        snapshot = _build(bundles)
        with (
            patch.object(os, "environ", _NoEnvironment()),
            patch.object(Path, "open", side_effect=AssertionError("validator opened file")),
            patch("sqlite3.connect", side_effect=AssertionError("validator opened SQLite")),
        ):
            cluster.validate_event_cluster_snapshot(snapshot)
            self.assertEqual(_build(bundles), snapshot)
        for target, field, value in (
            ("root", "members_count", True),
            ("root", "conflicts", []),
            ("root", "data_status", "real"),
            ("root", "source_provenance", dict(snapshot["source_provenance"], replay_sha256="a" * 64)),
            ("members", "event_id", "\ud800"),
            ("members", "available_at", _LATER),
            ("clusters", "supporting_evidence_ids", ["evidence_b_1"]),
            ("clusters", "member_event_version_ids", ["event_a_1"]),
            ("clusters", "event_family_id", "efam_forged"),
        ):
            invalid = deepcopy(snapshot)
            record = invalid if target == "root" else invalid[target][0]
            record[field] = value
            if value != "\ud800":
                _rehash(invalid, "snapshot_sha256")
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "^cluster_snapshot_invalid$"):
                cluster.validate_event_cluster_snapshot(invalid)

    def test_evaluation_distinguishes_exact_and_final_errors_and_null_metrics(self):
        bundles = [
            _bundle("a"), _bundle("b"), _bundle("c", text="Different."),
            _bundle("d", text="Other.", title="Other title"),
        ]
        snapshot = _build(bundles, adjudications=[_adjudicate("event_a_1", "event_c_1", "same_event")])
        labels = [
            _label("event_b_1", "event_a_1", False),
            _label("event_a_1", "event_c_1", True),
            _label("event_a_1", "event_d_1", True),
        ]
        report = cluster.evaluate_cluster_snapshot(snapshot, labels)
        self.assertEqual(report, cluster.evaluate_cluster_snapshot(snapshot, list(reversed(labels))))
        self.assertEqual(report["exact_rules_metrics"]["false_positive_pairs"], [["event_a_1", "event_b_1"]])
        self.assertEqual(report["exact_rules_metrics"]["false_negative_pairs"],
                         [["event_a_1", "event_c_1"], ["event_a_1", "event_d_1"]])
        final = report["final_clusters_metrics"]
        self.assertEqual(final["false_negative_pairs"], [["event_a_1", "event_d_1"]])
        self.assertEqual(final["false_positive_pairs"], [["event_a_1", "event_b_1"]])
        self.assertEqual((final["precision_bps"], final["recall_bps"], final["f1_bps"]), (5000, 5000, 5000))
        self.assertEqual(report["ambiguous_queue_coverage"]["covered_exact_fn_pairs"], [["event_a_1", "event_c_1"]])
        empty = cluster.evaluate_cluster_snapshot(snapshot, [])["final_clusters_metrics"]
        self.assertEqual([empty[key] for key in ("precision_bps", "recall_bps", "f1_bps")], [None] * 3)
        cluster.validate_cluster_evaluation_report(report)
        for key, value in (("false_positive_pairs", []), ("recall_bps", 5000.0), ("f1_bps", 5001)):
            tampered = deepcopy(report)
            tampered["final_clusters_metrics"][key] = value
            _rehash(tampered, "report_sha256")
            with self.subTest(metric=key), self.assertRaisesRegex(ValueError, "^cluster_evaluation_invalid$"):
                cluster.validate_cluster_evaluation_report(tampered)
        for invalid in ([labels[0], _label("event_a_1", "event_b_1", True)],
                        [_label("event_a_1", "event_not_visible", True)]):
            with self.assertRaisesRegex(ValueError, "^cluster_evaluation_invalid$"):
                cluster.evaluate_cluster_snapshot(snapshot, invalid)

    def test_fraction_rounds_ties_to_even_from_integer_counts(self):
        bundles = [_bundle(f"n{index:02d}") for index in range(33)]
        labels = [_label("event_n00_1", f"event_n{index:02d}_1", index == 1) for index in range(1, 33)]
        report = cluster.evaluate_cluster_snapshot(_build(bundles), labels)
        for key in ("exact_rules_metrics", "final_clusters_metrics"):
            metrics = report[key]
            self.assertEqual((metrics["true_positive"], metrics["false_positive"]), (1, 31))
            self.assertEqual((metrics["precision_bps"], metrics["recall_bps"], metrics["f1_bps"]),
                             (312, 10000, 606))

    def test_verified_extraction_overlay_uses_proposals_and_excludes_future_run(self):
        source = self.root / "source"
        replay = self.root / "frozen-replay"
        manifest = self.root / "manifest"
        result_path = self.root / "result.json"
        with closing(connect(source / "market.db")) as db, db:
            for bundle in (
                _bundle("real", synthetic=False),
                _bundle("synthetic", text="Different."),
                _bundle("abstain", text="a" * 301, synthetic=False),
            ):
                for key, table, identity in (("raw", "raw_items", "raw_item_id"),
                                             ("event", "event_versions", "event_version_id"),
                                             ("evidence", "evidence", "evidence_id")):
                    insert_immutable(db, table, identity, bundle[key])
                raw = bundle["raw"]
                content = source / raw["content_ref"]
                content.parent.mkdir(exist_ok=True)
                content.write_text(raw["normalized_text"], encoding="utf-8")
                if not raw["is_synthetic"]:
                    db.execute("INSERT INTO availability_receipts VALUES (?,?)",
                               (bundle["event"]["event_version_id"], "2026-11-09T00:00:01Z"))
        freeze_candidate_snapshot(source, manifest, _EARLIER, include_synthetic=True)
        replay_candidate_snapshot(source, manifest / MANIFEST_FILE, replay)
        run = run_extraction_candidates(
            replay, self.root / "mock-llm", output_path=result_path,
            clock=lambda: datetime(2026, 11, 9, 12, tzinfo=timezone.utc), run_id="run_b58",
        )
        self.assertFalse(run["live_called"])
        self.assertEqual((run["counts"]["accepted"], run["counts"]["abstained"]), (2, 1))

        def read_overlay(cutoff, **options):
            with patch.object(os, "environ", _NoEnvironment()):
                return cluster.build_event_cluster_snapshot_from_extraction(
                    replay, result_path, cutoff=cutoff, cluster_version_id="overlay", **options,
                )

        before = {path: _file_state(path) for path in [result_path, *replay.iterdir()] if path.is_file()}
        late = read_overlay(_EARLIER, include_synthetic=True)
        self.assertEqual((late["excluded_after_cutoff_count"], late["members_count"]), (3, 0))
        visible = read_overlay(_CUTOFF)
        self.assertEqual((visible["source_mode"], visible["data_status"]), ("extraction_overlay", "real"))
        self.assertEqual(visible["excluded_synthetic_count"], 1)
        self.assertEqual(visible["excluded_not_accepted_count"], 1)
        self.assertEqual([row["category"] for row in visible["members"]], ["other"])
        self.assertEqual([row["relation"] for row in visible["members"]], ["reports"])
        self.assertEqual(visible["source_provenance"]["extraction_run_id"], "run_b58")
        self.assertEqual(visible["source_provenance"]["extraction_result_sha256"],
                         sha256(result_path.read_bytes()).hexdigest())
        self.assertEqual(read_overlay(_CUTOFF, include_synthetic=True)["members_count"], 2)
        self.assertEqual(self._cli(
            "build-cluster-snapshot", "--replay-dir", replay, "--extraction-result", result_path,
            "--cutoff", _CUTOFF, "--cluster-version-id", "overlay",
        )[:1], (0,))
        self.assertEqual({path: _file_state(path) for path in before}, before)
        accepted = next(row for row in run["results"] if row["status"] == "accepted")
        accepted["proposal"]["quote"] = _CANARY
        _write_json(result_path, run)
        with self.assertRaisesRegex(ValueError, "^cluster_snapshot_invalid$"):
            read_overlay(_CUTOFF)

    def test_ledger_idempotency_corrections_and_pre_transaction_failures(self):
        root = _build([_bundle("root")])
        revision = _build([_bundle("root"), _bundle("new")], cluster_version_id="snapshot_v2",
                          supersedes_cluster_version_id="snapshot_v1", cutoff=_LATER)
        conflict = _build()
        invalid = dict(root, snapshot_sha256="0" * 64)
        for candidate, reason in ((invalid, "cluster_commit_invalid"), (revision, "cluster_predecessor_invalid")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                cluster.commit_cluster_snapshot(self.ledger, candidate)
            self.assertFalse(self.ledger.exists())
        first = cluster.commit_cluster_snapshot(self.ledger, root)
        second = cluster.commit_cluster_snapshot(self.ledger, revision)
        before = _file_state(self.db_path)
        repeat = cluster.commit_cluster_snapshot(self.ledger, root)
        self.assertEqual(_file_state(self.db_path), before)
        self.assertIs(first["idempotent_replay"], False)
        self.assertIs(second["idempotent_replay"], False)
        self.assertIs(repeat["idempotent_replay"], True)
        cluster.validate_cluster_snapshot_record(repeat)
        with self.assertRaises(ValueError):
            cluster.validate_cluster_snapshot_record(dict(repeat, cluster_version_id="other"))

        fork = _build(cluster_version_id="fork", supersedes_cluster_version_id="snapshot_v1", cutoff=_LATER)
        regression = _build(cluster_version_id="older", supersedes_cluster_version_id="snapshot_v2")
        missing = _build(cluster_version_id="orphan", supersedes_cluster_version_id="missing")
        for candidate, reason in ((conflict, "cluster_version_id_conflict"), (fork, "cluster_predecessor_invalid"),
                                  (missing, "cluster_predecessor_invalid"), (regression, "cluster_cutoff_regressed")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, f"^{reason}$"):
                cluster.commit_cluster_snapshot(self.ledger, candidate)
            self.assertEqual(_file_state(self.db_path), before)
        with patch.object(os, "environ", _NoEnvironment()):
            verified = cluster.verify_cluster_snapshot_ledger(self.ledger)
            read = cluster.read_cluster_snapshot(self.ledger, "snapshot_v1")
            chain = cluster.list_cluster_snapshot_chain(self.ledger, "snapshot_v1")
        self.assertEqual(read["snapshot"], root)
        self.assertEqual([record["snapshot"] for record in chain], [root, revision])
        for record in [read, *chain]:
            cluster.validate_cluster_snapshot_record(record)
        cluster.validate_cluster_ledger_verification(verified)
        self.assertEqual((verified["snapshots_count"], verified["roots_count"], verified["revisions_count"]),
                         (2, 1, 1))
        self.assertEqual(_file_state(self.db_path), before)
        self.assertEqual(list(self.ledger.iterdir()), [self.db_path])
        with self.assertRaises(ValueError):
            cluster.validate_cluster_ledger_verification(dict(verified, read_only=1))

    def test_database_triggers_reject_external_replace_update_delete_and_tamper(self):
        snapshot = _build()
        cluster.commit_cluster_snapshot(self.ledger, snapshot)
        before = _file_state(self.db_path)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (1,))
            db.execute("PRAGMA recursive_triggers = OFF")
            for sql in (
                "UPDATE cluster_snapshots SET payload = payload",
                "DELETE FROM cluster_snapshots",
                "INSERT OR REPLACE INTO cluster_snapshots SELECT * FROM cluster_snapshots",
            ):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                    db.execute(sql)
                db.rollback()
            for payload in ("not json", canonical_json(snapshot)):
                with self.subTest(payload=payload[:16]), self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO cluster_snapshots VALUES (?, ?, ?, ?, ?, ?)",
                               ("forged", None, _CUTOFF, snapshot["data_status"], snapshot["snapshot_sha256"], payload))
                db.rollback()
        self.assertEqual(_file_state(self.db_path), before)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("CREATE TABLE extra_table (id INTEGER)")
        with self.assertRaisesRegex(ValueError, "^cluster_ledger_invalid$"):
            cluster.verify_cluster_snapshot_ledger(self.ledger)

    def test_read_only_preflight_rejects_bad_headers_and_sidecars_before_connect(self):
        cluster.commit_cluster_snapshot(self.ledger, _build())
        data = self.db_path.read_bytes()
        self.assertEqual(data[18:20], b"\x01\x01")

        def assert_rejected(path):
            with patch("sqlite3.connect", side_effect=AssertionError("SQLite opened before preflight")) as connect_db:
                with self.assertRaisesRegex(ValueError, "^cluster_ledger_invalid$"):
                    cluster.verify_cluster_snapshot_ledger(path)
                connect_db.assert_not_called()

        self.db_path.write_bytes(data[:99])
        assert_rejected(self.ledger)
        self.db_path.write_bytes(data[:18] + b"\x02\x02" + data[20:])
        assert_rejected(self.ledger)
        self.db_path.write_bytes(data)
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(sidecar=suffix):
                sidecar = self.db_path.with_name(self.db_path.name + suffix)
                sidecar.touch()
                assert_rejected(self.ledger)
                sidecar.unlink()
        assert_rejected(r"\\server\share\cluster-dir")
        assert_rejected(self._junction(self.root / "real-link", self.ledger))
        assert_rejected(self._junction(self.root / "dangling-link", self.root / "missing"))
        self._junction(self.db_path.with_name(self.db_path.name + "-wal"), self.root / "missing")
        assert_rejected(self.ledger)

    def test_four_cli_commands_are_safe_and_read_only_where_promised(self):
        bundles = _write_json(self.root / "bundles.json", [_bundle("a"), _bundle("b")])
        labels = _write_json(self.root / "labels.json", [_label("event_a_1", "event_b_1", True)])
        source_state = _file_state(bundles)
        args = ["build-cluster-snapshot", "--input", bundles, "--cutoff", _CUTOFF,
                "--cluster-version-id=snapshot_v1", "--include-synthetic"]
        code, stdout, stderr = self._cli(*args)
        self.assertEqual((code, stderr), (0, ""))
        snapshot = json.loads(stdout)
        cluster.validate_event_cluster_snapshot(snapshot)
        self.assertEqual(_file_state(bundles), source_state)
        snapshot_path = _write_json(self.root / "snapshot.json", snapshot)
        commit = ["commit-cluster-snapshot", "--cluster-dir", self.ledger, "--snapshot", snapshot_path]
        verify = ["verify-cluster-ledger", "--cluster-dir", self.ledger]
        evaluate = ["evaluate-cluster-snapshot", "--snapshot", snapshot_path, "--labels", labels]
        code, stdout, stderr = self._cli(*commit)
        self.assertEqual((code, stderr), (0, ""))
        cluster.validate_cluster_snapshot_record(json.loads(stdout))
        db_state = _file_state(self.db_path)
        for command, validator in ((verify, cluster.validate_cluster_ledger_verification),
                                   (evaluate, cluster.validate_cluster_evaluation_report)):
            code, stdout, stderr = self._cli(*command)
            self.assertEqual((code, stderr), (0, ""))
            validator(json.loads(stdout))
        self.assertEqual(_file_state(self.db_path), db_state)
        self.assertEqual(list(self.ledger.iterdir()), [self.db_path])

        nested = _write_json(self.ledger / "nested.json", snapshot)
        self._assert_cli_error("cluster_commit_invalid", *commit[:-1], nested)
        self._assert_cli_error("cluster_evaluation_invalid", *evaluate[:-1], r"\\server\share\labels.json")
        self._assert_cli_error("cluster_ledger_invalid", *verify, "--cluster-dir", _CANARY)
        self._assert_cli_error("cluster_snapshot_invalid", *args, "--include-synthetic")
        for data in (b"\xef\xbb\xbf[]", b"[NaN]", b"[Infinity]", b"[-Infinity]",
                     b"[{\"B58-untrusted-sentinel\":0,\"B58-untrusted-sentinel\":1}]",
                     b"[]" + b" " * (2 * 1024 * 1024 - 1)):
            with self.subTest(size=len(data)):
                bundles.write_bytes(data)
                self._assert_cli_error("cluster_snapshot_invalid", *args)

        environment = {key: value for key, value in os.environ.items() if key != "DEEPSEEK_API_KEY"}
        environment["PYTHONPATH"] = str(_REPO / "src")
        process = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "market_intel", *map(str, verify)],
            cwd=_REPO, env=environment, capture_output=True, text=True, encoding="utf-8",
            timeout=20, check=False,
        )
        self.assertEqual((process.returncode, process.stderr), (0, ""))
        self.assertEqual(json.loads(process.stdout)["snapshots_count"], 1)

