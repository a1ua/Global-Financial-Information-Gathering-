# Batch57 独立对抗验收报告（`QA-B57` / `B57-OPS01-JOBS-STATUS-WINDOWS`）

- **最终验收结论**：**`PASS`（Round-2 独立对抗复验全绿通过，零遗留阻塞/高危/中危缺陷；定向 106 项 106 通过 / 0 跳过 / 0 失败 / 0 错误，退出码 `0`；全量 1062 项离线回归 1058 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **验收轮次**：
  - **Round-1（2026-12-03）**：`FAIL` — 逐行静态审计全部 Batch57 交付文件并编写 9 项独立对抗测试（`tests/test_batch57_ops01_qa.py`），检出 1 项高危阻塞缺陷 `B57-QA-01`：`scripts/windows/install-tasks.ps1` 与 `scripts/windows/run-job.ps1` 在 Windows PowerShell 5.1 标准 `-File` 调用下因 `param(...)` 中对空 `$PSScriptRoot` 调用 `Join-Path` 崩溃（定向 104 项与全量 1062 项均仅该 2 个 PowerShell `-File` 子用例失败，退出码 `1`）。
  - **Round-2（2026-12-04）**：`PASS` — 逐行复审 Codex `B57-FIX` 最小修复（`src/market_intel/ops/jobs.py:487-494,533-540`、同步更新 `scripts/windows/{run-job.ps1,install-tasks.ps1,manifest.json}` 与 `tests/ops/test_jobs.py` 2 项真实 PowerShell 5.1 `-File` 回归），确认全部受保护文件未触碰；在 `tests/test_batch57_ops01_qa.py` 中进一步增补显式空/空白 `-RepositoryRoot` 拒收断言（未弱化任何 Round-1 用例）；定向 106 项与全量 `./scripts/dev.ps1 test` 1062 项均以退出码 `0` 全绿通过，`B57-QA-01` 闭环关闭。
- **被测任务**：`B57-OPS01-JOBS-STATUS-WINDOWS`（推进 `OPS-01`：锁保护 RPT-01/RPT-02 双模板作业编排、严格只读运维状态报告与安全 Markdown 渲染、默认禁用/干跑/零凭证 Windows 任务模板包导出与确定性核验、单机 Windows 运维手册及三条纯 Python 零 `os.environ` CLI）
- **权威规范与契约**：
  - `docs/contracts/ops01-jobs-status-v0.1.md`（冻结权威契约，SHA-256 `5b5509ed3fa143c8e96b468217f04604ac4ff5f4e7977f17bd646e8cb20077b5`）
  - `docs/contracts/ops-schedule-v0.1.md`（上游 Batch41 调度契约）
  - `collaboration/codex/B57-OPS01-JOBS-STATUS-WINDOWS-task.md`（派发任务单与文件所有权边界）
  - `docs/development-status-plan-20261201-batch57.md`（Codex Round-1 与 Round-2 修复交接）
- **验收执行方**：独立 QA 子 Agent（`QA-B57`）
- **QA 专属产物（严格守界）**：
  - `tests/test_batch57_ops01_qa.py`（9 项高强度独立对抗测试，含 PowerShell 5.1 `-File` 默认省略与显式空/空白 `-RepositoryRoot` 实测）
  - `docs/verification/batch-57-review.md`（本验收报告）
- **验证隔离条件**：全程 100% 离线执行，剥离 `DEEPSEEK_API_KEY`，零真实网络请求、零真实模型 API 调用、零安装或修改 Windows 计划任务、零触碰 `data/live`；全部纯契约校验器、状态报告/Markdown 渲染、模板核验及三条 CLI 均在 `_StrictNoEnv`（0 次 `os.environ` 读取）及阻断 `argparse.ArgumentParser`/`getopt.getopt` 下实测；使用已验证解释器 Python 3.12.14。

---

## 1. 审计范围与受保护路径核验

已逐行审计全部 Batch57 交付文件及 Round-2 最小修复：
1. `src/market_intel/ops/jobs.py`（698 行；Round-2 仅修改 `_WINDOWS_RUN_JOB` lines 487–494 与 `_WINDOWS_INSTALL_TASKS` lines 533–540）
2. `src/market_intel/ops/status.py`（331 行；Round-2 未改动）
3. `src/market_intel/cli.py`（lines 807–955 `_OPS01_COMMANDS` / `_ops01_parse` / `_ops01_*_command`、lines 976–977 `main()` 前置分派；既有命令零改动，Round-2 未改动）
4. `scripts/windows/`（精确 5 文件：`pre_market.xml` 1377B、`post_market.xml` 1379B、`run-job.ps1` 2027B、`install-tasks.ps1` 2016B、`manifest.json` 980B；`bundle_sha256` = `1171b7f1d28dafe6f95f559a5ca68bf0ee5dc14050f5b7b29f8363590718561a`，经 `verify_windows_task_templates` 逐字节重渲染一致性通过）
5. `docs/operations.md`（63 行；Round-2 未改动）
6. `tests/ops/test_jobs.py`（718 行，25 项开发测试，含 Round-2 新增 2 项真实 PowerShell 5.1 `-File` 回归）

**受保护路径核验（全部干净未触碰）**：
- `docs/contracts/ops01-jobs-status-v0.1.md` SHA-256 精确匹配冻结值 `5b5509ed3fa143c8e96b468217f04604ac4ff5f4e7977f17bd646e8cb20077b5`。
- `scripts/windows/pre_market.xml`（SHA-256 `4d3f2bce95adb9c4ee9d275b009665a35f90b01f80742763f3618aa1df49264e`，1377B）与 `scripts/windows/post_market.xml`（SHA-256 `0e108428e29807f92ccc78150c656765fe097a0f217d07356a59df674098d8ba`，1379B）在 Round-2 中逐字节保持不变。
- `src/market_intel/ops/status.py`、`src/market_intel/cli.py`、`docs/operations.md`、`src/market_intel/ops/{backup,scheduler,session_runner,workspace_health,external_gates,market_replay,provider_preflight,provider_receipt}.py`、`src/market_intel/contracts/**`、`src/market_intel/store/**`、`src/market_intel/report/**`、`src/market_intel/review/**` 及 Round-1 期间写入的 `tests/test_batch57_ops01_qa.py` 均未被 Codex 触碰。
- 独立 QA 仅写入 `tests/test_batch57_ops01_qa.py` 与 `docs/verification/batch-57-review.md`，未修改任何其他文件。

---

## 2. 缺陷跟踪与 Round-2 闭环验证

### `B57-QA-01`（高危 / 阻塞）— **已修复并闭环验证（CLOSED / PASS）**

- **Round-1 缺陷摘要**：`src/market_intel/ops/jobs.py` 的 `_WINDOWS_RUN_JOB` 与 `_WINDOWS_INSTALL_TASKS` 原在 `param(...)` 中使用 `[string]$RepositoryRoot = (Join-Path $PSScriptRoot '../..')`，在 Windows PowerShell 5.1 标准 `powershell -NoProfile -ExecutionPolicy Bypass -File` 调用模式下 `$PSScriptRoot` 为空字符串，导致 `install-tasks.ps1`（含默认 `-DryRun`）与 `run-job.ps1` 直接以 `ParameterArgumentValidationErrorEmptyStringNotAllowed` 崩溃。
- **Round-2 修复核验**：
  - `src/market_intel/ops/jobs.py:487-494`（同步渲染至 `scripts/windows/run-job.ps1:12-19`）与 `src/market_intel/ops/jobs.py:533-540`（同步渲染至 `scripts/windows/install-tasks.ps1:6-13`）将参数默认值改为 `[string]$RepositoryRoot = ''`，并在脚本正文中通过 `$PSBoundParameters.ContainsKey('RepositoryRoot')` 区分：省略时解析 `Join-Path $PSScriptRoot '../..'`，显式传入空字符串或空白字符串时抛出 `'Use a local repository root.'`。
  - `scripts/windows/manifest.json` 同步由 `export_windows_task_templates` 重生成并通过 `verify_windows_task_templates` 只读重渲染逐字节比对（`bundle_sha256` = `1171b7f1d28dafe6f95f559a5ca68bf0ee5dc14050f5b7b29f8363590718561a`）。
  - 独立对抗测试 `test_08_windows_templates_committed_export_verify_and_runbook` 及开发回归 `test_powershell_file_installer_defaults_to_dry_run_and_rejects_blank_root` / `test_powershell_file_run_job_resolves_default_root_and_rejects_blank_root` 均在真实 Windows PowerShell 5.1 `-File` 子进程中验证通过：省略 `-RepositoryRoot` 正常执行（`install-tasks.ps1` 输出 2 条干跑命令、退出码 `0`、零 OS 修改；`run-job.ps1` 正常绑定根路径并隔离执行），显式 `""` 与 `"   "` 均非零退出并输出 `'Use a local repository root.'`。

---

## 3. 分域对抗审查结论（Round-2 最终状态）

| 审查域 | 结论 | 实测详情 |
| :--- | :---: | :--- |
| 1. 导出符号与三套纯契约校验器（`jobs.py` & `status.py`） | **PASS** | `jobs.py` 全部 11 项冻结符号与 `status.py` 全部 7 项冻结符号精确导出；三套 schema 精确字段数（21 / 18 / 12 + 4×3）逐键缺省/多余均拒；严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`_DictSub`/`_ListSub`/`_StrSub`/`_IntSub`（含顶层与嵌套字典键子类）、非 ASCII ID/日期/时间戳/`HH:MM`/哈希、孤立代理码点 `\ud800`、控制字符、零入参修改、零 `os.environ` 读取、零金丝雀回显；三套 schema 全部双向跨字段不变量全部通过（`test_01`–`test_04`）。 |
| 2. Pre-Lock 预检、单实例锁、过期锁恢复与诚实结果（`jobs.py`） | **PASS** | 全部 28 类非法入参、路径重叠、UNC、实/悬空 NTFS 连接点（`workspace`/`archive_root`/`archive_root/<report_id>`/`ops`/`replay_dir`）、缺失 `market.db`、既有目标归档（`dual_report_already_exists`）、损坏 `runs.jsonl`、重复 `run_id` 与活动锁 `run_id` 冲突均在 `acquire_run_lock` 前零写入拦截；真实无 mock `extraction_overlay` 完整跑通 `succeeded`（`manifest_status="published"`），同一干净覆盖层开启 `retrospective_catchup=True` 恒转 `degraded` 且带 `retrospective_catchup` 标记；活动锁/禁恢复过期锁 -> `skipped_locked` 零归档写且保留原锁；过期锁恢复 -> 原子归档至 `ops/stale-locks/` 并 `finally` 释放新锁；损坏锁 -> `blocked_corrupt_lock` 零归档零写台账；断网模拟 -> `failed_network`；真实篡改引文触发 `publish_dual_report` 引用门禁 -> `blocked_by_citation_gate`（台账 `failed_runtime`、零归档、锁必释放）；发布/核验异常 -> `failed_runtime`（零金丝雀泄露、锁必释放）（`test_05`–`test_06`）。 |
| 3. 严格只读状态报告与安全 Markdown 渲染（`status.py`） | **PASS** | 空工作区（无 `ops/`）零写入返回 `overall_status="attention_required"`、`attention_codes=["no_runs_recorded"]`、`lock_state="unlocked"`；点位防前视（晚于 `now_utc` 的未来槽位与 `finished_at > now_utc` 的运行记录均不提前计入 `recovery_plan`）；干净 `overall_status="ok"`、活动锁、过期锁、损坏锁最高优先级均准确；全路径零字节/`mtime_ns` 改动、零 `os.environ`、拒绝 UNC 与实/悬空 NTFS 连接点；`render_ops_status_markdown` 纯内存 LF-only，严格转义 `<script>`/`<img>`/`` ` ``/`|`/`[x](javascript:...)`/bidi `\u202e`/NEL `\u0085`/`\u2028`/`\u2029` 并脱敏 `sk-...`/`Bearer ...`/`api_key=...`/URL 凭据与本地路径（`test_07`）。 |
| 4. Windows 任务模板包、`scripts/windows/` 与 `docs/operations.md` | **PASS** | 仓库内 `scripts/windows/` 精确 5 文件通过 `verify_windows_task_templates` 只读重渲染一致性核验，XML 禁用态/`IgnoreNew`/`StartWhenAvailable=true`/`%MARKET_INTEL_PYTHON%`/零凭证；`install-tasks.ps1` 与 `run-job.ps1` 在真实 Windows PowerShell 5.1 `-File` 调用下默认省略 `-RepositoryRoot` 正常执行、显式 `""`/`"   "` 与 UNC 严格拒绝；非覆盖导出（含实/悬空 NTFS 连接点）、篡改后重算 `manifest.json` 哈希拦截、BOM/重复键/`NaN`/`Infinity`/深嵌套拒绝与 `docs/operations.md` 运维覆盖全部通过（`test_08`）。 |
| 5. 纯 Python 零 Env CLI 与真实子进程（`cli.py`） | **PASS** | `ops-run-dual-brief`、`ops-status-report`、`ops-windows-templates` 在 `_StrictNoEnv` + 阻断 `argparse.ArgumentParser`/`getopt.getopt` 下全路径（成功/退出码 `2`/失败/`--help`/`-h`）0 次 `os.environ` 读取；精确验证全部退出码 `0`（`succeeded`/`degraded`）、`2`（`skipped_locked`/`blocked_by_citation_gate`）、`1`（`blocked_corrupt_lock`/`failed_network`/`failed_runtime`/参数与预检错误）；`--calendar-file` 互斥、工作区外隔离、1 MiB 限制与 BOM/重复键/非有限数拒绝通过；畸形/重复/未知/`--help --unknown`/`--workspace --help`/非 `str` 与 `_StrSub` 参数全部返回退出码 `1` 且零金丝雀回显；真实 `python -X utf8 -m market_intel` 子进程实测退出码 `0`/`2`/`1` 全通过（`test_09`）。 |

---

## 4. 非阻塞轻微观察（符合契约，不构成缺陷）

1. **`tests/ops/test_jobs.py` 未被 `./scripts/dev.ps1 test` 默认发现**：`tests/ops/` 目录无 `__init__.py`（与既有 `tests/ops/test_backup.py` 一致），`unittest discover -s tests` 发现顶层 `tests/test_*.py`（包含 `tests/test_batch57_ops01_qa.py`），`tests.ops.test_jobs` 通过定向命令显式覆盖。
2. **顶层 `--help` 列表**：与 Batch55/56 一致，3 条零 env 子命令位于 `cli.py` `main()` 前置纯 Python 分派，各子命令 `<cmd> --help` / `-h` 正常工作且 0 次 `os.environ` 读取。

---

## 5. 实际执行命令与真实测试结果（Round-2）

全部命令均使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，100% 离线执行、零真实网络与模型请求、零安装 Windows 任务、零触碰 `data/live`：

1. **Round-2 定向回归（独立 QA `test_batch57_ops01_qa` 9 项 + 作者 `tests.ops.test_jobs` 25 项 + 上游 `test_ops_scheduler`、`test_ops_session_runner`、`test_batch41_ops_scheduler_qa`、`test_batch46_ops_session_runner_qa`、`test_batch48_workspace_health_qa`、`test_batch53_rpt02_qa`）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:MARKET_INTEL_PYTHON = $py
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest test_batch57_ops01_qa tests.ops.test_jobs test_ops_scheduler test_ops_session_runner test_batch41_ops_scheduler_qa test_batch46_ops_session_runner_qa test_batch48_workspace_health_qa test_batch53_rpt02_qa -v
   ```
   - **真实结果**：`Ran 106 tests in 81.387s — OK`（**106 通过，0 跳过，0 失败，0 错误**，退出码 **`0`**）。

2. **Round-2 全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：`Ran 1062 tests in 310.908s — OK (skipped=4)`（**1058 通过，4 既有 Windows `os.symlink` 权限跳过，0 失败，0 错误**，退出码 **`0`**）。

---

## 6. 诚实未验证项（显式声明）

1. **真实 Windows 任务计划程序注册与七交易日连续运行观察**：本批全程离线且严格禁止调用 `schtasks.exe /Create` 注册或启用 OS 计划任务（`install-tasks.ps1` 仅实测默认 `-DryRun` 与非法参数拒绝）；真实 Windows 任务注册、盘前/盘后连续运行与真实断网/休眠恢复留待 `QA-02` 七交易日运行验收。
2. **Windows 原生符号链接权限**：当前非提权 Windows 会话无 `SeCreateSymbolicLinkPrivilege`，既有 4 项 `os.symlink` 测试跳过；本批已通过 `mklink /J` 对 Windows 实/悬空 NTFS 目录连接点在 `workspace`、`archive_root`、`archive_root/<report_id>`、`ops`、`ops/stale-locks`、`replay_dir` 与模板导出/核验路径完成等价实测。

---

## 7. 最终判定

- **`B57-OPS01-JOBS-STATUS-WINDOWS` 独立 QA Round-2 最终验收结论：`PASS`**。
- Round-1 阻塞缺陷 `B57-QA-01` 已彻底修复并经独立回归闭环验证，全部冻结契约、单实例锁与诚实失败记账、只读状态报告与安全 Markdown 渲染、Windows 模板防篡改与 PowerShell 5.1 `-File` 实测、零 `os.environ` 纯 Python CLI 及全量离线回归全部通过，零阻塞缺陷；可由主控推进 `B57-OPS01-JOBS-STATUS-WINDOWS`、`QA-B57` 及 `OPS-01` 状态结算。
