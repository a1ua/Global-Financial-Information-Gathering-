# Codex 修复任务单：Batch54 Round-1 QA 缺陷修复（`B54-FIX`）

- **主控**：Antigravity (`antigravity_lead`)
- **修复方**：Codex (`codex_dev`)
- **独立 QA 复验方**：`QA-B54`（独立 QA 子 Agent，待 Codex 修复提交 `review` 后执行 Round-2 复验）
- **参考审查报告**：`docs/verification/batch-54-review.md`、`tests/test_batch54_rev01_qa.py`

---

## 1. 需修复项（严格最小变更）

### 必改阻塞项：`DEFECT-B54-01`（Medium-High / 阻塞 — 显式 `committed_at` 未在 Tx1 前置校验导致未封存脏行、静默放行与更正链永久锁死）
- **定位**：`src/market_intel/review/predictions.py:258-327`（`_seal_time` 与 `commit_frozen_prediction`）
- **问题（`test_08a`、`test_08b`、`test_08c` 实测复现）**：
  1. 显式传入非法格式 `committed_at`（如 `"GARBAGE"`、`"+08:00"`、`12345`、字符串子类）或回退的 `committed_at < created_at` 时，未在创建目录与 `Tx1` 写入前拦截，导致新建库写入未封存脏行（`all_sealed=False`），且把语法/类型错误误报为 `prediction_clock_regressed` 而非 `prediction_clock_invalid`；
  2. 对已封存 `prediction_id` 重试提交并传入非法 `--committed-at GARBAGE` 时，`Tx1` 提前返回 `current`，导致 Python API 与 CLI 静默返回成功（exit `0`）；
  3. 提交指向已封存前驱的更正时，若显式 `committed_at` 格式非法或早于前驱 `committed_at`，`Tx1` 已将该更正写入 `frozen_predictions(predecessor_id=...)`，随后 `Tx2` 失败，永久占用 `UNIQUE(predecessor_id)` 并锁死该前驱的后续更正链。
- **修复要求**：
  1. 在 `commit_frozen_prediction` 创建目录与进入 `Tx1` **之前**：若显式传入 `committed_at is not None`，先严格通过 `utc_instant(committed_at, ...)` 校验类型与 UTC `Z` 格式（失败统一抛 `ValueError("prediction_clock_invalid")`），再校验 `parsed_committed_at >= utc_instant(prediction["created_at"])`（失败抛 `ValueError("prediction_clock_regressed")`）；
  2. 在 `Tx1` 写事务内、调用 `_insert_prediction` **之前**：若 `parent is not None` 且显式 `committed_at is not None`，先校验 `parsed_committed_at >= utc_instant(parent["receipt"]["committed_at"])`（失败抛 `ValueError("prediction_clock_regressed")` 且 `Tx1` 回滚，不留任何未封存脏行、不占用 `predecessor_id`！）；
  3. 修正 `_seal_time`：区分动态 `clock` 回调或显式时间的语法/类型非法（抛 `ValueError("prediction_clock_invalid")`）与时间早于 `created_at`/前驱 `committed_at`（抛 `ValueError("prediction_clock_regressed")`）；动态 `clock` 采样仍保留在 `Tx2` 执行。
  4. 在 `tests/review/test_protocol.py` 补充对应回归断言（非法显式 `committed_at` 零写库与准确错误码、已封存重试拒绝非法 `committed_at`、更正失败不锁死前驱链）。

---

## 2. 严格允许写入路径

1. `src/market_intel/review/predictions.py`
2. `tests/review/test_protocol.py`（补充回归测试）
3. `docs/development-status-plan-20261130-batch54.md`（补充 Round-1 修复与自测记录）
4. `collaboration/task-board.json`（修复自测全绿后将 `B54-REV01-PROTOCOL-PREDICTIONS` 改回 `review`；**勿修改 `QA-B54` 状态、勿提前标 `done`、勿改动 `REV-01` 状态**）
5. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 刷新）

## 3. 严禁修改路径

- `tests/test_batch54_rev01_qa.py`、`docs/verification/batch-54-review.md`（独立 QA 独占，禁止修改）
- `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`
- `src/market_intel/review/protocol.py`、`src/market_intel/cli.py` 及一切非本单列出的源码文件

---

## 4. 自测验证与交接要求（零真实外网调用）

请剥离 `DEEPSEEK_API_KEY` 后运行以下两条命令并回传真实结果：

1. 定向回归（必须包含独立 QA 用例 `test_batch54_rev01_qa`）：
   ```powershell
   & $py -X utf8 -m unittest test_batch54_rev01_qa tests.review.test_protocol test_prediction_input test_prediction_store test_evaluation_window test_abnormal_return -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认 0 失败、0 错误后将 `B54-REV01-PROTOCOL-PREDICTIONS` 恢复为 `review`（勿推送 Batch54），回传真实结果供 Antigravity 触发 `QA-B54` Round-2 独立复验。
