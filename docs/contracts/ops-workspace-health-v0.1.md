# 工作区只读健康体检与发布前预检契约（v0.1）

本文定义 `ops-workspace-health/0.1` 契约及只读命令行入口 `ops-workspace-audit`（面向任务板 `OPS-01` / `OPS-02` / `QA-01` 的离线纵贯体检与预检，隶属 **Batch48 / `B48-WORKSPACE-HEALTH-AUDIT`**）。

本能力在单次**严格只读**调用中综合核查数据库完整性、原始证据哈希闭包、全部已发布报告（含既有 `report-manifest/0.1` 与双模板 `session-brief-manifest/0.1` 及冲突谱系）、运维锁与运行台账、可选排班漏跑与可选模型账本绑定，输出确定性、脱敏、可机检的健康报告。本能力纯离线运行，不触发任何网络请求、模型调用、任务计划安装或文件写入。

---

## 1. 核心不变量与安全边界

1. **全程严格只读**：
   - 严禁创建或修改工作区、`market.db`、`raw/`、`reports/`、`ops/`、`llm-state.db`、`llm-binding.json` 或任何 SQLite 辅助文件（`-wal` / `-shm` / `-journal`）。
   - 打开 `market.db`（及存在时的 `llm-state.db`）前必须执行头部与辅助文件预检：若为 WAL 模式（文件头第 18–19 字节含 `\x02`）、存在 `-wal`/`-shm`/`-journal` 辅助文件、文件为空或头不足 100 字节，**不得直接调用 `sqlite3.connect`**，应直接记录对应 `critical` finding，防止 SQLite 只读连接创建 `-shm` 或触发恢复写盘。
2. **路径与符号链接故障关闭**：
   - 传入非法工作区路径（UNC 路径 `\\server\share`、指向符号链接/NTFS 目录连接点或其祖先含符号链接、非目录、或目录不存在）属于调用前置错误，直接抛 `ValueError`（CLI 退出码 `1`，标准输出为空，标准错误输出固定 JSON）。
   - 工作区内部组件（`market.db`、`raw/`、`reports/`、`ops/`、`llm-state.db`、`llm-binding.json` 或其子项）若出现符号链接/目录连接点，直接记录 `critical` finding（`code="workspace_symlink_detected"`），不跟踪符号链接。
3. **故障隔离与完整汇报告警（不因单组件损坏掩盖其他问题）**：
   - 单个组件损坏（例如 `market.db` 缺失、`raw/` 哈希损坏、某份报告被篡改、`ops/run.lock` 损坏、`ops/runs.jsonl` 损坏、`llm-binding.json` 损坏）不得导致整份体检中途崩溃；应捕获为结构化 `findings` 条目并继续审计其余独立组件，最终统一返回 `overall_status="unhealthy"`。
4. **严格脱敏（零原始文本、零本机路径、零凭证泄漏）**：
   - JSON 报告（`ops-workspace-health/0.1`）仅输出 `workspace_sha256`（规范化工作区路径的 64 位小写 SHA-256）、合法 ID、枚举、UTC 时间戳、计数与固定 `finding.code`；
   - **严禁输出任何原始文件系统路径、用户名、文章标题/正文/引文、原始 URL、环境变量或 API Key**（特别注意：调用 `check_workspace_ledger` 返回的 `ledger` 原始路径字段必须丢弃，仅提取状态与 `ledger_id`）。
5. **诚实离线口径**：
   - `overall_status` 仅允许 `"healthy_offline_degraded"`、`"degraded_warnings"`、`"unhealthy"`，永不宣称 `"production_ready"`；
   - `reason_codes` 必含 `"read_only_audit"` 与 `"offline_audit_only"`。

---

## 2. 数据契约（`ops-workspace-health/0.1`）

`validate_workspace_health_report(payload)` 位于 `src/market_intel/contracts/workspace_health.py`，纯函数、零 I/O、不修改入参。

### 2.1 顶层精确字段

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定为 `"ops-workspace-health/0.1"` |
| `evaluated_at` | UTC `Z` 时间戳 |
| `workspace_sha256` | 64 位小写十六进制 SHA-256 |
| `read_only` | 固定为布尔值 `true` |
| `overall_status` | `"healthy_offline_degraded"` \| `"degraded_warnings"` \| `"unhealthy"` |
| `database` | 精确子对象（见 §2.2） |
| `raw_evidence` | 精确子对象（见 §2.3） |
| `reports` | 精确子对象（见 §2.4） |
| `ops` | 精确子对象（见 §2.5） |
| `recovery` | 精确子对象（见 §2.6） |
| `llm_ledger` | 精确子对象（见 §2.7） |
| `findings` | 按 `(severity_rank, component, code, target_id or "")` 升序排序的数组（`critical` 排在 `warning` 前，元素见 §2.8） |
| `counts` | 精确 2 键对象 `{"critical_findings": int, "warning_findings": int}`（与 `findings` 严格一致） |
| `reason_codes` | 去重枚举数组，与检查结果严格一致（见 §2.9） |

`overall_status` 必须与 `counts` 严格一致：
- `critical_findings > 0` ↔ `overall_status == "unhealthy"`
- `critical_findings == 0 and warning_findings > 0` ↔ `overall_status == "degraded_warnings"`
- `critical_findings == 0 and warning_findings == 0` ↔ `overall_status == "healthy_offline_degraded"`

### 2.2 `database` 精确字段

- `status`: `"ok"` | `"missing"` | `"unsupported_journal_mode"` | `"corrupt"` | `"symlink_forbidden"`
- `schema_version`: 可空正整数（`status == "ok"` 时必填 `1..5`，否则为 `null`）
- `integrity_check_ok`: 布尔值（`status == "ok"` 时必须为 `true`，否则为 `false`）
- `foreign_key_check_ok`: 布尔值（`status == "ok"` 时必须为 `true`，否则为 `false`）
- `raw_items_count`: 非负整数（`status != "ok"` 时为 `0`）
- `event_versions_count`: 非负整数（`status != "ok"` 时为 `0`）
- `evidence_count`: 非负整数（`status != "ok"` 时为 `0`）
- `receipts_count`: 非负整数（`status != "ok"` 时为 `0`）

### 2.3 `raw_evidence` 精确字段

- `status`: `"ok"` | `"skipped_database_unavailable"` | `"corrupt"`
- `checked_files`: 非负整数（当 `database.status == "ok"` 时等于数据库去重 `content_ref` 数）
- `missing_files`: 非负整数
- `hash_mismatches`: 非负整数
- `symlink_violations`: 非负整数
- 约束：`status == "ok"` 时 `missing_files == hash_mismatches == symlink_violations == 0`；`status == "skipped_database_unavailable"` 时四项计数均为 `0` 且 `database.status != "ok"`。

### 2.4 `reports` 精确字段

- `status`: `"ok"` | `"skipped_database_unavailable"` | `"corrupt"`
- `total_reports`: 非负整数（等于 `verified_legacy_reports + verified_session_briefs + failed_reports`）
- `verified_legacy_reports`: 非负整数（通过 `verify_report` 的 `report-manifest/0.1` 数量）
- `verified_session_briefs`: 非负整数（同时通过 `verify_session_brief` 与 `inspect_session_brief_conflicts` 的 `session-brief-manifest/0.1` 数量）
- `failed_reports`: 非负整数
- `failed_report_ids`: 按字典序排序的唯一合法 `report_id`（或经安全占位符/合法目录名，仅限合法 ID 或受控标签；非法目录名记录在 `findings` 且 `target_id=null`）数组，长度 `<= failed_reports`（精确要求：合法 report_id 全部列入，非法目录名记 `target_id=null`）
  - **简化冻结规则**：为保证精确相等不变量，`failed_report_ids` 仅记录合法报告目录名（满足 `[A-Za-z0-9_-]{1,128}`）并按字典序唯一排序；非法目录名或 `reports/` 非目录本身单列在 `invalid_entries_count`（非负整数）中，确保 `len(failed_report_ids) == failed_reports`！
- `invalid_entries_count`: 非负整数（`reports/` 中非目录、非法目录名或符号链接条目数；不计 `.staging-*`）
- `orphaned_staging_dirs_count`: 非负整数（`reports/` 下以 `.staging-` 开头的隐藏临时目录数；`> 0` 触发 `warning` finding `orphaned_report_staging_dir`）
- `session_brief_direct_contradictions`: 非负整数（全部已验真 `session-brief` 的 `counts.direct_contradictions` 之和）
- `session_brief_prior_revision_contradictions`: 非负整数（全部已验真 `session-brief` 的 `counts.prior_revision_contradictions` 之和，必须 `<= session_brief_direct_contradictions`）

### 2.5 `ops` 精确字段

- `lock_state`: `"unlocked"` | `"active"` | `"expired"` | `"corrupt"` | `"symlink_forbidden"`
- `journal_status`: `"ok"` | `"empty"` | `"corrupt"` | `"symlink_forbidden"`
- `total_runs`: 非负整数（`journal_status in {"empty", "corrupt", "symlink_forbidden"}` 时为 `0`）
- `counts_by_outcome`: 精确 5 键对象（`degraded`、`failed_network`、`failed_runtime`、`skipped_locked`、`succeeded`，五项之和等于 `total_runs`）
- `stale_locks_archived_count`: 非负整数
- `leftover_temp_locks_count`: 非负整数（`ops/` 下残留 `.lock-staging-*`、`.stale-recovery.lock`、`.runs-journal.lock` 文件数；`> 0` 触发 `warning` finding `leftover_ops_temp_lock`）

### 2.6 `recovery` 精确字段

- `evaluated`: 布尔值（仅当调用方传入 `scheduled_dates` 时为 `true`）
- `status`: `"not_evaluated"` | `"ok"` | `"missed_runs_detected"` | `"skipped_journal_corrupt"`
- `scheduled_slots_checked`: 非负整数（`not_evaluated` / `skipped_journal_corrupt` 时为 `0`）
- `completed_slots`: 非负整数
- `missed_slots`: 非负整数
- 约束：`scheduled_slots_checked == completed_slots + missed_slots`；`evaluated == False` ↔ `status == "not_evaluated"`；`status == "missed_runs_detected"` ↔ `evaluated == True and missed_slots > 0`。

### 2.7 `llm_ledger` 精确字段

- `status`: `"not_configured"` | `"bound_ok"` | `"unbound"` | `"unsupported_journal_mode"` | `"binding_error"` | `"symlink_forbidden"`
- `ledger_id`: 可空字符串（满足 `ledger_[0-9a-f]{32}`；仅在 `status in {"bound_ok", "unbound"}` 时允许非空，其余状态必须为 `null`）
- 严禁读取 `DEEPSEEK_API_KEY` 或任何外部环境变量。

### 2.8 `findings` 元素精确字段与允许错误码

每个 finding 精确包含 4 键：
- `severity`: `"critical"` | `"warning"`
- `component`: `"database"` | `"raw_evidence"` | `"reports"` | `"ops"` | `"recovery"` | `"llm_ledger"`
- `code`: 固定允许枚举（见下表）
- `target_id`: 可空字符串（合法 ID `^[A-Za-z0-9_.-]{1,128}$`，例如 `report_id` 或 `ledger_id`；严禁包含路径或原文）

| `code` | 默认 `severity` | `component` | 触发条件 |
| :--- | :--- | :--- | :--- |
| `workspace_symlink_detected` | `critical` | 对应受损组件 | 内部关键文件或目录为符号链接/目录连接点 |
| `database_missing` | `critical` | `database` | `market.db` 不存在 |
| `database_unsupported_journal_mode` | `critical` | `database` | `market.db` 为 WAL 模式或存在 `-wal`/`-shm`/`-journal` |
| `database_corrupt` | `critical` | `database` | 完整性/外键/schema 版本或读取失败 |
| `raw_evidence_missing` | `critical` | `raw_evidence` | DB 引用的 `raw/<sha256>.txt` 缺失 |
| `raw_evidence_hash_mismatch` | `critical` | `raw_evidence` | `raw/<sha256>.txt` 字节哈希不匹配或表记录非法 |
| `report_verification_failed` | `critical` | `reports` | 某报告目录校验失败（`target_id=report_id`） |
| `report_directory_invalid` | `critical` | `reports` | `reports/` 非目录或存在非法名称/非目录条目 |
| `orphaned_report_staging_dir` | `warning` | `reports` | `reports/` 下存在残留 `.staging-*` 目录 |
| `session_brief_contradictions_present` | `warning` | `reports` | 已验真双模板简报存在直接冲突证据（`direct_contradictions > 0`） |
| `ops_lock_corrupt` | `critical` | `ops` | `ops/run.lock` 损坏或跨工作区哈希不匹配 |
| `ops_lock_expired` | `warning` | `ops` | `ops/run.lock` 已过期但尚未恢复归档 |
| `ops_run_journal_corrupt` | `critical` | `ops` | `ops/runs.jsonl` 损坏或存在重复 `run_id` |
| `ops_recent_failures_present` | `warning` | `ops` | `ops/runs.jsonl` 中存在 `failed_runtime > 0` 或 `failed_network > 0` |
| `leftover_ops_temp_lock` | `warning` | `ops` | `ops/` 下存在残留 `.lock-staging-*`/`.stale-recovery.lock`/`.runs-journal.lock` |
| `missed_scheduled_runs` | `warning` | `recovery` | 已评估排班窗口内 `missed_slots > 0` |
| `llm_ledger_unbound` | `warning` | `llm_ledger` | 存在 `llm-state.db` 但缺少 `llm-binding.json` |
| `llm_ledger_unsupported_journal_mode` | `critical` | `llm_ledger` | `llm-state.db` 为 WAL 模式或存在辅助文件 |
| `llm_ledger_binding_error` | `critical` | `llm_ledger` | `llm-binding.json` 损坏或身份/路径不匹配 |

同一 `(severity, component, code, target_id)` 不得重复出现。

### 2.9 `reason_codes` 精确派生规则

- 必含：`"read_only_audit"`、`"offline_audit_only"`
- 按 `overall_status` 三选一：
  - `"healthy_offline_degraded"` → `"all_offline_checks_passed"`
  - `"degraded_warnings"` → `"warnings_require_attention"`
  - `"unhealthy"` → `"critical_integrity_failures"`
- 若 `recovery.evaluated == True`：必含 `"recovery_window_checked"`
- 若 `llm_ledger.status == "bound_ok"`：必含 `"llm_ledger_bound_offline"`

---

## 3. 本地命令（CLI：`ops-workspace-audit`）

```powershell
# 只读全面体检工作区（JSON 输出）
python -m market_intel ops-workspace-audit --workspace out/demo

# 指定确定性评估时间、排班日期列表与 Markdown 视图输出
python -m market_intel ops-workspace-audit --workspace out/demo --now 2026-11-06T09:00:00Z --session-dates 2026-11-06 --format markdown

# 指定 scheduled-session-snapshot/0.1 日历文件
python -m market_intel ops-workspace-audit --workspace out/demo --calendar-file calendar.json --now 2026-11-06T09:00:00Z
```

**CLI 退出码契约**：
- `0`：`overall_status == "healthy_offline_degraded"`
- `2`：`overall_status == "degraded_warnings"`
- `3`：`overall_status == "unhealthy"`
- `1`：命令行参数非法、时间/日期/日历文件非法、工作区不存在、UNC 路径或工作区符号链接/目录连接点（标准输出为空，标准错误输出固定 JSON）。

---

## 4. 未验证与边界说明

- 本契约覆盖离线工作区完整性、双模板简报、冲突谱系、单实例锁/台账、排班漏跑与账本绑定的只读联合预检。
- 真实联网来源覆盖、真实 DeepSeek API 账单结算、授权行情源与真实 7 交易日 Windows 计划任务运行仍待对应外部闸门解锁。
