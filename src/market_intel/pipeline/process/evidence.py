"""Bind extraction proposals to frozen evidence and verify results offline."""

from hashlib import sha256
import os
from pathlib import Path
from string import punctuation

from ...contracts.extraction_runner import (
    EXTRACTOR_VERSION,
    MAX_INPUT_TEXT_CHARS,
    MAX_INPUT_TEXT_UTF8_BYTES,
    validate_extraction_proposal,
    validate_extraction_run_result,
    validate_extraction_verification,
)
from ...ops.backup import _linked
from ...ops.candidate_snapshot import INPUTS_FILE, INPUTS_LIMIT, _read_json, verify_candidate_replay


_RESULT_LIMIT = 8 * 1024 * 1024
_RAW_FIELDS = ("raw_item_id", "source_id", "storage_policy", "content_sha256", "is_synthetic")
_WIRE_PROPOSAL_FIELDS = ("title", "fact_summary", "category", "markets", "relation", "claim_key", "quote")
_MARKDOWN_ESCAPES = str.maketrans({
    **{char: "\\" + char for char in punctuation},
    **{chr(code): " " for code in (*range(32), 127)},
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
})


def _safe_path(value):
    """Resolve a local path without accepting links in any path component."""
    try:
        requested = os.fspath(value)
        if type(requested) is not str or not requested.strip() or requested.startswith(("\\\\", "//")):
            raise ValueError
        path = Path(requested).absolute()
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            raise ValueError
        current = Path(path.anchor)
        if _linked(current):
            raise ValueError
        for part in path.parts[1:]:
            current = current.parent if part == ".." else current / part
            if _linked(current):
                raise ValueError
        return current.resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError("extraction_path_invalid") from None


def _load_replay(replay_dir):
    directory = _safe_path(replay_dir)
    summary = verify_candidate_replay(directory)
    _, replay, data = _read_json(directory / INPUTS_FILE, INPUTS_LIMIT)
    # Bind the consumed bytes to the already verified replay snapshot.
    if sha256(data).hexdigest() != summary["replay_sha256"]:
        raise ValueError("extraction_replay_changed")
    return directory, summary, replay["bundles"]


def truncate_source_text(normalized_text):
    """Return the longest prefix satisfying both code point and UTF-8 limits."""
    if type(normalized_text) is not str:
        raise ValueError("extraction_source_text_invalid")
    end = size = 0
    try:
        for char in normalized_text[:MAX_INPUT_TEXT_CHARS]:
            size += len(char.encode("utf-8"))
            if size > MAX_INPUT_TEXT_UTF8_BYTES:
                break
            end += 1
    except UnicodeError:
        raise ValueError("extraction_source_text_invalid") from None
    return normalized_text[:end], end < len(normalized_text)


def _has_controls(value):
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def _quarantine(reason):
    return "quarantined", reason, None


def bind_extraction_output(raw, source_text, wire_output):
    """Bind a wire-schema-valid reply to an exact literal slice in the replay."""
    output = wire_output
    abstain_reason = output["abstain_reason"]
    title, fact_summary, quote = (output[key] for key in ("title", "fact_summary", "quote"))
    markets, entities = output["markets"], output["entities"]
    if output["abstain"]:
        if not abstain_reason.strip() or _has_controls(abstain_reason) or any((title, fact_summary, quote, markets, entities)):
            return _quarantine("inconsistent_abstain_payload")
        return "abstained", "model_abstained_missing_evidence", None
    if abstain_reason:
        return _quarantine("inconsistent_abstain_payload")
    if not (title.strip() and fact_summary.strip() and quote.strip() and markets):
        return _quarantine("missing_required_fields")
    if _has_controls(title) or _has_controls(fact_summary):
        return _quarantine("invalid_control_chars")
    if len(set(markets)) != len(markets):
        return _quarantine("duplicate_market")

    metadata_only = raw["storage_policy"] == "metadata_only"
    if metadata_only and not (title == fact_summary == quote == raw["title"]
                              and output["relation"] == "reports" and output["claim_key"] == "title"):
        return _quarantine("metadata_only_body_fact_forbidden")

    normalized_entities = []
    seen_entities = set()
    source_lower = source_text.lower()
    for entity in entities:
        name, code, kind = entity["name"], entity.get("code", ""), entity["type"]
        if not name.strip() or _has_controls(name) or _has_controls(code):
            return _quarantine("invalid_control_chars")
        code = code if code.strip() else None
        if name.lower() not in source_lower:
            return _quarantine("ungrounded_entity_name")
        if code is not None and code.lower() not in source_lower:
            return _quarantine("ungrounded_entity_code")
        identity = (name, code, kind)
        if identity in seen_entities:
            return _quarantine("duplicate_entity")
        seen_entities.add(identity)
        normalized_entities.append({"name": name, "code": code, "type": kind})

    start = source_text.find(quote)
    if start == -1:
        return _quarantine("quote_not_found")
    if source_text.find(quote, start + 1) != -1:
        return _quarantine("quote_ambiguous")
    end = start + len(quote)
    if end > len(raw["normalized_text"]) or raw["normalized_text"][start:end] != quote:
        return _quarantine("quote_not_found")

    proposal = {
        "schema_version": "extraction-proposal/0.1",
        **{field: raw[field] for field in _RAW_FIELDS},
        **{field: output[field] for field in _WIRE_PROPOSAL_FIELDS},
        "normalization_version": raw["normalization_version"],
        "markets": list(markets),
        "entities": normalized_entities,
        "locator": {"field": "normalized_text", "offset_unit": "unicode_code_point", "start": start, "end": end},
        "validation_status": "exact_quote_match",
        "extraction_method": "model",
        "extractor_version": EXTRACTOR_VERSION,
        "extraction_quality": "metadata_only" if metadata_only else "structurally_valid",
        "content_support_reviewed": False,
    }
    validate_extraction_proposal(proposal)
    return "accepted", None, proposal


def _verify_item(item, bundle):
    raw, event = bundle["raw"], bundle["event"]
    source_text, truncated = truncate_source_text(raw["normalized_text"])
    if (any(item[field] != raw[field] for field in _RAW_FIELDS)
            or any(item[field] != event[field] for field in ("event_id", "event_version_id"))
            or item["input_truncated"] != truncated or item["input_char_count"] != len(source_text)):
        raise ValueError
    if item["status"] == "accepted":
        proposal = item["proposal"]
        wire = {
            **{field: proposal[field] for field in _WIRE_PROPOSAL_FIELDS},
            "abstain": False,
            "abstain_reason": "",
            "entities": [{**entity, "code": entity["code"] or ""} for entity in proposal["entities"]],
        }
        status, _, bound = bind_extraction_output(raw, source_text, wire)
        if status != "accepted" or bound != proposal:
            raise ValueError


def verify_extraction_run_file(replay_dir, result_path):
    """Recheck accepted evidence against the same frozen replay without writes."""
    try:
        path = _safe_path(result_path)
        _, replay, bundles = _load_replay(replay_dir)
        _, result, data = _read_json(path, _RESULT_LIMIT)
        validate_extraction_run_result(result)
        if (result["replay_sha256"] != replay["replay_sha256"]
                or result["input_manifest_sha256"] != replay["input_manifest_sha256"]
                or result["replay_candidate_count"] != replay["selected_count"]):
            raise ValueError
        for item, bundle in zip(result["results"], bundles[:result["selected_count"]], strict=True):
            _verify_item(item, bundle)
        counts = result["counts"]
        summary = {
            "schema_version": "extraction-run-verification/0.1",
            "status": "verified", "read_only": True, "network_called": False, "model_called": False,
            "content_support_reviewed": False,
            **{field: result[field] for field in (
                "run_id", "mode", "input_manifest_sha256", "replay_sha256", "selected_count",
                "data_status", "is_synthetic", "mixed_test_data",
            )},
            "result_sha256": sha256(data).hexdigest(),
            "verified_proposals_count": counts["accepted"],
            **{field + "_count": counts[field] for field in (
                "abstained", "quarantined", "model_failed", "not_attempted",
            )},
        }
        validate_extraction_verification(summary)
        return summary
    except (OSError, RuntimeError, TypeError, ValueError, KeyError):
        raise ValueError("extraction_verification_invalid") from None


def render_extraction_run_markdown(result):
    """Render a validated run with untrusted strings escaped as inline text."""
    validate_extraction_run_result(result)
    lines = [
        "# 候选抽取运行", "",
        f"- 运行标识 `{result['run_id']}`",
        f"- 模式 `{result['mode']}`，结果 `{result['status']}`，数据类型 `{result['data_status']}`",
        f"- 选定候选 {result['selected_count']} 条",
        "- 本次核验覆盖结构和引文字面匹配，内容支撑度待独立复核。",
    ]
    for item in result["results"]:
        lines.extend(["", f"## 候选 {item['index']}", "", f"- 状态 `{item['status']}`"])
        proposal = item["proposal"]
        if proposal is None:
            lines.append(f"- 原因 `{item['reason_code']}`")
            continue
        for field, label in (("title", "标题"), ("fact_summary", "事实摘要"), ("quote", "证据引文")):
            lines.append(f"- {label} {proposal[field].translate(_MARKDOWN_ESCAPES)}")
        for entity in proposal["entities"]:
            name = entity["name"].translate(_MARKDOWN_ESCAPES)
            code = entity["code"]
            suffix = f"（{code.translate(_MARKDOWN_ESCAPES)}）" if code is not None else ""
            lines.append(f"- 实体 {name}{suffix}，类型 `{entity['type']}`")
    return "\n".join(lines) + "\n"
