# Codex 发布任务单：Batch54 推送至 GitHub `main`（PUBLISH-B54）

- **基线提交**：Batch53（GitHub `main` `d713000d8513becd40fc52fa894ff5dcbc6584f3`）
- **当前状态**：`B54-DESIGN`、`B54-REV01-PROTOCOL-PREDICTIONS` 与 `QA-B54`（独立对抗审查，Round-1 检出 `DEFECT-B54-01` 显式 `committed_at` 事务前置校验缺陷并修复，Round-2 复验 0 缺陷通过）均已标为 `done`；主任务 `REV-01` 已推进至 `in_progress`（定向回归 **57 项运行、57 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **979 项运行、975 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-54-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch54 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/review/__init__.py`
   - `src/market_intel/review/protocol.py`
   - `src/market_intel/review/predictions.py`
   - `src/market_intel/cli.py`
   - `docs/review-protocol.md`
   - `docs/contracts/rev01-protocol-predictions-v0.1.md`
   - `docs/development-status-plan-20261130-batch54.md`
   - `docs/verification/batch-54-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B54-REV01-PROTOCOL-PREDICTIONS-task.md`
   - `collaboration/codex/B54-FIX-task.md`
   - `collaboration/codex/PUBLISH-B54-task.md`
   - `tests/review/__init__.py`
   - `tests/review/test_protocol.py`
   - `tests/test_batch54_rev01_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
