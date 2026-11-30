# NLP-02 独立标注评测与人工证据支持度复核契约 v0.1（`nlp02-eval-support-review-v0.1`）

- **状态**：冻结（Batch51 `B51-DESIGN` 权威契约）
- **所属任务**：推进 `NLP-02`（独立标注验证集评测与人工证据支持度复核，面向 `G3`）
- **基线前提**：严格复用 Batch50 的 `extraction-run-result/0.1` 与 `verify_extraction_run_file`，全程**严格只读、零网络、零模型调用、零 `os.environ` 读取、零生产库写入**；不修改 `src/market_intel/llm/**` 或 Batch50 既有源码模块。

---

## 1. 目标、范围与诚实边界

1. **核心目标**：
   - 将 Batch50 生成的 `extraction-run-result/0.1` 接入可审计的**独立标注集评测**（`extraction-label-set/0.1`）与**人工证据支持度复核**（`extraction-support-review-input/0.1`），输出自验证的 `extraction-evaluation-report/0.1`（JSON + 消毒 Markdown）与独立复核回执 `extraction-support-review-verification/0.1`。
2. **全分母与诚实统计红线**：
   - 所有选定候选（`selected_count`）全部留在分母中；`abstained`、`quarantined`、`model_failed`、`not_attempted` 绝不得从分母剔除。
   - 所有比例采用整数基点 `*_bps`（`0..10000`，即 `numerator * 10000 // denominator`）；分母为 `0` 时严格返回 `null`，绝不将未定义值转换为 `0`。
3. **验证集独立性与闸门诚实红线**：
   - 标注集显式区分 `split`（`"dev"` | `"validation"`），`dev` 集绝不可冒充 `G3` 独立验证集。
   - 人工支持度复核必须绑定 `run_id`、`result_sha256`、`reviewed_at >= executed_at` 以及每条已接受提案的 `(index, event_id, event_version_id, raw_item_id, content_sha256, locator_start, locator_end, quote_sha256)`；任一字节篡改立即失效。
   - `content_support_reviewed` 仅在提供人工复核、且 `accepted_count > 0` 且 **100% 已接受提案均已逐条裁决**时才为 `true`。
   - `gate_assessment.auto_closes_gate` 恒为 `false`；即使全部条件满足，最高状态亦仅为 `"candidate_ready_for_human_gate_signoff"`，由人工/主控最终签署 `G3`。

---

## 2. 四套冻结 Schema 与双向跨字段不变量

全部四套纯校验器均位于 `src/market_intel/contracts/extraction_evaluation.py`：零 I/O、不修改入参、错误消息绝不回显不可信值/路径/密钥、全部整数字段严格拒绝 `bool`、全部布尔字段严格要求 `type(v) is bool`。

### 2.1 `extraction-label-set/0.1`（`validate_extraction_label_set`）

精确包含 **9 个顶层字段**：
`schema_version`（`"extraction-label-set/0.1"`）、`label_set_id`（合法 ID）、`dataset_version`（合法 ID）、`split`（`"dev" | "validation"`）、`annotator_id`（合法 ID）、`created_at`（UTC `Z`）、`input_manifest_sha256`（64 位小写 hex）、`replay_sha256`（64 位小写 hex）、`labels`（列表，长度 `0..10`）。

每条 `labels[i]` 精确包含 **9 个字段**：
`index`（`1..len(labels)` 严格递增连续）、`event_id`（列表内唯一）、`event_version_id`（列表内唯一）、`raw_item_id`、`content_sha256`（64 位小写 hex）、`expected_abstain`（`bool`）、`expected_category`（`EVENT_CATEGORIES` 或 `null`）、`expected_markets`（无重复 `{"A","US","GLOBAL"}` 列表）、`expected_relation`（`{"supports","reports","contradicts"}` 或 `null`）。

**强制双向不变量**：
- `expected_abstain is True` <=> `expected_category is None` 且 `expected_markets == []` 且 `expected_relation is None`。
- `expected_abstain is False` <=> `expected_category in EVENT_CATEGORIES` 且 `1 <= len(expected_markets) <= 3`（无重复）且 `expected_relation in {"supports","reports","contradicts"}`。

---

### 2.2 `extraction-support-review-input/0.1`（`validate_support_review_input`）

精确包含 **7 个顶层字段**：
`schema_version`（`"extraction-support-review-input/0.1"`）、`review_id`（合法 ID）、`reviewer_id`（合法 ID）、`reviewed_at`（UTC `Z`）、`run_id`（合法 ID）、`result_sha256`（64 位小写 hex）、`reviews`（列表，长度 `0..10`）。

每条 `reviews[i]` 精确包含 **10 个字段**：
`index`（`1..10`，严格递增无重复）、`event_id`（列表内唯一）、`event_version_id`（列表内唯一）、`raw_item_id`、`content_sha256`（64 位小写 hex）、`locator_start`（`int >= 0`）、`locator_end`（`int`，满足 `0 <= locator_start < locator_end <= 1500` 且 `locator_end - locator_start <= 1000`）、`quote_sha256`（64 位小写 hex）、`verdict`（`"supported" | "partially_supported" | "unsupported" | "contradicted_or_hallucinated"`）、`review_note`（非空字符串，`1..300` 字符，无 ASCII 控制字符 `< 32` 或 `== 127`）。

---

### 2.3 `extraction-support-review-verification/0.1`（`validate_support_review_verification`）

精确包含 **19 个顶层字段**：
`schema_version`（`"extraction-support-review-verification/0.1"`）、`status`（`"verified"`）、`read_only`（`true`）、`network_called`（`false`）、`model_called`（`false`）、`review_id`、`reviewer_id`、`reviewed_at`、`run_id`、`input_manifest_sha256`、`replay_sha256`、`result_sha256`、`support_review_sha256`、`accepted_count`（`0..10`）、`reviewed_count`（`0..accepted_count`）、`unreviewed_count`（`0..accepted_count`）、`content_support_reviewed`（`bool`）、`verdict_counts`（精确 4 键 `{"supported","partially_supported","unsupported","contradicted_or_hallucinated"}` 均为非负 `int`）、`supported_rate_bps`（`0..10000` 或 `null`）。

**强制双向不变量**：
1. `reviewed_count + unreviewed_count == accepted_count`。
2. `sum(verdict_counts.values()) == reviewed_count`。
3. `content_support_reviewed == (accepted_count > 0 and reviewed_count == accepted_count)`。
4. `reviewed_count == 0` <=> `supported_rate_bps is None`；`reviewed_count > 0` => `supported_rate_bps == verdict_counts["supported"] * 10000 // reviewed_count`。

---

### 2.4 `extraction-evaluation-report/0.1`（`validate_extraction_evaluation_report`）

精确包含 **29 个顶层字段**：
1. `schema_version`（`"extraction-evaluation-report/0.1"`）
2. `read_only`（`true`）
3. `network_called`（`false`）
4. `model_called`（`false`）
5. `run_id`
6. `executed_at`（UTC `Z`）
7. `mode`（`"mock" | "live"`）
8. `provider`（`"mock" | "deepseek"`）
9. `model`（`"mock-extraction-v1" | "deepseek-flash"`）
10. `run_status`（`"completed" | "stopped"`）
11. `data_status`（`"empty" | "real" | "synthetic" | "mixed"`）
12. `is_synthetic`（`bool`）
13. `mixed_test_data`（`bool`）
14. `label_set_id`
15. `dataset_version`
16. `split`（`"dev" | "validation"`）
17. `annotator_id`
18. `input_manifest_sha256`（64 位小写 hex）
19. `replay_sha256`（64 位小写 hex）
20. `result_sha256`（64 位小写 hex）
21. `label_set_sha256`（64 位小写 hex）
22. `denominator_total`（`int`, `0..10`）
23. `label_counts`（精确 `{"expected_extract_count", "expected_abstain_count"}`）
24. `outcome_counts`（精确 `{"accepted", "abstained", "quarantined", "model_failed", "not_attempted"}`）
25. `accuracy_counts`（精确 `{"abstain_decision_correct", "category_exact_matches", "markets_exact_matches", "relation_exact_matches", "full_field_exact_matches"}`）
26. `rates_bps`（精确 `{"abstain_decision_accuracy_bps", "category_accuracy_bps", "markets_exact_accuracy_bps", "relation_accuracy_bps", "full_field_accuracy_bps", "quarantine_rate_bps"}`）
27. `support_review`（精确 **12 字段**对象：`provided`、`review_id`、`reviewer_id`、`reviewed_at`、`support_review_sha256`、`accepted_count`、`reviewed_count`、`unreviewed_count`、`content_support_reviewed`、`verdict_counts`、`supported_rate_bps`、`unsupported_or_contradicted_count`）
28. `per_item_diagnostics`（长度等于 `denominator_total` 的列表；每项精确 **19 字段**，仅含元数据、枚举与布尔/空值判定，**绝不含源正文、引文、人工备注原文或路径**）
29. `gate_assessment`（精确 **5 字段**对象：`gate_id`（固定 `"G3-NLP02"`）、`eligible_for_gate_evidence`（`bool`）、`gate_status`（`"not_eligible" | "pending_support_review" | "needs_remediation" | "candidate_ready_for_human_gate_signoff"`）、`blocking_reasons`（排序去重固定列表）、`auto_closes_gate`（固定 `false`））

**`per_item_diagnostics[i]` 精确 19 字段**：
`index`、`event_id`、`event_version_id`、`raw_item_id`、`storage_policy`、`expected_abstain`、`expected_category`、`expected_markets`、`expected_relation`、`actual_status`、`actual_category`、`actual_markets`、`actual_relation`、`actual_reason_code`、`abstain_decision_match`、`category_match`、`markets_match`、`relation_match`、`support_verdict`。

**强制双向跨字段不变量（逐项全闭合）**：
1. `mode`/`provider`/`model` 与 `data_status`/`is_synthetic`/`mixed_test_data`（含 `empty` <=> `denominator_total == 0`、`mixed` => `denominator_total >= 2`）双向一致。
2. `run_status == "stopped"` <=> `outcome_counts["model_failed"] == 1`；`run_status == "completed"` <=> `outcome_counts["model_failed"] == 0` 且 `outcome_counts["not_attempted"] == 0`；`per_item_diagnostics` 中 `actual_status` 满足早停顺序不变量（至多 1 条 `model_failed`，其后全 `not_attempted`，其前无 `not_attempted`）。
3. `per_item_diagnostics` 中 `index` 为 `1..denominator_total`，`event_id` / `event_version_id` 唯一；当 `data_status == "real"` 时禁止任一条目 `storage_policy == "full_text_fixture"`；每条记录内部：
   - `expected_abstain` 双向约束同 `2.1`；
   - `actual_status == "accepted"` <=> `actual_category`、`actual_markets`（1..3 无重复）、`actual_relation` 均合法且 `actual_reason_code is None`；
   - `actual_status != "accepted"` <=> `actual_category is None`、`actual_markets == []`、`actual_relation is None`，且 `actual_reason_code` 严格匹配状态规则（`abstained`: `"model_abstained_missing_evidence"`；`quarantined`: `QUARANTINE_REASON_CODES`；`model_failed`: `^[a-z][a-z0-9_]{0,79}$`；`not_attempted`: `"stopped_after_prior_model_error"`）；
   - `abstain_decision_match == ((expected_abstain and actual_status == "abstained") or (not expected_abstain and actual_status == "accepted"))`；
   - 若 `expected_abstain is True`：`category_match`、`markets_match`、`relation_match` 均为 `None`；
   - 若 `expected_abstain is False` 且 `actual_status == "accepted"`：三项分别等于严格相等比较（`markets` 按集合相等比较）；
   - 若 `expected_abstain is False` 且 `actual_status != "accepted"`：三项均为 `False`（绝不剔除分母）；
   - 若 `actual_status != "accepted"` 或 `not support_review["provided"]`：`support_verdict` 必为 `None`。
4. **全量重算一致**：`label_counts`、`outcome_counts`、`accuracy_counts`、`rates_bps` 与 `support_review` 的全部计数字段、比率字段必须与从 `per_item_diagnostics` 重算的结果逐字段完全一致。其中 `rates_bps` 精确口径如下（分母为 `0` 时严格返回 `null`）：
   - `abstain_decision_accuracy_bps`：`abstain_decision_correct * 10000 // denominator_total`
   - `quarantine_rate_bps`：`outcome_counts["quarantined"] * 10000 // denominator_total`
   - `category_accuracy_bps`：`category_exact_matches * 10000 // expected_extract_count`
   - `markets_exact_accuracy_bps`：`markets_exact_matches * 10000 // expected_extract_count`
   - `relation_accuracy_bps`：`relation_exact_matches * 10000 // expected_extract_count`
   - `full_field_accuracy_bps`：`full_field_exact_matches * 10000 // expected_extract_count`
   （说明：`expected_abstain == False` 条目即便实际结果为 `abstained` / `quarantined` / `model_failed` / `not_attempted`，仍全部留在 `expected_extract_count` 分母中且匹配为 `False`，绝不剔除分母；而 `expected_abstain == True` 条目的三项字段匹配为 `None`，不计入上述 4 项字段准确率分母。）
5. **`support_review` 双向约束**：
   - `provided is False` <=> `review_id`/`reviewer_id`/`reviewed_at`/`support_review_sha256` 均为 `None`，`reviewed_count == 0`，`unreviewed_count == accepted_count`，`content_support_reviewed is False`，`verdict_counts` 全为 `0`，`supported_rate_bps is None`，`unsupported_or_contradicted_count == 0`。
   - `provided is True` <=> 四项元信息全非空且 `reviewed_at >= executed_at`，`reviewed_count + unreviewed_count == accepted_count`，`sum(verdict_counts.values()) == reviewed_count`，`content_support_reviewed == (accepted_count > 0 and reviewed_count == accepted_count)`，`supported_rate_bps == (None if reviewed_count == 0 else verdict_counts["supported"] * 10000 // reviewed_count)`，`unsupported_or_contradicted_count == verdict_counts["unsupported"] + verdict_counts["contradicted_or_hallucinated"]`。
6. **`gate_assessment` 精确派生**：
   - `eligible_for_gate_evidence == (mode == "live" and data_status == "real" and split == "validation" and run_status == "completed" and denominator_total >= 1)`。
   - `blocking_reasons` 严格等于以下 8 项触发条件的排序列表：
     - `mode != "live"` -> `"mock_mode_not_gate_eligible"`
     - `data_status != "real"` -> `"non_real_data_not_gate_eligible"`
     - `split != "validation"` -> `"dev_split_not_independent_validation"`
     - `run_status != "completed"` -> `"run_stopped_incomplete"`
     - `denominator_total == 0` -> `"empty_evaluation_set"`
     - `not support_review["content_support_reviewed"]` -> `"support_review_missing_or_incomplete"`
     - `outcome_counts["quarantined"] > 0` -> `"has_quarantined_items"`
     - `support_review["unsupported_or_contradicted_count"] > 0` -> `"has_unsupported_or_contradicted_proposals"`
   - `gate_status`：若 `not eligible_for_gate_evidence` -> `"not_eligible"`；否则若 `not support_review["content_support_reviewed"]` -> `"pending_support_review"`；否则若 `blocking_reasons` 非空 -> `"needs_remediation"`；否则 -> `"candidate_ready_for_human_gate_signoff"`。

---

## 3. 交叉复核、只读安全与 CLI 约定

### 3.1 文件读取与安全边界
- 所有输入路径（`--replay`、`--result`、`--labels`、`--support-review`）必须拒绝 UNC 路径、符号链接及 Windows NTFS 目录连接点（复用 `_safe_path` / `_linked` 语义）。
- JSON 文件大小上限：`result <= 8 MiB`、`labels <= 1 MiB`、`support-review <= 1 MiB`；均采用严格 JSON 解析（拒绝重复键、拒绝 `NaN`/`Infinity`/`-Infinity`）。
- 复核前先调用 `verify_extraction_run_file(replay_dir, result_path)` 核验提取结果与回放目录的逐条字面绑定与 `result_sha256` 字节绑定。
- 交叉校验：
  - `labels` 的 `input_manifest_sha256`、`replay_sha256`、`len(labels) == selected_count` 以及逐条 `(index, event_id, event_version_id, raw_item_id, content_sha256)` 必须与已核验的 `extraction-run-result/0.1` 逐一完全一致。
  - `support-review` 的 `run_id`、`result_sha256` 必须与提取结果完全一致，`reviewed_at >= executed_at`；每条 `reviews[j]` 必须指向 `actual_status == "accepted"` 的对应条目，且 `(event_id, event_version_id, raw_item_id, content_sha256, locator_start, locator_end)` 与 `sha256(proposal["quote"].encode("utf-8")).hexdigest() == quote_sha256` 逐项完全一致。

### 3.2 CLI 子命令（`getopt` 解析，零 `os.environ` 读取）

1. **`verify-support-review`**：
   ```powershell
   python -m market_intel verify-support-review --replay <dir> --result <file> --support-review <file>
   ```
   - 退出码：`0`（stdout 输出 `extraction-support-review-verification/0.1` JSON）；`1`（空 stdout，stderr 输出 `{"status":"failed","error_type":"ValueError","reason":"extraction_support_review_invalid"}`）。

2. **`evaluate-extraction-run`**：
   ```powershell
   python -m market_intel evaluate-extraction-run --replay <dir> --result <file> --labels <file> [--support-review <file>] [--format json|markdown]
   ```
   - 退出码：`0`（stdout 输出 `extraction-evaluation-report/0.1` JSON 或经严格消毒的中文 Markdown）；`1`（空 stdout，stderr 输出 `{"status":"failed","error_type":"ValueError","reason":"extraction_evaluation_invalid"}`）。
   - `render_extraction_evaluation_markdown(report)` 首步必须调用 `validate_extraction_evaluation_report(report)`，纯内存零 I/O，对所有标识符/枚举字段安全渲染，绝不输出任何宿主机路径、源正文或人工备注原文。
