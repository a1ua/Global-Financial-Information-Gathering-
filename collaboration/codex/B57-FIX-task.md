# Codex 最小修复任务单：Batch57 Round-1 阻断缺陷修复（`B57-FIX`）

- **主控定级方**：Antigravity (`antigravity_lead`)
- **修复执行方**：Codex (`codex_dev`)
- **复验方**：Antigravity 独立 QA 子 Agent（`QA-B57` Round-2）
- **缺陷来源**：独立 QA 验收报告 `docs/verification/batch-57-review.md` 与独立对抗测试 `tests/test_batch57_ops01_qa.py`（Round-1 判定 `FAIL`，检出 1 项 High/阻断缺陷 **`B57-QA-01`**，其余 8 项 QA 测试与全部 1053 项既有测试均 0 回归通过）。

---

## 1. 阻断缺陷详情（`B57-QA-01`）

- **定位**：
  - `src/market_intel/ops/jobs.py:487`（`_WINDOWS_RUN_JOB` -> `scripts/windows/run-job.ps1:12`）
  - `src/market_intel/ops/jobs.py:528`（`_WINDOWS_INSTALL_TASKS` -> `scripts/windows/install-tasks.ps1:6`）
  - 仓库内已提交的 `scripts/windows/run-job.ps1`、`scripts/windows/install-tasks.ps1`、`scripts/windows/manifest.json`
- **根因**：
  Windows 内置 PowerShell 5.1（`powershell.exe`）通过标准方式 `powershell -NoProfile -ExecutionPolicy Bypass -File <script.ps1>` 调用脚本时，在 `param(...)` 默认值求值阶段 `$PSScriptRoot` 仍为空字符串 `""`，导致 `[string]$RepositoryRoot = (Join-Path $PSScriptRoot '../..')` 在进入脚本正文前即抛 `ParameterArgumentValidationErrorEmptyStringNotAllowed`（退出码 `1`），使默认 `-DryRun` 模式的 `install-tasks.ps1` 与默认 `-RepositoryRoot` 的 `run-job.ps1` 均直接崩溃。
- **复现用例**：
  - `tests/test_batch57_ops01_qa.py::Batch57OPS01QATests::test_08_windows_templates_committed_export_verify_and_runbook` 中 `powershell_file='install-tasks.ps1'` 与 `powershell_file='run-job.ps1'` 两个子测试。

---

## 2. 最小修复要求

1. 在 `src/market_intel/ops/jobs.py` 的 `_WINDOWS_RUN_JOB`（line 487）与 `_WINDOWS_INSTALL_TASKS`（line 528）中：
   - 将 `param(...)` 中的 `[string]$RepositoryRoot = (Join-Path $PSScriptRoot '../..')` 改为 `[string]$RepositoryRoot = ''`；
   - 在脚本正文（`$PSScriptRoot` 在 `-File` 与 `-Command` 下均已填充）使用统一逻辑解析默认与显式入参：
     ```powershell
     if (-not $PSBoundParameters.ContainsKey('RepositoryRoot')) {
         $RepositoryRoot = Join-Path $PSScriptRoot '../..'
     } elseif ([string]::IsNullOrWhiteSpace($RepositoryRoot)) {
         throw 'Use a local repository root.'
     }
     ```
   - 保持 `run-job.ps1` 与 `install-tasks.ps1` 的全部安全守卫（UNC 拦截、`-DryRun` 默认打印、`MARKET_INTEL_PYTHON` 校验、清除 `DEEPSEEK_API_KEY`、不自动安装/启用）完全不变。
2. 重新调用 `export_windows_task_templates` 刷新仓库 `scripts/windows/`（同步更新 `run-job.ps1`、`install-tasks.ps1`、`manifest.json`，保持 `pre_market.xml` 与 `post_market.xml` 不变），并用 `verify_windows_task_templates` 核验逐字节一致。
3. 在 `tests/ops/test_jobs.py` 补充 Windows PowerShell 5.1 `powershell -NoProfile -ExecutionPolicy Bypass -File` 对 `install-tasks.ps1`（默认 `-DryRun`）与 `run-job.ps1`（默认 `-RepositoryRoot` 及显式空白 `-RepositoryRoot ''` 拒绝）的离线回归测试。

---

## 3. 严格允许修改白名单（最小范围）

本轮修复仅允许修改以下文件：
1. `src/market_intel/ops/jobs.py`
2. `scripts/windows/run-job.ps1`
3. `scripts/windows/install-tasks.ps1`
4. `scripts/windows/manifest.json`
5. `tests/ops/test_jobs.py`
6. `docs/development-status-plan-20261201-batch57.md`（追加 Round-1 修复与复测证据）
7. `collaboration/task-board.json`（仅将 `B57-OPS01-JOBS-STATUS-WINDOWS` 恢复为 `review` 并补充修复复测证据，保持 `QA-B57` 为 `in_progress`、主任务 `OPS-01` 为 `planned`）
8. `docs/ACTIVE_CONTEXT.md`（用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 刷新）

**严禁修改**：
- `tests/test_batch57_ops01_qa.py`、`docs/verification/batch-57-review.md`（独立 QA 独占文件，严禁触碰）
- `src/market_intel/ops/status.py`、`src/market_intel/cli.py`、`docs/operations.md`、`scripts/windows/pre_market.xml`、`scripts/windows/post_market.xml`
- 任何冻结契约、上游模块、既有测试与 `data/live/**`

---

## 4. 复现与复测验收命令（全程离线，移除 `DEEPSEEK_API_KEY`）

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 修复前先复现 B57-QA-01 失败（留证）
& $py -X utf8 -m unittest test_batch57_ops01_qa.Batch57OPS01QATests.test_08_windows_templates_committed_export_verify_and_runbook -v

# 2. 修复后定向回归（含独立 QA 用例）
& $py -X utf8 -m unittest test_batch57_ops01_qa tests.ops.test_jobs test_ops_scheduler test_ops_session_runner test_batch41_ops_scheduler_qa test_batch46_ops_session_runner_qa test_batch48_workspace_health_qa test_batch53_rpt02_qa -v

# 3. 修复后全量离线回归
./scripts/dev.ps1 test
```

全部通过（0 失败 / 0 错误）后，按上述白名单更新交接与任务板（`B57-OPS01-JOBS-STATUS-WINDOWS` -> `review`，勿标 `done`，勿推送 Batch57），回传复现与复测真实证据，供 Antigravity 启动 `QA-B57` Round-2 独立复验。
