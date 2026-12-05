# OPS-01 锁保护双模板作业、状态报告与 Windows 任务模板契约 v0.1（`ops01-jobs-status-v0.1`）

- **状态**：冻结（Batch57 `B57-DESIGN` 权威契约）
- **所属任务**：推进 `OPS-01`（实现调度、锁与漏跑恢复，补齐 `G3` 运维层代码与手册）
- **上游依赖与基线**：
  - 严格复用 Batch41 `ops/scheduler.py` & `contracts/ops_schedule.py`（单实例锁 `ops/run.lock`、过期锁取证归档 `ops/stale-locks/`、只追加台账 `ops/runs.jsonl`、只读漏跑规划 `plan_missed_runs`、XML 模板渲染 `render_windows_task_template`）与 Batch52/53 `RPT-01`/`RPT-02`（`publish_dual_report` / `verify_published_dual_report`）。
  - 保持既有 `ops/scheduler.py`、`ops/session_runner.py`、`ops/workspace_health.py`、`contracts/ops_schedule.py`、`report/render.py` 与全部 Batch54–56 `review/` 代码 **100% 不变**。
  - 本批交付 `src/market_intel/ops/jobs.py`、`src/market_intel/ops/status.py`、`scripts/windows/`、`docs/operations.md`、`tests/ops/test_jobs.py` 及三条纯 Python 零 `os.environ` CLI。全程**离线确定性、零真实网络、零模型调用、不自动向 Windows 任务计划程序安装或启用任务、不落盘任何凭证**。

---

## 1. 通用校验与安全铁律

1. **纯内存校验与渲染**：全部纯契约校验器与 `render_ops_status_markdown` 零 I/O、零 `os.environ` 读取、绝不修改入参、错误消息绝不回显不可信值、文件系统路径或密钥。
2. **严格类型检查**：
   - 对象 `type(v) is dict` 且全部键 `type(k) is str`（拒绝子类、缺键、多键）；
   - 列表 `type(v) is list`；布尔 `type(v) is bool`；整数 `type(v) is int`（拒 `bool` 与 `int` 子类）；字符串 `type(v) is str` 且 UTF-8 可编码（拒孤立代理码点）；
   - ID、日期、UTC `Z` 时间戳、SHA-256 必须为纯 ASCII。
3. **路径与 Windows 链接防护**：
   - 全部路径参数经 `_safe_path` 与 `_linked(path)` 校验，拒绝 UNC（`\\server\share` / `//server/share`）、符号链接、Windows 实/悬空 NTFS 目录连接点；
   - `workspace` 与 `archive_root`（以及任何输入 JSON/overlay 路径）严禁互含重叠（`a.is_relative_to(b) or b.is_relative_to(a)`）；
   - SQLite 与状态只读路径严格零写入、零建目录、零改字节与 `mtime_ns`。

---

## 2. 三套冻结 Schema 与双向跨字段不变量

### 2.1 `ops-dual-job-result/0.1`（`validate_ops_dual_job_result`，位于 `src/market_intel/ops/jobs.py`，精确 **21 个顶层字段**）

1. `schema_version`：固定 `"ops-dual-job-result/0.1"`
2. `status`：`"succeeded" | "degraded" | "skipped_locked" | "blocked_corrupt_lock" | "blocked_by_citation_gate" | "failed_network" | "failed_runtime"`
3. `job_name`：`"pre_market" | "post_market"`（`SESSION_JOBS`）
4. `run_id`：纯 ASCII ops ID（`[A-Za-z0-9_-]{1,128}`）
5. `market_session_date`：纯 ASCII 合法公历 `YYYY-MM-DD`
6. `cutoff`：纯 ASCII UTC `Z`
7. `scheduled_for`：纯 ASCII UTC `Z` 或 `null`
8. `retrospective_catchup`：`bool`
9. `report_id`：纯 ASCII ops ID 或 `null`
10. `verified`：`bool`
11. `recorded_run`：`bool`
12. `lock_id`：纯 ASCII ops ID 或 `null`
13. `lock_released`：`bool`
14. `stale_lock_recovered`：`bool`
15. `recovered_stale_lock_id`：纯 ASCII ops ID 或 `null`
16. `archived_stale_lock`：非空相对路径字符串（形如 `ops/stale-locks/...json`，无控制字符与 `..`）或 `null`
17. `reason_code`：封闭枚举字符串：
    `{"normal_completion", "degraded_publication", "lock_held_active", "stale_lock_recovery_disabled", "lock_corrupt_manual_check_required", "citation_gate_blocked", "network_unreachable", "runtime_error"}`
18. `is_synthetic`：`bool`
19. `manifest_status`：`"published" | "degraded" | null`
20. `run_record`：已通过 `validate_ops_run_record` 校验的 `ops-run-record/0.1` 对象或 `null`
21. `network_called`：固定 `false`

**强制双向跨字段不变量**：
1. 成功发布类（`status in {"succeeded", "degraded"}`）**<=>** `report_id is not None` 且 `verified is True` 且 `manifest_status is not None`：
   - `status == "succeeded"` **<=>** `manifest_status == "published"` 且 `reason_code == "normal_completion"` 且 `is_synthetic is False` 且 `retrospective_catchup is False`；
   - `status == "degraded"` **<=>** `manifest_status == "degraded"` 且 `reason_code == "degraded_publication"`。
2. 锁占用与释放双向绑定：
   - `(lock_id is not None)` **<=>** `status in {"succeeded", "degraded", "blocked_by_citation_gate", "failed_network", "failed_runtime"}` **<=>** `lock_released is True`；
   - `stale_lock_recovered is True` => `lock_id is not None` 且 `recovered_stale_lock_id is not None` 且 `recovered_stale_lock_id != lock_id` 且 `archived_stale_lock is not None`；
   - `stale_lock_recovered is False` <=> `recovered_stale_lock_id is None` 且 `archived_stale_lock is None`。
3. 非发布态固定原因码：
   - `status == "skipped_locked"` <=> `reason_code in {"lock_held_active", "stale_lock_recovery_disabled"}`；
   - `status == "blocked_corrupt_lock"` <=> `reason_code == "lock_corrupt_manual_check_required"` 且 `recorded_run is False` 且 `run_record is None`；
   - `status == "blocked_by_citation_gate"` <=> `reason_code == "citation_gate_blocked"`；
   - `status == "failed_network"` <=> `reason_code == "network_unreachable"`；
   - `status == "failed_runtime"` <=> `reason_code == "runtime_error"`；
   - 非发布态均要求 `report_id is None`、`verified is False`、`manifest_status is None`、`is_synthetic is False`。
4. 台账记录一致性：
   - `(recorded_run is True)` **<=>** `(run_record is not None)` **<=>** `(status != "blocked_corrupt_lock")`；
   - 当 `run_record is not None` 时，其 `run_id`、`job_name`、`market_session_date`、`scheduled_for`、`report_id`、`lock_id`、`stale_lock_recovered`、`is_synthetic` 必须与外层逐项相等，且 `run_record["outcome"]` 映射为：
     - `succeeded` -> `"succeeded"`、`degraded` -> `"degraded"`、`skipped_locked` -> `"skipped_locked"`、`failed_network` -> `"failed_network"`、`blocked_by_citation_gate` / `failed_runtime` -> `"failed_runtime"`。

---

### 2.2 `ops-status-report/0.1`（`validate_ops_status_report`，位于 `src/market_intel/ops/status.py`，精确 **18 个顶层字段**）

1. `schema_version`：固定 `"ops-status-report/0.1"`
2. `evaluated_at`：纯 ASCII UTC `Z`
3. `workspace_sha256`：64 位小写 hex
4. `read_only`：固定 `true`
5. `network_called`：固定 `false`
6. `model_called`：固定 `false`
7. `overall_status`：`"ok" | "attention_required" | "blocked_or_corrupt"`
8. `lock_state`：`"unlocked" | "active" | "expired" | "corrupt"`
9. `total_runs`：非负 `int`
10. `counts_by_outcome`：精确 5 键（`degraded`、`failed_network`、`failed_runtime`、`skipped_locked`、`succeeded`），值均为非负 `int` 且和 `== total_runs`
11. `stale_locks_archived_count`：非负 `int`
12. `missed_slots_count`：非负 `int`
13. `recent_failure_runs_count`：非负 `int`
14. `lock_conflict_runs_count`：非负 `int`
15. `last_run_by_job`：字典（键为 `JOB_NAMES` 子集，每项精确 5 键：`run_id`、`market_session_date`、`outcome`、`finished_at`、`report_id`）
16. `recovery_plan`：已通过 `validate_ops_recovery_plan` 校验的 `ops-missed-run-plan/0.1` 对象或 `null`
17. `attention_codes`：严格升序去重字符串列表，元素取自封闭集合：
    `{"lock_corrupt", "lock_expired", "missed_runs_present", "network_failures_present", "runtime_failures_present", "lock_conflicts_present", "no_runs_recorded"}`
18. `status_sha256`：64 位小写 hex，等于去掉 `status_sha256` 后的 `payload_sha256(report)`。

**强制双向跨字段不变量**：
1. `recent_failure_runs_count == counts_by_outcome["failed_network"] + counts_by_outcome["failed_runtime"]`；
2. `lock_conflict_runs_count == counts_by_outcome["skipped_locked"]`；
3. `missed_slots_count == (0 if recovery_plan is None else recovery_plan["missed_slots"])`；若 `recovery_plan is not None`，`recovery_plan["evaluated_at"] == evaluated_at`；
4. `total_runs == 0` <=> `last_run_by_job == {}`；
5. `attention_codes` **完全确定性双向推导**：
   - `"lock_corrupt"` in `attention_codes` <=> `lock_state == "corrupt"`；
   - `"lock_expired"` in `attention_codes` <=> `lock_state == "expired"`；
   - `"missed_runs_present"` in `attention_codes` <=> `missed_slots_count > 0`；
   - `"network_failures_present"` in `attention_codes` <=> `counts_by_outcome["failed_network"] > 0`；
   - `"runtime_failures_present"` in `attention_codes` <=> `counts_by_outcome["failed_runtime"] > 0`；
   - `"lock_conflicts_present"` in `attention_codes` <=> `lock_conflict_runs_count > 0`；
   - `"no_runs_recorded"` in `attention_codes` <=> `total_runs == 0`；
6. `overall_status` 双向推导：
   - `overall_status == "blocked_or_corrupt"` <=> `"lock_corrupt"` in `attention_codes`；
   - `overall_status == "attention_required"` <=> `"lock_corrupt"` not in `attention_codes` 且 `len(attention_codes) > 0`；
   - `overall_status == "ok"` <=> `attention_codes == []`。

---

### 2.3 `ops-windows-template-bundle/0.1`（`validate_windows_template_bundle`，位于 `src/market_intel/ops/jobs.py`，精确 **12 个顶层字段**）

1. `schema_version`：固定 `"ops-windows-template-bundle/0.1"`
2. `bundle_version`：固定 `"ops01-windows-templates/0.1"`
3. `workspace_rel`：纯安全相对路径（如 `"data/live"`）
4. `archive_rel`：纯安全相对路径（如 `"out/dual-reports"`，且与 `workspace_rel` 不重叠）
5. `pre_market_local`：合法 `HH:MM`（默认 `"08:30"`）
6. `post_market_local`：合法 `HH:MM`（默认 `"16:30"`，严格晚于 `pre_market_local`）
7. `installed_to_os`：固定 `false`
8. `auto_enabled`：固定 `false`
9. `contains_credentials`：固定 `false`
10. `read_only_safe_defaults`：固定 `true`
11. `files`：精确 4 键（`"pre_market_xml"`、`"post_market_xml"`、`"run_job_ps1"`、`"install_tasks_ps1"`），每项精确 3 键：`filename`（分别固定 `"pre_market.xml"`、`"post_market.xml"`、`"run-job.ps1"`、`"install-tasks.ps1"`）、`sha256`（64 位小写 hex）、`size_bytes`（正整数）
12. `bundle_sha256`：64 位小写 hex，等于去掉 `bundle_sha256` 后的 `payload_sha256(bundle)`。

---

## 3. 核心运行语义

### 3.1 `run_locked_dual_brief_job`（`src/market_intel/ops/jobs.py`）
1. **Pre-Lock 全量预检（失败零加锁、零写台账、零写归档）**：
   - 校验全部入参、路径安全（`_safe_path`、无 UNC/链接）、`workspace`（必须为既有目录）与 `archive_root` 不互含重叠、`report_id` 在 `archive_root` 下尚不存在且非链接、`ops/runs.jsonl` 完整性及 `run_id` 未冲突（冲突抛 `ValueError("ops_run_id_conflict")`）；
   - 若为 `store` 模式（`replay_dir is None`），确认 `workspace/market.db` 为常规非链接文件；若为 `extraction_overlay` 模式，确认 `replay_dir` 与 `result_path` 均不与 `archive_root` 重叠。
2. **单实例锁、重复触发与过期锁恢复**：
   - 调用 `acquire_run_lock`：
     - `blocked_corrupt_lock`：故障关闭，零归档、零写台账，返回 `status="blocked_corrupt_lock"`；
     - `locked` / `expired_lock_present`：零归档、零覆盖既有报告，追加 `outcome="skipped_locked"` 记录至 `ops/runs.jsonl`，返回 `status="skipped_locked"`；
     - 获取成功（含过期锁原子归档取证）：进入执行并在 `finally` 中**保证释放 `held_lock_id`**。
3. **诚实执行、断网/失败记录与验证**：
   - `simulate_network_failure=True`：不调用 `publish_dual_report`，如实记录 `outcome="failed_network"`（`reason_codes` 含 `"network_unreachable"`），返回 `status="failed_network"`；
   - 否则调用 `publish_dual_report(...)`（`retrospective=retrospective_catchup`）：
     - 若被引用门禁拦截（`status == "blocked_by_citation_gate"`）：零归档写入，如实记录 `outcome="failed_runtime"`，返回 `status="blocked_by_citation_gate"`；
     - 若发布成功：立即执行只读 `verify_published_dual_report(archive_root, report_id)`，核验通过后按 `manifest["status"]` 映射 `succeeded` 或 `degraded`（`degraded` 原因码严格映射到 `DEGRADED_REASONS`）写入 `ops/runs.jsonl`；
     - 若发布或核验抛错：如实记录 `outcome="failed_runtime"`，绝不静默报告成功！

### 3.2 `build_ops_status_report` 与 `render_ops_status_markdown`（`src/market_intel/ops/status.py`）
- `build_ops_status_report(workspace, *, now_utc=None, scheduled_dates=None, display_timezone="Asia/Shanghai", pre_market_local="08:30", post_market_local="16:30")`：
  - 严格只读（绝不创建 `ops/` 或任何文件，零 `os.environ`）；
  - 复用 `read_ops_status` 与（当 `scheduled_dates is not None` 时）`plan_missed_runs`，推导 `attention_codes`、`overall_status` 与 `status_sha256`，经 `validate_ops_status_report` 自检返回；
- `render_ops_status_markdown(report)`：纯内存确定性 LF Markdown，完整展示总体状态、锁状态、各结果计数、漏跑槽位与建议补跑命令、明确声明离线只读且不隐瞒断网/失败/漏跑缺口，严格转义并脱敏。

### 3.3 `export_windows_task_templates` 与 `verify_windows_task_templates`（`src/market_intel/ops/jobs.py`）
- `export_windows_task_templates(destination_dir, *, workspace_rel="data/live", archive_rel="out/dual-reports", pre_market_local="08:30", post_market_local="16:30")`：
  - 原子非覆盖输出 5 文件（`pre_market.xml`、`post_market.xml`、`run-job.ps1`、`install-tasks.ps1`、`manifest.json`）至新建目录（若目标已存在或为链接直接报错 `ops_template_destination_exists`）；
  - XML 使用 `render_windows_task_template` 生成（`<Enabled>false</Enabled>`、`IgnoreNew`、`StartWhenAvailable=true`、`%MARKET_INTEL_PYTHON%`）；
  - `run-job.ps1` 调用 `ops-run-dual-brief` 且显式剥离/不嵌入任何密钥；
  - `install-tasks.ps1` 默认 `-DryRun` 仅打印审阅命令，必须显式传入 `-Apply` 才会调用 `schtasks` 且保持禁用态（绝不自动启用）；
- `verify_windows_task_templates(template_dir)`：严格只读（零写入、零 `os.environ`），校验目录内精确 5 文件、无链接/悬空连接点、校验 `manifest.json` 契约与哈希，并**确定性重新渲染全部 4 文件逐字节比对一致**！
- 仓库 `scripts/windows/` 提交一组由 `export_windows_task_templates` 生成的标准默认模板（`workspace_rel="data/live"`, `archive_rel="out/dual-reports"`, `08:30`/`16:30`），并在测试中以 `verify_windows_task_templates` 核验逐字节一致。

---

## 4. CLI 子命令（纯 Python 参数循环，零 `argparse` / 零 `getopt` / 零 `os.environ` 读取）

在 `src/market_intel/cli.py` `main()` 前置分派中新增 3 条子命令（均拒绝 UNC、链接、重复 flag、未知参数、BOM/重复 JSON 键/`NaN`/`Infinity`）：

1. **`ops-run-dual-brief`**：
   ```powershell
   python -m market_intel ops-run-dual-brief --workspace <dir> --archive-dir <dir> --job <pre_market|post_market> --session-date <YYYY-MM-DD> --cutoff <UTC_Z> --run-id <id> --report-id <id> [--scheduled-for <UTC_Z>] [--display-timezone <IANA>] [--market-data-as-of <UTC_Z>] [--supersedes <id>] [--include-synthetic] [--retrospective-catchup] [--ttl-seconds <int>] [--now <UTC_Z>] [--lock-id <id>] [--no-recover-expired] [--simulate-network-failure] [--replay-dir <dir> --extraction-result <file> [--support-review <file>]]
   ```
   - 输出规范 `ops-dual-job-result/0.1` JSON；退出码：
     - `0`：`status in {"succeeded", "degraded"}`
     - `2`：`status in {"skipped_locked", "blocked_by_citation_gate"}`
     - `1`：`status in {"blocked_corrupt_lock", "failed_network", "failed_runtime"}` 或参数/预检错误（参数错误输出安全 stderr JSON，`reason = "ops_job_invalid"`）。
2. **`ops-status-report`**（严格只读）：
   ```powershell
   python -m market_intel ops-status-report --workspace <dir> [--now <UTC_Z>] [--session-dates <d1,d2>] [--calendar-file <file>] [--display-timezone <IANA>] [--pre-market <HH:MM>] [--post-market <HH:MM>] [--format json|markdown]
   ```
   - `--session-dates` 与 `--calendar-file`（<= 1 MiB）互斥；`--format` 默认 `json`。退出码 `0` / `1`（stderr `reason = "ops_status_invalid"`）。
3. **`ops-windows-templates`**：
   ```powershell
   python -m market_intel ops-windows-templates --action <export|verify> --dir <dir> [--workspace-rel <rel>] [--archive-rel <rel>] [--pre-market <HH:MM>] [--post-market <HH:MM>]
   ```
   - `export` 导出并返回 `ops-windows-template-bundle/0.1`；`verify` 严格只读核验并返回 `ops-windows-template-bundle/0.1`。退出码 `0` / `1`（stderr `reason = "ops_templates_invalid"`）。
