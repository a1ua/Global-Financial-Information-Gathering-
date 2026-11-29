# Codex 修复任务单：Batch50 Round-1 QA 缺陷修复（`B50-FIX`）

- **主控**：Antigravity (`antigravity_lead`)
- **修复方**：Codex (`codex_dev`)
- **独立 QA 复验方**：`QA-B50`（独立 QA 子 Agent，待 Codex 修复提交 `review` 后执行 Round-2 复验）
- **参考审查报告**：`docs/verification/batch-50-review.md`、`tests/test_batch50_extraction_runner_qa.py`

---

## 1. 需修复项（严格最小变更）

### 必改阻塞项：Defect #1（High / 安全守卫绕过）
- **定位**：`src/market_intel/pipeline/process/extract.py:255-258`
- **问题**：`if marker.exists() or marker.is_symlink():` 在 Windows Python 3.12 上无法检测悬空 NTFS 目录连接点（`mklink /J` 且目标已删除时 `exists()` 与 `is_symlink()` 均为 `False`），导致 `--mode live --live` 绕过 `ModelError("isolated_ledger_not_live")` 守卫。
- **修复要求**：
  - 在 `src/market_intel/pipeline/process/extract.py` 中复用 `from ...ops.backup import _linked`；
  - 将第 257 行修改为：
    ```python
    if marker.exists() or _linked(marker):
        raise ModelError("isolated_ledger_not_live")
    ```

### 建议顺带加固项：Obs #1（Low / 非阻塞）
- **定位**：`src/market_intel/cli.py:345`
- **建议**：在 `run-extraction-candidates` 解析 `--max-items` 时，先校验 `re.fullmatch(r"[0-9]+", options["max-items"])` 再转 `int`，拒绝非 ASCII 数字（如 `"٥"`）、下划线 `"1_0"` 或带空白的值，返回统一 exit `1` 安全 JSON 错误。

---

## 2. 严格允许写入路径

1. `src/market_intel/pipeline/process/extract.py`
2. `src/market_intel/cli.py`（仅加固 `--max-items` 解析）
3. `tests/test_extraction_runner.py`（可选补充回归断言）
4. `docs/development-status-plan-20261129-batch50.md`（补充 Round-1 修复与自测记录）
5. `collaboration/task-board.json`（修复自测全绿后将 `B50-NLP02-EXTRACTION-RUNNER` 改回 `review`；**勿修改 `QA-B50` 状态、勿提前标 `done`、勿改动 `NLP-02` 状态**）
6. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 刷新）

## 3. 严禁修改路径

- `tests/test_batch50_extraction_runner_qa.py`、`docs/verification/batch-50-review.md`（独立 QA 独占，禁止修改）
- `docs/contracts/nlp02-extraction-runner-v0.1.md`
- `src/market_intel/llm/**` 及一切非本单列出的文件

---

## 4. 自测验证与交接要求（零真实外网调用）

请剥离 `DEEPSEEK_API_KEY` 后运行以下两条命令并回传真实输出：

1. 定向回归（必须包含独立 QA 用例 `test_batch50_extraction_runner_qa`）：
   ```powershell
   & $py -X utf8 -m unittest test_batch50_extraction_runner_qa test_extraction_runner test_batch34_synthetic_extraction test_candidate_snapshot test_candidate_snapshot_artifacts test_deepseek test_llm -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认 0 失败、0 错误后将 `B50-NLP02-EXTRACTION-RUNNER` 恢复为 `review`（勿推送 Batch50），回传实际结果交由 Antigravity 触发 `QA-B50` Round-2 独立复验。
