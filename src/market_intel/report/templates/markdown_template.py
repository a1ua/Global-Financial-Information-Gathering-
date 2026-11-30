"""Render a validated report as deterministic Markdown."""

from html import escape

from ...pipeline.process.evidence import _MARKDOWN_ESCAPES
from . import _checked_metadata, _fact_metadata, _redact


_INLINE_CONTROLS = str.maketrans({code: " " for code in (*range(32), 127)})


def _inline(value):
    return _redact(value).translate(_MARKDOWN_ESCAPES)


def _code(value):
    # Structured values stay legible and unambiguous inside Markdown code spans.
    escaped = escape(_redact(value).translate(_INLINE_CONTROLS), quote=True)
    return "`" + escaped.replace("`", "｀") + "`"


def _list_rows(rows):
    return [f"- {label}：{_code(value)}" for label, value in rows]


def render_dual_report_markdown(manifest, draft):
    """Return the Markdown template without reading or modifying report files."""
    metadata = _checked_metadata(manifest, draft)
    lines = ["# 市场报告", "", *_list_rows(metadata), "", "## 事实"]
    if not draft["facts"]:
        lines.extend(("", "截点前无可用事实。"))
    for fact in draft["facts"]:
        lines.extend((
            "",
            "### " + _inline(fact["title"]),
            "",
            _inline(fact["fact_summary"]),
            "",
            "> " + _inline(fact["quote"]),
            "",
            *_list_rows(_fact_metadata(fact)),
        ))
    lines.extend(("", "## 解释", ""))
    if not draft["interpretations"]:
        lines.append("无解释。")
    for item in draft["interpretations"]:
        lines.extend((
            "- " + _inline(item["statement"]),
            "  - 关联事实：" + "、".join(_code(fact_id) for fact_id in item["fact_ids"]),
            "  - 不确定性说明：" + _inline(item["uncertainty_note"]),
        ))
    lines.extend(("", "## 观察与风险事项", ""))
    if not draft["watch_items"]:
        lines.append("无观察与风险事项。")
    for item in draft["watch_items"]:
        lines.append(
            f"- {_code(item['code'])}（{_code(item['severity'])} × {_code(str(item['count']))}）"
            f"{_inline(item['summary'])}"
        )
    return "\n".join((*lines, ""))
