# Codex 发布任务单：Batch59 推送至 GitHub `main`（PUBLISH-B59）

- **基线提交**：Batch58（GitHub `main` `f607c868d46d5b0c9b8d153638ab5fb312afca79`）
- **当前状态**：`B59-DESIGN`、`B59-MKT02-MARKET-SYNC` 与 `QA-B59`（独立对抗审查 Round-1 一次通过，0 阻塞/高危/中危/低危缺陷）均已标为 `done`；主任务 `MKT-02` 已推进至 `in_progress`（定向回归 **60 项运行、60 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **1093 项运行、1089 通过、4 项既有 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-59-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 在基于 `origin/main`（`f607c868d46d5b0c9b8d153638ab5fb312afca79`）的干净隔离副本中（绝不触碰本地 `master`），仅按以下 **16 个白名单文件** 提交并推送 Batch59 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/market/__init__.py`
   - `src/market_intel/market/calendar.py`
   - `src/market_intel/market/quality.py`
   - `src/market_intel/market/ledger.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/mkt02-market-sync-v0.1.md`
   - `docs/development-status-plan-20261205-batch59.md`
   - `docs/verification/batch-59-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B59-MKT02-MARKET-SYNC-task.md`
   - `collaboration/codex/PUBLISH-B59-task.md`
   - `tests/fixtures/market/sse-2026-holiday-calendar.synthetic.json`
   - `tests/fixtures/market/us-2026-dst-early-close-calendar.synthetic.json`
   - `tests/market/test_mkt02_market_sync.py`
   - `tests/test_batch59_mkt02_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
