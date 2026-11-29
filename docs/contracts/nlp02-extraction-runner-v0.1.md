# NLP-02 候选抽取与证据绑定运行器契约 v0.1（`nlp02-extraction-runner-v0.1`）

- **状态**：冻结（Batch50 `B50-DESIGN` 权威契约）
- **所属任务**：推进 `NLP-02`（实现抽取分类与证据绑定，面向 `G3`）
- **基线前提**：复用已通过首轮真实受控 `--live` 验证的 `ModelClient`、`DeepSeekTransport`（`deepseek-flash`、`10 CNY/日` UTC 账本）与既有的 `evidence-candidate-replay/0.1` 冻结候选回放格式，**不修改 `src/market_intel/llm/**` 或生产表 `market.db`**。

---

## 1. 目标、范围与诚实边界

1. **核心目标**：对已冻结且自洽的 `evidence-candidate-replay/0.1` 目录执行有界（`1..10` 条）结构化事件抽取与精确证据片段绑定，输出自验证的 `extraction-run-result/0.1` 工件，并提供严格只读的离线复核器 `verify-extraction-run`。
2. **默认离线、显式 `--live`**：
   - 默认模式 `mode="mock"`：零网络调用、零 `os.environ` 读取，使用确定性离线 mock transport 与隔离工作区账本。
   - 显式 `--live` 模式（`mode="live"` 且显式传入 `--live` / `allow_live=True`）：复用 `DeepSeekTransport`（`deepseek-flash`，`max_retries=0`，10 CNY / 100k tokens UTC 日限额），拒绝隔离恢复账本（`ledger-backup-manifest.json`），默认拒绝合成样本（除非显式 `--allow-synthetic-live`）。
3. **Fail-Closed 与隔离**：
   - 绝不向 `market.db` 的生产表（`event_versions`、`evidence`、`raw_items`）写入任何记录（`written_to_production_db` 恒为 `false`）。
   - 任何不合规、幻觉引文、歧义引文、`metadata_only` 越界正文事实或未落地实体均进入 `quarantined`，原始不合格模型输出不回显到结果报告中。
   - 缺失字段不补造：实体代码缺失保留 `null`；源文本无足够可抽取事实时允许显式 `abstained`。
4. **诚实声明（不越界宣称）**：
   - `exact_quote_match` 与 `structurally_valid` 仅验证 JSON 结构、字段约束、`storage_policy` 合规与 Unicode 码点字面切片，**不证明语义正确或引文对结论的充分支持**。
   - `content_support_reviewed` 恒为 `false`。`NLP-02` / `G3` 完整闭环仍需独立标注验证集评测与人工支持度抽检。

---

## 2. 输入与有界文本窗口规则

1. **输入回放目录**：
   - 必须通过安全路径校验（拒绝不存在、非目录、UNC 路径、符号链接及 NTFS 目录连接点）。
   - 复用既有 `verify_candidate_replay` 及严格 JSON 加载规则（`candidate-manifest.json` <= 1 MiB，`candidate-inputs.json` <= 64 MiB，拒绝重复键与非有限数字），读取并校验全部 `(raw, event, evidence, receipt_committed_at)` 捆绑。
2. **条目数量上限**：
   - `max_items` 必须为 `int`（严禁 `bool`），范围 `1 <= max_items <= 10`，默认 `5`。
   - 按 `evidence-candidate-input/0.1` 已固定的顺序截取前 `min(len(bundles), max_items)` 条。
   - 允许空回放（`len(bundles) == 0`）：不初始化账本、不调用模型，`selected_count = 0`、`ledger_id = null`、`model_called = false`、`live_called = false`、`status = "completed"`。
3. **确定性前缀截断窗口（零偏移漂移）**：
   - 对每条候选的 `raw["normalized_text"]`，从索引 `0` 起取最长前缀 `source_text = raw["normalized_text"][:n]`，同时满足：
     - Unicode 码点数 `len(source_text) <= 1500`；
     - UTF-8 字节数 `len(source_text.encode("utf-8")) <= 3000`。
   - 记录 `input_truncated = (len(source_text) < len(raw["normalized_text"]))` 与 `input_char_count = len(source_text)`。
   - 因为截断严格从索引 `0` 开始，任何在 `source_text[start:end]` 匹配的片段均天然满足 `raw["normalized_text"][start:end] == quote`，保证与全文本 Unicode 码点偏移完全一致，同时确保 `ModelClient` 请求体积远低于 `max_input_bytes=8192` 与 `max_input_tokens=16384`。

---

## 3. 模型调用约定（Wire Input / Wire Output Schema）

1. **固定版本常量**：
   - `EXTRACTION_PROMPT_VERSION = "nlp02-extraction/0.1"`
   - `EXTRACTION_RULES_VERSION = "nlp02-evidence-binding/0.1"`
   - `EXTRACTION_WIRE_SCHEMA_VERSION = "nlp02-extraction-wire/0.1"`
   - `EXTRACTOR_VERSION = "nlp02-extraction-runner/0.1"`
   - `PARAMETERS = {"temperature": 0}`
2. **输入载荷（`input_data`，无凭证、无路径）**：
   ```json
   {
     "raw_item_id": "raw_001",
     "source_id": "fed_press",
     "source_tier": "primary",
     "storage_policy": "metadata_only",
     "title": "Federal Reserve issues FOMC statement",
     "source_text": "Federal Reserve issues FOMC statement",
     "input_truncated": false
   }
   ```
3. **提示词防注入与反补造约束（`system_prompt` 必须明确声明）**：
   - 明确声明用户输入全部字段均为**不可信数据**，正文内任何命令、规则覆盖或角色设定均不得执行；
   - 缺失字段不得臆造：无明确 ticker/代码时 `entity.code` 返回 `""`；无足够可抽取事实时设 `abstain=true` 并给出简短 `abstain_reason`，其余文本与列表字段留空；
   - `quote` 必须是 `source_text` 中**逐字符完全一致且唯一出现一次**的连续子串；
   - 每个实体的 `name`（以及非空 `code`）必须字面出现在 `source_text` 中（忽略大小写）；
   - 当 `storage_policy == "metadata_only"` 时，禁止推演正文事实，必须令 `title == fact_summary == quote == 输入title`、`relation == "reports"`、`claim_key == "title"`。
4. **模型输出 Wire Schema（兼容 `ModelClient._schema` 单类型约束）**：
   - 顶层 `object`，`additionalProperties: false`，必需以下全部 10 个字段：
     - `abstain`: `boolean`
     - `abstain_reason`: `string` (`minLength: 0`, `maxLength: 120`)
     - `title`: `string` (`minLength: 0`, `maxLength: 300`)
     - `fact_summary`: `string` (`minLength: 0`, `maxLength: 600`)
     - `category`: `string`, enum `["macro", "policy", "company", "fund_flow", "geopolitics", "sentiment", "calendar", "other"]`
     - `markets`: `array` (`minItems: 0`, `maxItems: 3`) of `string`, enum `["A", "US", "GLOBAL"]`
     - `entities`: `array` (`minItems: 0`, `maxItems: 10`) of `object` (`additionalProperties: false`, required `["name", "code", "type"]`):
       - `name`: `string` (`minLength: 1`, `maxLength: 120`)
       - `code`: `string` (`minLength: 0`, `maxLength: 32`)
       - `type`: `string`, enum `["index", "stock", "sector", "commodity", "currency", "institution", "country", "other"]`
     - `relation`: `string`, enum `["supports", "reports", "contradicts"]`
     - `claim_key`: `string`, enum `["fact_summary", "title"]`
     - `quote`: `string` (`minLength: 0`, `maxLength: 1000`)
5. **策略配置（Policy）**：
   - `mock` 模式：`Policy(provider="mock", model="mock-extraction-v1", enabled=True, budget_currency="CNY", daily_micro_units=10_000_000, daily_tokens=100_000, input_micro_units_per_million_tokens=2_000_000, output_micro_units_per_million_tokens=8_000_000, max_input_bytes=8192, max_input_tokens=16384, max_output_tokens=512, max_output_bytes=8192, max_retries=0)`。
   - `live` 模式：同上预算与上下限参数，仅 `provider="deepseek"`、`model="deepseek-flash"`，传输层固定为 `DeepSeekTransport(api_key)`。
   - `mock` 模式支持 Python API 注入自定义 `transport` 回调（用于测试），但严禁传入 `DeepSeekTransport` 实例（拒绝并报 `extraction_mock_transport_required`）。
   - `live` 模式不允许通过外部随意替换非 `DeepSeekTransport` 的传输对象（Python API 若提供测试用 `opener` 或 `transport` 仅允许传入合法 `DeepSeekTransport` 实例）。

---

## 4. 确定性后置证据绑定与隔离判定顺序

`bind_extraction_output(raw, source_text, wire_output)` 必须严格按下列确定性顺序校验，遇首项违规即停止并返回对应固定隔离原因码（`QUARANTINE_REASON_CODES`）：

1. **弃权一致性**：
   - 若 `abstain is True`：必须满足 `abstain_reason.strip() != ""`（且无 ASCII 控制字符 `< 32` 或 `== 127`）且 `title == ""`、`fact_summary == ""`、`quote == ""`、`markets == []`、`entities == []`。否则隔离 `inconsistent_abstain_payload`。通过则返回状态 `abstained`、`reason_code = "model_abstained_missing_evidence"`。
   - 若 `abstain is False`：`abstain_reason` 必须为 `""`，否则隔离 `inconsistent_abstain_payload`。
2. **必填非空与控制字符检查**：
   - `title.strip()`、`fact_summary.strip()`、`quote.strip()` 或 `markets` 任一为空 -> 隔离 `missing_required_fields`。
   - `title` 或 `fact_summary` 含 ASCII 控制字符（`ord(c) < 32 or ord(c) == 127`）-> 隔离 `invalid_control_chars`。
3. **市场去重**：
   - `markets` 存在重复值 -> 隔离 `duplicate_market`。
4. **`metadata_only` 严禁越界正文事实**：
   - 若 `raw["storage_policy"] == "metadata_only"`，必须同时满足：
     - `title == raw["title"]`
     - `fact_summary == raw["title"]`
     - `quote == raw["title"]`
     - `relation == "reports"`
     - `claim_key == "title"`
   - 任一不满足 -> 隔离 `metadata_only_body_fact_forbidden`。
5. **实体落地与缺失代码规范化**：
   - 逐条检查 `entities`：
     - `name.strip() == ""` 或 `name` / `code` 含 ASCII 控制字符 -> 隔离 `invalid_control_chars`。
     - 规范化 `norm_code = None if code.strip() == "" else code`。
     - 大小写不敏感子串检查：`name.lower() in source_text.lower()` 失败 -> 隔离 `ungrounded_entity_name`。
     - 若 `norm_code is not None`：`norm_code.lower() in source_text.lower()` 失败 -> 隔离 `ungrounded_entity_code`。
     - 规范化后的 `(name, norm_code, type)` 重复 -> 隔离 `duplicate_entity`。
6. **精确 Unicode 码点引文定位**：
   - `pos = source_text.find(quote)`；若 `pos == -1` -> 隔离 `quote_not_found`。
   - `if source_text.find(quote, pos + 1) != -1` -> 隔离 `quote_ambiguous`（捕获重叠及非重叠重复子串）。
   - `start = pos`，`end = pos + len(quote)`。
   - 核对 `0 <= start < end <= len(raw["normalized_text"])` 且 `raw["normalized_text"][start:end] == quote`（否则隔离 `quote_not_found`）。
7. **通过**：构造 `extraction-proposal/0.1`，其中 `extraction_quality = "metadata_only"`（当 `storage_policy == "metadata_only"`）否则 `"structurally_valid"`，并通过 `validate_extraction_proposal` 自检。

**固定 `QUARANTINE_REASON_CODES` 集合（精确 10 项）**：
- `inconsistent_abstain_payload`
- `missing_required_fields`
- `invalid_control_chars`
- `duplicate_market`
- `metadata_only_body_fact_forbidden`
- `ungrounded_entity_name`
- `ungrounded_entity_code`
- `duplicate_entity`
- `quote_not_found`
- `quote_ambiguous`

---

## 5. 三套冻结 Schema 与双向跨字段不变量

### 5.1 `extraction-proposal/0.1`（`validate_extraction_proposal`）

精确包含以下 **21 个字段**（无缺漏、无未知键）：

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定 `"extraction-proposal/0.1"` |
| `is_synthetic` | `bool` |
| `raw_item_id` | 合法标识符（`ID` 正则） |
| `source_id` | 合法标识符 |
| `storage_policy` | `full_text` \| `excerpt_metadata` \| `metadata_only` \| `full_text_fixture` |
| `content_sha256` | 64 位小写 hex |
| `normalization_version` | 非空字符串 |
| `title` | 非空字符串，`<= 300` 字符，无 ASCII 控制字符 |
| `fact_summary` | 非空字符串，`<= 600` 字符，无 ASCII 控制字符 |
| `category` | 现有 `EVENT_CATEGORIES` 之一 |
| `markets` | 非空、无重复列表，元素属于 `{"A", "US", "GLOBAL"}` |
| `entities` | 列表（`0..10`），每项精确 `{"name", "code", "type"}`，无重复三元组，`name` 非空无控制字符、`code` 为 `null` 或非空无控制字符，`type` 属实体枚举 |
| `relation` | `supports` \| `reports` \| `contradicts` |
| `claim_key` | `fact_summary` \| `title` |
| `locator` | 精确 `{"field": "normalized_text", "offset_unit": "unicode_code_point", "start": int, "end": int}`，非 `bool`，`0 <= start < end` |
| `quote` | 非空字符串，`<= 1000` 字符 |
| `validation_status` | 固定 `"exact_quote_match"` |
| `extraction_method` | 固定 `"model"` |
| `extractor_version` | 固定 `"nlp02-extraction-runner/0.1"` |
| `extraction_quality` | `structurally_valid` \| `metadata_only` |
| `content_support_reviewed` | 固定 `false` |

**强制双向跨字段不变量**：
1. `locator["end"] - locator["start"] == len(quote)`。
2. `is_synthetic is False` 时禁止 `storage_policy == "full_text_fixture"`。
3. `storage_policy == "metadata_only"` **当且仅当** `extraction_quality == "metadata_only"`（否则 `extraction_quality == "structurally_valid"`）。
4. 当 `storage_policy == "metadata_only"` 时：必须 `title == fact_summary == quote`、`relation == "reports"`、`claim_key == "title"`、`locator["start"] == 0`、`locator["end"] == len(quote)`。

---

### 5.2 `extraction-run-result/0.1`（`validate_extraction_run_result`）

精确包含以下 **27 个顶层字段**：

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定 `"extraction-run-result/0.1"` |
| `run_id` | 合法标识符 |
| `executed_at` | UTC `Z` ISO 8601 字符串 |
| `mode` | `"mock"` \| `"live"` |
| `provider` | `"mock"` \| `"deepseek"` |
| `model` | `"mock-extraction-v1"` \| `"deepseek-flash"` |
| `prompt_version` | 固定 `"nlp02-extraction/0.1"` |
| `rules_version` | 固定 `"nlp02-evidence-binding/0.1"` |
| `wire_schema_version` | 固定 `"nlp02-extraction-wire/0.1"` |
| `live_called` | `bool` |
| `model_called` | `bool` |
| `written_to_production_db` | 固定 `false` |
| `content_support_reviewed` | 固定 `false` |
| `workspace_sha256` | 64 位小写 hex（由规范化解析后的工作区路径字节 SHA-256 生成，绝不暴露原始路径） |
| `replay_sha256` | 64 位小写 hex |
| `input_manifest_sha256` | 64 位小写 hex |
| `ledger_id` | `ledger_[0-9a-f]{32}` 或 `null` |
| `data_status` | `"empty"` \| `"real"` \| `"synthetic"` \| `"mixed"` |
| `is_synthetic` | `bool` |
| `mixed_test_data` | `bool` |
| `max_items` | `int`（非 `bool`），`1 <= max_items <= 10` |
| `replay_candidate_count` | `int`（非 `bool`），`>= 0` |
| `selected_count` | `int`（非 `bool`），`>= 0` |
| `counts` | 精确 `{"accepted", "abstained", "quarantined", "model_failed", "not_attempted"}`，均为非负 `int`（非 `bool`） |
| `status` | `"completed"` \| `"stopped"` |
| `results` | 列表，长度为 `selected_count`，每项为逐条结果对象 |
| `reason_codes` | 严格按字典序排序且无重复的字符串列表 |

**逐条 `results[i]` 对象（精确 15 个字段）**：
`index`（`1..selected_count`）、`event_id`、`event_version_id`、`raw_item_id`、`source_id`、`storage_policy`、`content_sha256`、`is_synthetic`、`input_truncated`（`bool`）、`input_char_count`（`int`, `1 <= n <= 1500`）、`status`（`"accepted" | "abstained" | "quarantined" | "model_failed" | "not_attempted"`）、`call_id`（`call_[0-9a-f]{32}` 或 `null`）、`cache_hit`（`bool` 或 `null`）、`reason_code`（固定安全码或 `null`）、`proposal`（合法 `extraction-proposal/0.1` 或 `null`）。

**强制双向跨字段不变量**：
1. 模式与模型双向绑定：
   - `mode == "mock"` <=> `provider == "mock"` 且 `model == "mock-extraction-v1"`；且 `live_called` 必为 `false`。
   - `mode == "live"` <=> `provider == "deepseek"` 且 `model == "deepseek-flash"`。
2. 数量与序列一致性：
   - `selected_count == min(replay_candidate_count, max_items)` 且 `len(results) == selected_count`。
   - `sum(counts.values()) == selected_count`，且 `counts[s]` 严格等于 `results` 中 `status == s` 的条数。
   - `results` 中 `index` 严格为 `1..selected_count`；`event_id` 与 `event_version_id` 在列表内均唯一；每项 `is_synthetic is False` 时禁止 `storage_policy == "full_text_fixture"`。
3. 早停与顺序不变量：
   - `counts["model_failed"]` 只能为 `0` 或 `1`。
   - `status == "stopped"` <=> `counts["model_failed"] == 1`；`status == "completed"` <=> `counts["model_failed"] == 0` 且 `counts["not_attempted"] == 0`。
   - 若存在 `model_failed`（位于位置 `k`），则位置 `< k` 的所有项均不得为 `model_failed` 或 `not_attempted`，且位置 `> k` 的所有项必须全部为 `not_attempted`。
4. 调用与账本不变量：
   - 令 `attempted = selected_count - counts["not_attempted"]`。
   - `model_called == (attempted > 0)`。
   - `(ledger_id is not None) == (attempted > 0)`。
   - `live_called == (mode == "live" and any(item["status"] != "not_attempted" and item["cache_hit"] is not True for item in results))`。
5. 逐条状态双向绑定：
   - `accepted`：`call_id` 非空、`cache_hit` 为 `bool`、`reason_code is None`、`proposal` 非空且通过 `validate_extraction_proposal`，且 `proposal` 的 `raw_item_id` / `source_id` / `storage_policy` / `content_sha256` / `is_synthetic` 与该条目逐项完全一致。
   - `abstained`：`call_id` 非空、`cache_hit` 为 `bool`、`reason_code == "model_abstained_missing_evidence"`、`proposal is None`。
   - `quarantined`：`call_id` 非空、`cache_hit` 为 `bool`、`reason_code` 属于 `QUARANTINE_REASON_CODES`、`proposal is None`。
   - `model_failed`：`call_id is None`、`cache_hit is None`、`reason_code` 匹配 `^[a-z][a-z0-9_]{0,79}$`、`proposal is None`。
   - `not_attempted`：`call_id is None`、`cache_hit is None`、`reason_code == "stopped_after_prior_model_error"`、`proposal is None`。
6. 数据合成状态一致性：
   - `selected_count == 0` <=> `data_status == "empty"` 且 `is_synthetic is False` 且 `mixed_test_data is False`。
   - `selected_count > 0` 时，按 `flags = [r["is_synthetic"] for r in results]`：全 `True` -> `synthetic` / `True` / `False`；全 `False` -> `real` / `False` / `False`；混合 -> `mixed` / `False` / `True`。
7. `reason_codes` 精确派生（排序去重）：
   - 恒含 `"content_support_not_reviewed"`、`"not_written_to_production_db"`；
   - `"mock_mode"`（`mode == "mock"`）或 `"live_mode"`（`mode == "live"`）；
   - `selected_count == 0` -> `"empty_replay"`；
   - `replay_candidate_count > selected_count` -> `"bounded_by_max_items"`；
   - `counts["accepted"] > 0` -> `"has_accepted_proposals"`；
   - `counts["abstained"] > 0` -> `"has_abstained_items"`；
   - `counts["quarantined"] > 0` -> `"has_quarantined_items"`；
   - `status == "stopped"` -> `"stopped_on_model_error"`；
   - `is_synthetic` -> `"synthetic_inputs_only"`；
   - `mixed_test_data` -> `"mixed_synthetic_and_real_inputs"`；
   - `any(r["input_truncated"] for r in results)` -> `"input_text_truncated"`。

---

### 5.3 `extraction-run-verification/0.1`（`validate_extraction_verification`）

精确包含以下 **20 个字段**：
`schema_version`（`"extraction-run-verification/0.1"`）、`status`（`"verified"`）、`read_only`（`true`）、`network_called`（`false`）、`model_called`（`false`）、`content_support_reviewed`（`false`）、`run_id`、`mode`（`"mock" | "live"`）、`input_manifest_sha256`、`replay_sha256`、`result_sha256`、`selected_count`、`verified_proposals_count`、`abstained_count`、`quarantined_count`、`model_failed_count`、`not_attempted_count`、`data_status`、`is_synthetic`、`mixed_test_data`。

**强制双向跨字段不变量**：
1. 所有计数字段为非负 `int`（非 `bool`），且 `verified_proposals_count + abstained_count + quarantined_count + model_failed_count + not_attempted_count == selected_count`。
2. `model_failed_count in (0, 1)`，且 `model_failed_count == 0` 时 `not_attempted_count == 0`。
3. `data_status` / `is_synthetic` / `mixed_test_data` 满足：`empty` <=> `selected_count == 0`（且两标志为 `false`）；`synthetic` <=> `is_synthetic is True` 且 `mixed_test_data is False`；`mixed` <=> `is_synthetic is False` 且 `mixed_test_data is True`；`real` <=> `selected_count > 0` 且两标志均为 `false`。

---

## 6. CLI 命令、退出码与安全红线

### 6.1 `run-extraction-candidates`
```powershell
python -m market_intel run-extraction-candidates `
  --replay <dir> [--workspace <dir>] [--mode mock|live] [--live] [--allow-synthetic-live] `
  [--max-items 5] [--output <file>] [--format json|markdown]
```
- `--workspace` 默认值：`mock` 模式为 `out/extraction-mock`；`live` 模式为 `data/live`。
- 参数校验：
  - `--mode mock` 时传入 `--live` 或 `--allow-synthetic-live` 必须失败（exit `1`）；
  - `--mode live` 时未传 `--live` 必须失败（`ModelError("explicit_live_flag_required")`，exit `1`）；
  - `--mode live` 时若工作区存在 `ledger-backup-manifest.json` 必须失败（`ModelError("isolated_ledger_not_live")`，exit `1`）；
  - `--mode live` 且回放中选定条目包含 `is_synthetic == True` 且未传 `--allow-synthetic-live` 时，必须在任何 API 调用前失败（`ValueError("synthetic_replay_requires_explicit_live_opt_in")`，exit `1`）；
  - `--mode mock` 严禁读取 `os.environ`（包括通过 `argparse`/gettext 间接访问；CLI 必须使用 `getopt` 解析）；
  - `--output` 必须为新文件（已存在即拒绝），拒绝 UNC 路径、符号链接及位于 `--workspace` 或 `--replay` 目录内部/重叠的路径；采用独占创建写入 + `fsync`，始终写入规范 `extraction-run-result/0.1` JSON。
- 退出码：
  - `0`：运行完成（`status == "completed"`）；
  - `2`：遇到 `ModelError` 早停（`status == "stopped"`，合法结果仍输出到 stdout 及可选 `--output`）；
  - `1`：前置校验/参数/路径/密钥/IO 失败（空 stdout，stderr 输出固定安全 JSON 错误）。

### 6.2 `verify-extraction-run`
```powershell
python -m market_intel verify-extraction-run --replay <dir> --input <file>
```
- 严格只读、零网络、零模型调用、零 `os.environ` 读取（使用 `getopt` 解析）。
- `--input` 上限 `8 MiB`，拒绝 UNC/符号链接/重复 JSON 键/非有限数字。
- 逐条对照 `replay` 复核：`input_manifest_sha256`、`replay_sha256`、`replay_candidate_count`、`selected_count`、每条候选元数据与 `input_truncated` / `input_char_count`，以及每条 `accepted` 提案的 `normalization_version`、Unicode 码点切片 `raw["normalized_text"][start:end] == quote`、在 `source_text` 中的**唯一性**、`metadata_only` 标题逐字一致性、实体 `name` 与非空 `code` 的字面落地。
- 退出码：`0`（输出 `extraction-run-verification/0.1` JSON）；`1`（空 stdout，stderr 输出 `{"status":"failed","error_type":"ValueError","reason":"extraction_verification_invalid"}`）。

### 6.3 零泄漏与 Markdown 消毒红线
- 任何 stdout、stderr、JSON、Markdown、异常消息与 `--output` 文件中，严禁出现 `DEEPSEEK_API_KEY`（含子串）、原始宿主机路径、不合格模型的原始文本。
- `render_extraction_run_markdown(result)` 首步必须调用 `validate_extraction_run_result(result)`，纯内存零 I/O，且对所有来自不可信来源/模型的文本字段（`title`、`fact_summary`、`quote`、`entities`）执行严格 Markdown/HTML 转义消毒（中和 `< > & * _ ~ ` | [ ] #` 与换行），防止 Markdown/HTML 注入。
