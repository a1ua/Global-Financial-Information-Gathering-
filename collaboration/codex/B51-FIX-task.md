# Codex 修复任务单：Batch51 Round-1 QA 缺陷修复（`B51-FIX`）

- **主控**：Antigravity (`antigravity_lead`，已同步在冻结契约 `docs/contracts/nlp02-eval-support-review-v0.1.md` 第 2.4 节第 4 条明示 6 项 `rates_bps` 精确分母公式)
- **修复方**：Codex (`codex_dev`)
- **独立 QA 复验方**：`QA-B51`（独立 QA 子 Agent，待 Codex 修复提交 `review` 后执行 Round-2 复验）
- **参考审查报告**：`docs/verification/batch-51-review.md`、`tests/test_batch51_extraction_evaluation_qa.py`

---

## 1. 需修复项（严格最小变更）

### 必改阻塞项：Defect #1（High / 字段准确率分母口径与零分母 `null` 违规）
- **定位**：`src/market_intel/contracts/extraction_evaluation.py:85-92`（`derive_evaluation_fields`）
- **问题**：`category_accuracy_bps`、`markets_exact_accuracy_bps`、`relation_accuracy_bps`、`full_field_accuracy_bps` 使用了 `total`（`denominator_total`）作为分母，而非 `extractable = total - abstentions`（`expected_extract_count`）。导致全量 `expected_abstain=True` 样本（`expected_extract_count == 0`）把未定义比率输出为 `0` 而非 `null`，并压低混合抽取+弃权数据集的字段准确率。
- **修复要求**：
  - 在 `derive_evaluation_fields` 中令 `extractable = total - abstentions`；
  - `abstain_decision_accuracy_bps` 与 `quarantine_rate_bps` 继续以 `total` 为分母；
  - `category_accuracy_bps`、`markets_exact_accuracy_bps`、`relation_accuracy_bps`、`full_field_accuracy_bps` 改以 `extractable` 为分母（`extractable == 0` 时返回 `None`，所有 `expected_abstain=False` 条目无论实际是否 `accepted` 均保留在 `extractable` 分母内）；
  - 同步更新 `tests/evaluation/test_extraction_evaluation.py` 中对应预期值（约 L189-193、L213），并补充 `expected_extract_count == 0` 时四项字段率为 `None` 的断言。

### 必改加固项：Defect #2（Low-Medium / 未知参数触发 `getopt` -> `gettext` 读环境变量）
- **定位**：`src/market_intel/cli.py:372-407`（`_extraction_evaluation_command`）
- **问题**：遇到未知参数（如 `--unknown`）时，标准库 `getopt.getopt` 在构造 `GetoptError` 消息时会调用 `gettext.gettext(...)`，间接访问 `os.environ.get('LANGUAGE'/'LC_ALL'/'LC_MESSAGES'/'LANG')`。
- **修复要求**：
  - 在 `_extraction_evaluation_command` 中用简洁的纯 Python 参数解析循环替代 `getopt.getopt`（支持 `-h`/`--help`、`--flag VALUE`、`--flag=VALUE`，拒绝任何未知 flag、缺值、多余位置参数），确保全路径（含非法参数与错误路径）对 `os.environ` 的访问次数严格为 `0`。

---

## 2. 严格允许写入路径

1. `src/market_intel/contracts/extraction_evaluation.py`
2. `src/market_intel/cli.py`（仅修改 `_extraction_evaluation_command`）
3. `tests/evaluation/test_extraction_evaluation.py`
4. `docs/development-status-plan-20261129-batch51.md`（补充 Round-1 修复与自测记录）
5. `collaboration/task-board.json`（修复自测全绿后将 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 改回 `review`；**勿修改 `QA-B51` 状态、勿提前标 `done`、勿改动 `NLP-02` 状态**）
6. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 刷新）

## 3. 严禁修改路径

- `tests/test_batch51_extraction_evaluation_qa.py`、`docs/verification/batch-51-review.md`（独立 QA 独占，禁止修改）
- `docs/contracts/nlp02-eval-support-review-v0.1.md`
- `src/market_intel/llm/**`、Batch50 模块（`contracts/extraction_runner.py`、`pipeline/process/evidence.py`、`pipeline/process/extract.py`）及一切非本单列出的文件

---

## 4. 自测验证与交接要求（零真实外网调用）

请剥离 `DEEPSEEK_API_KEY` 后运行以下两条命令并回传真实结果：

1. 定向回归（必须包含独立 QA 用例 `test_batch51_extraction_evaluation_qa`）：
   ```powershell
   & $py -X utf8 -m unittest test_batch51_extraction_evaluation_qa tests.evaluation.test_extraction_evaluation test_extraction_runner test_batch50_extraction_runner_qa test_batch34_synthetic_extraction -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认 0 失败、0 错误后将 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 恢复为 `review`（勿推送 Batch51），回传实际结果供 Antigravity 触发 `QA-B51` Round-2 独立复验。
