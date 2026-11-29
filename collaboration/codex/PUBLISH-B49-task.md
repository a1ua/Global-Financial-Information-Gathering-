# Codex 发布任务单：Batch49 推送至 GitHub `main`（PUBLISH-B49）

- **基线提交**：Batch48（GitHub `main` `ed780bf9ca66aa54ac915a86f76235f55468d1fe`）
- **当前状态**：`B49-DESIGN`、`B49-EXTERNAL-GATE-TOOLING` 与 `QA-B49`（独立对抗审查，0 缺陷一次通过）均已标为 `done`（定向 79/79 全通过；全量 `./scripts/dev.ps1 test` **836 项运行、832 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 [batch-49-review.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/docs/verification/batch-49-review.md)）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch49 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/external_gates.py`
   - `src/market_intel/ops/external_gates.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/external-gate-readiness-v0.1.md`
   - `docs/external-gates-unlock-checklist-v0.1.md`
   - `docs/development-status-plan-20261129-batch49.md`
   - `docs/verification/batch-49-review.md`
   - `docs/verification/nlp01-live-smoke-20261129.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B49-EXTERNAL-GATE-TOOLING-task.md`
   - `collaboration/codex/PUBLISH-B49-task.md`
   - `tests/test_external_gates.py`
   - `tests/test_batch49_external_gates_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
