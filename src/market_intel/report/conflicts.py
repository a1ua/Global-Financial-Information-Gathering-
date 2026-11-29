"""Read-only conflict and revision lineage view for a verified session brief."""

from collections import Counter, defaultdict
from hashlib import sha256
import json

from ..contracts import identifier, instant, validate_bundle
from ..contracts.candidate_snapshot import payload_sha256
from ..contracts.session_brief import validate_session_brief_manifest
from ..contracts.session_brief_conflicts import (
    SCHEMA_VERSION, derive_reason_codes, validate_session_brief_conflicts_report,
)
from ..llm.client import _strict_loads
from .session_brief import _build_documents, _digest, _safe_dir, _safe_file, verify_session_brief


def _payload(db, table, identity):
    row = db.execute(f"SELECT payload FROM {table} WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError("session_brief_conflicts_input_missing")
    return _strict_loads(row[0])


def _load_visible_bundle(db, workspace, version_id, event, cutoff):
    if type(event) is not dict:
        raise ValueError("session_brief_conflicts_invalid_bundle")
    event_at = instant(event.get("available_at"), "event.available_at")
    if event_at > cutoff:
        return None

    times = [(event_at, event["available_at"])]
    if event.get("is_synthetic") is False:
        row = db.execute("SELECT committed_at FROM availability_receipts WHERE event_version_id=?",
                         (version_id,)).fetchone()
        if row is None:
            return None
        committed = instant(row[0], "receipt.committed_at")
        if committed > cutoff:
            return None
        times.append((committed, row[0]))

    references = []
    for field in ("input_raw_item_ids", "evidence_ids"):
        ids = event.get(field)
        if type(ids) is not list or len(ids) != 1:
            raise ValueError("session_brief_conflicts_invalid_bundle")
        identifier(ids[0], "bundle.reference")
        references.append(ids[0])
    raw_id, evidence_id = references
    raw = _payload(db, "raw_items", raw_id)
    evidence = _payload(db, "evidence", evidence_id)
    for item in (raw, evidence):
        if type(item) is not dict:
            raise ValueError("session_brief_conflicts_invalid_bundle")
        available = instant(item.get("available_at"), "available_at")
        if available > cutoff:
            return None
        times.append((available, item["available_at"]))

    bundle = {"raw": raw, "event": event, "evidence": evidence}
    validate_bundle(bundle)
    if (event["event_version_id"] != version_id or raw["raw_item_id"] != raw_id
            or evidence["evidence_id"] != evidence_id):
        raise ValueError("session_brief_conflicts_identity_mismatch")
    content = _safe_file(workspace, raw["content_ref"]).read_bytes()
    if sha256(content).hexdigest() != raw["content_sha256"]:
        raise ValueError("session_brief_conflicts_content_corrupt")
    return bundle, max(times, key=lambda entry: entry[0])[1]


def _collect_lineages(db, workspace, manifest):
    cutoff = instant(manifest["information_cutoff"], "information_cutoff")
    published = {}
    lineages = {}
    for version_id in manifest["input_manifest"]["event_version_ids"]:
        event = _payload(db, "event_versions", version_id)
        found = _load_visible_bundle(db, workspace, version_id, event, cutoff)
        event_id = event["event_id"]
        if found is None or event_id in published:
            raise ValueError("session_brief_conflicts_invalid_selection")
        published[event_id] = found
        lineages[event_id] = [found]

    if not published:
        return published, lineages
    rows = db.execute(
        "SELECT id,payload FROM event_versions "
        "WHERE json_extract(payload,'$.event_id') IN (SELECT value FROM json_each(?))",
        (json.dumps(list(published)),),
    )
    for version_id, payload in rows:
        event = _strict_loads(payload)
        event_id = event["event_id"]
        published_event = published[event_id][0]["event"]
        if version_id == published_event["event_version_id"]:
            continue
        version = event.get("version")
        if type(version) is not int or version < 1 or version == published_event["version"]:
            raise ValueError("session_brief_conflicts_invalid_revision")
        if version < published_event["version"]:
            found = _load_visible_bundle(db, workspace, version_id, event, cutoff)
            if found is not None:
                lineages[event_id].append(found)
    return published, lineages


def _version_record(bundle, available_at):
    event = bundle["event"]
    return {
        "event_version_id": event["event_version_id"],
        "version": event["version"],
        "raw_item_id": bundle["raw"]["raw_item_id"],
        "evidence_id": bundle["evidence"]["evidence_id"],
        "relation": bundle["evidence"]["relation"],
        "supersedes_event_version_id": event["supersedes_event_version_id"],
        "available_at": available_at,
        "bundle_sha256": payload_sha256(bundle),
    }


def _check_verified_snapshot(manifest, published, verified_hashes):
    # The existing verifier owns its transaction. Rebind this audit snapshot to its verified artifacts.
    bundles = [bundle for bundle, _ in published.values()]
    raw_map = {b["raw"]["raw_item_id"]: b["raw"] for b in bundles}
    evidence_map = {b["evidence"]["evidence_id"]: b["evidence"] for b in bundles}
    inputs = manifest["input_manifest"]
    if set(raw_map) != set(inputs["raw_item_ids"]) or set(evidence_map) != set(inputs["evidence_ids"]):
        raise ValueError("session_brief_conflicts_manifest_changed")
    html, markdown, watch_count = _build_documents(
        report_id=manifest["report_id"], run_id=manifest["run_id"], report_type=manifest["report_type"],
        market_session_date=manifest["market_session_date"], display_timezone=manifest["display_timezone"],
        cutoff=manifest["information_cutoff"], supersedes_report_id=manifest["supersedes_report_id"],
        synthetic=manifest["is_synthetic"], mixed="mixed_test_data" in manifest["reason_codes"],
        reason_codes=manifest["reason_codes"], selected=[b["event"] for b in bundles],
        raw_map=raw_map, evidence_map=evidence_map,
    )
    if ({"brief.html": _digest(html), "brief.md": _digest(markdown)} != verified_hashes
            or watch_count != manifest["sections"]["watch_items_count"]):
        raise ValueError("session_brief_conflicts_manifest_changed")


def _relation_counts(bundles):
    counts = Counter(bundle["evidence"]["relation"] for bundle in bundles)
    return {relation: counts[relation] for relation in ("supports", "reports", "contradicts")}


def _overlap_groups(bundles):
    titles = defaultdict(list)
    exact = defaultdict(list)
    for bundle in bundles:
        event, raw = bundle["event"], bundle["raw"]
        category, markets = event["category"], tuple(sorted(event["markets"]))
        titles[category, markets, event["title"]].append(bundle)
        exact[category, markets, raw["normalization_version"], raw["content_sha256"]].append(bundle)

    def describe(category, markets, members):
        return {
            "category": category,
            "markets": list(markets),
            "member_event_version_ids": sorted(b["event"]["event_version_id"] for b in members),
            "has_contradiction": any(b["evidence"]["relation"] == "contradicts" for b in members),
        }

    same_title = [
        {**describe(category, markets, members), "relation_summary": _relation_counts(members)}
        for (category, markets, _), members in titles.items()
        if len({b["raw"]["content_sha256"] for b in members}) >= 2
    ]
    duplicates = [
        {**describe(category, markets, members), "normalization_version": version, "content_sha256": digest}
        for (category, markets, version, digest), members in exact.items()
        if len(members) >= 2
    ]
    return (
        sorted(same_title, key=lambda group: group["member_event_version_ids"]),
        sorted(duplicates, key=lambda group: group["member_event_version_ids"]),
    )


def inspect_session_brief_conflicts(db, workspace, report_id, *, reports_root=None):
    """Verify the archive, then inspect frozen inputs and visible revisions."""
    verified = verify_session_brief(db, workspace, report_id, reports_root=reports_root)
    if db.in_transaction:
        raise ValueError("session_brief_conflicts_requires_clean_transaction")
    workspace = _safe_dir(workspace)
    root = reports_root if reports_root is not None else workspace / "reports"
    manifest = _strict_loads(_safe_file(root, f"{report_id}/manifest.json").read_text(encoding="utf-8"))
    validate_session_brief_manifest(manifest, expected_report_id=report_id)
    if (any(manifest[key] != verified[key] for key in ("report_type", "market_session_date", "is_synthetic",
                                                       "artifact_sha256", "supersedes_report_id"))
            or len(manifest["input_manifest"]["event_version_ids"]) != verified["events"]):
        raise ValueError("session_brief_conflicts_manifest_changed")
    db.execute("BEGIN")
    try:
        published, lineages = _collect_lineages(db, workspace, manifest)
        _check_verified_snapshot(manifest, published, verified["artifact_sha256"])
    finally:
        db.rollback()

    contradictions, chains = [], []
    for event_id, entries in sorted(lineages.items()):
        published_id = published[event_id][0]["event"]["event_version_id"]
        versions = []
        for bundle, available_at in sorted(entries, key=lambda entry: entry[0]["event"]["version"]):
            version = _version_record(bundle, available_at)
            versions.append(version)
            if version["relation"] == "contradicts":
                contradictions.append({
                    **version, "event_id": event_id, "is_synthetic": bundle["raw"]["is_synthetic"],
                    "storage_policy": bundle["raw"]["storage_policy"],
                    "scope": ("published_version" if version["event_version_id"] == published_id
                              else "prior_visible_revision"),
                })
        if len(versions) >= 2:
            chains.append({
                "event_id": event_id, "published_event_version_id": published_id,
                "visible_version_count": len(versions), "versions": versions,
                "has_contradiction_in_chain": any(v["relation"] == "contradicts" for v in versions),
            })
    selected = [bundle for bundle, _ in published.values()]
    relations = _relation_counts(selected)
    titles, duplicates = _overlap_groups(selected)
    counts = {
        "published_events": len(selected), "direct_contradictions": len(contradictions),
        "published_contradictions": relations["contradicts"],
        "prior_revision_contradictions": len(contradictions) - relations["contradicts"],
        "events_with_revision_chains": len(chains), "cross_event_same_title_groups": len(titles),
        "cross_event_exact_duplicate_groups": len(duplicates),
    }
    report = {
        "schema_version": SCHEMA_VERSION, "read_only": True,
        **{key: manifest[key] for key in ("report_id", "report_type", "market_session_date",
                                          "information_cutoff", "input_manifest_sha256", "is_synthetic")},
        "counts": counts, "relation_breakdown": relations, "direct_contradictions": contradictions,
        "revision_chains": chains, "cross_event_same_title_groups": titles,
        "cross_event_exact_duplicate_groups": duplicates,
        "reason_codes": derive_reason_codes(counts, manifest["is_synthetic"]),
    }
    validate_session_brief_conflicts_report(report)
    return report


def render_session_brief_conflicts_markdown(report):
    """Render only validated audit metadata, with no database or filesystem reads."""
    validate_session_brief_conflicts_report(report)
    lines = ["# 简报冲突与修订审计", ""]
    metadata = {
        "报告": report["report_id"], "类型": report["report_type"], "交易日": report["market_session_date"],
        "UTC 截点": report["information_cutoff"], "输入清单 SHA-256": report["input_manifest_sha256"],
        "合成数据": "是" if report["is_synthetic"] else "否",
    }
    lines.extend(f"- {label}：`{value}`" for label, value in metadata.items())
    lines.extend(["", "## 统计", "", "| 项目 | 数量 |", "| --- | ---: |"])
    labels = {
        "published_events": "已发布事件", "direct_contradictions": "直接冲突",
        "published_contradictions": "发布版冲突", "prior_revision_contradictions": "历史版本冲突",
        "events_with_revision_chains": "含修订链的事件", "cross_event_same_title_groups": "同标题重叠组",
        "cross_event_exact_duplicate_groups": "精确重复组",
    }
    lines.extend(f"| {label} | {report['counts'][key]} |" for key, label in labels.items())
    for key in ("supports", "reports", "contradicts"):
        lines.append(f"| 发布版关系 `{key}` | {report['relation_breakdown'][key]} |")

    lines.extend(["", "## 直接冲突", ""])
    for entry in report["direct_contradictions"]:
        lines.append(f"- `{entry['event_version_id']}` · `{entry['scope']}` · 证据 `{entry['evidence_id']}`")
    if not report["direct_contradictions"]:
        lines.append("无")

    lines.extend(["", "## 修订谱系", ""])
    for chain in report["revision_chains"]:
        versions = " → ".join(f"`{item['event_version_id']}`（`{item['relation']}`）"
                              for item in chain["versions"])
        lines.append(f"- `{chain['event_id']}`：{versions}")
    if not report["revision_chains"]:
        lines.append("无")

    for label, key in (("同标题重叠", "cross_event_same_title_groups"),
                       ("精确重复", "cross_event_exact_duplicate_groups")):
        lines.extend(["", f"## {label}", ""])
        for group in report[key]:
            members = "、".join(f"`{identity}`" for identity in group["member_event_version_ids"])
            conflict_label = "含冲突" if group["has_contradiction"] else "无直接冲突"
            lines.append(f"- {members}（{conflict_label}）")
        if not report[key]:
            lines.append("无")
    lines.extend(["", "## 原因码", ""])
    lines.extend(f"- `{code}`" for code in derive_reason_codes(report["counts"], report["is_synthetic"]))
    return "\n".join(lines)
