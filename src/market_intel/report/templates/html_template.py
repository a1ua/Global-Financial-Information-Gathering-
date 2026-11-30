"""Render a validated report as deterministic HTML."""

from html import escape

from . import _HTML_CONTROLS, _checked_metadata, _fact_metadata, _redact


def _html(value):
    return escape(_redact(value).translate(_HTML_CONTROLS), quote=True)


def _definition_list(rows):
    return "<dl>" + "".join(f"<dt>{_html(label)}</dt><dd>{_html(value)}</dd>" for label, value in rows) + "</dl>"


def _fact_html(fact):
    quote = fact["quote"].replace("\r\n", "\n").replace("\r", "\n")
    safe_quote = _html(quote).replace("\n", "<br>\n")
    return "\n".join((
        "<article>",
        f"<h3>{_html(fact['title'])}</h3>",
        f"<p>{_html(fact['fact_summary'])}</p>",
        f"<blockquote>{safe_quote}</blockquote>",
        _definition_list(_fact_metadata(fact)),
        "</article>",
    ))


def render_dual_report_html(manifest, draft):
    """Return the HTML template without reading or modifying report files."""
    metadata = _checked_metadata(manifest, draft)
    facts = [_fact_html(fact) for fact in draft["facts"]]
    interpretations = [
        f"<li><p>{_html(item['statement'])}</p>"
        f"<p>关联事实：{_html('、'.join(item['fact_ids']))}</p>"
        f"<p>不确定性说明：{_html(item['uncertainty_note'])}</p></li>"
        for item in draft["interpretations"]
    ]
    watches = [
        f"<li><code>{_html(item['code'])}</code> "
        f"（{_html(item['severity'])} × {_html(str(item['count']))}）"
        f"{_html(item['summary'])}</li>"
        for item in draft["watch_items"]
    ]
    return "\n".join((
        "<!doctype html>",
        '<html lang="zh-CN">',
        '<head><meta charset="utf-8"><title>市场报告</title></head>',
        "<body><main>",
        "<h1>市场报告</h1>",
        _definition_list(metadata),
        "<section><h2>事实</h2>",
        "\n".join(facts) or "<p>截点前无可用事实。</p>",
        "</section>",
        "<section><h2>解释</h2>",
        "<ul>" + "\n".join(interpretations) + "</ul>" if interpretations else "<p>无解释。</p>",
        "</section>",
        "<section><h2>观察与风险事项</h2>",
        "<ul>" + "\n".join(watches) + "</ul>" if watches else "<p>无观察与风险事项。</p>",
        "</section>",
        "</main></body></html>",
        "",
    ))
