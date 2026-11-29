# Codex 实现任务单：Batch49（`B49-EXTERNAL-GATE-TOOLING`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结、外部闸门解锁操作清单与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B49`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提**：
  - 如 Batch48（`PUBLISH-B48-task.md`）尚未推送至 GitHub `main`，请先按 `collaboration/codex/PUBLISH-B48-task.md` 仅按白名单提交并推送 Batch48，再在同一 `main` 基线上开展 Batch49 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/external-gate-readiness-v0.1.md`（**本批冻结权威契约，两套 schema 字段、跨字段双向不变量、退出码、只读与零泄漏规则严格以此为准**）
- `docs/external-gates-unlock-checklist-v0.1.md`（外部闸门操作清单）
- `docs/deepseek-smoke-runbook.md`、`docs/market/sample-audit-intake.md`
- `src/market_intel/llm/binding.py`、`src/market_intel/ops/model_calls.py`、`src/market_intel/ops/provider_preflight.py`、`src/market_intel/ops/provider_receipt.py`、`src/market_intel/ops/llm_backup.py`、`src/market_intel/ops/workspace_health.py`
- `src/market_intel/pipeline/market_sample_audit.py`、`src/market_intel/contracts/scheduled_sessions.py`
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件：

1. `src/market_intel/contracts/external_gates.py`（新建）
2. `src/market_intel/ops/external_gates.py`（新建）
3. `src/market_intel/cli.py`（仅新增 `gate-readiness-preflight` 与 `assemble-gate-evidence` 两个只读子命令，不得改动既有命令行为）
4. `tests/test_external_gates.py`（新建，单元、脱敏/密钥防护、只读与 CLI 测试）
5. `docs/development-status-plan-20261129-batch49.md`（新建，实现交接摘要，标明待 `QA-B49` 独立验收）
6. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B49-EXTERNAL-GATE-TOOLING` 更新为 `review` 并补充自测证据，**请勿将 `B49-EXTERNAL-GATE-TOOLING` 或 `QA-B49` 提前标为 `done`**）
7. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/llm/**`（特别是 `deepseek.py`、`client.py`、`binding.py`，保持 `"deepseek-flash"` 既有契约与测试 100% 不变）
- `src/market_intel/ops/model_calls.py`、`src/market_intel/ops/provider_preflight.py`、`src/market_intel/ops/provider_receipt.py`、`src/market_intel/ops/llm_backup.py`、`src/market_intel/ops/workspace_health.py`、`src/market_intel/ops/scheduler.py`、`src/market_intel/ops/session_runner.py`、`src/market_intel/ops/backup.py`
- `src/market_intel/pipeline/**`、`src/market_intel/report/**`
- `docs/contracts/external-gate-readiness-v0.1.md`、`docs/external-gates-unlock-checklist-v0.1.md`
- `tests/test_batch49_external_gates_qa.py`、`docs/verification/batch-49-review.md`（保留给独立 QA `QA-B49` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/external_gates.py`**：
   - 实现两个纯校验函数 `validate_external_gate_preflight(payload)` 与 `validate_external_gate_evidence(payload)`：
     - 零 I/O、不修改入参、错误消息绝不回显不可信值、路径或密钥；
     - 严格拒绝 `bool` 冒充 `int`（覆盖全部预算/计数/token 字段）；
     - 严格校验跨字段双向不变量（总结 Batch48 QA 经验，务必无绕过）：
       - `preflight`：`budget_day_utc == evaluated_at[:10]`；至少一条轨道 `evaluated == True`；`overall_ready == all(轨道就绪 for 已评估轨道)`；`nlp01_deepseek.ready_for_controlled_smoke == (evaluated and blocking_reasons == [])`；`blocking_reasons` 与 `isolated_backup_marker_present` / `ledger_status` / `key_env_checked` / `key_env_present` / `key_format_valid` / `budget.remaining_*` / `budget.day_pending_calls` 严格一致；`ledger_status == "bound_ok"` 必有非空 `ledger_id`，非 `bound_ok`/`unbound` 必 `ledger_id is None`；`mkt01_market.ready_for_sample_acceptance == (evaluated and blocking_reasons == [] and sample_audit_status == "complete")`；`remaining_acceptance_gaps` 在 `evaluated == True` 时必精确等于固定三项排序列表；`reason_codes` 精确派生。
       - `evidence`：`nlp01_evidence` 与 `mkt01_evidence` 至少一项非空；`nlp01_evidence` 非空时 `workspace_sha256` 必非空；所有固定安全标志（`read_only=True`、`network_called=False`、`model_called=False`、`invoice_verified=False`、`settlement_allowed=False`、`switch_allowed=False`）严格强制；`mkt01_evidence.revision_comparison` 为 `coverage_incomplete` 时 `changed_sessions_count == 0` 且 `changed_dates == []`，否则 `len(changed_dates) == changed_sessions_count`；`reason_codes` 精确派生。
2. **`src/market_intel/ops/external_gates.py`**：
   - 实现 `preflight_external_gates(workspace, *, now_utc=None, evaluate_nlp01=True, check_key_env=False, market_exchange=None, calendar_file=None, sample_file=None, symbol=None, start_date=None, end_date=None)`：
     - 严格路径安全（拒绝不存在的工作区、非目录、UNC 路径、符号链接/NTFS 目录连接点）；
     - 读取 `llm-state.db` 前先做非符号链接 + 100 字节 SQLite 头 + 无 `-wal`/`-shm`/`-journal` 预检，绝不创建 `-shm` 或任何文件；
     - `check_key_env=False` 时完全不访问 `os.environ`；`check_key_env=True` 时仅检查 `DEEPSEEK_API_KEY` 存在性与 ASCII/长度/无空白控制字符格式，**永不返回/打印/哈希密钥值或长度**；
     - 绑定账本可读且 schema3 时，在同一只读事务（`BEGIN ... db.rollback()`）核查当日 `budget_day_utc` 的 `consumed_micro_units`、`remaining_micro_units`、`consumed_tokens`、`remaining_tokens`、`day_pending_calls`、`day_failed_calls`、`day_succeeded_calls`；
     - MKT-01 轨道复用 `compile_scheduled_sessions` 与 `audit_sse_index_sample`/`audit_szse_index_sample`（通过安全有界 256 KiB 文件读取 + 拒绝符号链接/UNC），不落盘原始响应、不输出 OHLC 明细；
     - 返回前通过 `validate_external_gate_preflight` 自检。
   - 实现 `assemble_external_gate_evidence(*, workspace=None, call_id=None, receipt_claim_file=None, market_exchange=None, calendar_file=None, sample_file=None, sample_after_file=None, symbol=None, start_date=None, end_date=None, now_utc=None)`：
     - 至少提供 `call_id`（需配 `workspace`）或完整的 MKT-01 参数组之一；
     - 读取 `llm-state.db` 前同样执行只读 WAL/热日志/链接预检，复用 `inspect_model_call` + `preflight_provider_evidence`（+ `compare_provider_receipt`），绝不读取 `DEEPSEEK_API_KEY`，剥离一切原始路径；
     - MKT-01 复用 `audit_sse_index_sample`/`audit_szse_index_sample`（`explain_scope=True`）及可选 `compare_index_samples`，仅保留哈希、计数、`scope_diagnostics` 与 `changed_dates`（**零 OHLC 明细价格**）；
     - 返回前通过 `validate_external_gate_evidence` 自检。
   - 实现 `render_external_gate_evidence_markdown(report)`：
     - 首步调用 `validate_external_gate_evidence(report)`，纯内存确定性渲染脱敏中文 Markdown 证据摘要，零 I/O。
3. **`src/market_intel/cli.py`**：
   - 新增 `gate-readiness-preflight`：支持 `--workspace`、`--now`、`--skip-nlp01`、`--check-key-env`、`--market-exchange SSE|SZSE`、`--calendar-file`、`--sample-file`、`--symbol`、`--start-date`、`--end-date`；退出码：`0`（`overall_ready=True`）、`2`（`overall_ready=False`）、`1`（参数/路径错误，空 stdout + JSON stderr）。
   - 新增 `assemble-gate-evidence`：支持 `--workspace`、`--call-id`、`--receipt-claim`、`--market-exchange SSE|SZSE`、`--calendar-file`、`--sample-file`、`--sample-after-file`、`--symbol`、`--start-date`、`--end-date`、`--now`、`--format json|markdown`；退出码：`0` 成功、`1` 失败（空 stdout + JSON stderr）。
4. **`tests/test_external_gates.py`**：
   - 覆盖 `NLP-01` 全部阻塞与就绪组合（未初始化、未绑定、隔离恢复副本 `ledger-backup-manifest.json`、WAL `llm-state.db`、未检查 key、缺 key、非法格式 key、当日预算耗尽、存在 `pending` 调用、完全就绪 exit 0）；
   - 覆盖 `DEEPSEEK_API_KEY` 金丝雀零泄漏（即使传入合法与非法金丝雀 key，stdout/stderr/JSON/Markdown 中均绝不出现密钥值或子串）；
   - 覆盖 `MKT-01` SSE/SZSE 完整覆盖、不完整覆盖、非法样本、二次取样 `unchanged`/`changed`/`coverage_incomplete` 以及零 OHLC 价格明细泄漏校验；
   - 覆盖 `assemble-gate-evidence`（含 `--receipt-claim`、含 `--sample-after-file`、双轨道联合、JSON 与 Markdown 零 I/O、零原始路径泄漏、严格只读字节与 `mtime_ns` 不变）；
   - 覆盖契约校验器跨字段绕过拒绝测试与 UNC/Windows NTFS 目录连接点拒绝测试。

---

## 5. 自测验收命令与交接要求

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest test_external_gates test_deepseek test_provider_receipt test_market_sample_audit -v
   ```
   （注：按实际存在的行情样本审计测试模块名补充定向测试。）
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后，将 `B49-EXTERNAL-GATE-TOOLING` 更新为 `review`（勿提前标 `done`，勿推送 Batch49），写入 `docs/development-status-plan-20261129-batch49.md` 并刷新 `docs/ACTIVE_CONTEXT.md`，回传真实测试结果供 Antigravity 主控启动 `QA-B49` 独立对抗验收。
