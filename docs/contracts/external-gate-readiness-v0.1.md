# 外部生产闸门预检与脱敏取证包契约（v0.1）

本文定义面向 `NLP-01 / G3`（DeepSeek 受控 `--live` smoke 与账单声明比对）与 `MKT-01 / G4`（授权上交所/深交所行情样本核对与二次取样比对）的两套只读、离线、零密钥泄漏契约及命令（隶属 **Batch49 / `B49-EXTERNAL-GATE-TOOLING`**）：

1. **`external-gate-preflight/0.1`**（CLI：`gate-readiness-preflight`）—— 真实外发或授权样本导入前的统一只读就绪预检；
2. **`external-gate-evidence/0.1`**（CLI：`assemble-gate-evidence`）—— 受控实测后的统一脱敏取证包汇总与确定性 Markdown 渲染。

---

## 1. 全局安全与诚实边界

1. **绝不触发隐式实网调用或写盘**：
   - `gate-readiness-preflight` 与 `assemble-gate-evidence` 均**严格只读**，绝不调用 `DeepSeekTransport`、绝不联网、绝不创建/修改 `llm-state.db`、`llm-binding.json`、`market.db` 或任何 SQLite `-wal`/`-shm`/`-journal` 辅助文件。
2. **环境变量与密钥严格零泄漏**：
   - `gate-readiness-preflight` 默认 `check_key_env=False`（完全不读取 `os.environ`）；
   - 仅当显式传入 `--check-key-env`（或 API `check_key_env=True`）时，才对 `DEEPSEEK_API_KEY` 做**存在性与格式校验**（ASCII、`1..4096`、无空白/控制字符），输出仅包含布尔字段 `key_env_present` 与 `key_format_valid`——**严禁在任何输出、错误消息或日志中出现密钥值、前后缀、哈希或精确长度**；
   - `assemble-gate-evidence` 永不读取 `DEEPSEEK_API_KEY`。
3. **原始路径、供应商原 ID 与授权行情行零泄漏**：
   - 两份 JSON 报告与 Markdown 视图均**严禁输出本机文件系统路径、用户名、供应商原始响应 ID、原始 HTTP 头/响应体、或授权 OHLC 价格明细行**；
   - 工作区仅以 `workspace_sha256`（规范化路径的 64 位小写 SHA-256）标识。
4. **SQLite 只读头预检**：
   - 读取 `llm-state.db` 前必须检查非符号链接、非空、头部 100 字节合法非 WAL（第 18–19 字节非 `\x02`）且不存在 `-wal`/`-shm`/`-journal` 辅助文件，防止只读连接生成 `-shm` 副作用。
5. **诚实状态声明（绝不提前放行生产切换或账单认证）**：
   - `external-gate-preflight/0.1` 固定包含 `read_only=true`、`network_called=false`、`model_called=false`；
   - `external-gate-evidence/0.1` 固定包含 `read_only=true`、`network_called=false`、`model_called=false`、`invoice_verified=false`、`settlement_allowed=false`、`switch_allowed=false`。

---

## 2. 契约一：`external-gate-preflight/0.1`

校验函数 `validate_external_gate_preflight(payload)` 位于 `src/market_intel/contracts/external_gates.py`（纯函数、零 I/O、不修改入参）。

### 2.1 顶层精确字段

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定为 `"external-gate-preflight/0.1"` |
| `evaluated_at` | UTC `Z` 时间戳 |
| `budget_day_utc` | 严格 ASCII 日历日期 `YYYY-MM-DD`（等于 `evaluated_at[:10]`） |
| `workspace_sha256` | 64 位小写十六进制 SHA-256 |
| `read_only` | 固定为 `true` |
| `network_called` | 固定为 `false` |
| `model_called` | 固定为 `false` |
| `overall_ready` | 布尔值（所有已评估轨道均就绪且至少评估了一条轨道时为 `true`，否则为 `false`） |
| `nlp01_deepseek` | 精确子对象（见 §2.2） |
| `mkt01_market` | 精确子对象（见 §2.3） |
| `reason_codes` | 去重枚举数组（见 §2.4） |

### 2.2 `nlp01_deepseek` 精确字段

- `evaluated`: 布尔值（是否执行了 `NLP-01` 轨道预检）
- `ready_for_controlled_smoke`: 布尔值（`evaluated == False` 时必为 `false`；`evaluated == True` 时当且仅当 `blocking_reasons == []` 为 `true`）
- `provider`: 固定 `"deepseek"`
- `model`: 固定 `"deepseek-flash"`（与 `DeepSeekTransport` 当前校验白名单一致）
- `isolated_backup_marker_present`: 布尔值（`ledger-backup-manifest.json` 是否存在）
- `ledger_status`: `"not_evaluated"` | `"uninitialized"` | `"bound_ok"` | `"unbound"` | `"unsupported_journal_mode"` | `"binding_error"` | `"symlink_forbidden"`
- `ledger_id`: 可空 `ledger_[0-9a-f]{32}`（仅 `bound_ok` 或 `unbound` 可非空；`bound_ok` 必非空）
- `key_env_checked`: 布尔值（仅 `--check-key-env` 启用且 `evaluated == True` 时为 `true`）
- `key_env_present`: 可空布尔值（`key_env_checked == False` 时为 `null`）
- `key_format_valid`: 可空布尔值（`key_env_checked == False` 时为 `null`；`key_env_present == False` 时为 `false`）
- `budget`: 精确子对象（`evaluated == False` 或 `ledger_status != "bound_ok"` 时各项为默认上限与 0 消耗，`currency="CNY"`）：
  - `currency`: `"CNY"`
  - `daily_cap_micro_units`: 固定 `10000000`
  - `daily_token_cap`: 固定 `100000`
  - `consumed_micro_units`: 非负整数（`day == budget_day_utc` 的 `succeeded` 用 `charged_cost`，`pending`/`failed` 用 `reserved_cost` 求和）
  - `remaining_micro_units`: 非负整数（`max(0, daily_cap_micro_units - consumed_micro_units)`）
  - `consumed_tokens`: 非负整数（`succeeded` 用 `charged_tokens`，`pending`/`failed` 用 `reserved_tokens` 求和）
  - `remaining_tokens`: 非负整数（`max(0, daily_token_cap - consumed_tokens)`）
  - `day_pending_calls`: 非负整数
  - `day_failed_calls`: 非负整数
  - `day_succeeded_calls`: 非负整数
- `blocking_reasons`: 去重排序枚举数组，允许码：
  - `"isolated_restore_not_live"`（存在 `ledger-backup-manifest.json`）
  - `"ledger_symlink_forbidden"`
  - `"ledger_unsupported_journal_mode"`
  - `"ledger_binding_error"`
  - `"ledger_unbound_adoption_required"`（`ledger_status == "unbound"`）
  - `"ledger_not_initialized"`（`ledger_status == "uninitialized"`，需先显式 `ledger-bind`）
  - `"ledger_schema3_required"`（schema 版本非 3）
  - `"key_env_not_checked"`（`key_env_checked == False` 时作为显式阻塞原因，防止未检密钥宣称就绪）
  - `"deepseek_key_missing"`（`key_env_present == False`）
  - `"deepseek_key_format_invalid"`（`key_env_present == True` 且 `key_format_valid == False`）
  - `"daily_budget_exhausted"`（`remaining_micro_units == 0` 或 `remaining_tokens == 0`）
  - `"pending_calls_present"`（当日存在未决 `pending` 调用）

### 2.3 `mkt01_market` 精确字段

- `evaluated`: 布尔值（是否传入了 `MKT-01` 日历或样本输入）
- `ready_for_sample_acceptance`: 布尔值（`evaluated == False` 时必为 `false`；`evaluated == True` 时当且仅当 `blocking_reasons == []` 且 `sample_audit_status == "complete"` 为 `true`）
- `exchange`: 可空 `"SSE"` | `"SZSE"`（`evaluated == True` 时必非空）
- `symbol`: 可空合法证券代码（`000000.SH` / `000000.SZ`）
- `start_date`: 可空严格 ASCII `YYYY-MM-DD`
- `end_date`: 可空严格 ASCII `YYYY-MM-DD`
- `calendar_status`: `"not_evaluated"` | `"valid"` | `"invalid"`
- `calendar_snapshot_sha256`: 可空 64-hex（仅 `calendar_status == "valid"` 非空）
- `sample_audit_status`: `"not_evaluated"` | `"complete"` | `"incomplete"` | `"invalid"`
- `response_sha256`: 可空 64-hex（仅提供样本且读取成功时非空）
- `blocking_reasons`: 去重排序枚举数组，允许码：
  - `"calendar_invalid"`
  - `"sample_not_provided"`
  - `"sample_invalid"`
  - `"sample_coverage_incomplete"`
- `remaining_acceptance_gaps`: 固定排序枚举数组（`evaluated == True` 时必含 `["actual_session_open_arrival_semantics", "historical_revision_retention_terms", "live_license_scope_signoff"]`；`evaluated == False` 时为空数组 `[]`）。

### 2.4 `reason_codes` 精确派生规则

- 必含：`"read_only_preflight"`、`"no_network_calls"`
- 若 `nlp01_deepseek.evaluated`: 必含 `"nlp01_evaluated"`
- 若 `mkt01_market.evaluated`: 必含 `"mkt01_evaluated"`
- 按 `overall_ready`: `true` → `"preflight_ready"`；`false` → `"preflight_blocked"`

---

## 3. 契约二：`external-gate-evidence/0.1`

校验函数 `validate_external_gate_evidence(payload)` 位于 `src/market_intel/contracts/external_gates.py`。

### 3.1 顶层精确字段

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定为 `"external-gate-evidence/0.1"` |
| `assembled_at` | UTC `Z` 时间戳 |
| `workspace_sha256` | 可空 64-hex（提供 `nlp01` 证据时必非空） |
| `read_only` | 固定为 `true` |
| `network_called` | 固定为 `false` |
| `model_called` | 固定为 `false` |
| `invoice_verified` | 固定为 `false` |
| `settlement_allowed` | 固定为 `false` |
| `switch_allowed` | 固定为 `false` |
| `nlp01_evidence` | 可空对象（见 §3.2） |
| `mkt01_evidence` | 可空对象（见 §3.3） |
| `reason_codes` | 去重枚举数组（至少含 `"read_only_evidence_assembly"`、`"no_raw_secrets_or_paths"`，按实际附 `"nlp01_evidence_included"`、`"nlp01_receipt_compared"`、`"mkt01_evidence_included"`、`"mkt01_revision_compared"`） |

约束：`nlp01_evidence` 与 `mkt01_evidence` 至少有一项非空。

### 3.2 `nlp01_evidence`（非空时精确字段）

由 `inspect_model_call` + `preflight_provider_evidence`（+ 可选 `compare_provider_receipt`）纯只读组装，严格脱敏：
- `ledger_id`, `call_id`, `call_status`, `provider`, `model`, `budget_day_utc`, `currency`
- `started_at`, `finished_at`（可空 UTC `Z`）
- `input_tokens`（可空非负 int）, `output_tokens`（可空非负 int）
- `reserved_cost_micro_units`, `charged_cost_micro_units`（可空非负 int）
- `correlation_status`, `response_id_sha256`（可空 64-hex）
- `evidence_gaps`（来自 `provider-evidence-preflight/0.1` 的排序列表）
- `receipt_comparison`: 可空对象（仅传入 `--receipt-claim` 时非空）：
  - `claim_sha256`（传入声明文件原始字节 SHA-256）
  - `status`（固定 `"unverified_comparison"`）
  - `missing_local_fields`（列表）
  - `mismatched_fields`（列表）
  - `amount_comparison`（`"configured_estimate_only"` | `"not_comparable_currency_mismatch"`）

### 3.3 `mkt01_evidence`（非空时精确字段）

由 `audit_sse_index_sample` / `audit_szse_index_sample`（+ 可选 `compare_index_samples`）纯只读组装，**零 OHLC 明细行**：
- `exchange`（`"SSE"` | `"SZSE"`）, `symbol`, `start_date`, `end_date`, `calendar_id`
- `calendar_snapshot_sha256`, `response_sha256`
- `coverage_status`（`"complete"` | `"incomplete"`）
- `expected_sessions_count`, `observed_sessions_count`, `missing_sessions_count`, `duplicate_sessions_count`, `unexpected_sessions_count`（均为非负整数）
- `scope_diagnostics`: `{"outside_requested_range": [...], "inside_range_not_scheduled": [...]}`
- `revision_comparison`: 可空对象（仅传入 `--sample-after-file` 时非空）：
  - `after_response_sha256`（64-hex）
  - `status`（`"unchanged"` | `"changed"` | `"coverage_incomplete"`）
  - `changed_sessions_count`（非负整数；`coverage_incomplete` 时为 `0`）
  - `changed_dates`（排序日期列表；`coverage_incomplete` 时为 `[]`）

---

## 4. 本地命令（CLI）

```powershell
# 1. 只读预检 NLP-01（显式检查 DEEPSEEK_API_KEY 存在性与格式，绝不输出值）
python -m market_intel gate-readiness-preflight --workspace data/live --check-key-env

# 2. 只读预检 MKT-01 授权上交所样本（可与 --check-key-env 同次联合执行）
python -m market_intel gate-readiness-preflight --workspace data/live --market-exchange SSE --calendar-file config/sse-2026-scheduled-days.example.json --sample-file out/sse-sample.json --symbol 000300.SH --start-date 2026-10-07 --end-date 2026-10-09

# 3. 只读组装脱敏实测取证包（Markdown 视图，零密钥/零路径/零 OHLC 明细）
python -m market_intel assemble-gate-evidence --workspace data/live --call-id call_<32hex> --receipt-claim out/receipt-claim.json --format markdown
```

**CLI 退出码契约**：
- `gate-readiness-preflight`：`overall_ready == True` → `0`；`overall_ready == False` → `2`；参数/路径/UNC/符号链接错误 → `1`（空 stdout + JSON stderr）。
- `assemble-gate-evidence`：成功 → `0`；参数/校验/缺失/路径/WAL/符号链接错误 → `1`（空 stdout + JSON stderr）。
