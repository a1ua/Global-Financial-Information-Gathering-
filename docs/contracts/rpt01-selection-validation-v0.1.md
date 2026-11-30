# RPT-01 正式报告截点选择与严格引用门禁契约 v0.1（`rpt01-selection-validation-v0.1`）

- **状态**：冻结（Batch52 `B52-DESIGN` 权威契约）
- **所属任务**：推进 `RPT-01`（实现报告截点与引用检查，直接承接 `NLP-02` -> 面向 `G3`）
- **基线前提**：严格复用既有的证据库（`market.db` schema 4/5 + `raw/*.txt`）以及 Batch50/51 已验收的 `evidence-candidate-replay/0.1`、`extraction-run-result/0.1`、`extraction-support-review-input/0.1`，全程**严格只读、零网络、零模型调用、零 `os.environ` 读取、零写库/零副作用**。

---

## 1. 目标、范围与 RPT-01 三项验收红线

1. **截点后的首次观察数据不进入截点版（严格截点模式，覆盖 R01/R02/R03）**：
   - 固定 UTC 截点 `information_cutoff`（`T`），解析后比较，禁止字符串比较。
   - **证据库模式（`source_mode="store"`）**：每条候选必须同时满足 `raw.first_seen_at <= T`、`raw.fetched_at <= T`、`raw.persisted_at <= T`、`raw.available_at <= T`、`event.processed_at <= T`、`event.available_at <= T`、`evidence.available_at <= T`，且非合成条目必须有 `availability_receipts.committed_at <= T`。`source_published_at` 仅作来源时间展示，绝不替代 `first_seen_at` / `available_at`（R01）。同一 `event_id` 仅选取 `<= T` 可见的最高 `version`（R02/R03）。
   - **抽取叠加模式（`source_mode="extraction_overlay"`）**：先通过 Batch50 `verify_extraction_run_file` 校验回放与抽取结果；必须满足 `replay_manifest.cutoff <= T`、`run_result.executed_at <= T` 且每条底层 bundle 满足 `first_seen_at <= T` 与 `effective_available_at <= T`（若 `executed_at > T`，严格模式视为截点时尚未完成结构化处理，该次抽取整体不纳入，计入 `excluded_counts.after_cutoff` 而非报错或偷入）。仅 `status == "accepted"` 提案进入 `facts`；其余状态（`abstained` / `quarantined` / `model_failed` / `not_attempted`）绝不进入 `facts`，计入 `excluded_counts.extraction_not_accepted`。若同时提供 Batch51 `support_review_path`，先通过 `verify_support_review_file` 校验，且仅当 `reviewed_at <= T` 时应用（若 `reviewed_at > T`，严格模式下该滞后复核不应用于 `T` 版，直接拒绝以避免时间穿越）；被裁决为 `unsupported` 或 `contradicted_or_hallucinated` 的提案绝不进入 `facts`，计入 `excluded_counts.rejected_by_support_review`。
2. **无效引用拒绝发布（Fail-Closed 引用门禁）**：
   - `validate_report_draft_for_publication` 对 `report-selection-draft/0.1` 逐条回溯原始不可变存储（`market.db` + `raw/*.txt` 或冻结 `replay` + `result` + 可选 `support_review`），检出任一引用失效、截点越界、哈希不符、切片不匹配、`metadata_only` 越界正文、无依托解释或被拒提案混入 `facts` 时，必须返回 `publication_allowed=False`、`citation_check="failed"` 与完整结构化 `violations`（CLI 退出码 `2`），拒绝发布。
3. **事实、解释及观察事项明确区分，无主题不强填**：
   - 顶层严格分离 `facts`、`interpretations`、`watch_items` 三个独立集合。
   - `facts` 仅承载有精确引用的事实；`interpretations` 每条必须引用至少一个已存在的 `fact_id` 并附带 `uncertainty_note`（确定性选择器默认输出 `interpretations=[]`，绝不凭空生成观点）；`watch_items` 承载结构化缺口/降级/冲突提示。
   - `empty_topics_omitted` 恒为 `true`，`categories_present` 仅列出 `facts` 实际存在的类别，截点前无可用事实时 `facts=[]`、`categories_present=[]` 并生成 `"no_eligible_facts_before_cutoff"` 观察项，绝不强填空白主题。

---

## 2. 两套冻结 Schema 与双向跨字段不变量

两套纯校验器位于 `src/market_intel/contracts/report_selection.py`：零 I/O、不修改入参、错误消息绝不回显不可信文本/路径/密钥、全部整数字段拒绝 `bool`、全部布尔字段要求 `type(v) is bool`、拒绝 `dict`/`list`/`str` 子类与孤立代理码点。

### 2.1 `report-selection-draft/0.1`（`validate_report_selection_draft`）

精确包含 **23 个顶层字段**：
1. `schema_version`（`"report-selection-draft/0.1"`）
2. `rules_version`（`"rpt01-strict-cutoff/0.1"`）
3. `read_only`（`true`）
4. `network_called`（`false`）
5. `model_called`（`false`）
6. `source_mode`（`"store" | "extraction_overlay"`）
7. `information_cutoff`（UTC `Z`）
8. `include_synthetic`（`bool`）
9. `data_status`（`"empty" | "real" | "synthetic" | "mixed"`）
10. `is_synthetic`（`bool`）
11. `mixed_test_data`（`bool`）
12. `content_support_check`（`"not_performed" | "partial_reviewed" | "all_reviewed_supported" | "reviewed_with_rejections"`）
13. `empty_topics_omitted`（固定 `true`）
14. `source_provenance`（精确 **6 字段**：`workspace_sha256`、`replay_sha256`、`input_manifest_sha256`、`extraction_run_id`、`extraction_result_sha256`、`support_review_sha256`）
15. `input_manifest`（精确 **4 字段**：`raw_item_ids`、`event_version_ids`、`evidence_ids`、`extraction_call_ids`，均为排序去重列表）
16. `input_manifest_sha256`（64 位小写 hex，`sha256(canonical_json(input_manifest))`）
17. `excluded_counts`（精确 **6 字段**：`after_cutoff`、`missing_receipt`、`excluded_synthetic`、`superseded_older_versions`、`extraction_not_accepted`、`rejected_by_support_review`，均为非负 `int`）
18. `section_counts`（精确 **3 字段**：`facts_count`、`interpretations_count`、`watch_items_count`，均为非负 `int`）
19. `facts`（事实列表，每项精确 **22 字段**）
20. `interpretations`（解释列表，每项精确 **5 字段**）
21. `watch_items`（观察事项列表，每项精确 **5 字段**）
22. `categories_present`（排序去重 `EVENT_CATEGORIES` 子集）
23. `reason_codes`（排序去重固定字符串列表）

**`facts[i]` 精确 22 字段**：
`fact_id`（列表内唯一）、`source_origin`（`"store_bundle" | "extraction_proposal"`）、`event_id`（列表内唯一）、`event_version_id`（列表内唯一）、`version`（`int >= 1`）、`source_id`、`source_tier`（`"primary" | "secondary"`）、`storage_policy`、`normalization_version`、`category`（`EVENT_CATEGORIES`）、`markets`（1..3 无重复 `{"A","US","GLOBAL"}`）、`title`（非空 `<=300` 无控制字符）、`fact_summary`（非空 `<=600` 无控制字符）、`relation`（`"supports"|"reports"|"contradicts"`）、`claim_key`（`"fact_summary"|"title"`）、`quote`（非空 `<=1000`）、`timestamps`（精确 **4 字段**：`source_published_at` 可空、`first_seen_at`、`effective_available_at`、`receipt_committed_at` 可空）、`extraction_call_id`（`call_<32hex>` 或 `null`）、`extraction_quality`（`"validated_fixture"|"structurally_valid"|"needs_review"|"metadata_only"`）、`support_verdict`（`"supported"|"partially_supported"|null`）、`is_synthetic`（`bool`）、`citations`（非空列表，v0.1 长度严格为 `1`，每项精确 **5 字段**：`raw_item_id`、`evidence_id`、`content_sha256`、`locator`（4 字段 `field="normalized_text"`, `offset_unit="unicode_code_point"`, `0 <= start < end`）、`quote_sha256`）。

**`interpretations[i]` 精确 5 字段**：
`interpretation_id`（唯一）、`basis_type`（`"conflict_note" | "model_interpretation" | "analyst_note"`）、`fact_ids`（非空无重复列表，每项必须存在于 `facts`）、`statement`（非空 `1..600` 无控制字符）、`uncertainty_note`（非空 `1..300` 无控制字符）。

**`watch_items[i]` 精确 5 字段**：
`watch_id`（唯一）、`code`（下述固定 10 项之一，列表内唯一且按 `code` 排序）、`severity`（固定映射 `"info" | "warning" | "blocking"`）、`count`（`int >= 1`）、`summary`（非空 `1..300` 无控制字符）。

**固定 10 项 `WATCH_CODES` 与 `severity` 映射**：
| `code` | `severity` | 触发条件与 `count` |
| :--- | :--- | :--- |
| `content_support_not_reviewed` | `warning` | `len(facts) > 0` 且存在 `f["support_verdict"] is None`；`count = sum(1 for f in facts if f["support_verdict"] is None)` |
| `extraction_conflict_or_contradiction` | `warning` | 存在 `f["relation"] == "contradicts"`；`count = 对应条数` |
| `extraction_not_accepted_items_present` | `warning` | `excluded_counts["extraction_not_accepted"] > 0`；`count = excluded_counts["extraction_not_accepted"]` |
| `late_items_excluded_after_cutoff` | `info` | `excluded_counts["after_cutoff"] > 0`；`count = excluded_counts["after_cutoff"]` |
| `missing_receipt_items_excluded` | `warning` | `excluded_counts["missing_receipt"] > 0`；`count = excluded_counts["missing_receipt"]` |
| `mixed_test_data` | `blocking` | `mixed_test_data is True`；`count = len(facts)` |
| `no_eligible_facts_before_cutoff` | `info` | `len(facts) == 0`；`count = 1` |
| `source_metadata_only` | `warning` | 存在 `f["storage_policy"] == "metadata_only"`；`count = 对应条数` |
| `synthetic_fixture_present` | `warning` | `is_synthetic is True`（全合成且非空）；`count = len(facts)` |
| `unsupported_or_contradicted_proposal_excluded` | `warning` | `excluded_counts["rejected_by_support_review"] > 0`；`count = excluded_counts["rejected_by_support_review"]` |

**强制双向跨字段不变量（`validate_report_selection_draft` 全闭合）**：
1. `source_mode == "store"` <=> `workspace_sha256` 非空、`replay_sha256`/`input_manifest_sha256`/`extraction_run_id`/`extraction_result_sha256`/`support_review_sha256` 均为 `None`、`input_manifest["extraction_call_ids"] == []`、`excluded_counts["extraction_not_accepted"] == 0`、`excluded_counts["rejected_by_support_review"] == 0`、`content_support_check == "not_performed"`，且每条 fact `source_origin == "store_bundle"`、`extraction_call_id is None`、`support_verdict is None`。
2. `source_mode == "extraction_overlay"` <=> `workspace_sha256 is None`、`replay_sha256`/`input_manifest_sha256`/`extraction_run_id`/`extraction_result_sha256` 均非空、`excluded_counts["missing_receipt"] == 0`、`excluded_counts["superseded_older_versions"] == 0`，且每条 fact `source_origin == "extraction_proposal"`、`extraction_call_id` 非空；若 `support_review_sha256 is None`，则 `excluded_counts["rejected_by_support_review"] == 0`、`content_support_check == "not_performed"`、每条 fact `support_verdict is None`。
3. **时间截点与引用局部一致性**：
   - `facts` 严格按 `(instant(f["timestamps"]["effective_available_at"]), f["event_id"], f["event_version_id"])` 升序排列；
   - 每条 fact：`first_seen_at <= effective_available_at <= information_cutoff`；`is_synthetic is True` => `include_synthetic is True` 且 `receipt_committed_at is None`；`is_synthetic is False` => `receipt_committed_at is not None` 且 `receipt_committed_at <= effective_available_at <= information_cutoff` 且 `storage_policy != "full_text_fixture"` 且 `extraction_quality != "validated_fixture"`；
   - `storage_policy == "metadata_only"` <=> `extraction_quality == "metadata_only"`，且必须 `title == fact_summary == quote`、`relation == "reports"`、`claim_key == "title"`、`citations[0]["locator"]["start"] == 0`、`citations[0]["locator"]["end"] == len(quote)`；
   - `citations[0]["locator"]["end"] - citations[0]["locator"]["start"] == len(quote)` 且 `citations[0]["quote_sha256"] == sha256(quote.encode("utf-8")).hexdigest()`。
4. **闭包与派生态一致性**：
   - `input_manifest` 四个列表与 `facts` 精确对齐，`input_manifest_sha256 == sha256(canonical_json(input_manifest))`；
   - `section_counts`、`categories_present`、`data_status`/`is_synthetic`/`mixed_test_data`（`empty` <=> `len(facts) == 0`，`mixed` => `len(facts) >= 2`）严格重算一致；
   - `content_support_check` 严格按规则派生：`store` 或 `support_review_sha256 is None` -> `"not_performed"`；否则若 `rejected_by_support_review > 0` -> `"reviewed_with_rejections"`；否则若 `len(facts) > 0` 且全有 `support_verdict` -> `"all_reviewed_supported"`；否则若存在至少一条 `support_verdict` -> `"partial_reviewed"`；否则 `"not_performed"`；
   - `interpretations` 每条引用的所有 `fact_id` 必须存在于 `facts`；
   - `watch_items` 精确等于上述 10 条规则触发的集合（按 `code` 升序，`severity` 与 `count` 精确匹配）；
   - `reason_codes` 精确等于 `sorted({"strict_cutoff_enforced", "empty_topics_omitted", *(w["code"] for w in watch_items)})`。

---

### 2.2 `report-citation-gate/0.1`（`validate_report_citation_gate`）

精确包含 **17 个顶层字段**：
1. `schema_version`（`"report-citation-gate/0.1"`）
2. `rules_version`（`"rpt01-citation-gate/0.1"`）
3. `read_only`（`true`）
4. `network_called`（`false`）
5. `model_called`（`false`）
6. `source_mode`（`"store" | "extraction_overlay"`）
7. `information_cutoff`（UTC `Z`）
8. `draft_sha256`（64 位小写 hex）
9. `input_manifest_sha256`（64 位小写 hex）
10. `publication_allowed`（`bool`）
11. `citation_check`（`"passed" | "failed"`）
12. `checked_facts_count`（非负 `int`）
13. `checked_citations_count`（非负 `int`）
14. `checked_interpretations_count`（非负 `int`）
15. `violation_count`（非负 `int`）
16. `violations`（列表，每项精确 **4 字段**：`code`、`fact_id` 可空、`event_version_id` 可空、`detail_code` 匹配 `^[a-z][a-z0-9_]{0,79}$`）
17. `reason_codes`（排序去重固定列表）

**固定 11 项 `CITATION_VIOLATION_CODES`**：
`draft_schema_invalid`、`manifest_hash_mismatch`、`source_provenance_mismatch`、`after_cutoff_input`、`missing_or_late_receipt`、`dangling_citation`、`content_hash_mismatch`、`quote_mismatch`、`metadata_only_violation`、`ungrounded_interpretation`、`rejected_proposal_in_facts`。

**强制双向跨字段不变量**：
- `violation_count == len(violations)`；
- `publication_allowed == (violation_count == 0)`；
- `citation_check == ("passed" if publication_allowed else "failed")`；
- `reason_codes` 精确等于 `["citation_gate_passed"]`（`publication_allowed is True`）或 `sorted({"publication_blocked_invalid_citation", *(v["code"] for v in violations)})`（`publication_allowed is False`）。

---

## 3. 只读安全、失败门禁语义与 CLI 约定

### 3.1 严格只读与文件系统安全
- 全路径拒绝 UNC、符号链接及 Windows 实/悬空 NTFS 目录连接点（复用 `_linked`）。
- 打开 `market.db` 前先做非链接检查 + 100 字节 SQLite 头 + 回滚日志模式检查（`header[18:20] == b"\x01\x01"`）+ 禁止存在 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点），确保绝不创建 `-shm` 或修改任何字节；单一只读事务（`?mode=ro` + `PRAGMA query_only=ON` + `BEGIN` ... `rollback()`）。
- JSON 文件大小上限：`draft <= 8 MiB`、`result <= 8 MiB`、`support-review <= 1 MiB`；严格 JSON 解析（拒绝重复键与 `NaN`/`Infinity`/`-Infinity`）。
- 重要语义区分：在 `validate_report_draft_for_publication` 中：
  - 若草稿本身为 `dict` 且至少具备合法 UTC `Z` `information_cutoff` 与合法 64 位小写 hex `input_manifest_sha256`（使门禁结果头无需伪造即可构造），但存在任意引用失效、哈希篡改、来源不匹配（门禁结果 `source_mode` 取校验器实际模式并记 `source_provenance_mismatch`）、截点越界、切片不符、`metadata_only` 越界、无依托解释、被拒提案混入或其余草稿 schema 不变量违反，**必须返回结构化 `report-citation-gate/0.1`（`publication_allowed=False`、`citation_check="failed"`、退出码 `2`）**，明确列出阻断项；
  - 若草稿非 `dict`、缺少合法 `information_cutoff` 或 `input_manifest_sha256`，或底层数据源路径非法、缺失、数据库损坏/WAL、文件超限、非合法 JSON 或参数错误，则抛出 `ValueError`（CLI 退出码 `1`，空 stdout + 固定 JSON stderr）。

### 3.2 CLI 子命令（纯 Python 参数解析，零 `getopt` / 零 `argparse` / 零 `os.environ` 读取）

1. **`select-report-inputs`**：
   ```powershell
   python -m market_intel select-report-inputs --cutoff <UTC_Z> --workspace <dir> [--include-synthetic] [--format json|markdown]
   python -m market_intel select-report-inputs --cutoff <UTC_Z> --replay <dir> --result <file> [--support-review <file>] [--include-synthetic] [--format json|markdown]
   ```
   - 严禁混用 `--workspace` 与 `--replay`/`--result`/`--support-review`；`--support-review` 须与 `--replay`+`--result` 同用。
   - 退出码：`0`（stdout 输出 `report-selection-draft/0.1` JSON 或严格消毒中文 Markdown）；`1`（空 stdout，stderr `{"status":"failed","error_type":"ValueError","reason":"report_selection_invalid"}`）。

2. **`validate-report-citations`**：
   ```powershell
   python -m market_intel validate-report-citations --draft <file> --workspace <dir>
   python -m market_intel validate-report-citations --draft <file> --replay <dir> --result <file> [--support-review <file>]
   ```
   - 退出码：`0`（`publication_allowed=True`，stdout 输出 `report-citation-gate/0.1` JSON）；`2`（`publication_allowed=False`，stdout 输出含 `violations` 的 `report-citation-gate/0.1` JSON）；`1`（参数/路径/底层库/非 JSON 错误，空 stdout，stderr `{"status":"failed","error_type":"ValueError","reason":"report_citation_validation_invalid"}`）。
