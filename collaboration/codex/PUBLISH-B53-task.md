# Codex 发布任务单：Batch53 推送至 GitHub `main`（PUBLISH-B53）

- **基线提交**：Batch52（GitHub `main` `b3359427921999d6d18170ec83519623310e9b45`）
- **当前状态**：`B53-DESIGN`、`B53-RPT02-DUAL-RENDER-ARCHIVE` 与 `QA-B53`（独立对抗审查，Round-1 零阻塞缺陷一次通过）均已标为 `done`；主任务 `RPT-02` 已推进至 `in_progress`（定向回归 **81 项运行、80 通过、1 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **949 项运行、945 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-53-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch53 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/report_render.py`
   - `src/market_intel/report/templates/__init__.py`
   - `src/market_intel/report/templates/html_template.py`
   - `src/market_intel/report/templates/markdown_template.py`
   - `src/market_intel/report/render.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/rpt02-dual-render-archive-v0.1.md`
   - `docs/development-status-plan-20261130-batch53.md`
   - `docs/verification/batch-53-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B53-RPT02-DUAL-RENDER-ARCHIVE-task.md`
   - `collaboration/codex/PUBLISH-B53-task.md`
   - `tests/report/test_render.py`
   - `tests/test_batch53_rpt02_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
