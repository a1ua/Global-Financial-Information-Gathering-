"""Common view data and redaction for the two report templates."""

import re

from ...contracts import instant
from ...contracts.report_render import dual_report_timezone, validate_dual_report_manifest
from ...contracts.report_selection import validate_report_selection_draft
from ..selection import _HOST_PATH


_FORWARD_UNC = re.compile(r"""(?<![\w:/])//[^\s/<>\"'\x60]+/[^\s<>\"'\x60]+""")
_ABSOLUTE_POSIX = re.compile(r"""(?<![\w:/<])/(?!/)[^\s<>\"'\x60]+""")
_LABELED_SECRET = re.compile(
    r"""(?i)\b(?:[A-Z0-9_]*API[_ -]?KEY|[A-Z0-9_]*TOKEN|PASSWORD|PASSWD|[A-Z0-9_]*SECRET(?:_KEY)?)"""
    r"""['"]?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;<>]+)"""
)
_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{12,}|github_pat_[a-z0-9_]{12,}"
    r"|(?:akia|asia)[a-z0-9]{16}|bearer\s+[a-z0-9._~+/=-]{8,}"
    r"|authorization\s*[:=]\s*basic\s+[a-z0-9+/=]{8,})"
)
_URL_CREDENTIAL = re.compile(r"""(?i)\bhttps?://[^\s:/<>\"']+:[^\s/@<>\"']+@""")
_LINE_CONTROLS = str.maketrans({ord(char): " " for char in "\u0085\u2028\u2029"})
_HTML_CONTROLS = str.maketrans({code: " " for code in (*range(32), 127) if code != 10})


def _redact(value):
    value = _LABELED_SECRET.sub("凭证已隐藏", value)
    value = _URL_CREDENTIAL.sub("凭证已隐藏", value)
    value = _TOKEN.sub("凭证已隐藏", value)
    value = _FORWARD_UNC.sub("本地路径已隐藏", value)
    value = _HOST_PATH.sub("本地路径已隐藏", value)
    return _ABSOLUTE_POSIX.sub("本地路径已隐藏", value).translate(_LINE_CONTROLS)


def _checked_metadata(manifest, draft):
    validate_report_selection_draft(draft)
    validate_dual_report_manifest(manifest)
    cutoff = manifest["information_cutoff"]
    local_cutoff = instant(cutoff, "information_cutoff").astimezone(
        dual_report_timezone(manifest["display_timezone"])
    ).isoformat()
    rows = [
        ("报告编号 (report_id)", manifest["report_id"]),
        ("运行编号 (run_id)", manifest["run_id"]),
        ("报告类型 (report_type)", manifest["report_type"]),
        ("交易日 (market_session_date)", manifest["market_session_date"]),
        ("展示时区 (display_timezone)", manifest["display_timezone"]),
        ("信息截点 (information_cutoff)", cutoff),
        ("本地信息截点", local_cutoff),
        ("生成时间 (generated_at)", manifest["generated_at"]),
        ("行情时点 (market_data_as_of)", manifest["market_data_as_of"] or "不可用（null）"),
        ("发布状态 (status)", manifest["status"]),
        ("原因码 (reason_codes)", "、".join(manifest["reason_codes"]) or "无"),
        ("来源模式 (source_mode)", manifest["source_mode"]),
        ("引用检查 (citation_check)", manifest["citation_check"]),
        ("内容支持复核 (content_support_check)", manifest["content_support_check"]),
    ]
    if manifest["supersedes_report_id"] is not None:
        rows.append(("替代旧版 (supersedes_report_id)", manifest["supersedes_report_id"]))
    return rows


def _fact_metadata(fact):
    citation = fact["citations"][0]
    locator = citation["locator"]
    times = fact["timestamps"]
    return [
        ("事实编号 (fact_id)", fact["fact_id"]),
        ("类别 (category)", fact["category"]),
        ("来源 (source_id)", fact["source_id"]),
        ("来源发布时间 (source_published_at)", times["source_published_at"] or "未知"),
        ("系统首次观察时间 (first_seen_at)", times["first_seen_at"]),
        ("有效可用时间 (effective_available_at)", times["effective_available_at"]),
        ("证据编号 (evidence_id)", citation["evidence_id"]),
        ("原文编号 (raw_item_id)", citation["raw_item_id"]),
        ("引文定位 (locator)", f"{locator['start']}–{locator['end']}（Unicode 码点）"),
        ("引文 SHA-256", citation["quote_sha256"]),
    ]
