"""Plan deterministic candidate groups from a fixed set of synthetic bundles."""

from collections import defaultdict

from ...contracts import choice, identifier, instant, record, validate_bundle
from ...contracts.candidate_snapshot import payload_sha256


def plan_synthetic_event_clusters(bundles, *, cutoff):
    """Preserve all visible versions and evidence; propose groups without merging."""
    members = []
    raws = {}
    versions = set()
    revisions = set()
    evidence_ids = set()
    exact = defaultdict(list)
    titles = defaultdict(list)
    excluded = 0
    try:
        cutoff_at = instant(cutoff, "cutoff")
        if type(bundles) is not list or len(bundles) > 1000:
            raise ValueError
        for bundle in bundles:
            validate_bundle(bundle)
            raw, event, evidence = bundle["raw"], bundle["event"], bundle["evidence"]
            if raw["is_synthetic"] is not True or raw["storage_policy"] != "full_text_fixture":
                raise ValueError
            raw_id = raw["raw_item_id"]
            event_id, version_id, version = event["event_id"], event["event_version_id"], event["version"]
            evidence_id = evidence["evidence_id"]
            revision = (event_id, version)
            if (version_id in versions or revision in revisions or evidence_id in evidence_ids
                    or raws.setdefault(raw_id, raw) != raw):
                raise ValueError
            versions.add(version_id)
            revisions.add(revision)
            evidence_ids.add(evidence_id)
            if any(instant(obj["available_at"], "available_at") > cutoff_at for obj in (raw, event, evidence)):
                excluded += 1
                continue
            members.append({
                "event_id": event_id,
                "event_version_id": version_id,
                "version": version,
                "raw_item_id": raw_id,
                "evidence_id": evidence_id,
                "relation": evidence["relation"],
            })
            scope = (event["category"], tuple(sorted(event["markets"])))
            content = raw["content_sha256"]
            exact[(*scope, raw["normalization_version"], content)].append((event_id, version_id))
            titles[(*scope, event["title"])].append((event_id, version_id, content))
    except ValueError:
        raise ValueError("synthetic_event_cluster_invalid") from None

    return {
        "schema_version": "synthetic-event-cluster-plan/0.1",
        "is_synthetic": True,
        "members": sorted(members, key=lambda member: (member["event_id"], member["version"])),
        "excluded_after_cutoff": excluded,
        "exact_duplicate_groups": sorted(
            sorted(version for _, version in group)
            for group in exact.values()
            if len({event for event, _ in group}) > 1
        ),
        "ambiguous_title_groups": sorted(
            sorted(version for _, version, _ in group)
            for group in titles.values()
            if len({event for event, _, _ in group}) > 1 and len({content for _, _, content in group}) > 1
        ),
    }


def _group_index(groups):
    return {
        version_id: number
        for number, group in enumerate(groups)
        for version_id in group
    }


def _same_group(group_ids, left, right):
    return left in group_ids and group_ids[left] == group_ids.get(right)


def _version_pair(ids, members):
    if type(ids) is not list or len(ids) != 2:
        raise ValueError
    for version_id in ids:
        identifier(version_id, "pair.event_version_id")
    left, right = sorted(ids)
    if (left not in members or right not in members
            or members[left]["event_id"] == members[right]["event_id"]):
        raise ValueError
    return left, right


def evaluate_synthetic_event_clusters(bundles, labels, *, cutoff, include_title_review=False):
    """Measure exact duplicate candidates against explicitly labeled visible pairs."""
    counts = dict.fromkeys(("true_positive", "false_positive", "false_negative", "true_negative"), 0)
    false_positive = []
    false_negative = []
    covered_false_negative = []
    different_event_candidates = 0
    seen = set()
    try:
        if type(labels) is not list or len(labels) > 1000 or type(include_title_review) is not bool:
            raise ValueError
        plan = plan_synthetic_event_clusters(bundles, cutoff=cutoff)
        members = {member["event_version_id"]: member for member in plan["members"]}
        group_ids = _group_index(plan["exact_duplicate_groups"])
        title_ids = _group_index(plan["ambiguous_title_groups"]) if include_title_review else {}
        for label in labels:
            record(label, {"event_version_ids", "same_event"}, "label")
            ids, same_event = label["event_version_ids"], label["same_event"]
            if type(same_event) is not bool:
                raise ValueError
            pair = _version_pair(ids, members)
            left, right = pair
            if pair in seen:
                raise ValueError
            seen.add(pair)
            predicted = _same_group(group_ids, left, right)
            if not predicted and _same_group(title_ids, left, right):
                if same_event:
                    covered_false_negative.append(pair)
                else:
                    different_event_candidates += 1
            if predicted == same_event:
                counts["true_positive" if same_event else "true_negative"] += 1
            elif predicted:
                counts["false_positive"] += 1
                false_positive.append(pair)
            else:
                counts["false_negative"] += 1
                false_negative.append(pair)
    except ValueError:
        raise ValueError("synthetic_event_cluster_evaluation_invalid") from None

    report = {
        "schema_version": "synthetic-event-cluster-evaluation/0.1",
        "is_synthetic": True,
        "counts": {"labeled_pairs": len(labels), **counts},
        "false_positive_pairs": [list(pair) for pair in sorted(false_positive)],
        "false_negative_pairs": [list(pair) for pair in sorted(false_negative)],
    }
    if include_title_review:
        covered_count = len(covered_false_negative)
        report["title_review"] = {
            "labeled_candidates": covered_count + different_event_candidates,
            "same_event_candidates": covered_count,
            "different_event_candidates": different_event_candidates,
            "uncovered_false_negatives": len(false_negative) - covered_count,
            "covered_false_negative_pairs": [list(pair) for pair in sorted(covered_false_negative)],
        }
    return report


def adjudicate_synthetic_event_clusters(bundles, decisions, *, cutoff):
    """Report explicit decisions for eligible title-review pairs."""
    counts = dict.fromkeys(("same_event", "different_event", "needs_more_evidence"), 0)
    adjudications = {}
    try:
        if type(decisions) is not list or len(decisions) > 1000:
            raise ValueError
        plan = plan_synthetic_event_clusters(bundles, cutoff=cutoff)
        members = {member["event_version_id"]: member for member in plan["members"]}
        bundles_by_version = {bundle["event"]["event_version_id"]: bundle for bundle in bundles}
        exact_ids = _group_index(plan["exact_duplicate_groups"])
        title_ids = _group_index(plan["ambiguous_title_groups"])
        for entry in decisions:
            record(entry, {"event_version_ids", "decision"}, "adjudication")
            decision = entry["decision"]
            choice(decision, counts, "adjudication.decision")
            pair = _version_pair(entry["event_version_ids"], members)
            left, right = pair
            if (pair in adjudications or not _same_group(title_ids, left, right)
                    or _same_group(exact_ids, left, right)):
                raise ValueError
            counts[decision] += 1
            adjudications[pair] = {
                "decision": decision,
                "members": [
                    {**members[version_id], "bundle_sha256": payload_sha256(bundles_by_version[version_id])}
                    for version_id in pair
                ],
            }
    except ValueError:
        raise ValueError("synthetic_event_cluster_adjudication_invalid") from None

    return {
        "schema_version": "synthetic-event-cluster-adjudication/0.1",
        "is_synthetic": True,
        "cutoff": cutoff,
        "counts": {"decisions": len(decisions), **counts},
        "adjudications": [adjudications[pair] for pair in sorted(adjudications)],
    }


from contextlib import closing
from fractions import Fraction
import json
import sqlite3

from ...contracts import SHA256
from ...contracts.candidate_snapshot import canonical_json


# Formal NLP-03 snapshots are separate from the synthetic prototype above.
CLUSTER_SNAPSHOT_SCHEMA = "event-cluster-snapshot/0.1"
CLUSTER_RULES_VERSION = "nlp03-cluster-conflict/0.1"
ADJUDICATION_DECISIONS = frozenset({
    "same_event", "different_event", "progression_followup", "needs_more_evidence",
})
ADJUDICATOR_KINDS = frozenset({"human", "rule_override", "adjudicator_offline"})
AMBIGUOUS_CANDIDATE_REASONS = frozenset({
    "identical_title_different_content", "shared_entity_same_scope",
})

_NLP03_PROVENANCE = frozenset({
    "input_manifest_sha256", "replay_sha256", "extraction_run_id", "extraction_result_sha256",
})
_NLP03_EXCLUSIONS = ("excluded_after_cutoff_count", "excluded_synthetic_count", "excluded_not_accepted_count")
_NLP03_LIST_COUNTS = {
    "members": "members_count", "clusters": "clusters_count", "ambiguous_pairs": "ambiguous_pairs_count",
    "adjudications": "adjudications_count", "conflicts": "conflicts_count",
}
_NLP03_SNAPSHOT_FIELDS = frozenset("""
    schema_version rules_version cluster_version_id supersedes_cluster_version_id source_mode cutoff
    data_status is_synthetic mixed_test_data source_provenance exact_duplicate_links_count snapshot_sha256
""".split()) | frozenset(_NLP03_EXCLUSIONS) | _NLP03_LIST_COUNTS.keys() | frozenset(_NLP03_LIST_COUNTS.values())
_NLP03_MEMBER_FIELDS = frozenset("""
    event_id event_version_id version raw_item_id evidence_id relation storage_policy category markets
    content_sha256 bundle_sha256 available_at supersedes_event_version_id is_synthetic
""".split())
_NLP03_CLUSTER_FIELDS = frozenset("""
    cluster_id event_family_id is_synthetic member_event_version_ids member_event_ids member_evidence_ids
    supporting_evidence_ids reporting_evidence_ids contradicting_evidence_ids has_conflict exact_rule_links
    adjudicated_same_event_links progression_links unresolved_ambiguous_links
""".split())
_NLP03_CONFLICT_PROJECTION = (
    "cluster_id", "event_family_id", "member_event_version_ids", "supporting_evidence_ids",
    "reporting_evidence_ids", "contradicting_evidence_ids",
)
_NLP03_AMBIGUITY_FIELDS = frozenset({"event_version_ids", "candidate_reasons", "status"})
_NLP03_ADJUDICATION_FIELDS = frozenset({"event_version_ids", "decision", "adjudicator", "decided_at"})
_NLP03_SNAPSHOT_ADJUDICATION_FIELDS = _NLP03_ADJUDICATION_FIELDS | {"member_bundle_sha256s"}
_NLP03_EVIDENCE_FIELDS = {
    "supports": "supporting_evidence_ids", "reports": "reporting_evidence_ids",
    "contradicts": "contradicting_evidence_ids",
}
_NLP03_STORAGE_POLICIES = frozenset({"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"})
_NLP03_MARKETS = frozenset({"A", "US", "GLOBAL"})
_NLP03_AMBIGUITY_STATUSES = ADJUDICATION_DECISIONS | {"unadjudicated"}
_NLP03_LIMIT = 1000


class _NLP03Contradiction(ValueError):
    pass


def _nlp03_object(value, fields):
    if type(value) is not dict or any(type(key) is not str for key in value):
        raise ValueError
    record(value, fields, "cluster")


def _nlp03_check_json(value, *, bundle_payload=False, opaque_text=False):
    """Reject Python-specific types before comparing or hashing supplied records."""
    kind = type(value)
    if kind is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError
            _nlp03_check_json(key)
            # The upstream bundle's exact source and quotation retain literal line breaks.
            _nlp03_check_json(child, bundle_payload=bundle_payload,
                              opaque_text=bundle_payload and key in {"normalized_text", "quote"})
    elif kind is list:
        for child in value:
            _nlp03_check_json(child, bundle_payload=bundle_payload)
    elif kind is str:
        value.encode("utf-8")
        if any((ord(char) < 32 or ord(char) == 127) and not (opaque_text and char in "\t\r\n")
               for char in value):
            raise ValueError
    elif value is not None and kind not in {int, bool}:
        raise ValueError


def _nlp03_time(value):
    if type(value) is not str or not value.isascii():
        raise ValueError
    return instant(value, "cluster.timestamp")


def _nlp03_digest(value, *, nullable=False):
    from ...contracts import SHA256

    if nullable and value is None:
        return
    if type(value) is not str or SHA256.fullmatch(value) is None:
        raise ValueError


def _nlp03_nonnegative(value):
    if type(value) is not int or value < 0:
        raise ValueError


def _nlp03_sorted_strings(value, allowed):
    if (type(value) is not list or not value
            or any(type(item) is not str or item not in allowed for item in value)
            or value != sorted(set(value))):
        raise ValueError


def _nlp03_pair(value, members, *, sorted_pair=True):
    left, right = _version_pair(value, members)
    if sorted_pair and value != [left, right]:
        raise ValueError
    return left, right


def _nlp03_scope(member):
    return member["is_synthetic"], member["category"], tuple(member["markets"])


def _nlp03_data_status(members):
    statuses = {member["is_synthetic"] for member in members.values()}
    if not statuses:
        return "empty"
    if len(statuses) == 2:
        return "mixed"
    return "synthetic" if True in statuses else "real"


class _NLP03Components:
    def __init__(self, version_ids):
        self._parents = {version_id: version_id for version_id in version_ids}
        self._sizes = dict.fromkeys(self._parents, 1)

    def find(self, version_id):
        while self._parents[version_id] != version_id:
            parent = self._parents[version_id]
            self._parents[version_id] = self._parents[parent]
            version_id = self._parents[version_id]
        return version_id

    def join(self, left, right):
        left, right = self.find(left), self.find(right)
        if left == right:
            return
        if self._sizes[left] < self._sizes[right]:
            left, right = right, left
        self._parents[right] = left
        self._sizes[left] += self._sizes[right]


def _nlp03_components(members, exact_links):
    components = _NLP03Components(members)
    event_roots = {}
    for version_id, member in members.items():
        # Logical IDs can be reused in test data without joining real events.
        key = member["is_synthetic"], member["event_id"]
        components.join(version_id, event_roots.setdefault(key, version_id))
    for left, right in exact_links:
        components.join(left, right)
    return components


def _nlp03_merge_adjudications(components, adjudications):
    for (left, right), item in adjudications.items():
        if item["decision"] in {"same_event", "progression_followup"}:
            components.join(left, right)
    for (left, right), item in adjudications.items():
        if item["decision"] == "different_event" and components.find(left) == components.find(right):
            raise _NLP03Contradiction


def _nlp03_cluster_views(members, components, exact_links, ambiguity, adjudications):
    groups = defaultdict(list)
    for version_id in sorted(members):
        groups[components.find(version_id)].append(version_id)

    by_root = {}
    for root, version_ids in groups.items():
        event_ids = sorted({members[version_id]["event_id"] for version_id in version_ids})
        evidence = {field: [] for field in _NLP03_EVIDENCE_FIELDS.values()}
        for version_id in version_ids:
            member = members[version_id]
            evidence[_NLP03_EVIDENCE_FIELDS[member["relation"]]].append(member["evidence_id"])
        for evidence_ids in evidence.values():
            evidence_ids.sort()
        by_root[root] = {
            "cluster_id": f"clu_{payload_sha256(version_ids)[:16]}",
            "event_family_id": f"efam_{payload_sha256(event_ids)[:16]}",
            "is_synthetic": members[version_ids[0]]["is_synthetic"],
            "member_event_version_ids": version_ids,
            "member_event_ids": event_ids,
            "member_evidence_ids": sorted(members[version_id]["evidence_id"] for version_id in version_ids),
            **evidence,
            "has_conflict": bool(evidence["contradicting_evidence_ids"]),
            "exact_rule_links": [],
            "adjudicated_same_event_links": [],
            "progression_links": [],
            "unresolved_ambiguous_links": [],
        }
    for left, right in sorted(exact_links):
        by_root[components.find(left)]["exact_rule_links"].append([left, right])
    for (left, right), item in sorted(adjudications.items()):
        decision = item["decision"]
        if decision == "same_event":
            by_root[components.find(left)]["adjudicated_same_event_links"].append([left, right])
        elif decision == "progression_followup":
            by_root[components.find(left)]["progression_links"].append([left, right])
    for (left, right), item in sorted(ambiguity.items()):
        if item["status"] in {"unadjudicated", "needs_more_evidence"}:
            # A cross-cluster unresolved edge is visible from both endpoints.
            for root in {components.find(left), components.find(right)}:
                by_root[root]["unresolved_ambiguous_links"].append([left, right])
    clusters = sorted(by_root.values(), key=lambda cluster: cluster["cluster_id"])
    conflicts = [
        {**{field: cluster[field] for field in _NLP03_CONFLICT_PROJECTION},
         "resolution_status": "preserved_unresolved"}
        for cluster in clusters if cluster["has_conflict"]
    ]
    return clusters, conflicts


def _nlp03_validate_version(cluster_version_id, supersedes_cluster_version_id):
    identifier(cluster_version_id, "cluster_version_id")
    identifier(supersedes_cluster_version_id, "supersedes_cluster_version_id", nullable=True)
    if cluster_version_id == supersedes_cluster_version_id:
        raise ValueError


def _nlp03_validate_members(rows, cutoff_at):
    from ...contracts import EVENT_CATEGORIES

    members, revisions, evidence_ids, raw_identities = {}, set(), set(), {}
    for member in rows:
        _nlp03_object(member, _NLP03_MEMBER_FIELDS)
        for field in ("event_id", "event_version_id", "raw_item_id", "evidence_id"):
            identifier(member[field], "cluster.member_id")
        predecessor = member["supersedes_event_version_id"]
        identifier(predecessor, "cluster.member_predecessor", nullable=True)
        version_id = member["event_version_id"]
        if predecessor == version_id or type(member["version"]) is not int or member["version"] < 1:
            raise ValueError
        if type(member["is_synthetic"]) is not bool or _nlp03_time(member["available_at"]) > cutoff_at:
            raise ValueError
        choice(member["category"], EVENT_CATEGORIES, "cluster.category")
        choice(member["relation"], _NLP03_EVIDENCE_FIELDS, "cluster.relation")
        choice(member["storage_policy"], _NLP03_STORAGE_POLICIES, "cluster.storage_policy")
        if member["storage_policy"] == "full_text_fixture" and not member["is_synthetic"]:
            raise ValueError
        if member["storage_policy"] == "metadata_only" and member["relation"] != "reports":
            raise ValueError
        _nlp03_sorted_strings(member["markets"], _NLP03_MARKETS)
        _nlp03_digest(member["content_sha256"])
        _nlp03_digest(member["bundle_sha256"])
        revision = member["event_id"], member["version"]
        evidence_id = member["evidence_id"]
        raw_identity = member["content_sha256"], member["is_synthetic"], member["storage_policy"]
        if (version_id in members or revision in revisions or evidence_id in evidence_ids
                or raw_identities.setdefault(member["raw_item_id"], raw_identity) != raw_identity):
            raise ValueError
        members[version_id] = member
        revisions.add(revision)
        evidence_ids.add(evidence_id)
    if list(members) != sorted(members):
        raise ValueError
    return members


def _nlp03_validate_exact_links(clusters, members):
    exact_links = set()
    for cluster in clusters:
        _nlp03_object(cluster, _NLP03_CLUSTER_FIELDS)
        if type(cluster["is_synthetic"]) is not bool or type(cluster["has_conflict"]) is not bool:
            raise ValueError
        links = cluster["exact_rule_links"]
        if type(links) is not list:
            raise ValueError
        for link in links:
            left, right = link_pair = _nlp03_pair(link, members)
            a, b = members[left], members[right]
            # normalization_version is retained by the bound bundle digest, not exposed in members.
            if (_nlp03_scope(a) != _nlp03_scope(b) or a["content_sha256"] != b["content_sha256"]
                    or link_pair in exact_links):
                raise ValueError
            exact_links.add(link_pair)
    return exact_links


def _nlp03_validate_ambiguity(rows, members, exact_components):
    ambiguity = {}
    for item in rows:
        _nlp03_object(item, _NLP03_AMBIGUITY_FIELDS)
        left, right = pair = _nlp03_pair(item["event_version_ids"], members)
        if (pair in ambiguity or _nlp03_scope(members[left]) != _nlp03_scope(members[right])
                or exact_components.find(left) == exact_components.find(right)):
            raise ValueError
        _nlp03_sorted_strings(item["candidate_reasons"], AMBIGUOUS_CANDIDATE_REASONS)
        choice(item["status"], _NLP03_AMBIGUITY_STATUSES, "cluster.ambiguity_status")
        ambiguity[pair] = item
    if list(ambiguity) != sorted(ambiguity):
        raise ValueError
    return ambiguity


def _nlp03_bind_adjudication(item, members, ambiguity, cutoff_at, *, snapshot):
    fields = _NLP03_SNAPSHOT_ADJUDICATION_FIELDS if snapshot else _NLP03_ADJUDICATION_FIELDS
    _nlp03_object(item, fields)
    left, right = pair = _nlp03_pair(item["event_version_ids"], members, sorted_pair=snapshot)
    if pair not in ambiguity:
        raise ValueError
    choice(item["decision"], ADJUDICATION_DECISIONS, "cluster.adjudication_decision")
    choice(item["adjudicator"], ADJUDICATOR_KINDS, "cluster.adjudicator")
    decided_at = _nlp03_time(item["decided_at"])
    if not max(_nlp03_time(members[vid]["available_at"]) for vid in pair) <= decided_at <= cutoff_at:
        raise ValueError
    digests = [members[left]["bundle_sha256"], members[right]["bundle_sha256"]]
    if snapshot and item["member_bundle_sha256s"] != digests:
        raise ValueError
    return pair, {**item, "event_version_ids": [left, right], "member_bundle_sha256s": digests}


def _nlp03_adjudications(rows, members, ambiguity, cutoff_at, *, snapshot):
    if type(rows) is not list or len(rows) > _NLP03_LIMIT:
        raise ValueError
    adjudications = {}
    for item in rows:
        pair, binding = _nlp03_bind_adjudication(item, members, ambiguity, cutoff_at, snapshot=snapshot)
        if pair in adjudications:
            raise ValueError
        adjudications[pair] = binding
    if snapshot and list(adjudications) != sorted(adjudications):
        raise ValueError
    return adjudications


def validate_event_cluster_snapshot(snapshot):
    """Validate an NLP-03 snapshot and reconstruct its exact graph and projections."""
    try:
        _nlp03_object(snapshot, _NLP03_SNAPSHOT_FIELDS)
        _nlp03_check_json(snapshot)
        choice(snapshot["schema_version"], {CLUSTER_SNAPSHOT_SCHEMA}, "cluster.schema_version")
        choice(snapshot["rules_version"], {CLUSTER_RULES_VERSION}, "cluster.rules_version")
        _nlp03_validate_version(snapshot["cluster_version_id"], snapshot["supersedes_cluster_version_id"])
        cutoff_at = _nlp03_time(snapshot["cutoff"])
        mode = snapshot["source_mode"]
        choice(mode, {"bundles", "extraction_overlay"}, "cluster.source_mode")
        provenance = snapshot["source_provenance"]
        _nlp03_object(provenance, _NLP03_PROVENANCE)
        _nlp03_digest(provenance["input_manifest_sha256"])
        if mode == "bundles":
            if any(provenance[field] is not None for field in _NLP03_PROVENANCE - {"input_manifest_sha256"}):
                raise ValueError
            if snapshot["excluded_not_accepted_count"] != 0:
                raise ValueError
        else:
            _nlp03_digest(provenance["replay_sha256"])
            _nlp03_digest(provenance["extraction_result_sha256"])
            identifier(provenance["extraction_run_id"], "cluster.extraction_run_id")
        for field in (*_NLP03_EXCLUSIONS, "exact_duplicate_links_count", *_NLP03_LIST_COUNTS.values()):
            _nlp03_nonnegative(snapshot[field])
        for field, count in _NLP03_LIST_COUNTS.items():
            if type(snapshot[field]) is not list or len(snapshot[field]) != snapshot[count]:
                raise ValueError

        members = _nlp03_validate_members(snapshot["members"], cutoff_at)
        status = _nlp03_data_status(members)
        if (snapshot["data_status"] != status or snapshot["is_synthetic"] is not (status == "synthetic")
                or snapshot["mixed_test_data"] is not (status == "mixed")):
            raise ValueError
        exact_links = _nlp03_validate_exact_links(snapshot["clusters"], members)
        if snapshot["exact_duplicate_links_count"] != len(exact_links):
            raise ValueError
        components = _nlp03_components(members, exact_links)
        ambiguity = _nlp03_validate_ambiguity(snapshot["ambiguous_pairs"], members, components)
        adjudications = _nlp03_adjudications(snapshot["adjudications"], members, ambiguity, cutoff_at, snapshot=True)
        for pair, item in ambiguity.items():
            if item["status"] != adjudications.get(pair, {}).get("decision", "unadjudicated"):
                raise ValueError
        _nlp03_merge_adjudications(components, adjudications)
        clusters, conflicts = _nlp03_cluster_views(members, components, exact_links, ambiguity, adjudications)
        if snapshot["clusters"] != clusters or snapshot["conflicts"] != conflicts:
            raise ValueError

        digest = snapshot["snapshot_sha256"]
        _nlp03_digest(digest)
        if digest != payload_sha256({key: value for key, value in snapshot.items() if key != "snapshot_sha256"}):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("cluster_snapshot_invalid") from None


def _nlp03_validate_bundle_identity(bundles):
    """Check the entire input batch, including bundles not visible at the cutoff."""
    if type(bundles) is not list or len(bundles) > _NLP03_LIMIT:
        raise ValueError
    raw_items, version_ids, revisions, evidence_ids = {}, set(), set(), set()
    for bundle in bundles:
        _nlp03_check_json(bundle, bundle_payload=True)
        validate_bundle(bundle)
        raw, event, evidence = (bundle[key] for key in ("raw", "event", "evidence"))
        revision = event["event_id"], event["version"]
        if (event["event_version_id"] in version_ids or revision in revisions
                or evidence["evidence_id"] in evidence_ids
                or raw_items.setdefault(raw["raw_item_id"], raw) != raw):
            raise ValueError
        version_ids.add(event["event_version_id"])
        revisions.add(revision)
        evidence_ids.add(evidence["evidence_id"])


def _nlp03_available_at(bundle, executed_at=None):
    instants = [_nlp03_time(bundle[key]["available_at"]) for key in ("raw", "event", "evidence")]
    if executed_at is not None:
        instants.append(executed_at)
    return max(instants)


def _nlp03_fact(bundle, available_at, proposal=None):
    raw, event, evidence = (bundle[key] for key in ("raw", "event", "evidence"))
    content = event if proposal is None else proposal
    member = {
        **{key: event[key] for key in ("event_id", "event_version_id", "version", "supersedes_event_version_id")},
        **{key: raw[key] for key in ("raw_item_id", "storage_policy", "content_sha256", "is_synthetic")},
        "evidence_id": evidence["evidence_id"],
        "relation": evidence["relation"] if proposal is None else proposal["relation"],
        "category": content["category"],
        "markets": sorted(content["markets"]),
        "bundle_sha256": payload_sha256({"raw": raw, "event": event, "evidence": evidence}),
        "available_at": available_at.isoformat().replace("+00:00", "Z"),
    }
    normalization = raw["normalization_version"] if proposal is None else proposal["normalization_version"]
    entity_keys = {(entity["type"], entity["code"] or entity["name"]) for entity in content["entities"]}
    return member, normalization, content["title"], entity_keys


def _nlp03_candidate_graph(facts, members):
    from itertools import combinations

    exact_keys, scope_keys = defaultdict(list), defaultdict(list)
    for member, normalization, _, _ in facts:
        scope = _nlp03_scope(member)
        version_id = member["event_version_id"]
        exact_keys[(*scope, normalization, member["content_sha256"])].append(version_id)
        scope_keys[scope].append(version_id)
    exact_links = [
        (left, right)
        for version_ids in exact_keys.values()
        for left, right in combinations(version_ids, 2)
        if members[left]["event_id"] != members[right]["event_id"]
    ]
    exact_components = _nlp03_components(members, exact_links)
    exact_roots = {version_id: exact_components.find(version_id) for version_id in members}
    match_keys = {member["event_version_id"]: (title, entities) for member, _, title, entities in facts}
    ambiguity = {}
    for version_ids in scope_keys.values():
        for left, right in combinations(version_ids, 2):
            if exact_roots[left] == exact_roots[right]:
                continue
            left_title, left_entities = match_keys[left]
            right_title, right_entities = match_keys[right]
            reasons = []
            if left_title == right_title:
                reasons.append("identical_title_different_content")
            if not left_entities.isdisjoint(right_entities):
                reasons.append("shared_entity_same_scope")
            if reasons:
                ambiguity[left, right] = {
                    "event_version_ids": [left, right], "candidate_reasons": reasons, "status": "unadjudicated",
                }
    return exact_links, exact_components, ambiguity


def _nlp03_build_snapshot(facts, *, mode, provenance, exclusions, cutoff, cutoff_at,
                          cluster_version_id, supersedes_cluster_version_id, adjudications):
    facts.sort(key=lambda fact: fact[0]["event_version_id"])
    members = {member["event_version_id"]: member for member, _, _, _ in facts}
    if len(members) != len(facts):
        raise ValueError
    exact_links, components, ambiguity = _nlp03_candidate_graph(facts, members)
    decisions = _nlp03_adjudications(
        [] if adjudications is None else adjudications, members, ambiguity, cutoff_at, snapshot=False,
    )
    for pair, decision in decisions.items():
        ambiguity[pair]["status"] = decision["decision"]
    _nlp03_merge_adjudications(components, decisions)
    clusters, conflicts = _nlp03_cluster_views(members, components, exact_links, ambiguity, decisions)
    status = _nlp03_data_status(members)
    snapshot = {
        "schema_version": CLUSTER_SNAPSHOT_SCHEMA, "rules_version": CLUSTER_RULES_VERSION,
        "cluster_version_id": cluster_version_id, "supersedes_cluster_version_id": supersedes_cluster_version_id,
        "source_mode": mode, "cutoff": cutoff, "data_status": status,
        "is_synthetic": status == "synthetic", "mixed_test_data": status == "mixed",
        "source_provenance": provenance, **exclusions,
        "exact_duplicate_links_count": len(exact_links), "members": list(members.values()), "clusters": clusters,
        "ambiguous_pairs": [ambiguity[pair] for pair in sorted(ambiguity)],
        "adjudications": [decisions[pair] for pair in sorted(decisions)], "conflicts": conflicts,
    }
    snapshot.update({count: len(snapshot[field]) for field, count in _NLP03_LIST_COUNTS.items()})
    snapshot["snapshot_sha256"] = payload_sha256(snapshot)
    validate_event_cluster_snapshot(snapshot)
    return snapshot


def _nlp03_build_options(cutoff, cluster_version_id, supersedes_cluster_version_id, include_synthetic, adjudications):
    cutoff_at = _nlp03_time(cutoff)
    _nlp03_validate_version(cluster_version_id, supersedes_cluster_version_id)
    if type(include_synthetic) is not bool:
        raise ValueError
    if adjudications is not None:
        if type(adjudications) is not list or len(adjudications) > _NLP03_LIMIT:
            raise ValueError
        _nlp03_check_json(adjudications)
    return cutoff_at


def build_event_cluster_snapshot(
    bundles, *, cutoff, cluster_version_id, supersedes_cluster_version_id=None, adjudications=None,
    include_synthetic=False,
):
    """Build a deterministic NLP-03 graph from standard evidence bundles."""
    try:
        cutoff_at = _nlp03_build_options(
            cutoff, cluster_version_id, supersedes_cluster_version_id, include_synthetic, adjudications,
        )
        _nlp03_validate_bundle_identity(bundles)
        exclusions, facts = dict.fromkeys(_NLP03_EXCLUSIONS, 0), []
        for bundle in bundles:
            available_at = _nlp03_available_at(bundle)
            if available_at > cutoff_at:
                exclusions["excluded_after_cutoff_count"] += 1
            elif bundle["raw"]["is_synthetic"] and not include_synthetic:
                exclusions["excluded_synthetic_count"] += 1
            else:
                facts.append(_nlp03_fact(bundle, available_at))
        provenance = dict.fromkeys(sorted(_NLP03_PROVENANCE))
        provenance["input_manifest_sha256"] = payload_sha256(
            sorted(bundles, key=lambda bundle: bundle["event"]["event_version_id"]),
        )
        return _nlp03_build_snapshot(
            facts, mode="bundles", provenance=provenance, exclusions=exclusions, cutoff=cutoff,
            cutoff_at=cutoff_at, cluster_version_id=cluster_version_id,
            supersedes_cluster_version_id=supersedes_cluster_version_id, adjudications=adjudications,
        )
    except _NLP03Contradiction:
        raise ValueError("cluster_adjudication_contradiction") from None
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise ValueError("cluster_snapshot_invalid") from None



def _nlp03_overlay_inputs(replay_dir, extraction_result_path):
    from hashlib import sha256

    from ...ops.candidate_snapshot import _read_json
    from .evidence import _load_replay, _safe_path, verify_extraction_run_file

    result_path = _safe_path(extraction_result_path)
    directory = _safe_path(replay_dir)
    if result_path.is_relative_to(directory) or directory.is_relative_to(result_path):
        raise ValueError
    _, result, data = _read_json(result_path, 2 * 1024 * 1024)
    verification = verify_extraction_run_file(directory, result_path)
    _, replay, bundles = _load_replay(directory)
    result_sha256 = sha256(data).hexdigest()
    # Consume exactly the frozen files validated in the two independent reads.
    if (result_sha256 != verification["result_sha256"]
            or replay["replay_sha256"] != verification["replay_sha256"]
            or replay["input_manifest_sha256"] != verification["input_manifest_sha256"]):
        raise ValueError
    return result, bundles, {
        "input_manifest_sha256": verification["input_manifest_sha256"],
        "replay_sha256": verification["replay_sha256"],
        "extraction_run_id": verification["run_id"],
        "extraction_result_sha256": result_sha256,
    }


def build_event_cluster_snapshot_from_extraction(
    replay_dir, extraction_result_path, *, cutoff, cluster_version_id, supersedes_cluster_version_id=None,
    adjudications=None, include_synthetic=False,
):
    """Build from proposals already bound by the frozen offline extraction verifier."""
    try:
        cutoff_at = _nlp03_build_options(
            cutoff, cluster_version_id, supersedes_cluster_version_id, include_synthetic, adjudications,
        )
        result, bundles, provenance = _nlp03_overlay_inputs(replay_dir, extraction_result_path)
        executed_at = _nlp03_time(result["executed_at"])
        exclusions, facts = dict.fromkeys(_NLP03_EXCLUSIONS, 0), []
        if executed_at > cutoff_at:
            exclusions["excluded_after_cutoff_count"] = result["selected_count"]
        else:
            for item, bundle in zip(result["results"], bundles[:result["selected_count"]], strict=True):
                available_at = _nlp03_available_at(bundle, executed_at)
                if available_at > cutoff_at:
                    exclusions["excluded_after_cutoff_count"] += 1
                elif item["status"] != "accepted":
                    exclusions["excluded_not_accepted_count"] += 1
                elif bundle["raw"]["is_synthetic"] and not include_synthetic:
                    exclusions["excluded_synthetic_count"] += 1
                else:
                    facts.append(_nlp03_fact(bundle, available_at, item["proposal"]))
        return _nlp03_build_snapshot(
            facts, mode="extraction_overlay", provenance=provenance, exclusions=exclusions, cutoff=cutoff,
            cutoff_at=cutoff_at, cluster_version_id=cluster_version_id,
            supersedes_cluster_version_id=supersedes_cluster_version_id, adjudications=adjudications,
        )
    except _NLP03Contradiction:
        raise ValueError("cluster_adjudication_contradiction") from None
    except (KeyError, TypeError, ValueError, OverflowError, RuntimeError, OSError):
        raise ValueError("cluster_snapshot_invalid") from None


CLUSTER_EVALUATION_SCHEMA = "cluster-evaluation-report/0.1"
CLUSTER_RECORD_SCHEMA = "cluster-snapshot-record/0.1"
CLUSTER_LEDGER_VERIFICATION_SCHEMA = "cluster-ledger-verification/0.1"
CLUSTER_LEDGER_FILENAME = "cluster-snapshots.db"

_CLUSTER_EVALUATION_FIELDS = {
    "schema_version", "rules_version", "cluster_version_id", "snapshot_sha256", "cutoff",
    "read_only", "network_called", "model_called", "labeled_pairs_count",
    "exact_rules_metrics", "final_clusters_metrics", "ambiguous_queue_coverage", "report_sha256",
}
_CLUSTER_EVALUATION_COUNT_FIELDS = (
    "labeled_pairs", "true_positive", "false_positive", "false_negative", "true_negative",
)
_CLUSTER_EVALUATION_METRICS_FIELDS = set(_CLUSTER_EVALUATION_COUNT_FIELDS) | {
    "precision_bps", "recall_bps", "f1_bps", "false_positive_pairs", "false_negative_pairs",
}
_CLUSTER_EVALUATION_COVERAGE_COUNTS = (
    "exact_fn_total", "covered_by_ambiguous_queue_count", "uncovered_exact_fn_count",
    "different_event_ambiguous_pairs_count",
)
_CLUSTER_RECORD_FIELDS = {
    "schema_version", "cluster_version_id", "snapshot_sha256", "idempotent_replay", "snapshot",
}
_CLUSTER_LEDGER_COUNTS = (
    "snapshots_count", "roots_count", "revisions_count", "total_clusters_count", "total_conflicts_count",
    "synthetic_snapshots_count", "non_synthetic_snapshots_count",
)
_CLUSTER_LEDGER_VERIFICATION_FIELDS = set(_CLUSTER_LEDGER_COUNTS) | {
    "schema_version", "status", "read_only", "network_called", "model_called", "db_schema_version",
}
_CLUSTER_LEDGER_DB_VERSION = 1
_CLUSTER_LEDGER_COMMIT_ERRORS = {
    "cluster_version_id_conflict", "cluster_predecessor_invalid", "cluster_cutoff_regressed",
}


def _cluster_evaluation_object(value, fields):
    if type(value) is not dict or any(type(key) is not str for key in value) or value.keys() != fields:
        raise ValueError


def _cluster_evaluation_choices(value, expected):
    for key, item in expected.items():
        field = value[key]
        if type(field) is not type(item) or field != item:
            raise ValueError


def _cluster_evaluation_counts(value, keys):
    if any(type(value[key]) is not int or value[key] < 0 for key in keys):
        raise ValueError


def _cluster_evaluation_hash(value):
    if type(value) is not str or SHA256.fullmatch(value) is None:
        raise ValueError


def _cluster_evaluation_pair(value):
    if type(value) is not list or len(value) != 2:
        raise ValueError
    left, right = value
    identifier(left, "event_version_id")
    identifier(right, "event_version_id")
    if left == right:
        raise ValueError
    return tuple(sorted(value))


def _cluster_evaluation_sorted_pairs(values):
    if type(values) is not list:
        raise ValueError
    pairs = []
    for value in values:
        pair = _cluster_evaluation_pair(value)
        if list(pair) != value or (pairs and pairs[-1] >= pair):
            raise ValueError
        pairs.append(pair)
    return set(pairs)


def _cluster_evaluation_bps(tp, fp, fn):
    ratios = ((tp, tp + fp), (tp, tp + fn), (2 * tp, 2 * tp + fp + fn))
    return {
        field: round(Fraction(numerator, denominator) * 10000) if denominator else None
        for field, (numerator, denominator) in zip(("precision_bps", "recall_bps", "f1_bps"), ratios, strict=True)
    }


def _cluster_evaluation_validate_metrics(metrics, labeled):
    _cluster_evaluation_object(metrics, _CLUSTER_EVALUATION_METRICS_FIELDS)
    _cluster_evaluation_counts(metrics, _CLUSTER_EVALUATION_COUNT_FIELDS)
    total, tp, fp, fn, tn = (metrics[key] for key in _CLUSTER_EVALUATION_COUNT_FIELDS)
    _cluster_evaluation_choices(metrics, _cluster_evaluation_bps(tp, fp, fn))
    false_positives = _cluster_evaluation_sorted_pairs(metrics["false_positive_pairs"])
    false_negatives = _cluster_evaluation_sorted_pairs(metrics["false_negative_pairs"])
    if (total != labeled or tp + fp + fn + tn != labeled
            or len(false_positives) != fp or len(false_negatives) != fn
            or not false_positives.isdisjoint(false_negatives)):
        raise ValueError
    return false_positives, false_negatives


def validate_cluster_evaluation_report(report):
    """Validate the frozen evaluation report, including exact scores and digest."""
    try:
        _cluster_evaluation_object(report, _CLUSTER_EVALUATION_FIELDS)
        _cluster_evaluation_choices(report, {
            "schema_version": CLUSTER_EVALUATION_SCHEMA, "rules_version": CLUSTER_RULES_VERSION,
            "read_only": True, "network_called": False, "model_called": False,
        })
        identifier(report["cluster_version_id"], "cluster_version_id")
        instant(report["cutoff"], "cutoff")
        if not report["cutoff"].isascii():
            raise ValueError
        _cluster_evaluation_hash(report["snapshot_sha256"])
        _cluster_evaluation_hash(report["report_sha256"])
        _cluster_evaluation_counts(report, ("labeled_pairs_count",))
        exact = report["exact_rules_metrics"]
        final = report["final_clusters_metrics"]
        labeled = report["labeled_pairs_count"]
        exact_fp, exact_fn = _cluster_evaluation_validate_metrics(exact, labeled)
        final_fp, final_fn = _cluster_evaluation_validate_metrics(final, labeled)
        if (not exact_fp <= final_fp or not final_fn <= exact_fn or not final_fp.isdisjoint(exact_fn)
                or exact["true_positive"] + exact["false_negative"]
                != final["true_positive"] + final["false_negative"]):
            raise ValueError
        coverage = report["ambiguous_queue_coverage"]
        _cluster_evaluation_object(coverage, set(_CLUSTER_EVALUATION_COVERAGE_COUNTS) | {"covered_exact_fn_pairs"})
        _cluster_evaluation_counts(coverage, _CLUSTER_EVALUATION_COVERAGE_COUNTS)
        covered_pairs = _cluster_evaluation_sorted_pairs(coverage["covered_exact_fn_pairs"])
        total, covered, uncovered, different = (coverage[key] for key in _CLUSTER_EVALUATION_COVERAGE_COUNTS)
        if (total != len(exact_fn) or covered + uncovered != total or covered != len(covered_pairs)
                or not covered_pairs <= exact_fn or different > exact["true_negative"]
                or report["report_sha256"] != payload_sha256({
                    key: value for key, value in report.items() if key != "report_sha256"
                })):
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError("cluster_evaluation_invalid") from None


def _cluster_evaluation_exact_groups(snapshot):
    members = {member["event_version_id"]: member for member in snapshot["members"]}
    links = (pair for cluster in snapshot["clusters"] for pair in cluster["exact_rule_links"])
    components = _nlp03_components(members, links)
    return {version: components.find(version) for version in members}


def _cluster_evaluation_metrics(labels, groups):
    tp = tn = 0
    false_positives = []
    false_negatives = []
    for left, right in sorted(labels):
        expected = labels[left, right]
        predicted = groups[left] == groups[right]
        if predicted and expected:
            tp += 1
        elif predicted:
            false_positives.append([left, right])
        elif expected:
            false_negatives.append([left, right])
        else:
            tn += 1
    fp, fn = len(false_positives), len(false_negatives)
    return {
        "labeled_pairs": len(labels),
        "true_positive": tp, "false_positive": fp, "false_negative": fn, "true_negative": tn,
        **_cluster_evaluation_bps(tp, fp, fn),
        "false_positive_pairs": false_positives, "false_negative_pairs": false_negatives,
    }


def evaluate_cluster_snapshot(snapshot, labels):
    """Score exact rule groups and final clusters against explicit visible pair labels."""
    try:
        validate_event_cluster_snapshot(snapshot)
        if type(labels) is not list:
            raise ValueError
        members = {member["event_version_id"]: member["event_id"] for member in snapshot["members"]}
        labeled = {}
        for label in labels:
            _cluster_evaluation_object(label, {"event_version_ids", "same_event"})
            pair = _cluster_evaluation_pair(label["event_version_ids"])
            left, right = pair
            same_event = label["same_event"]
            if (left not in members or right not in members or members[left] == members[right]
                    or type(same_event) is not bool or pair in labeled):
                raise ValueError
            labeled[pair] = same_event
        exact_metrics = _cluster_evaluation_metrics(labeled, _cluster_evaluation_exact_groups(snapshot))
        final_groups = {
            version: cluster["cluster_id"]
            for cluster in snapshot["clusters"] for version in cluster["member_event_version_ids"]
        }
        final_metrics = _cluster_evaluation_metrics(labeled, final_groups)
        queue = {tuple(candidate["event_version_ids"]) for candidate in snapshot["ambiguous_pairs"]}
        covered = [pair for pair in exact_metrics["false_negative_pairs"] if tuple(pair) in queue]
        report = {
            "schema_version": CLUSTER_EVALUATION_SCHEMA, "rules_version": CLUSTER_RULES_VERSION,
            "cluster_version_id": snapshot["cluster_version_id"], "snapshot_sha256": snapshot["snapshot_sha256"],
            "cutoff": snapshot["cutoff"], "read_only": True, "network_called": False, "model_called": False,
            "labeled_pairs_count": len(labeled), "exact_rules_metrics": exact_metrics,
            "final_clusters_metrics": final_metrics, "ambiguous_queue_coverage": {
                "exact_fn_total": exact_metrics["false_negative"],
                "covered_by_ambiguous_queue_count": len(covered),
                "uncovered_exact_fn_count": exact_metrics["false_negative"] - len(covered),
                "covered_exact_fn_pairs": covered,
                "different_event_ambiguous_pairs_count": sum(not labeled[pair] for pair in labeled.keys() & queue),
            },
        }
        report["report_sha256"] = payload_sha256(report)
        validate_cluster_evaluation_report(report)
        return report
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError("cluster_evaluation_invalid") from None


def validate_cluster_snapshot_record(record):
    """Validate a snapshot receipt and its embedded immutable payload."""
    try:
        _cluster_evaluation_object(record, _CLUSTER_RECORD_FIELDS)
        _cluster_evaluation_choices(record, {"schema_version": CLUSTER_RECORD_SCHEMA})
        if type(record["idempotent_replay"]) is not bool:
            raise ValueError
        snapshot = record["snapshot"]
        validate_event_cluster_snapshot(snapshot)
        _cluster_evaluation_choices(record, {
            "cluster_version_id": snapshot["cluster_version_id"],
            "snapshot_sha256": snapshot["snapshot_sha256"],
        })
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError("cluster_commit_invalid") from None


def validate_cluster_ledger_verification(report):
    """Validate the frozen read-only ledger summary and its count partitions."""
    try:
        _cluster_evaluation_object(report, _CLUSTER_LEDGER_VERIFICATION_FIELDS)
        _cluster_evaluation_choices(report, {
            "schema_version": CLUSTER_LEDGER_VERIFICATION_SCHEMA, "status": "verified",
            "db_schema_version": _CLUSTER_LEDGER_DB_VERSION, "read_only": True,
            "network_called": False, "model_called": False,
        })
        _cluster_evaluation_counts(report, _CLUSTER_LEDGER_COUNTS)
        total = report["snapshots_count"]
        if (report["roots_count"] + report["revisions_count"] != total
                or report["synthetic_snapshots_count"] + report["non_synthetic_snapshots_count"] != total
                or report["total_conflicts_count"] > report["total_clusters_count"]):
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        raise ValueError("cluster_ledger_invalid") from None


def _cluster_ledger_create_schema(db):
    db.execute("""CREATE TABLE cluster_snapshots(
        cluster_version_id TEXT PRIMARY KEY,
        predecessor_id TEXT UNIQUE REFERENCES cluster_snapshots(cluster_version_id),
        cutoff TEXT NOT NULL,
        data_status TEXT NOT NULL,
        snapshot_sha256 TEXT NOT NULL,
        payload TEXT NOT NULL
    ) WITHOUT ROWID""")
    for operation in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER cluster_snapshots_no_{operation.lower()}
            BEFORE {operation} ON cluster_snapshots BEGIN SELECT RAISE(ABORT,'append_only'); END""")
    # Check both unique constraints on INSERT too: SQLite REPLACE can bypass
    # DELETE triggers on connections with recursive triggers disabled.
    db.execute("""CREATE TRIGGER cluster_snapshots_insert_guard BEFORE INSERT ON cluster_snapshots
        WHEN CASE WHEN typeof(NEW.payload) IS NOT 'text' OR json_valid(NEW.payload)=0 THEN 1 ELSE
            json_type(NEW.payload) IS NOT 'object'
            OR json_type(NEW.payload,'$.cluster_version_id') IS NOT 'text'
            OR json_type(NEW.payload,'$.supersedes_cluster_version_id')
                IS NOT (CASE WHEN NEW.predecessor_id IS NULL THEN 'null' ELSE 'text' END)
            OR json_type(NEW.payload,'$.cutoff') IS NOT 'text'
            OR json_type(NEW.payload,'$.data_status') IS NOT 'text'
            OR json_type(NEW.payload,'$.snapshot_sha256') IS NOT 'text'
            OR json_extract(NEW.payload,'$.cluster_version_id') IS NOT NEW.cluster_version_id
            OR json_extract(NEW.payload,'$.supersedes_cluster_version_id') IS NOT NEW.predecessor_id
            OR json_extract(NEW.payload,'$.cutoff') IS NOT NEW.cutoff
            OR json_extract(NEW.payload,'$.data_status') IS NOT NEW.data_status
            OR json_extract(NEW.payload,'$.snapshot_sha256') IS NOT NEW.snapshot_sha256
            OR EXISTS(SELECT 1 FROM cluster_snapshots
                WHERE cluster_version_id=NEW.cluster_version_id OR predecessor_id=NEW.predecessor_id)
            OR (NEW.predecessor_id IS NOT NULL AND (NEW.predecessor_id=NEW.cluster_version_id
                OR NOT EXISTS(SELECT 1 FROM cluster_snapshots WHERE cluster_version_id=NEW.predecessor_id)))
        END BEGIN SELECT RAISE(ABORT,'cluster_snapshot_insert_invalid'); END""")
    db.execute(f"PRAGMA user_version={_CLUSTER_LEDGER_DB_VERSION}")


def _cluster_ledger_schema(db):
    return db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()


def _cluster_ledger_verify_schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != _CLUSTER_LEDGER_DB_VERSION:
        raise ValueError
    with closing(sqlite3.connect(":memory:")) as reference:
        _cluster_ledger_create_schema(reference)
        if _cluster_ledger_schema(db) != _cluster_ledger_schema(reference):
            raise ValueError


def _cluster_ledger_preflight(root, *, allow_missing=False):
    from ...ops.backup import _linked

    path = root / CLUSTER_LEDGER_FILENAME
    if (root.exists() and not root.is_dir()) or _linked(root) or _linked(path):
        raise ValueError
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if _linked(sidecar) or sidecar.exists():
            raise ValueError
    if allow_missing and not path.exists():
        return path, False
    if not path.is_file():
        raise ValueError
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError
    return path, True


def _cluster_ledger_row(snapshot, encoded):
    return (
        snapshot["cluster_version_id"], snapshot["supersedes_cluster_version_id"], snapshot["cutoff"],
        snapshot["data_status"], snapshot["snapshot_sha256"], encoded,
    )


def _cluster_ledger_decode(row):
    encoded = row[-1]
    if type(encoded) is not str:
        raise ValueError
    snapshot = json.loads(encoded)
    validate_event_cluster_snapshot(snapshot)
    # Reject duplicate keys, noncanonical encodings and altered columns.
    if _cluster_ledger_row(snapshot, canonical_json(snapshot)) != tuple(row):
        raise ValueError
    return snapshot


def _cluster_ledger_receipt(snapshot, *, idempotent_replay=False):
    return {
        "schema_version": CLUSTER_RECORD_SCHEMA, "cluster_version_id": snapshot["cluster_version_id"],
        "snapshot_sha256": snapshot["snapshot_sha256"], "idempotent_replay": idempotent_replay, "snapshot": snapshot,
    }


_CLUSTER_LEDGER_SELECT = """SELECT cluster_version_id,predecessor_id,cutoff,data_status,snapshot_sha256,payload
    FROM cluster_snapshots"""


def _cluster_ledger_store(db, snapshot, encoded):
    identity, predecessor, cutoff, *_ = _cluster_ledger_row(snapshot, encoded)
    current = db.execute(_CLUSTER_LEDGER_SELECT + " WHERE cluster_version_id=?", (identity,)).fetchone()
    if current is not None:
        saved = _cluster_ledger_decode(current)
        if current[-1] != encoded:
            raise ValueError("cluster_version_id_conflict")
        return _cluster_ledger_receipt(saved, idempotent_replay=True)
    if predecessor is not None:
        parent = db.execute(_CLUSTER_LEDGER_SELECT + " WHERE cluster_version_id=?", (predecessor,)).fetchone()
        child = db.execute("SELECT 1 FROM cluster_snapshots WHERE predecessor_id=?", (predecessor,)).fetchone()
        if parent is None or child is not None:
            raise ValueError("cluster_predecessor_invalid")
        previous = _cluster_ledger_decode(parent)
        if instant(cutoff, "cutoff") < instant(previous["cutoff"], "cutoff"):
            raise ValueError("cluster_cutoff_regressed")
    db.execute("INSERT INTO cluster_snapshots VALUES (?,?,?,?,?,?)", _cluster_ledger_row(snapshot, encoded))
    return _cluster_ledger_receipt(snapshot)


def commit_cluster_snapshot(cluster_dir, snapshot):
    """Append a validated immutable root or revision, or replay an identical receipt."""
    from .evidence import _safe_path

    try:
        validate_event_cluster_snapshot(snapshot)
        encoded = canonical_json(snapshot)
        # Keep the receipt and stored row bound to the same detached, validated payload.
        snapshot = json.loads(encoded)
        validate_event_cluster_snapshot(snapshot)
        root = _safe_path(cluster_dir)
        path, exists = _cluster_ledger_preflight(root, allow_missing=True)
        if not exists and snapshot["supersedes_cluster_version_id"] is not None:
            raise ValueError("cluster_predecessor_invalid")
        if not exists:
            root.mkdir(parents=True, exist_ok=True)
            if _safe_path(root) != root:
                raise ValueError
            path, exists = _cluster_ledger_preflight(root, allow_missing=True)
        mode = "rw" if exists else "rwc"
        with closing(sqlite3.connect(
                path.as_uri() + f"?mode={mode}", uri=True, isolation_level=None, timeout=5)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA recursive_triggers=ON")
            if db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ValueError
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not exists and db.execute("PRAGMA user_version").fetchone()[0] == 0 and not _cluster_ledger_schema(db):
                    _cluster_ledger_create_schema(db)
                _cluster_ledger_verify_schema(db)
                receipt = _cluster_ledger_store(db, snapshot, encoded)
            return receipt
    except ValueError as exc:
        if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in _CLUSTER_LEDGER_COMMIT_ERRORS:
            raise ValueError(exc.args[0]) from None
        raise ValueError("cluster_commit_invalid") from None
    except (OSError, RuntimeError, sqlite3.Error, TypeError, KeyError, OverflowError):
        raise ValueError("cluster_commit_invalid") from None


def _cluster_ledger_chains(snapshots):
    roots, successors = [], {}
    for identity, snapshot in snapshots.items():
        predecessor = snapshot["supersedes_cluster_version_id"]
        if predecessor is None:
            roots.append(identity)
        else:
            if predecessor in successors or predecessor not in snapshots:
                raise ValueError
            parent = snapshots[predecessor]
            if instant(snapshot["cutoff"], "cutoff") < instant(parent["cutoff"], "cutoff"):
                raise ValueError
            successors[predecessor] = identity
    chains, visited = {}, set()
    for identity in roots:
        chain = chains[identity] = []
        while identity is not None:
            if identity in visited:
                raise ValueError
            visited.add(identity)
            chain.append(identity)
            identity = successors.get(identity)
    if len(visited) != len(snapshots):
        raise ValueError
    return chains


def _cluster_ledger_inventory(cluster_dir):
    from .evidence import _safe_path

    try:
        path, _ = _cluster_ledger_preflight(_safe_path(cluster_dir))
        with closing(sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN")
                _cluster_ledger_verify_schema(db)
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise ValueError
                snapshots = {row[0]: _cluster_ledger_decode(row) for row in db.execute(_CLUSTER_LEDGER_SELECT)}
                return snapshots, _cluster_ledger_chains(snapshots)
    except (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("cluster_ledger_invalid") from None


def verify_cluster_snapshot_ledger(cluster_dir):
    """Verify the ledger schema, canonical payloads and complete revision chains without writes."""
    snapshots, chains = _cluster_ledger_inventory(cluster_dir)
    total, roots = len(snapshots), len(chains)
    synthetic = sum(snapshot["is_synthetic"] for snapshot in snapshots.values())
    report = {
        "schema_version": CLUSTER_LEDGER_VERIFICATION_SCHEMA, "status": "verified",
        "read_only": True, "network_called": False, "model_called": False,
        "db_schema_version": _CLUSTER_LEDGER_DB_VERSION, "snapshots_count": total, "roots_count": roots,
        "revisions_count": total - roots,
        "total_clusters_count": sum(snapshot["clusters_count"] for snapshot in snapshots.values()),
        "total_conflicts_count": sum(snapshot["conflicts_count"] for snapshot in snapshots.values()),
        "synthetic_snapshots_count": synthetic, "non_synthetic_snapshots_count": total - synthetic,
    }
    validate_cluster_ledger_verification(report)
    return report


def read_cluster_snapshot(cluster_dir, cluster_version_id):
    """Return the immutable record for one version, or None if it is absent."""
    try:
        identifier(cluster_version_id, "cluster_version_id")
    except ValueError:
        raise ValueError("cluster_ledger_invalid") from None
    snapshots, _ = _cluster_ledger_inventory(cluster_dir)
    snapshot = snapshots.get(cluster_version_id)
    return None if snapshot is None else _cluster_ledger_receipt(snapshot)


def list_cluster_snapshot_chain(cluster_dir, root_cluster_version_id):
    """Return immutable records in predecessor order, or an empty list for an unknown root."""
    try:
        identifier(root_cluster_version_id, "root_cluster_version_id")
    except ValueError:
        raise ValueError("cluster_ledger_invalid") from None
    snapshots, chains = _cluster_ledger_inventory(cluster_dir)
    return [_cluster_ledger_receipt(snapshots[identity]) for identity in chains.get(root_cluster_version_id, ())]
