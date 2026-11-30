"""Deterministic report inputs bound to an immutable cutoff and evidence source."""

from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
import re
import sqlite3

from ..contracts import ContractError, instant, validate_bundle
from ..contracts.candidate_snapshot import payload_sha256, validate_candidate_snapshot
from ..contracts.report_selection import (
    REPORT_SELECTION_RULES_VERSION,
    WATCH_CODE_SEVERITIES,
    derive_content_support_check,
    derive_draft_data_status,
    derive_draft_reason_codes,
    derive_source_manifest,
    derive_watch_counts,
    validate_report_selection_draft,
)
from ..ops.backup import _linked
from ..ops.candidate_snapshot import MANIFEST_FILE, MANIFEST_LIMIT, _read_json
from ..pipeline.evidence_candidates import _parse
from ..pipeline.process.evaluation import _verified_reviews, verify_support_review_file
from ..pipeline.process.evidence import (
    _MARKDOWN_ESCAPES, _RESULT_LIMIT, _load_replay, _safe_path, verify_extraction_run_file,
)


_EXCLUSIONS = (
    "after_cutoff", "missing_receipt", "excluded_synthetic", "superseded_older_versions",
    "extraction_not_accepted", "rejected_by_support_review",
)
_PROVENANCE = (
    "workspace_sha256", "replay_sha256", "input_manifest_sha256",
    "extraction_run_id", "extraction_result_sha256", "support_review_sha256",
)
_WATCH_SUMMARIES = {
    "content_support_not_reviewed": "部分或全部事实尚无内容支持复核裁决。",
    "extraction_conflict_or_contradiction": "入选事实含有矛盾关系，需结合证据阅读。",
    "extraction_not_accepted_items_present": "未通过结构化抽取的条目已排除。",
    "late_items_excluded_after_cutoff": "截点后才可见的条目已排除。",
    "missing_receipt_items_excluded": "缺少可用性回执的条目已排除。",
    "mixed_test_data": "结果包含真实来源和合成样本。",
    "no_eligible_facts_before_cutoff": "截点前没有符合要求的事实。",
    "source_metadata_only": "部分事实仅有来源标题可用。",
    "synthetic_fixture_present": "入选事实均来自合成样本。",
    "unsupported_or_contradicted_proposal_excluded": "内容复核未获支持或发现矛盾的提案已排除。",
}
_REJECTED_VERDICTS = {"unsupported", "contradicted_or_hallucinated"}
_UTC_Z = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


@dataclass(frozen=True)
class _Candidate:
    fact: dict | None
    eligibility: str | None = None
    raw_text: str | None = None
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class _SelectionSnapshot:
    draft: dict
    candidates: dict[str, _Candidate]
    issues: tuple[str, ...] = ()


def _timestamp(value):
    if type(value) is not str or _UTC_Z.fullmatch(value) is None:
        raise ValueError("report_selection_invalid")
    return instant(value, "report_selection.timestamp")


def _options(cutoff, include_synthetic):
    if type(include_synthetic) is not bool:
        raise ValueError("report_selection_invalid")
    return _timestamp(cutoff)


def _normalized_time(value):
    return value.isoformat().replace("+00:00", "Z")


def _make_fact(bundle, effective, receipt, *, item=None, verdict=None):
    raw, event, evidence = (bundle[key] for key in ("raw", "event", "evidence"))
    origin = "store_bundle" if item is None else "extraction_proposal"
    content = event if item is None else item["proposal"]
    cited = evidence if item is None else content
    quote = cited["quote"]
    return {
        "fact_id": event["event_version_id"],
        "source_origin": origin,
        **{field: event[field] for field in ("event_id", "event_version_id", "version", "is_synthetic")},
        **{field: raw[field] for field in ("source_id", "source_tier", "storage_policy", "normalization_version")},
        **{field: content[field] for field in ("category", "title", "fact_summary", "extraction_quality")},
        "markets": list(content["markets"]),
        "relation": cited["relation"],
        # Immutable RSS rows use fact_summary as an alias for the exact title.
        "claim_key": "title" if raw["storage_policy"] == "metadata_only" else cited["claim_key"],
        "quote": quote,
        "timestamps": {
            "source_published_at": raw["source_published_at"],
            "first_seen_at": raw["first_seen_at"],
            "effective_available_at": _normalized_time(effective),
            "receipt_committed_at": receipt,
        },
        "extraction_call_id": item["call_id"] if item is not None else None,
        "support_verdict": verdict,
        "citations": [{
            "raw_item_id": raw["raw_item_id"],
            "evidence_id": evidence["evidence_id"],
            "content_sha256": raw["content_sha256"],
            "locator": dict(cited["locator"]),
            "quote_sha256": sha256(quote.encode("utf-8")).hexdigest(),
        }],
    }


def _make_draft(mode, cutoff, include_synthetic, provenance, excluded, facts):
    facts.sort(key=lambda fact: (_timestamp(fact["timestamps"]["effective_available_at"]),
                                 fact["event_id"], fact["event_version_id"]))
    manifest = derive_source_manifest(facts)
    status, synthetic, mixed = derive_draft_data_status(facts)
    draft = {
        "schema_version": "report-selection-draft/0.1",
        "rules_version": REPORT_SELECTION_RULES_VERSION,
        "read_only": True,
        "network_called": False,
        "model_called": False,
        "source_mode": mode,
        "information_cutoff": cutoff,
        "include_synthetic": include_synthetic,
        "data_status": status,
        "is_synthetic": synthetic,
        "mixed_test_data": mixed,
        "empty_topics_omitted": True,
        "source_provenance": dict.fromkeys(_PROVENANCE) | provenance,
        "input_manifest": manifest,
        "input_manifest_sha256": payload_sha256(manifest),
        "excluded_counts": excluded,
        "facts": facts,
        "interpretations": [],
        "categories_present": sorted({fact["category"] for fact in facts}),
    }
    draft["content_support_check"] = derive_content_support_check(draft)
    draft["watch_items"] = [{
        "watch_id": code, "code": code, "severity": WATCH_CODE_SEVERITIES[code],
        "count": count, "summary": _WATCH_SUMMARIES[code],
    } for code, count in derive_watch_counts(draft).items()]
    draft["section_counts"] = {
        "facts_count": len(facts), "interpretations_count": 0, "watch_items_count": len(draft["watch_items"]),
    }
    draft["reason_codes"] = derive_draft_reason_codes(draft)
    return draft


def _database_path(root):
    db_path = root / "market.db"
    if not root.is_dir() or _linked(db_path) or not db_path.is_file():
        raise ValueError
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = root / ("market.db" + suffix)
        if _linked(sidecar) or sidecar.exists():
            raise ValueError
    with db_path.open("rb") as stream:
        header = stream.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise ValueError
    return db_path


def _integrity_check(db):
    if db.execute("PRAGMA user_version").fetchone()[0] not in (4, 5):
        raise ValueError
    if [tuple(row) for row in db.execute("PRAGMA integrity_check")] != [("ok",)]:
        raise ValueError
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError


def _store_bundle(db, row):
    event = _parse(row["payload"])
    if type(event) is not dict or event.get("event_version_id") != row["id"]:
        return None, "source_provenance_mismatch"
    for field in ("input_raw_item_ids", "evidence_ids"):
        value = event.get(field)
        if type(value) is not list or len(value) != 1 or type(value[0]) is not str:
            return None, "dangling_citation"
    raw_id, evidence_id = event["input_raw_item_ids"][0], event["evidence_ids"][0]
    raw_row = db.execute("SELECT payload FROM raw_items WHERE id=?", (raw_id,)).fetchone()
    evidence_row = db.execute(
        "SELECT payload,raw_item_id,event_version_id FROM evidence WHERE id=?", (evidence_id,),
    ).fetchone()
    if (raw_row is None or evidence_row is None or evidence_row["raw_item_id"] != raw_id
            or evidence_row["event_version_id"] != row["id"]):
        return None, "dangling_citation"
    raw, evidence = _parse(raw_row["payload"]), _parse(evidence_row["payload"])
    if (type(raw) is not dict or raw.get("raw_item_id") != raw_id
            or type(evidence) is not dict or evidence.get("evidence_id") != evidence_id):
        return None, "dangling_citation"
    bundle = {"raw": raw, "event": event, "evidence": evidence}
    try:
        validate_bundle(bundle)
    except ContractError as exc:
        field, _, detail = str(exc).partition(": ")
        if detail == "metadata_only_cannot_assert_body_facts":
            return None, "metadata_only_violation"
        if field in {"raw.content_sha256", "raw.content_ref"}:
            return None, "content_hash_mismatch"
        if field == "evidence.quote" or field.startswith("evidence.locator"):
            return None, "quote_mismatch"
        if detail == "broken_reference":
            return None, "dangling_citation"
        return None, "source_provenance_mismatch"
    if (raw["storage_policy"] == "metadata_only") != (event["extraction_quality"] == "metadata_only"):
        return None, "metadata_only_violation"
    return bundle, None


def _store_candidate(bundle, receipt, limit, include_synthetic):
    raw, event, evidence = (bundle[key] for key in ("raw", "event", "evidence"))
    effective = max(
        _timestamp(row[key])
        for row, fields in (
            (raw, ("first_seen_at", "fetched_at", "persisted_at", "available_at")),
            (event, ("processed_at", "available_at")),
            (evidence, ("available_at",)),
        )
        for key in fields
    )
    synthetic = event["is_synthetic"]
    eligibility, issues = None, ()
    if synthetic:
        if not include_synthetic:
            eligibility = "excluded_synthetic"
        receipt = None
    elif receipt is None:
        eligibility = "missing_receipt"
        issues = ("missing_or_late_receipt",)
    else:
        committed = _timestamp(receipt)
        if committed > limit:
            issues = ("missing_or_late_receipt",)
        effective = max(effective, committed)
    if effective > limit:
        if eligibility is None:
            eligibility = "after_cutoff"
        else:
            issues = (*issues, "after_cutoff_input")
    return _Candidate(_make_fact(bundle, effective, receipt), eligibility, raw["normalized_text"], issues)


def _physical_content(root, candidate):
    digest = candidate.fact["citations"][0]["content_sha256"]
    raw_dir = root / "raw"
    if _linked(raw_dir):
        raise ValueError
    path = raw_dir / (digest + ".txt")
    if _linked(path):
        raise ValueError
    if not path.is_file():
        return "dangling_citation"
    expected = candidate.raw_text.encode("utf-8")
    with path.open("rb") as stream:
        data = stream.read(len(expected) + 1)
    if data != expected or sha256(data).hexdigest() != digest:
        return "content_hash_mismatch"
    return None


def _store_snapshot(db, root, cutoff, limit, include_synthetic, for_gate, referenced):
    _integrity_check(db)
    candidates, latest = {}, {}
    logical_versions = set()
    excluded = dict.fromkeys(_EXCLUSIONS, 0)
    rows = db.execute(
        "SELECT e.id,e.payload,r.committed_at FROM event_versions AS e "
        "LEFT JOIN availability_receipts AS r ON r.event_version_id=e.id",
    )
    for row in rows:
        event_version_id = row["id"]
        bundle, issue = _store_bundle(db, row)
        if issue is not None:
            if not for_gate:
                raise ValueError
            candidates[event_version_id] = _Candidate(None, issues=(issue,))
            continue
        candidate = _store_candidate(bundle, row["committed_at"], limit, include_synthetic)
        candidates[event_version_id] = candidate
        event_id, version = candidate.fact["event_id"], candidate.fact["version"]
        if (event_id, version) in logical_versions:
            raise ValueError
        logical_versions.add((event_id, version))
        if candidate.eligibility is not None:
            excluded[candidate.eligibility] += 1
            continue
        previous = latest.get(event_id)
        if previous is not None:
            excluded["superseded_older_versions"] += 1
            if version < candidates[previous].fact["version"]:
                candidates[event_version_id] = replace(candidate, eligibility="superseded_older_versions")
                continue
            candidates[previous] = replace(candidates[previous], eligibility="superseded_older_versions")
        latest[event_id] = event_version_id

    selected = set(latest.values())
    for version_id in selected | (set(referenced) if for_gate else set()):
        candidate = candidates.get(version_id)
        if candidate is None or candidate.fact is None:
            continue
        issue = _physical_content(root, candidate)
        if issue is not None:
            if not for_gate:
                raise ValueError
            candidates[version_id] = replace(candidate, issues=(*candidate.issues, issue))
    facts = [candidates[key].fact for key in selected if not candidates[key].issues]
    provenance = {"workspace_sha256": sha256(str(root).encode("utf-8")).hexdigest()}
    draft = _make_draft("store", cutoff, include_synthetic, provenance, excluded, facts)
    return _SelectionSnapshot(draft, candidates)


def _read_store(workspace, cutoff, *, include_synthetic, for_gate=False, referenced=()):
    limit = _options(cutoff, include_synthetic)
    try:
        root = _safe_path(workspace)
        db_path = _database_path(root)
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN")
            try:
                return _store_snapshot(db, root, cutoff, limit, include_synthetic, for_gate, referenced)
            finally:
                db.rollback()
    except (OSError, RuntimeError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
        raise ValueError("report_selection_invalid") from None


def _overlay_inputs(replay_dir, result_path, support_review_path):
    directory, replay, bundles = _load_replay(replay_dir)
    verification = verify_extraction_run_file(directory, result_path)
    _, result, data = _read_json(_safe_path(result_path), _RESULT_LIMIT)
    result_digest = sha256(data).hexdigest()
    _, snapshot, _ = _read_json(_safe_path(directory / MANIFEST_FILE), MANIFEST_LIMIT)
    validate_candidate_snapshot(snapshot)
    if (result_digest != verification["result_sha256"] or verification["replay_sha256"] != replay["replay_sha256"]
            or verification["input_manifest_sha256"] != replay["input_manifest_sha256"]
            or snapshot["input_manifest_sha256"] != replay["input_manifest_sha256"]):
        raise ValueError
    review, verdicts = None, {}
    if support_review_path is not None:
        verified = verify_support_review_file(directory, result_path, support_review_path)
        review, verdicts = _verified_reviews(result, result_digest, support_review_path)
        if (verified["result_sha256"] != result_digest
                or verified["support_review_sha256"] != review["support_review_sha256"]):
            raise ValueError
    return result, bundles, snapshot["input_manifest"], result_digest, review, verdicts


def _overlay_snapshot(replay_dir, result_path, cutoff, limit, support_review_path, include_synthetic, for_gate):
    result, bundles, manifest, digest, review, verdicts = _overlay_inputs(replay_dir, result_path, support_review_path)
    late_review = review is not None and _timestamp(review["reviewed_at"]) > limit
    if late_review and not for_gate:
        raise ValueError("report_selection_review_after_cutoff")
    late_run = _timestamp(result["executed_at"]) > limit or _timestamp(manifest["cutoff"]) > limit
    excluded = dict.fromkeys(_EXCLUSIONS, 0)
    candidates, facts = {}, []
    descriptors = manifest["candidates"][:result["selected_count"]]
    for item, bundle, descriptor in zip(result["results"], bundles[:result["selected_count"]], descriptors, strict=True):
        raw = bundle["raw"]
        effective, receipt = _timestamp(descriptor["effective_available_at"]), descriptor["receipt_committed_at"]
        verdict = None if late_review else verdicts.get(item["index"])
        accepted = item["status"] == "accepted"
        rejected = verdict in _REJECTED_VERDICTS
        if late_run or effective > limit or _timestamp(raw["first_seen_at"]) > limit:
            eligibility = "after_cutoff"
        elif raw["is_synthetic"] and not include_synthetic:
            eligibility = "excluded_synthetic"
        elif not accepted:
            eligibility = "extraction_not_accepted"
        elif rejected:
            eligibility = "rejected_by_support_review"
        else:
            eligibility = None
        fact = _make_fact(bundle, effective, receipt, item=item, verdict=None if rejected else verdict) if accepted else None
        missed_rejection = (not accepted or rejected) and eligibility in {"after_cutoff", "excluded_synthetic"}
        issues = ("rejected_proposal_in_facts",) if missed_rejection else ()
        candidates[item["event_version_id"]] = _Candidate(fact, eligibility, raw["normalized_text"], issues)
        if eligibility is not None:
            excluded[eligibility] += 1
        elif not late_review:
            facts.append(fact)
    provenance = {
        "replay_sha256": result["replay_sha256"],
        "input_manifest_sha256": result["input_manifest_sha256"],
        "extraction_run_id": result["run_id"],
        "extraction_result_sha256": digest,
        "support_review_sha256": review["support_review_sha256"] if review is not None else None,
    }
    draft = _make_draft("extraction_overlay", cutoff, include_synthetic, provenance, excluded, facts)
    return _SelectionSnapshot(draft, candidates, ("after_cutoff_input",) if late_review else ())


def _read_overlay(replay_dir, result_path, cutoff, *, support_review_path, include_synthetic, for_gate=False):
    limit = _options(cutoff, include_synthetic)
    try:
        return _overlay_snapshot(replay_dir, result_path, cutoff, limit, support_review_path, include_synthetic, for_gate)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError) as exc:
        if type(exc) is ValueError and exc.args == ("report_selection_review_after_cutoff",):
            raise
        raise ValueError("report_selection_invalid") from None


def select_report_inputs_from_store(workspace, cutoff, *, include_synthetic=False):
    """Select the latest eligible event version from a read-only evidence snapshot."""
    draft = _read_store(workspace, cutoff, include_synthetic=include_synthetic).draft
    validate_report_selection_draft(draft)
    return draft


def select_report_inputs_from_extraction(
    replay_dir, result_path, cutoff, *, support_review_path=None, include_synthetic=False,
):
    """Select eligible accepted proposals from verified offline extraction artifacts."""
    draft = _read_overlay(
        replay_dir, result_path, cutoff, support_review_path=support_review_path, include_synthetic=include_synthetic,
    ).draft
    validate_report_selection_draft(draft)
    return draft


_LOCAL_PATH_PREFIX = r"(?:(?<![a-z0-9+.-])(?:[a-z]:[/\\]|file:/+)|\\\\|(?<![\w/])/(?!/))"
_HOST_PATH = re.compile(
    rf"(?P<delim>[\"'\x60]){_LOCAL_PATH_PREFIX}[^\r\n]+?(?P=delim)|"
    rf"{_LOCAL_PATH_PREFIX}[^\s<>\"'\x60]+",
    re.IGNORECASE,
)


def _markdown(value):
    escaped = _HOST_PATH.sub("本地路径已隐藏", value).translate(_MARKDOWN_ESCAPES)
    return escaped.replace("\u2028", " ").replace("\u2029", " ")


def render_report_selection_markdown(draft):
    """Render a checked draft without formatting untrusted text as Markdown."""
    validate_report_selection_draft(draft)
    lines = ["# 报告输入选择", "", "信息截点 " + _markdown(draft["information_cutoff"]), "", "## 事实"]
    for fact in draft["facts"]:
        citation = fact["citations"][0]
        timestamps = fact["timestamps"]
        lines.extend([
            "",
            "### " + _markdown(fact["title"]),
            "",
            _markdown(fact["fact_summary"]),
            "",
            "> " + _markdown(fact["quote"]),
            "",
            "- 来源 " + _markdown(fact["source_id"]),
            "- 事实 " + _markdown(fact["fact_id"]),
            "- 证据 " + _markdown(citation["evidence_id"]),
            "- 首次观察时间 " + _markdown(timestamps["first_seen_at"]),
            "- 可用时间 " + _markdown(timestamps["effective_available_at"]),
        ])
        if timestamps["source_published_at"] is not None:
            lines.append("- 来源发布时间 " + _markdown(timestamps["source_published_at"]))
    lines.extend(["", "## 解释"])
    for item in draft["interpretations"]:
        refs = "、".join(_markdown(value) for value in item["fact_ids"])
        lines.extend(["", "- " + _markdown(item["statement"]),
                      "  - 事实 " + refs, "  - 不确定性 " + _markdown(item["uncertainty_note"])])
    lines.extend(["", "## 观察事项"])
    for item in draft["watch_items"]:
        lines.append(f"- {_markdown(item['summary'])}（{item['count']}）")
    return "\n".join(lines) + "\n"
