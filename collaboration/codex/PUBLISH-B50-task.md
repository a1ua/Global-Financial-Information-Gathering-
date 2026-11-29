# Codex 发布任务单：Batch50 推送至 GitHub `main`（PUBLISH-B50）

- **基线提交**：Batch49 + 首轮实网 smoke 归档（GitHub `main` `d6c2c601cc9ed5a70bfca26ef01aaccfb0176c05`）
- **当前状态**：`B50-DESIGN`、`B50-NLP02-EXTRACTION-RUNNER` 与 `QA-B50`（独立对抗审查，Round-1 检出悬空 NTFS 目录连接点绕过缺陷并修复，Round-2 复验 0 缺陷通过）均已标为 `done`；主任务 `NLP-02` 已推进至 `in_progress`（定向回归 **135 项运行、134 通过、1 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **874 项运行、870 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-50-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch50 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/extraction_runner.py`
   - `src/market_intel/pipeline/process/evidence.py`
   - `src/market_intel/pipeline/process/extract.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/nlp02-extraction-runner-v0.1.md`
   - `docs/development-status-plan-20261129-batch50.md`
   - `docs/verification/batch-50-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B50-NLP02-EXTRACTION-RUNNER-task.md`
   - `collaboration/codex/B50-FIX-task.md`
   - `collaboration/codex/PUBLISH-B50-task.md`
   - `tests/test_extraction_runner.py`
   - `tests/test_batch50_extraction_runner_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
