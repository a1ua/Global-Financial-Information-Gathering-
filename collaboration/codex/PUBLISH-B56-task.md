# Codex 发布任务单：Batch56 推送至 GitHub `main`（PUBLISH-B56）

- **基线提交**：Batch55（GitHub `main` `abbf7d306883a1fcab000e932166dd1543e9d562`）
- **当前状态**：`B56-DESIGN`、`B56-REV03-WEEKLY-SUMMARY` 与 `QA-B56`（独立对抗审查 Round-1 一次通过，0 阻塞/高危/中危缺陷）均已标为 `done`；主任务 `REV-03` 已推进至 `in_progress`（定向回归 **109 项运行、109 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **1053 项运行、1049 通过、4 项既有 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-56-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下 **15 个白名单文件** 提交并推送 Batch56 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/review/summary.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/rev03-weekly-summary-v0.1.md`
   - `docs/review-samples/synthetic-weekly-review-demo/summary.json`
   - `docs/review-samples/synthetic-weekly-review-demo/report.md`
   - `docs/review-samples/synthetic-weekly-review-demo/report.html`
   - `docs/review-samples/synthetic-weekly-review-demo/manifest.json`
   - `docs/development-status-plan-20261201-batch56.md`
   - `docs/verification/batch-56-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B56-REV03-WEEKLY-SUMMARY-task.md`
   - `collaboration/codex/PUBLISH-B56-task.md`
   - `tests/review/test_summary.py`
   - `tests/test_batch56_rev03_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
