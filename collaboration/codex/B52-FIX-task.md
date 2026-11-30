# Codex 修复任务单：Batch52 Round-1 QA 缺陷修复（`B52-FIX`）

- **主控**：Antigravity (`antigravity_lead`)
- **修复方**：Codex (`codex_dev`)
- **独立 QA 复验方**：`QA-B52`（独立 QA 子 Agent，待 Codex 修复提交 `review` 后执行 Round-2 复验）
- **参考审查报告**：`docs/verification/batch-52-review.md`、`tests/test_batch52_rpt01_qa.py`

---

## 1. 需修复项（严格最小变更）

### 必改阻塞项：`DEFECT-B52-01`（High-Medium / 契约不符导致多行引文崩溃）
- **定位**：`src/market_intel/contracts/report_selection.py:151-154` 与 `src/market_intel/contracts/report_selection.py:267-268`
- **问题**：`validate_report_selection_draft` 对 `fact["quote"]` 调用了禁止 ASCII 控制字符的 `_text(..., 1000)`，导致包含合法多行 `\n` 引文的 `store` 全文 bundle 与 Batch50 已验收的多行 `extraction_overlay` 提案均崩溃（`ContractError: fact.quote: invalid_text`，CLI exit `1`），且 `validate_report_draft_for_publication` 误判为 `draft_schema_invalid`。
- **契约依据**：冻结契约 `docs/contracts/rpt01-selection-validation-v0.1.md` 第 2.1 节明确仅对 `title`、`fact_summary`、`interpretations[i].statement`、`interpretations[i].uncertainty_note`、`watch_items[i].summary` 要求 `无控制字符`，对 `quote` 仅要求 `非空 <=1000`（与 `validate_bundle` 及 Batch50 `validate_extraction_proposal` 的 `no_controls=False` 口径一致）。
- **修复要求**：
  - 在 `src/market_intel/contracts/report_selection.py` 为 `_text(value, field, maximum, *, no_controls=True)` 增加 `no_controls` 参数；
  - 仅对 `fact["quote"]` 传入 `no_controls=False`（保留非空、合法 UTF-8/无孤立代理码点与 `len <= 1000` 检查），其余文本字段（`title`、`fact_summary`、`interpretations`、`watch_items`、`normalization_version`）保持 `no_controls=True`；
  - 检查 `tests/report/test_selection.py` / `tests/report/test_validation.py` 与 `docs/development-status-plan-20261130-batch52.md` 中若存在“含控制字符引文被拒绝”的旧断言或描述，同步修正并补充合法多行 `\n` 引文通过测试（同时验证 `render_report_selection_markdown` 对多行引文消毒安全）。

---

## 2. 严格允许写入路径

1. `src/market_intel/contracts/report_selection.py`
2. `tests/report/test_selection.py`（如含旧断言则同步更新并补充多行引文用例）
3. `tests/report/test_validation.py`（可选补充多行引文门禁通过用例）
4. `docs/development-status-plan-20261130-batch52.md`（补充 Round-1 修复与自测记录）
5. `collaboration/task-board.json`（修复自测全绿后将 `B52-RPT01-SELECTION-VALIDATION` 改回 `review`；**勿修改 `QA-B52` 状态、勿提前标 `done`、勿改动 `RPT-01` 或 `NLP-02` 状态**）
6. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 刷新）

## 3. 严禁修改路径

- `tests/test_batch52_rpt01_qa.py`、`docs/verification/batch-52-review.md`（独立 QA 独占，禁止修改）
- `docs/contracts/rpt01-selection-validation-v0.1.md`
- `src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/cli.py` 及一切非本单列出的文件

---

## 4. 自测验证与交接要求（零真实外网调用）

请剥离 `DEEPSEEK_API_KEY` 后运行以下两条命令并回传真实结果：

1. 定向回归（必须包含独立 QA 用例 `test_batch52_rpt01_qa`）：
   ```powershell
   & $py -X utf8 -m unittest test_batch52_rpt01_qa tests.report.test_selection tests.report.test_validation tests.evaluation.test_extraction_evaluation test_batch51_extraction_evaluation_qa test_session_brief test_batch40_session_brief_qa -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认 0 失败、0 错误后将 `B52-RPT01-SELECTION-VALIDATION` 恢复为 `review`（勿推送 Batch52），回传真实结果供 Antigravity 触发 `QA-B52` Round-2 独立复验。
