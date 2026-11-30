"""Read-only evaluation and human support review of verified extraction results."""

from hashlib import sha256

from ...contracts import instant
from ...contracts.extraction_evaluation import (
    derive_diagnostic_matches,
    derive_evaluation_fields,
    derive_gate_assessment,
    derive_support_counts,
    validate_extraction_evaluation_report,
    validate_extraction_label_set,
    validate_support_review_input,
    validate_support_review_verification,
)
from ...ops.candidate_snapshot import _read_json
from .evidence import _RESULT_LIMIT, _safe_path, verify_extraction_run_file


_ANNOTATION_LIMIT = 1024 * 1024
_ITEM_BINDING = ("index", "event_id", "event_version_id", "raw_item_id", "content_sha256")
_LABEL_FIELDS = ("expected_abstain", "expected_category", "expected_markets", "expected_relation")
_REVIEW_METADATA = ("review_id", "reviewer_id", "reviewed_at")
_READ_ONLY_FLAGS = {"read_only": True, "network_called": False, "model_called": False}
_INVALID_INPUT_ERRORS = (OSError, RuntimeError, TypeError, ValueError, KeyError)


def _read_input(path, limit):
    _, payload, data = _read_json(_safe_path(path), limit)
    return payload, sha256(data).hexdigest()


def _verified_result(replay_dir, result_path):
    verification = verify_extraction_run_file(replay_dir, result_path)
    result, digest = _read_input(result_path, _RESULT_LIMIT)
    if digest != verification["result_sha256"]:
        raise ValueError
    return result, digest


def _verified_reviews(result, result_digest, review_path):
    review, digest = _read_input(review_path, _ANNOTATION_LIMIT)
    validate_support_review_input(review)
    if (review["run_id"] != result["run_id"] or review["result_sha256"] != result_digest
            or instant(review["reviewed_at"], "reviewed_at") < instant(result["executed_at"], "executed_at")):
        raise ValueError

    items = result["results"]
    verdicts = {}
    for entry in review["reviews"]:
        index = entry["index"]
        if index > len(items):
            raise ValueError
        item = items[index - 1]
        if item["status"] != "accepted" or any(entry[field] != item[field] for field in _ITEM_BINDING):
            raise ValueError
        proposal = item["proposal"]
        if (entry["locator_start"] != proposal["locator"]["start"]
                or entry["locator_end"] != proposal["locator"]["end"]
                or entry["quote_sha256"] != sha256(proposal["quote"].encode("utf-8")).hexdigest()):
            raise ValueError
        verdicts[index] = entry["verdict"]
    return {**{field: review[field] for field in _REVIEW_METADATA}, "support_review_sha256": digest}, verdicts


def verify_support_review_file(replay_dir, result_path, support_review_path):
    """Verify recorded human verdicts against the exact accepted proposals."""
    try:
        result, result_digest = _verified_result(replay_dir, result_path)
        review_metadata, verdicts = _verified_reviews(result, result_digest, support_review_path)
        verification = {
            "schema_version": "extraction-support-review-verification/0.1",
            "status": "verified",
            **_READ_ONLY_FLAGS,
            **review_metadata,
            **{field: result[field] for field in ("run_id", "input_manifest_sha256", "replay_sha256")},
            "result_sha256": result_digest,
            **derive_support_counts(result["counts"]["accepted"], verdicts.values()),
        }
        validate_support_review_verification(verification)
        return verification
    except _INVALID_INPUT_ERRORS:
        raise ValueError("extraction_support_review_invalid") from None


def _item_diagnostic(label, item, verdict):
    if any(label[field] != item[field] for field in _ITEM_BINDING):
        raise ValueError
    proposal = item["proposal"]
    diagnostic = {
        **{field: item[field] for field in ("index", "event_id", "event_version_id", "raw_item_id", "storage_policy")},
        **{field: label[field] for field in _LABEL_FIELDS},
        "actual_status": item["status"],
        "actual_category": proposal["category"] if proposal is not None else None,
        "actual_markets": proposal["markets"] if proposal is not None else [],
        "actual_relation": proposal["relation"] if proposal is not None else None,
        "actual_reason_code": item["reason_code"],
        "support_verdict": verdict,
    }
    diagnostic.update(derive_diagnostic_matches(diagnostic))
    return diagnostic


def evaluate_extraction_run_files(replay_dir, result_path, labels_path, *, support_review_path=None):
    """Evaluate every selected candidate using its independently labelled expectation."""
    try:
        result, result_digest = _verified_result(replay_dir, result_path)
        labels, labels_digest = _read_input(labels_path, _ANNOTATION_LIMIT)
        validate_extraction_label_set(labels)
        if (labels["input_manifest_sha256"] != result["input_manifest_sha256"]
                or labels["replay_sha256"] != result["replay_sha256"]
                or len(labels["labels"]) != result["selected_count"]):
            raise ValueError

        provided = support_review_path is not None
        if provided:
            review_metadata, verdicts = _verified_reviews(result, result_digest, support_review_path)
        else:
            review_metadata = dict.fromkeys((*_REVIEW_METADATA, "support_review_sha256"))
            verdicts = {}

        diagnostics = [
            _item_diagnostic(label, item, verdicts.get(item["index"]))
            for label, item in zip(labels["labels"], result["results"], strict=True)
        ]
        support = derive_support_counts(result["counts"]["accepted"], verdicts.values())
        verdict_counts = support["verdict_counts"]
        report = {
            "schema_version": "extraction-evaluation-report/0.1",
            **_READ_ONLY_FLAGS,
            **{field: result[field] for field in (
                "run_id", "executed_at", "mode", "provider", "model", "data_status", "is_synthetic",
                "mixed_test_data", "input_manifest_sha256", "replay_sha256",
            )},
            "run_status": result["status"],
            **{field: labels[field] for field in ("label_set_id", "dataset_version", "split", "annotator_id")},
            "result_sha256": result_digest,
            "label_set_sha256": labels_digest,
            "denominator_total": result["selected_count"],
            **derive_evaluation_fields(diagnostics),
            "support_review": {
                "provided": provided, **review_metadata, **support,
                "unsupported_or_contradicted_count": (
                    verdict_counts["unsupported"] + verdict_counts["contradicted_or_hallucinated"]
                ),
            },
            "per_item_diagnostics": diagnostics,
        }
        report["gate_assessment"] = derive_gate_assessment(report)
        validate_extraction_evaluation_report(report)
        return report
    except _INVALID_INPUT_ERRORS:
        raise ValueError("extraction_evaluation_invalid") from None


def render_extraction_evaluation_markdown(report):
    """Render a sanitized summary from the validated report in memory."""
    validate_extraction_evaluation_report(report)
    gate = report["gate_assessment"]
    support = report["support_review"]
    outcomes = report["outcome_counts"]
    lines = [
        "# 抽取评测与支持度复核", "",
        f"- 运行 `{report['run_id']}`，模式 `{report['mode']}`，数据类型 `{report['data_status']}`",
        f"- 标注集 `{report['label_set_id']}`，版本 `{report['dataset_version']}`，分组 `{report['split']}`",
        f"- 选定候选 {report['denominator_total']} 条，已接受 {outcomes['accepted']} 条，"
        f"弃权 {outcomes['abstained']} 条，隔离 {outcomes['quarantined']} 条，"
        f"模型失败 {outcomes['model_failed']} 条，未尝试 {outcomes['not_attempted']} 条",
        f"- 人工复核 {support['reviewed_count']}/{support['accepted_count']} 条已接受提案，"
        f"不支持或矛盾 {support['unsupported_or_contradicted_count']} 条",
        f"- 闸门 `{gate['gate_id']}` 评估为 `{gate['gate_status']}`，须由人工签署。",
        "", "## 评测比例（基点）", "",
        "| 指标 | 基点 |", "| --- | ---: |",
    ]
    for field, title in (
        ("abstain_decision_accuracy_bps", "弃权决策准确率"),
        ("category_accuracy_bps", "类别匹配率"),
        ("markets_exact_accuracy_bps", "市场集合匹配率"),
        ("relation_accuracy_bps", "关系匹配率"),
        ("full_field_accuracy_bps", "全字段匹配率"),
        ("quarantine_rate_bps", "隔离率"),
    ):
        value = report["rates_bps"][field]
        lines.append(f"| {title} | {value if value is not None else '未定义'} |")
    supported_rate = support["supported_rate_bps"]
    lines.append(f"| 人工复核支持率 | {supported_rate if supported_rate is not None else '未定义'} |")
    if gate["blocking_reasons"]:
        lines.extend(["", "## 闸门阻塞原因", ""])
        lines.extend(f"- `{reason}`" for reason in gate["blocking_reasons"])
    return "\n".join(lines) + "\n"
