# RPT-02 双模板正式/降级渲染与原子归档契约 v0.1（`rpt02-dual-render-archive-v0.1`）

- **状态**：冻结（Batch53 `B53-DESIGN` 权威契约）
- **所属任务**：推进 `RPT-02`（实现双模板、降级与原子归档，直接承接 `RPT-01` -> 面向 `G3`）
- **基线前提**：严格复用 Batch52 的 `report-selection-draft/0.1`（`report/selection.py`）与 `report-citation-gate/0.1`（`report/validation.py`），全程**离线确定性、零网络、零模型调用、零 `os.environ` 读取**；不修改 `src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**` 或 Batch52 既有模块。

---

## 1. 目标、范围与 RPT-02 三项验收红线

1. **HTML 与 Markdown 双模板完整披露关键元信息**：
   - 独立模板模块位于 `src/market_intel/report/templates/`（`html_template.py` 与 `markdown_template.py`）。
   - 两份产物 `brief.html` 与 `brief.md` 均必须明确展示：`report_id`、`run_id`、`report_type`（`pre_market` | `post_market`）、`market_session_date`、`display_timezone`、`information_cutoff`（UTC `Z` 及本地展示时区换算）、`market_data_as_of`（空时明确显示 `不可用（null）`）、`status`（`published` | `degraded`）、`reason_codes`、`source_mode`、`citation_check`（`passed`）、`content_support_check` 及可选 `supersedes_report_id`。
   - 严格分节呈现「事实（Facts，含精确引用与来源/系统发现时间） / 解释（Interpretations，含不确定性说明；空时明确标明无解释） / 观察与风险事项（Watch Items）」，空白类别不强填。
   - `brief.html` 执行严格 HTML 转义（`html.escape(..., quote=True)`）；`brief.md` 执行严格 Markdown/HTML 注入消毒（中和 `< > & * _ ~ ` | [ ] #`、换行与行分隔符 `\u2028`/`\u2029`）；两份产物均绝不泄露宿主机路径或凭证。
2. **模型或行情缺失时生成明确降级版（诚实状态派生）**：
   - 定义 10 项降级触发码 `DEGRADATION_CODES`：`market_data_unavailable`、`model_unavailable`、`retrospective`、`no_eligible_facts_before_cutoff`、`source_metadata_only`、`content_support_not_reviewed`、`synthetic_fixture_present`、`mixed_test_data`、`extraction_not_accepted_items_present`、`unsupported_or_contradicted_proposal_excluded`。
   - `status == "published"` **当且仅当** `citation_check == "passed"` 且 `reason_codes` 不含任何 `DEGRADATION_CODES`（即：真实抽取叠加源 + 授权 `market_data_as_of` 非空且 `<= information_cutoff` + 非回溯 + 纯真实数据 + 100% 人工支持度复核通过且无拒收/无未接受项 + 无 `metadata_only` 事实 + 至少 1 条事实）。
   - 否则 `status` 必须为 `"degraded"`，并在 `manifest.json`、`brief.html`、`brief.md` 中显式列明全部降级原因码。
3. **引用门禁强阻断 + 原子发布不覆盖旧版 + 补版独立版本**：
   - **引用门禁强阻断**：任何归档写入前必须先执行 Batch52 `validate_report_draft_for_publication`；若 `publication_allowed is False`，**严禁创建归档目录、临时目录或任何文件（包括 `manifest.json`）**，返回结构化阻断回执（`dual-report-publish-blocked/0.1`，CLI 退出码 `2`）。
   - **不可覆盖旧版**：若 `archive_root / report_id` 已存在（含符号链接及 Windows 实/悬空 NTFS 目录连接点），立即拒绝（`ValueError("dual_report_already_exists")`），绝不修改或覆盖旧版。
   - **原子暂存发布**：全部 5 份文件（`draft.json`、`citation-gate.json`、`brief.html`、`brief.md`、`manifest.json`）先写入同目录独占临时暂存目录 `.staging-<report_id>-<hex>` 并逐一 `flush()` + `os.fsync()`、核验全部 SHA-256，再通过单次 `os.rename(staging_dir, target_dir)` 原子发布；任意中途失败必须清理临时暂存目录，不残留半成品或 `manifest.json`。
   - **补版独立归档**：若提供 `supersedes_report_id`，必须 `supersedes_report_id != report_id`，且 `archive_root / supersedes_report_id` 必须已存在并通过 `verify_published_dual_report` 只读校验；补版独立写入新目录 `archive_root / report_id`，旧版目录字节与 `mtime_ns` 100% 不变。

---

## 2. 两套冻结 Schema 与双向跨字段不变量

纯契约校验器位于 `src/market_intel/contracts/report_render.py`：零 I/O、不修改入参、错误消息绝不回显不可信值/路径/密钥、全部整数字段拒绝 `bool`、全部布尔字段要求 `type(v) is bool`、拒绝 `dict`/`list`/`str` 子类与孤立代理码点。

### 2.1 `dual-report-manifest/0.1`（`validate_dual_report_manifest`）

精确包含 **27 个顶层字段**：
1. `schema_version`（`"dual-report-manifest/0.1"`）
2. `rules_version`（`"rpt02-dual-archive/0.1"`）
3. `renderer_version`（`"rpt02-renderer/0.1"`）
4. `template_version`（`"rpt02-dual-templates/0.1"`）
5. `canonical_json_version`（`"python-json-sorted-utf8/0.1"`）
6. `report_id`（`[A-Za-z0-9_-]{1,128}` 纯 ASCII）
7. `run_id`（`[A-Za-z0-9_-]{1,128}` 纯 ASCII）
8. `report_type`（`"pre_market" | "post_market"`）
9. `market_session_date`（合法公历 `YYYY-MM-DD`，纯 ASCII 数字）
10. `display_timezone`（纯 ASCII 无首尾空白且 `ZoneInfo` 合法的 IANA 时区，如 `Asia/Shanghai`、`UTC`）
11. `information_cutoff`（纯 ASCII UTC `Z`）
12. `generated_at`（纯 ASCII UTC `Z`）
13. `market_data_as_of`（纯 ASCII UTC `Z` 或 `null`）
14. `source_mode`（`"store" | "extraction_overlay"`）
15. `status`（`"published" | "degraded"`）
16. `retrospective`（`bool`）
17. `data_status`（`"empty" | "real" | "synthetic" | "mixed"`）
18. `is_synthetic`（`bool`）
19. `mixed_test_data`（`bool`）
20. `citation_check`（固定 `"passed"`）
21. `content_support_check`（`"not_performed" | "partial_reviewed" | "all_reviewed_supported" | "reviewed_with_rejections"`）
22. `input_manifest_sha256`（64 位小写 hex）
23. `section_counts`（精确 3 键 `{"facts_count", "interpretations_count", "watch_items_count"}`，非负 `int`）
24. `artifact_refs`（固定精确顺序列表 `["brief.html", "brief.md", "citation-gate.json", "draft.json"]`）
25. `artifact_sha256`（精确 4 键对象，与 `artifact_refs` 一一对应，值均为 64 位小写 hex）
26. `supersedes_report_id`（`[A-Za-z0-9_-]{1,128}` 或 `null`，不得等于 `report_id`）
27. `reason_codes`（排序去重列表，元素必须属于固定 14 项 `ALL_MANIFEST_REASON_CODES`）

**固定 14 项 `ALL_MANIFEST_REASON_CODES`**：
- 10 项 `DEGRADATION_CODES`：`market_data_unavailable`、`model_unavailable`、`retrospective`、`no_eligible_facts_before_cutoff`、`source_metadata_only`、`content_support_not_reviewed`、`synthetic_fixture_present`、`mixed_test_data`、`extraction_not_accepted_items_present`、`unsupported_or_contradicted_proposal_excluded`
- 4 项非降级审计码：`supplement_revision`、`late_items_excluded_after_cutoff`、`missing_receipt_items_excluded`、`extraction_conflict_or_contradiction`

**强制双向跨字段不变量**：
1. `expected_report_id` 若传入必须等于 `report_id`；`supersedes_report_id != report_id`。
2. `market_data_as_of is not None` => `instant(market_data_as_of) <= instant(information_cutoff)`。
3. `market_data_as_of is None` <=> `"market_data_unavailable" in reason_codes`。
4. `source_mode == "store"` <=> `"model_unavailable" in reason_codes`；且 `source_mode == "store"` 时必须 `content_support_check == "not_performed"` 且 `"extraction_not_accepted_items_present" not in reason_codes` 且 `"unsupported_or_contradicted_proposal_excluded" not in reason_codes`。
5. `retrospective is True` <=> `"retrospective" in reason_codes`。
6. `supersedes_report_id is not None` <=> `"supplement_revision" in reason_codes`。
7. `data_status` / `is_synthetic` / `mixed_test_data` / `section_counts["facts_count"]` 双向一致：`empty` <=> `facts_count == 0`；`mixed` => `facts_count >= 2`；`facts_count == 0` <=> `"no_eligible_facts_before_cutoff" in reason_codes`；`is_synthetic is True` <=> `"synthetic_fixture_present" in reason_codes`；`mixed_test_data is True` <=> `"mixed_test_data" in reason_codes`。
8. `facts_count == 0` 时禁止 `section_counts["interpretations_count"] > 0`、`source_metadata_only`、`content_support_not_reviewed`、`extraction_conflict_or_contradiction` 与 `content_support_check in {"partial_reviewed", "all_reviewed_supported"}`。
9. `content_support_check == "all_reviewed_supported"` => `facts_count > 0` 且 `"content_support_not_reviewed" not in reason_codes` 且 `"unsupported_or_contradicted_proposal_excluded" not in reason_codes`；`content_support_check == "not_performed"` 且 `facts_count > 0` => `"content_support_not_reviewed" in reason_codes`；`content_support_check == "partial_reviewed"` => `facts_count > 0` 且 `"content_support_not_reviewed" in reason_codes`；`content_support_check == "reviewed_with_rejections"` => `"unsupported_or_contradicted_proposal_excluded" in reason_codes`。
10. `status == "published"` <=> `not (set(reason_codes) & DEGRADATION_CODES)`；`status == "degraded"` <=> `bool(set(reason_codes) & DEGRADATION_CODES)`。

---

### 2.2 `dual-report-verification/0.1`（`validate_dual_report_verification`）

精确包含 **15 个顶层字段**：
`schema_version`（`"dual-report-verification/0.1"`）、`status`（`"verified"`）、`read_only`（`true`）、`network_called`（`false`）、`model_called`（`false`）、`report_id`、`run_id`、`report_status`（`"published" | "degraded"`）、`source_mode`（`"store" | "extraction_overlay"`）、`information_cutoff`、`market_data_as_of`（可空）、`supersedes_report_id`（可空，不得等于 `report_id`）、`input_manifest_sha256`、`source_reverified`（`bool`）、`artifact_sha256`（精确 4 键 64-hex）。
若 `market_data_as_of is not None`，必满足 `instant(market_data_as_of) <= instant(information_cutoff)`。

---

### 2.3 归档目录与只读确定性重渲染复核规则

- 归档路径：`archive_root / report_id`，精确包含 **5 个文件**：`manifest.json`、`draft.json`、`citation-gate.json`、`brief.html`、`brief.md`（不得缺失、不得多出任何文件或子目录）。
- 路径安全：`archive_root`、`archive_root / report_id` 及全部输入路径拒绝 UNC、符号链接与 Windows 实/悬空 NTFS 连接点；`archive_root` 不得与 `workspace`、`replay_dir`、`result_path`、`support_review_path` 或 `draft_path` 重叠或互相包含。
- `verify_published_dual_report` 必须执行：
  1. 精确 5 文件清单与非链接校验；
  2. `manifest.json`、`draft.json`、`citation-gate.json` 严格 JSON 与各自契约校验（且 `gate["publication_allowed"] is True`、`gate["citation_check"] == "passed"`）；
  3. 4 份产物的实际字节 SHA-256 与 `manifest["artifact_sha256"]` 逐一匹配；
  4. `manifest` 与 `draft`/`gate` 交叉字段完全一致（`source_mode`、`information_cutoff`、`input_manifest_sha256`、`section_counts`、`data_status`、`is_synthetic`、`mixed_test_data`、`content_support_check`、`reason_codes`、`gate["draft_sha256"] == manifest["artifact_sha256"]["draft.json"]`）；
  5. **纯内存确定性重渲染比对**：使用 `html_template` 与 `markdown_template` 从 `(manifest, draft)` 重渲染，确认字节与归档中的 `brief.html`、`brief.md` **逐字节完全一致**（防止同时篡改 HTML/MD 与 manifest 哈希）；
  6. 若 `supersedes_report_id` 非空：核验 `archive_root / supersedes_report_id` 存在且通过基础归档结构与 `manifest.json` 校验（`report_id == supersedes_report_id`）；
  7. 若传入可选底层源（`workspace` 或 `replay_dir`+`result_path`[+`support_review_path`]）：调用 `validate_report_draft_for_publication` 重新验证，确认 `publication_allowed is True` 并令 `source_reverified = True`。

---

## 3. CLI 子命令（纯 Python 参数解析，零 `getopt` / 零 `argparse` / 零 `os.environ` 读取）

1. **`publish-dual-report`**：
   ```powershell
   python -m market_intel publish-dual-report --archive <dir> --report-id <ID> --run-id <ID> --report-type pre_market|post_market --session-date YYYY-MM-DD --cutoff <UTC_Z> --workspace <dir> [--draft <file>] [--display-timezone Asia/Shanghai] [--market-data-as-of <UTC_Z>] [--supersedes <ID>] [--include-synthetic] [--retrospective] [--generated-at <UTC_Z>]
   python -m market_intel publish-dual-report --archive <dir> --report-id <ID> --run-id <ID> --report-type pre_market|post_market --session-date YYYY-MM-DD --cutoff <UTC_Z> --replay <dir> --result <file> [--support-review <file>] [--draft <file>] [--display-timezone Asia/Shanghai] [--market-data-as-of <UTC_Z>] [--supersedes <ID>] [--include-synthetic] [--retrospective] [--generated-at <UTC_Z>]
   ```
   - 退出码：
     - `0`：原子归档成功，stdout 输出 `dual-report-manifest/0.1` JSON；
     - `2`：被 `RPT-01` 引用门禁阻断，stdout 输出 `{"schema_version":"dual-report-publish-blocked/0.1","status":"blocked_by_citation_gate","published":false,"report_id":"...","gate":<report-citation-gate/0.1>}`，归档目录零写入；
     - `1`：参数/路径/已存在/补版无效/WAL/JSON 错误，空 stdout，stderr 输出 `{"status":"failed","error_type":"ValueError","reason":"dual_report_publish_invalid"}`。

2. **`verify-dual-report`**：
   ```powershell
   python -m market_intel verify-dual-report --archive <dir> --report-id <ID> [--workspace <dir>]
   python -m market_intel verify-dual-report --archive <dir> --report-id <ID> [--replay <dir> --result <file> [--support-review <file>]]
   ```
   - 退出码：`0`（stdout 输出 `dual-report-verification/0.1` JSON）；`1`（空 stdout，stderr 输出 `{"status":"failed","error_type":"ValueError","reason":"dual_report_verification_invalid"}`）。
