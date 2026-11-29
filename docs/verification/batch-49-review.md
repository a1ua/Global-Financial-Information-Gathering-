# Batch49 独立验收记录（QA-B49）

- **审查任务**：`QA-B49`（独立对抗审查 `B49-EXTERNAL-GATE-TOOLING`：外部生产闸门只读就绪预检契约 `external-gate-preflight/0.1`、脱敏取证包契约 `external-gate-evidence/0.1`、`preflight_external_gates` / `assemble_external_gate_evidence` / `render_external_gate_evidence_markdown` 实现与 CLI 子命令 `gate-readiness-preflight` / `assemble-gate-evidence`）
- **审查日期**：2026-11-29
- **契约版本**：`external-gate-preflight/0.1`、`external-gate-evidence/0.1`（冻结权威契约 `docs/contracts/external-gate-readiness-v0.1.md`），及派发任务单 `collaboration/codex/B49-EXTERNAL-GATE-TOOLING-task.md`
- **最终验收结论**：**PASS（零阻塞缺陷；全部 5 大对抗审查域一次性通过，定向 79 项全绿、全量 836 项离线回归 832 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **独立 QA 写入范围（严格守界）**：仅新增 `tests/test_batch49_external_gates_qa.py`（12 个对抗测试方法，含数百组契约绕过/金丝雀脱敏/SQLite 预检/真实 Windows `mklink /J` 目录连接点/子进程 CLI 实测子用例）与本验收报告 `docs/verification/batch-49-review.md`；未改动 `src/market_intel/**`、`tests/test_external_gates.py`、`docs/contracts/**`、`docs/external-gates-unlock-checklist-v0.1.md`、`collaboration/task-board.json` 或 `docs/ACTIVE_CONTEXT.md`。

---

## 一、实测命令与真实结果

使用本机经验证的 Python 解释器：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

1. **定向回归（独立 QA `test_batch49_external_gates_qa` 12 项 + 作者 `test_external_gates` 16 项 + 相关模块 51 项：`test_deepseek`、`test_provider_receipt`、`test_market_sample_audit`、`test_szse_index_audit`、`test_batch33_index_compare`、`test_provider_preflight`、`test_scheduled_sessions`）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:PYTHONPATH = "src;tests"
   $env:TEMP = "$PWD\out\test-temp"
   $env:TMP = "$PWD\out\test-temp"
   & $py -X utf8 -m unittest test_batch49_external_gates_qa test_external_gates test_deepseek test_provider_receipt test_market_sample_audit test_szse_index_audit test_batch33_index_compare test_provider_preflight test_scheduled_sessions -v
   ```
   - **真实结果**：共运行 **79** 项，**79 项通过、0 跳过、0 失败、0 错误**，耗时 **14.236s**，退出码 **`0`**。

2. **全量离线回归**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:MARKET_INTEL_PYTHON = $py
   powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：共运行 **836** 项，**832 项通过、4 项跳过**（均为既有 Windows `SeCreateSymbolicLinkPrivilege` 符号链接权限限制跳过）、**0 失败、0 错误**，耗时 **174.507s**，退出码 **`0`**。

---

## 二、五大对抗审查域核查详情

| 审查域 | 结论 | 实测覆盖与核查结果 |
| :--- | :---: | :--- |
| 1. 双纯契约校验器（`validate_external_gate_preflight` 与 `validate_external_gate_evidence`） | **通过** | **Preflight**：顶层 11 键、`nlp01_deepseek` 12 键、`budget` 10 键、`mkt01_market` 12 键精确缺键/多键拒绝；`budget` 全部 9 处整数字段拒 `bool`/负数/浮点/字符串；SHA-256 大小写/长度/换行校验；非 ASCII 日期（`٢٠٢٦-١١-١٠`）、非 UTC 时间戳及 `budget_day_utc != evaluated_at[:10]` 均拒；双轨 `evaluated == False` 必拒；`overall_ready` 与已评估轨道双向一致；`ready_for_controlled_smoke` 与 `blocking_reasons` 严格派生（逐一对抗遗漏与伪造阻塞码、排序与去重、`ledger_id` 可空性、`key_env_*` 悖论、`budget` 余额与零调用消费校验、超额截断至 0 校验）；`mkt01_market` 就绪/覆盖/`remaining_acceptance_gaps` 固定 3 项排序/两处 SHA-256 可空性/交易所与证券代码后缀一致/日期倒序与跨年校验、`reason_codes` 精确派生。<br>**Evidence**：6 类嵌套对象精确键集；双轨皆空拒；`nlp01_evidence` 非空时 `workspace_sha256=None` 拒（仅 `mkt01_evidence` 时 `None` 与 64-hex 皆合法）；6 项安全标志（`read_only`/`network_called`/`model_called`/`invoice_verified`/`settlement_allowed`/`switch_allowed`）错布尔或 `1`/`0` 均拒；全部 10 处整数字段拒 `bool`；`nlp01_evidence` 时间/用量/费用/关联状态/`evidence_gaps`/`receipt_comparison`（含缺失与不匹配字段互斥及币种不匹配抑制 `billed_micro_units`）双向校验；`mkt01_evidence` 覆盖计数/`scope_diagnostics` 区间划分与排序去重/`revision_comparison`（`coverage_incomplete` 必为 0/空、`unchanged` 必为 0/空、`changed` 必非空、排序去重与相同样本哈希冲突）及 `reason_codes` 精确派生。两者均验证零入参修改（`deepcopy`）及 `ContractError` 零回显不可信值。 |
| 2. 零密钥 / 路径 / 供应商原 ID / OHLC 泄漏与严格环境隔离 | **通过** | 注入含空格、`#`、`%25` 与中文的工作区路径（`秘密工作区 # %25 验收 QA-B49`）、唯一哨兵 OHLC 价格（`4123.7891` 等 8 组前后价格）、供应商原始响应 ID（`chatcmpl-sentinel-secret-998877`）及 13 组 `DEEPSEEK_API_KEY` 金丝雀（含合法、长度 1 / 1379 / 4096 / 4097、空串、空格/制表/换行、控制字符 `\x1f`/`\x7f`、非 ASCII 中文与缺失）：实测 JSON、Markdown、stdout、stderr 及真实子进程 `python -m market_intel` 均**零泄漏**（无子串、无前后缀、无密钥哈希、无精确长度）。通过严格 `_StrictEnvGuard` 猴子补丁验证：`check_key_env=False`、`--skip-nlp01 --check-key-env`、`assemble-gate-evidence`（API & CLI JSON/Markdown）、`--help` 与 `render_external_gate_evidence_markdown` 均 **0 次访问 `os.environ`**；打桩 `socket.create_connection`、`socket.socket`、`http.client.HTTPSConnection`、`http.client.HTTPConnection`、`urllib.request.urlopen` 与 `DeepSeekTransport.__call__` 验证 **0 次网络或模型调用**。 |
| 3. 严格只读与 SQLite WAL / 热日志 / 空文件 / Schema / 币种预检与预算口径 | **通过** | 对 `llm-state.db` 实测 WAL（`PRAGMA journal_mode=WAL`、头部 `\x02\x01`/`\x01\x02`）、非法头 `\x03\x03`、`-wal`/`-shm`/`-journal` 侧车、0 字节空文件、50 字节截断、100 字节垃圾文件：`sqlite3.connect` 打桩抛错验证 **0 次连接**、零侧车创建、工作区所有文件字节与 `mtime_ns` 零变化。验证非 CNY 当日币种（`USD`）报 `binding_error` 而次日干净 UTC 日仍 `bound_ok`；验证 schema1/schema2 未绑定账本报 `unbound` + `ledger_schema3_required` + `ledger_unbound_adoption_required`，已绑定不匹配报 `binding_error` 且均零修改。实测当日混合调用（2 `succeeded` 计 `charged_*`、1 `failed` 计 `reserved_*`、1 `pending` 计 `reserved_*` 且触发 `pending_calls_present`）与前一日调用完全隔离，以及仅 `remaining_tokens == 0`（`remaining_micro_units > 0`）准确触发 `daily_budget_exhausted`（退出码 `2`）。 |
| 4. 路径安全（UNC / Windows NTFS 目录连接点 / 超限与坏编码） | **通过** | 验证 UNC 路径（`\\server\share\...` 与 `//server/share/...`）作用于工作区、日历、样本、二次样本、账单声明文件均拒绝（退出码 `1`、空 stdout、固定 JSON stderr、零路径回显）。实测真实 Windows `mklink /J` 目录连接点覆盖全部 10 类目标：工作区自身、工作区祖先目录、日历/样本/二次样本/账单声明祖先目录（退出码 `1`）；`llm-state.db`、`llm-binding.json`、`llm-state.db-wal`（`preflight` 报 `symlink_forbidden` 且 **0 次 `sqlite3.connect`**、`assemble-gate-evidence` 退出码 `1`）；`ledger-backup-manifest.json` 有效连接点与悬空连接点（`isolated_backup_marker_present=True` 阻断 `isolated_restore_not_live`，退出码 `2`，不打开目标）。同时覆盖 >256 KiB 样本、>16 KiB 账单声明与非法 UTF-8 字节 fail-closed。 |
| 5. CLI 退出码精确性与 Markdown 渲染器确定性 / 零 I/O | **通过** | 精确核验 `gate-readiness-preflight` 退出码：`0`（NLP 单轨/MKT 单轨/双轨皆就绪）、`2`（任一已评估轨道受阻）、`1`（文件冒充目录、缺值、开关赋值 `--check-key-env=1`、多余位置参数、`--skip-nlp01` 缺行情输入、跨交易所代码、日期倒序等，空 stdout + 固定 JSON stderr）；`assemble-gate-evidence` 退出码：`0`（JSON/Markdown，支持 `pending`/`failed`+`ObservedTransportError`/`id_unavailable`、币种不匹配账单、无 `--workspace` 纯行情取证、未决调用+账单比对）与 `1`（缺轨/参数错误/不存在调用/非法格式/全节假日无交易日范围/跨交易所日历，空 stdout + 固定 JSON stderr）。`render_external_gate_evidence_markdown` 经打桩 `builtins.open`/`Path.open`/`sqlite3.connect`/`os.environ`/`socket.create_connection` 验证首步校验契约（篡改 `invoice_verified=True` 即抛 `ContractError`）、零 I/O 且 100% 确定性。 |

---

## 三、发现的缺陷与风险观察

- **阻塞或功能缺陷**：**0 项**。Codex 在 Batch49 中吸取了 Batch48 QA 经验，两套契约纯校验器的双向跨字段不变量闭合严密，且 CLI 为 `gate-readiness-preflight` / `assemble-gate-evidence` 使用独立 `getopt` 解析规避了 `argparse` 内部 `gettext` 读取进程环境变量的问题，安全隔离表现扎实。
- **既有外部闸门诚实边界（未验证项）**：
  - 本轮独立验收完全在离线环境中完成，使用合成 DeepSeek 响应、手工账单声明与合成 SSE/SZSE 行情样本；
  - 真实 DeepSeek `--live` smoke 实网调用、真实供应商账单认证、授权行情源许可/开盘到达语义/历史修订留存条款等外部生产闸门仍保持未解锁（`invoice_verified=false`、`settlement_allowed=false`、`switch_allowed=false`），待后续按 `docs/external-gates-unlock-checklist-v0.1.md` 人工解锁。

---

## 四、验收交接结论

- **`B49-EXTERNAL-GATE-TOOLING` 独立 QA 验收结论：PASS**。
- 可由主控将 `B49-EXTERNAL-GATE-TOOLING` 与 `QA-B49` 更新为 `done`，刷新 `docs/ACTIVE_CONTEXT.md`，并安排 Batch49 归档发布。
