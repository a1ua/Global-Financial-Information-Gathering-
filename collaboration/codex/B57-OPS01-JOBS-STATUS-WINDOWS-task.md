# Codex 实现任务单：Batch57（`B57-OPS01-JOBS-STATUS-WINDOWS`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结 `docs/contracts/ops01-jobs-status-v0.1.md` 与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B57`，待 Codex 交付 `review` 后由主控派发独立对抗验收）

---

## Step 0（基线前提，请先核对并执行）

1. 先核对 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支最新提交 SHA（已知 Batch55 基线为 `abbf7d306883a1fcab000e932166dd1543e9d562`）。
2. **若 Batch56 尚未推送至 `main`**：请**先在干净隔离副本中严格按 `collaboration/codex/PUBLISH-B56-task.md` 的 15 个白名单文件提交并推送 Batch56**（注意：`collaboration/task-board.json` 与 `docs/ACTIVE_CONTEXT.md` 仅纳入截至 Batch56 收尾的发布快照，Batch57 契约、任务单与任务板新增登记保留在本地工作区，不混入 Batch56 提交），并记录推送后的 Batch56 `main` 提交 SHA。
3. **若 Batch56 已推送至 `main`**：记录当前 `main` 提交 SHA，直接开展下方 Batch57 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/ops-schedule-v0.1.md`（既有 Batch41 锁/台账/漏跑规划契约）
- `docs/contracts/ops01-jobs-status-v0.1.md`（**本批冻结权威契约，三套 schema、锁保护双模板作业、只读状态报告与安全 Markdown 渲染、Windows 任务模板包导出/核验及三条零 env CLI 严格以此为准**）
- `src/market_intel/ops/scheduler.py`、`src/market_intel/ops/session_runner.py`、`src/market_intel/ops/workspace_health.py`、`src/market_intel/contracts/ops_schedule.py`（复用单实例锁、台账、漏跑规划与 XML 渲染，**严禁修改**）
- `src/market_intel/report/render.py`、`src/market_intel/contracts/report_render.py`（复用 Batch53 `publish_dual_report` / `verify_published_dual_report`，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `OPS-01` 计划写入路径）：

1. `src/market_intel/ops/jobs.py`（新建：`ops-dual-job-result/0.1` 与 `ops-windows-template-bundle/0.1` 纯契约校验器、锁保护双模板作业编排 `run_locked_dual_brief_job`、以及 Windows 任务模板包导出 `export_windows_task_templates` 与只读核验 `verify_windows_task_templates`）
2. `src/market_intel/ops/status.py`（新建：`ops-status-report/0.1` 纯契约校验器、严格只读状态报告 `build_ops_status_report` 与纯内存安全 Markdown 渲染 `render_ops_status_markdown`）
3. `scripts/windows/`（新建：由 `export_windows_task_templates` 生成并经 `verify_windows_task_templates` 核验的标准默认模板 5 文件：`pre_market.xml`、`post_market.xml`、`run-job.ps1`、`install-tasks.ps1`、`manifest.json`；默认禁用、`-DryRun`、零凭证）
4. `docs/operations.md`（新建：单机 Windows 运维与恢复手册，清晰说明盘前/盘后调度模板、单实例锁与过期锁取证归档、重复触发/崩溃/断网/电脑离线漏跑恢复流程、诚实状态核查、`data/live` 隔离与待 `QA-02` 七交易日运行观察边界）
5. `src/market_intel/cli.py`（仅在 `main()` 前置分派中新增 `ops-run-dual-brief`、`ops-status-report`、`ops-windows-templates` 三条纯 Python 参数解析子命令，零 `argparse`/零 `getopt`/零 `os.environ` 读取，不得改动任何既有命令行为）
6. `tests/ops/test_jobs.py`（新建：覆盖三套契约双向不变量、重复触发 `skipped_locked`、损坏锁 `blocked_corrupt_lock` 零写入、过期锁原子归档与恢复、引用门禁拦截 `blocked_by_citation_gate` 零归档、断网模拟 `failed_network` 与运行失败 `failed_runtime` 诚实记录且 `finally` 必释放锁、补跑 `retrospective_catchup=True` 恒 `degraded`、pre-lock 预检零脏锁/零脏台账、`ops-status-report` 全状态与漏跑缺口只读核验及安全 Markdown 渲染、Windows 模板导出/只读重渲染核验与仓库 `scripts/windows/` 逐字节核验、Windows 实/悬空 NTFS 连接点与 UNC、三条零 `os.environ` CLI 及退出码 `0`/`2`/`1` 实测）
7. `docs/development-status-plan-20261201-batch57.md`（新建：开发交接与真实测试证据，标明待 `QA-B57` 独立验收）
8. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B57-OPS01-JOBS-STATUS-WINDOWS` 更新为 `review` 并补充自测证据；**严禁将 `B57-OPS01-JOBS-STATUS-WINDOWS` 或 `QA-B57` 提前标为 `done`，也严禁提前改动主任务 `OPS-01` 状态**）
9. `docs/ACTIVE_CONTEXT.md`（使用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/ops/backup.py`、`scheduler.py`、`session_runner.py`、`workspace_health.py`、`external_gates.py`、`market_replay.py`、`provider_preflight.py`、`provider_receipt.py`
- `src/market_intel/contracts/**`、`src/market_intel/store/**`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/report/**`、`src/market_intel/review/**`
- `docs/contracts/ops01-jobs-status-v0.1.md`、`docs/contracts/ops-schedule-v0.1.md` 及其他冻结契约
- `tests/ops/test_backup.py`、`tests/test_ops_scheduler.py`、`tests/test_ops_session_runner.py`、`tests/test_batch41_ops_scheduler_qa.py`、`tests/test_batch46_ops_session_runner_qa.py`、`tests/test_batch48_workspace_health_qa.py`
- `tests/test_batch57_ops01_qa.py`、`docs/verification/batch-57-review.md`（保留给独立 QA `QA-B57` 独占写入）
- `data/live/**`（离线测试严禁读取或污染 `data/live`）

---

## 4. 关键实现要求与防踩坑铁律

1. **导出符号清单**：
   - `src/market_intel/ops/jobs.py`：
     - 常量：`SCHEMA_DUAL_JOB_RESULT = "ops-dual-job-result/0.1"`、`SCHEMA_WINDOWS_TEMPLATE_BUNDLE = "ops-windows-template-bundle/0.1"`、`WINDOWS_TEMPLATE_BUNDLE_VERSION = "ops01-windows-templates/0.1"`、`DUAL_JOB_STATUSES`、`DUAL_JOB_REASON_CODES`、`WINDOWS_TEMPLATE_FILES`；
     - 函数：`validate_ops_dual_job_result`、`validate_windows_template_bundle`、`run_locked_dual_brief_job`、`export_windows_task_templates`、`verify_windows_task_templates`。
   - `src/market_intel/ops/status.py`：
     - 常量：`SCHEMA_OPS_STATUS_REPORT = "ops-status-report/0.1"`、`OVERALL_STATUSES`、`LOCK_STATES`、`ATTENTION_CODES`；
     - 函数：`validate_ops_status_report`、`build_ops_status_report`、`render_ops_status_markdown`。
2. **Pre-Lock 与诚实失败铁律**：
   - 所有非法入参、路径重叠、UNC/符号链接/实与悬空 NTFS 连接点（`_linked`）、既有目标报告目录（`dual_report_already_exists`）、损坏台账或重复 `run_id`（`ops_run_id_conflict`）必须在加锁前拦截，绝不留下脏锁或脏台账；
   - `blocked_corrupt_lock` 零归档、零写台账；`skipped_locked` 零归档、如实记录 `skipped_locked`；`failed_network` / `failed_runtime` / `blocked_by_citation_gate` 如实记入台账且 `finally` 必释放锁，绝不静默报告成功；
   - `retrospective_catchup=True` 传入 `publish_dual_report(..., retrospective=True)`，因此永不伪装为正常 `succeeded`（恒为 `degraded` 且带 `retrospective_catchup` 标记）。
3. **只读状态与安全渲染**：
   - `build_ops_status_report` 严格只读（零建 `ops/` 目录、零修改任何文件、零 `os.environ`）；
   - `render_ops_status_markdown` 严格转义与脱敏、确定性 LF，清晰披露离线/断网/失败/过期锁/漏跑缺口。
4. **Windows 任务模板零自动安装与确定性核验**：
   - `scripts/windows/` 5 文件全部由 `export_windows_task_templates` 确定性生成并经 `verify_windows_task_templates` 验证（`<Enabled>false</Enabled>`、`IgnoreNew`、`StartWhenAvailable=true`、`%MARKET_INTEL_PYTHON%`、`-DryRun` 默认、零密钥/零凭证）；
   - 导出绝不覆盖既有目录或链接（`ops_template_destination_exists`），只读核验拒绝多余文件、链接、篡改与悬空 NTFS 连接点。
5. **零环境变量纯 Python CLI**：
   - `ops-run-dual-brief`（退出码 `0`/`2`/`1`）、`ops-status-report`（退出码 `0`/`1`）、`ops-windows-templates`（退出码 `0`/`1`）全部在 `cli.py` `main()` 前置分派中以纯 Python 参数循环实现，禁用 `argparse`/`getopt`，全路径 `0` 次 `os.environ` 读取，拒绝重复 flag、未知参数、BOM/重复 JSON 键/`NaN`/`Infinity` 与金丝雀回显。

---

## 5. 自测验收命令与交接要求

> 重要：使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络与模型请求、零安装 Windows 计划任务、零触碰 `data/live`。

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 定向回归
& $py -X utf8 -m unittest tests.ops.test_jobs test_ops_scheduler test_ops_session_runner test_batch41_ops_scheduler_qa test_batch46_ops_session_runner_qa test_batch48_workspace_health_qa test_batch53_rpt02_qa -v

# 2. 全量离线回归
./scripts/dev.ps1 test
```

确认全绿无回归后：
1. 将 `collaboration/task-board.json` 中 `B57-OPS01-JOBS-STATUS-WINDOWS` 更新为 `review` 并填入真实测试证据（**勿标 `done`，勿改 `QA-B57` 或主任务 `OPS-01` 状态，勿推送 Batch57**）；
2. 写入 `docs/development-status-plan-20261201-batch57.md`（含 Step 0 Batch56 推送 SHA、修改清单、`scripts/windows/` 模板核验结果、定向与全量真实测试数据及日志路径）；
3. 用上述 `$py` 运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
4. 回传 Step 0 提交 SHA、修改文件清单与完整测试证据，供 Antigravity 主控派发独立 QA 子 Agent（`QA-B57`）验收。
