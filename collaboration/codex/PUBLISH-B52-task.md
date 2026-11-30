# Codex 发布任务单：Batch52 推送至 GitHub `main`（PUBLISH-B52）

- **基线提交**：Batch51（GitHub `main` `14532073b3cf788b3cc4ef0d671fb92ff4cd65c5`）
- **当前状态**：`B52-DESIGN`、`B52-RPT01-SELECTION-VALIDATION` 与 `QA-B52`（独立对抗审查，Round-1 检出 `DEFECT-B52-01` 多行 `\n` 引文误拒并修复，Round-2 复验 0 缺陷通过）均已标为 `done`；主任务 `RPT-01` 已推进至 `in_progress`（定向回归 **83 项运行、82 通过、1 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **927 项运行、923 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-52-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch52 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/report_selection.py`
   - `src/market_intel/report/selection.py`
   - `src/market_intel/report/validation.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/rpt01-selection-validation-v0.1.md`
   - `docs/development-status-plan-20261130-batch52.md`
   - `docs/verification/batch-52-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B52-RPT01-SELECTION-VALIDATION-task.md`
   - `collaboration/codex/B52-FIX-task.md`
   - `collaboration/codex/PUBLISH-B52-task.md`
   - `tests/report/__init__.py`
   - `tests/report/test_selection.py`
   - `tests/report/test_validation.py`
   - `tests/test_batch52_rpt01_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
