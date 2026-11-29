# Batch48 独立验收记录（QA-B48）

- **审查任务**：`QA-B48`（独立对抗审查 `B48-WORKSPACE-HEALTH-AUDIT`：工作区只读健康体检契约 `ops-workspace-health/0.1`、审计实现 `ops-workspace-audit` 及离线端到端纵贯故障矩阵 `QA-01`）
- **审查日期**：2026-11-29
- **契约版本**：`ops-workspace-health/0.1`（`docs/contracts/ops-workspace-health-v0.1.md`）、`report-manifest/0.1`、`session-brief-manifest/0.1`、`session-brief-conflicts/0.1`、`ops-lock/0.1`、`ops-run-record/0.1`、`ops-missed-run-plan/0.1`
- **最终验收结论**：**PASS（两轮独立 QA 闭环完成：第一轮在 `src/market_intel/contracts/workspace_health.py` 中检出 5 类契约校验绕过缺陷 / 12 项对抗子用例退回修复；第二轮核查修复精准到位、QA 独占文件未被改动，定向 52 项全过、全量 808 项离线回归 804 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **独立 QA 测试文件**：`tests/test_batch48_workspace_health_qa.py`（16 个对抗测试方法，含 Windows 真实 `mklink /J` 目录连接点、双库 SQLite 预检、`DEEPSEEK_API_KEY` 隔离与 12 项契约绕过对抗子用例；两轮全程严格遵守写入边界，未修改 `src/market_intel/**`、`tests/test_workspace_health.py`、`tests/integration/**`、`docs/contracts/**`、`docs/operations-runbook-offline-v0.1.md`、`collaboration/task-board.json` 或 `docs/ACTIVE_CONTEXT.md`）。

---

## 一、两轮实测命令与真实结果

使用本机经验证的 Python 解释器：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

### 第一轮（初审 — FAIL，检出 5 类纯校验器绕过缺陷）

1. **定向回归（独立 QA 16 项 + 作者 `test_workspace_health` 15 项 + E2E 4 项 + `test_ops_session_runner` 6 项 + `test_session_brief_conflicts` 11 项）**：
   - 命令：`& $py -X utf8 -m unittest test_batch48_workspace_health_qa test_workspace_health integration.test_offline_e2e_fault_matrix test_ops_session_runner test_session_brief_conflicts -v`
   - **真实结果**：共运行 **52** 项，耗时 **28.654s**，退出码 **1**（`FAILED (failures=12)`；51/52 测试方法通过，0 跳过，0 错误；唯一失败方法为 `test_adversarial_validator_bypasses_contradictory_component_states_must_fail` 下 12 项契约绕过对抗子用例）。
2. **全量离线回归**：
   - 命令：`$env:MARKET_INTEL_PYTHON=$py; powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test`
   - **真实结果**：共运行 **808** 项，耗时 **215.005s**，退出码 **1**（`FAILED (failures=12, skipped=4)`；既有 792 项 + 新 QA 15 项全部通过，4 项既有 Windows 符号链接权限跳过，0 错误）。

### 第二轮（终验 — PASS，全部 5 类缺陷修复闭环且全绿通过）

1. **文件所有权与修复范围核查**：
   - 确认 `tests/test_batch48_workspace_health_qa.py`（`LastWriteTime: 2026/11/29 17:42:46`）与 `docs/verification/batch-48-review.md`（`LastWriteTime: 2026/11/29 17:48:03`）在 Codex 修复轮次中**未被修改**；
   - 逐行审查 `src/market_intel/contracts/workspace_health.py`（`LastWriteTime: 2026/11/29 17:56:26`，314 行），确认 5 类校验绕过缺陷全部精准修复且不破坏任何合法体检报告。

2. **定向回归（独立 QA 16 项 + 作者 15 项 + E2E 4 项 + `test_ops_session_runner` 6 项 + `test_session_brief_conflicts` 11 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:PYTHONPATH = "src;tests"
   $env:TEMP = "$PWD\out\test-temp"
   $env:TMP = "$PWD\out\test-temp"
   & $py -X utf8 -m unittest test_batch48_workspace_health_qa test_workspace_health integration.test_offline_e2e_fault_matrix test_ops_session_runner test_session_brief_conflicts -v
   ```
   - **真实结果**：共运行 **52** 项，**52 项通过、0 跳过、0 失败、0 错误**，耗时 **27.273s**，退出码 **0**。

3. **全量离线回归**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:MARKET_INTEL_PYTHON = $py
   powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：共运行 **808** 项，**804 项通过、4 项跳过**（均为既有 Windows `SeCreateSymbolicLinkPrivilege` 符号链接权限受限跳过）、**0 失败、0 错误**，耗时 **206.075s**，退出码 **0**。

---

## 二、第一轮 5 类缺陷修复与复验闭环核查

全部 5 类契约校验绕过均位于 `src/market_intel/contracts/workspace_health.py`，第二轮已逐项闭合：

1. **缺陷 1（高危 — 已修复并复验通过）：`raw_evidence.status == "corrupt"` / `reports.status == "corrupt"` 在零 findings 下被接受为 `healthy_offline_degraded`**
   - **修复核查**：`_validate_finding_triggers`（第 271–278 行）新增反向约束，`raw["status"] == "corrupt"` 必有 `missing_files` / `hash_mismatches` / `symlink_violations` 或 `"raw_evidence" in linked`；`reports["status"] == "corrupt"` 必有 `failed_reports` / `invalid_entries_count` 或 `"reports" in linked`，否则报 `corruption_evidence_required`。
   - **复验结果**：`raw_corrupt_with_healthy_overall`、`reports_corrupt_with_healthy_overall` 均准确抛 `ContractError`。
2. **缺陷 2（高危 — 已修复并复验通过）：`database.status != "ok"` 时仍接受 `raw_evidence.status == "ok"` 与 `reports.status == "ok"`**
   - **修复核查**：`_validate_raw_evidence`（第 118–120 行）与 `_validate_reports`（第 148–151 行）在 `database["status"] != "ok"` 时均拒绝 `status == "ok"`，报 `unavailable_database_mismatch`。
   - **复验结果**：`db_missing_but_raw_evidence_ok`、`db_missing_but_reports_ok` 均准确抛 `ContractError`。
3. **缺陷 3（中危 — 已修复并复验通过）：允许与组件状态矛盾的虚假 `workspace_symlink_detected`（含无文件组件 `recovery`）**
   - **修复核查**：`_validate_findings`（第 219–222 行）禁止 `component == "recovery"`；`_validate_finding_triggers`（第 261–269 行）强制 `database` 与 `llm_ledger` 的 `component in linked` 严格等价于 `status == "symlink_forbidden"`，且 `"raw_evidence" in linked` 禁止 `raw.status == "ok"`、`"reports" in linked` 要求 `reports.status == "corrupt"`（同时保留 `ops/stale-locks` 连接点兼容）。
   - **复验结果**：`spurious_symlink_on_healthy_{database, raw_evidence, reports, recovery, llm_ledger}` 全部 5 项均准确抛 `ContractError`。
4. **缺陷 4（中危 — 已修复并复验通过）：`recovery.status` 与 `ops.journal_status` 跨组件矛盾被放行**
   - **修复核查**：`_validate_recovery(recovery, ops)`（第 168–177 行）在 `recovery["evaluated"]` 为 `True` 时强制 `(status == "skipped_journal_corrupt") == (ops["journal_status"] in {"corrupt", "symlink_forbidden"})`，否则报 `journal_status_mismatch`。
   - **复验结果**：`recovery_skipped_journal_corrupt_when_journal_empty`、`recovery_ok_when_journal_corrupt` 均准确抛 `ContractError`。
5. **缺陷 5（中危 — 已修复并复验通过）：`llm_ledger.status == "bound_ok"` 允许 `ledger_id: null`**
   - **修复核查**：`_validate_ledger`（第 191 行）将 `_match(..., nullable=ledger["status"] != "bound_ok")`，要求 `"bound_ok"` 必含合法 `ledger_[0-9a-f]{32}`，同时兼容 `"unbound"` 可空与其他状态必为 `None`。
   - **复验结果**：`bound_ok_with_null_ledger_id` 准确抛 `ContractError`。

---

## 三、五大审查域终验摘要

| 审查域 | 状态 | 实测覆盖与核查结果 |
| --- | --- | --- |
| 1. 契约纯校验器（`validate_workspace_health_report`） | **通过** | 精确 14 顶层键与 8 类子对象键集合、全 30 处整数字段拒 `bool`/负数/浮点/字符串、12 种 `reason_codes` 组合、`overall_status` 与 `counts` 双向一致、`findings` 排序/去重/码表/合法 `target_id`、非法 `workspace_sha256`/UTC 时间戳/`read_only!=True`、零入参修改及错误消息零回显全部通过；上述 5 类（12 子用例）跨字段状态绕过已全部闭合。 |
| 2. 严格只读与双库 SQLite WAL/热日志/空文件预检 | **通过** | 对 `market.db` 与 `llm-state.db` 均实测 WAL（`\x02\x02`、`\x02\x01`、`\x01\x02`）、无效版本 `\x03\x03`、`-wal`/`-shm`/`-journal` 侧车、0 字节、16 字节、99 字节与 100 字节垃圾文件：全部在连接前拦截（`sqlite3.connect` 0 调用）、零侧车创建、字节与 `mtime_ns` 零变更；空工作区与极简工作区审计零新建文件或目录；注入 `DEEPSEEK_API_KEY`、含空格/`#`/`%25`/中文路径、正文/标题/引文/URL 金丝雀及 `check_workspace_ledger["ledger"]` 原始路径，JSON/Markdown/stderr 零泄漏。 |
| 3. 多组件故障隔离与边界场景 | **通过** | 同步注入 8 类故障（原始证据缺失+1 字节篡改、session-brief `brief.md` 1 字节篡改、legacy `brief.html` 1 字节篡改、`.staging-xyz`、非法目录名+杂散文件、损坏 `run.lock`、损坏 `runs.jsonl`、残留 3 类临时锁、损坏 `llm-binding.json`）后体检不崩溃、精确产出全部排序去重 finding、退出码 `3` 且工作区零变更；`market.db` 缺失时 `raw_evidence` 跳过、`reports` 仍核查目录非法项与 `.staging-*` 且 `ops`/`llm_ledger` 正常审计；多份 `session-brief`（含补版链 v1+v2+post_market）精确汇总 `direct_contradictions=4`、`prior_revision_contradictions=2`；`ops` 活跃锁/跨工作区锁/重复 `run_id`/`failed_runtime` 及 `llm_ledger` 全部 6 种状态均准确。 |
| 4. CLI 退出码、Markdown 确定性与 Windows 路径/连接点安全 | **通过** | CLI 退出码精确覆盖 `0`/`2`/`3`/`1`（含不存在目录、文件冒充目录、UNC `\\server\share\ws` 与 `//server/share/ws`、非法 `--now`/`--display-timezone`/`--session-dates`/`--calendar-file`、超 256KiB 日历、JSON 数组日历、`pre >= post`）；真实 Windows `mklink /J` 目录连接点覆盖工作区自身与祖先（退出码 `1`、空 stdout、固定 JSON stderr）以及 10 类内部组件（`raw/`、`raw/<sha>.txt`、`reports/`、`reports/<id>`、`reports/<id>/brief.md`、`ops/`、`ops/stale-locks`、`market.db`、`llm-state.db`、`llm-binding.json`，均退出码 `3` 且绝不跟踪连接点）；`render_workspace_health_markdown` 首步校验契约、零 I/O（打桩 `open`/`Path.open`/`sqlite3.connect` 实测）且 100% 确定性。 |
| 5. `tests/integration/test_offline_e2e_fault_matrix.py` 独立复核 | **通过** | 逐行审查全部 4 项 E2E 测试（多日入库+补版链+1 微秒防前视；锁争用 `skipped_locked` -> 过期锁归档恢复 -> 补跑闭环；`backup`/`verify-backup`/`restore`/`replay-session-brief` 字节哈希一致+审计恢复目录；4 类故障注入精准定位+WAL 零侧车），均经真实 CLI 端到端执行、无 Mock 捷径、无同义反复断言，且每步体检均核验文件字节与 `mtime_ns` 零变化。 |

---

## 四、未验证项与交接

- 本次独立验收覆盖离线工作区完整性、双模板简报、冲突谱系、单实例锁/台账、排班漏跑与账本绑定的只读联合预检及离线端到端纵贯故障矩阵。
- 真实联网来源覆盖、真实 DeepSeek API 账单结算、授权行情源与真实 7 交易日 Windows 计划任务运行仍待对应外部闸门解锁。
- **`B48-WORKSPACE-HEALTH-AUDIT` 已满足独立 QA 验收要求（PASS）**，可由主控将 `B48-WORKSPACE-HEALTH-AUDIT` 与 `QA-B48` 更新为 `done`、刷新 `docs/ACTIVE_CONTEXT.md` 并统一归档发布。
