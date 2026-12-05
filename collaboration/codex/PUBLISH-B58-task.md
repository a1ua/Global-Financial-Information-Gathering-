# Codex 发布任务单：Batch58 推送至 GitHub `main`（PUBLISH-B58）

- **基线提交**：Batch57（GitHub `main` `816e2b432ec5bbdb51bcaa8dfa45bf20dbbaf28e`）
- **当前状态**：`B58-DESIGN`、`B58-NLP03-CLUSTER-CONFLICT` 与 `QA-B58`（独立对抗审查 Round-1 一次通过，0 阻塞/高危/中危缺陷）均已标为 `done`；主任务 `NLP-03` 已推进至 `in_progress`（定向回归 **69 项运行、69 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **1082 项运行、1078 通过、4 项既有 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-58-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 在干净隔离副本中，仅按以下 **11 个白名单文件** 提交并推送 Batch58 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/pipeline/process/cluster.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/nlp03-cluster-conflict-v0.1.md`
   - `docs/development-status-plan-20261205-batch58.md`
   - `docs/verification/batch-58-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B58-NLP03-CLUSTER-CONFLICT-task.md`
   - `collaboration/codex/PUBLISH-B58-task.md`
   - `tests/clustering/test_nlp03_cluster.py`
   - `tests/test_batch58_nlp03_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
