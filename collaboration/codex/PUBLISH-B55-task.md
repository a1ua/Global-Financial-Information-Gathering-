# Codex 发布任务单：Batch55 推送至 GitHub `main`（PUBLISH-B55）

- **基线提交**：Batch54（GitHub `main` `cf5067156ffa10d7daf344edab8a3856b7f98f32`）
- **当前状态**：`B55-DESIGN`、`B55-REV02-MATURITY-CALCULATE` 与 `QA-B55`（独立对抗审查 Round-1 一次通过，0 阻塞/高危/中危缺陷）均已标为 `done`；主任务 `REV-02` 已推进至 `in_progress`（定向回归 **85 项运行、85 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **1022 项运行、1018 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-55-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下 **13 个白名单文件** 提交并推送 Batch55 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/review/maturity.py`
   - `src/market_intel/review/calculate.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/rev02-maturity-ar-car-v0.1.md`
   - `docs/development-status-plan-20261201-batch55.md`
   - `docs/verification/batch-55-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B55-REV02-MATURITY-CALCULATE-task.md`
   - `collaboration/codex/PUBLISH-B55-task.md`
   - `tests/review/test_maturity.py`
   - `tests/review/test_calculate.py`
   - `tests/test_batch55_rev02_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
