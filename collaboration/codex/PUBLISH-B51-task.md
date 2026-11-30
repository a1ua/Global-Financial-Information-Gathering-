# Codex 发布任务单：Batch51 推送至 GitHub `main`（PUBLISH-B51）

- **基线提交**：Batch50（GitHub `main` `4cf54d397dc5b3a5a660ca5656c61969e0ebf4fd`）
- **当前状态**：`B51-DESIGN`、`B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 与 `QA-B51`（独立对抗审查，Round-1 检出 4 项字段准确率分母口径与 `getopt` 未知参数环境变量读取 2 项缺陷并修复，Round-2 复验 0 缺陷通过）均已标为 `done`；主任务 `NLP-02` 保持 `in_progress`（定向回归 **67 项运行、67 通过、0 跳过、0 失败**；全量 `./scripts/dev.ps1 test` **898 项运行、894 通过、4 项 Windows 符号链接权限跳过、0 失败**，详见 `docs/verification/batch-51-review.md`）。

## 请 Codex 执行的步骤

1. 检查 `git status` 与改动差异，确认不包含 `out/`、`tmp/`、`data/live/`、本地凭证或无关文件。
2. 仅按以下白名单文件提交并推送 Batch51 到 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支：
   - `src/market_intel/contracts/extraction_evaluation.py`
   - `src/market_intel/pipeline/process/evaluation.py`
   - `src/market_intel/cli.py`
   - `docs/contracts/nlp02-eval-support-review-v0.1.md`
   - `docs/development-status-plan-20261129-batch51.md`
   - `docs/verification/batch-51-review.md`
   - `docs/ACTIVE_CONTEXT.md`
   - `collaboration/task-board.json`
   - `collaboration/codex/B51-NLP02-EVAL-AND-SUPPORT-REVIEW-task.md`
   - `collaboration/codex/B51-FIX-task.md`
   - `collaboration/codex/PUBLISH-B51-task.md`
   - `tests/evaluation/__init__.py`
   - `tests/evaluation/test_extraction_evaluation.py`
   - `tests/test_batch51_extraction_evaluation_qa.py`
3. 返回最新 GitHub `main` 提交 SHA。
