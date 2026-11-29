# Codex 发布任务单：Batch47 推送至 GitHub `main`（PUBLISH-B47）

- **基线提交**：Batch46（GitHub `main` `e154c6704b44054e0731f5f55cc16bd38a6594a9`）
- **当前状态**：`B47-DESIGN`、`B47-SESSION-CONFLICT-VIEW` 与 `QA-B47` 均已通过独立对抗验收并标为 `done`（21/21 独立 QA 测试通过；全量 `./scripts/dev.ps1 test` **773 项运行、769 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 [batch-47-review.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/docs/verification/batch-47-review.md)）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch47 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/session_brief_conflicts.py`
   - `src/market_intel/report/conflicts.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/session-brief-conflicts-v0.1.md`
   - `docs/development-status-plan-20261127-batch47.md`
   - `docs/verification/batch-47-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B47-SESSION-CONFLICT-VIEW-task.md`
   - `collaboration/codex/PUBLISH-B47-task.md`
   - `tests/test_session_brief_conflicts.py`
   - `tests/test_batch47_session_brief_conflicts_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
