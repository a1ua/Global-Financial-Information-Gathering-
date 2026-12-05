# Codex 发布任务单：Batch57 推送至 GitHub `main`（PUBLISH-B57）

- **基线提交**：Batch56（GitHub `main` `3cc4463fa7eff9c1a85d9e4a6dcdabeba3ed21e8`）
- **当前状态**：`B57-DESIGN`、`B57-OPS01-JOBS-STATUS-WINDOWS` 与 `QA-B57`（独立对抗审查 Round-1 检出 `B57-QA-01` PowerShell 5.1 `-File` 参数默认值缺陷并经 `B57-FIX` 最小修复，Round-2 复验 0 缺陷通过）均已标为 `done`；主任务 `OPS-01` 已推进至 `in_progress`（定向回归 **106 项运行、106 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **1062 项运行、1058 通过、4 项既有 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-57-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 在干净隔离副本中，仅按以下 **19 个白名单文件** 提交并推送 Batch57 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/ops/jobs.py`
   - `src/market_intel/ops/status.py`
   - `src/market_intel/cli.py`
   - `scripts/windows/pre_market.xml`
   - `scripts/windows/post_market.xml`
   - `scripts/windows/run-job.ps1`
   - `scripts/windows/install-tasks.ps1`
   - `scripts/windows/manifest.json`
   - `docs/contracts/ops01-jobs-status-v0.1.md`
   - `docs/operations.md`
   - `docs/development-status-plan-20261201-batch57.md`
   - `docs/verification/batch-57-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B57-OPS01-JOBS-STATUS-WINDOWS-task.md`
   - `collaboration/codex/B57-FIX-task.md`
   - `collaboration/codex/PUBLISH-B57-task.md`
   - `tests/ops/test_jobs.py`
   - `tests/test_batch57_ops01_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
