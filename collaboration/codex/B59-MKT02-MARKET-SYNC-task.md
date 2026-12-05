# Codex 实现任务单：Batch59（`B59-MKT02-MARKET-SYNC`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结 `docs/contracts/mkt02-market-sync-v0.1.md` 与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B59`，待 Codex 交付 `review` 后由主控派发独立对抗验收）

---

## Step 0（基线前提，请先核对并执行）

1. 先核对 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支最新提交 SHA（已知 Batch57 基线为 `816e2b432ec5bbdb51bcaa8dfa45bf20dbbaf28e`）。
2. **若 Batch58 尚未推送至 `main`**：请**先在干净隔离副本中严格按 `collaboration/codex/PUBLISH-B58-task.md` 的 11 个白名单文件提交并推送 Batch58**（注意：`collaboration/task-board.json` 与 `docs/ACTIVE_CONTEXT.md` 仅纳入截至 Batch58 收尾的发布快照，Batch59 契约、任务单与任务板新增登记保留在本地工作区，不混入 Batch58 提交），并记录推送后的 Batch58 `main` 提交 SHA。
3. **若 Batch58 已推送至 `main`**：记录当前 `main` 提交 SHA，直接开展下方 Batch59 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/mkt02-market-sync-v0.1.md`（**本批冻结权威契约，全部 schema、DST/假期/提前收市规则、质量门禁、不可变 `market-sync.db` 触发器与只读核验、Tushare 样本桥接及 7 条零 env CLI 严格以此为准**）
- `src/market_intel/review/protocol.py`、`src/market_intel/review/maturity.py`、`src/market_intel/review/predictions.py`（参考 `evaluation-session-calendar/0.1`、`review-market-snapshot/0.1`、`WITHOUT ROWID` 追加式 SQLite 触发器与只读预检，**严禁修改**）
- `src/market_intel/adapters/market/tushare_sample.py`（复用 `parse_index_daily_sample`，**严禁修改**）
- `src/market_intel/ops/backup.py`（复用 `_linked`）与 `src/market_intel/pipeline/process/evidence.py`（复用 `_safe_path`，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `MKT-02` 计划写入路径）：

1. `src/market_intel/market/__init__.py`（新建：重导出全部公开常量、校验器与操作函数）
2. `src/market_intel/market/calendar.py`（新建：`market-calendar-spec/0.1`、`market-calendar-version/0.1` 校验与编译，支持假期、IANA 时区 DST 切换与非存在空洞/歧义重叠段拦截、提前收市及直接导出 `evaluation-session-calendar/0.1`）
3. `src/market_intel/market/quality.py`（新建：`market-sync-batch/0.1`、`market-quality-report/0.1`、`market-snapshot-request/0.1` 校验与纯内存质量审计，精确 `Fraction` 价格/范围/非正价/非交易日/提前可用/缺失/延迟/停牌/缺开盘/未复权与已复权公司行动/单日涨跌幅告警检查，`build_sync_batch_from_tushare_sample` 桥接，以及 `review-market-snapshot/0.1` 装配）
4. `src/market_intel/market/ledger.py`（新建：追加式不可变 `market-sync.db` schema 1 四表与全套 `BEFORE UPDATE`/`BEFORE DELETE`/`BEFORE INSERT` 触发器、Pre-Tx1 零脏库检查、日历更正链、供应商观测修订链、防历史快照回溯污染守卫、`commit_market_calendar` / `commit_market_sync_batch` / `build_market_snapshot_from_ledger` / `freeze_market_snapshot_from_ledger` / `verify_market_ledger` / `read_market_calendar` / `export_calendar_from_ledger` / `list_market_calendar_chain` / `list_observation_revisions` / `read_frozen_market_snapshot` 及严格只读预检）
5. `src/market_intel/cli.py`（仅在 `main()` 前置分派中新增 7 条纯 Python 参数解析子命令：`build-market-calendar`、`commit-market-calendar`、`audit-market-sync-batch`、`commit-market-sync-batch`、`export-market-snapshot`、`freeze-market-sync-snapshot`、`verify-market-ledger`，零 `argparse`/零 `getopt`/零 `os.environ` 读取，不得改动任何既有命令行为）
6. `tests/fixtures/market/`（新建清晰标记 `is_synthetic: true` 的离线合成样例：如 `us-2026-dst-early-close-calendar.synthetic.json`、`sse-2026-holiday-calendar.synthetic.json`）
7. `tests/market/test_mkt02_market_sync.py`（新建：覆盖假期/DST 春进秋退与空洞重叠拒收/提前收市、全部 7 类硬错误隔离与 5 类有效质量状态及 `price_jump_warning`/`adjusted_corporate_action`、供应商修订链不覆盖旧快照与点位重放、防回溯污染守卫、Tushare 离线样本桥接、`MKT-02 -> REV-01 -> REV-02 -> REV-03` 端到端无缝联接、四表不可变 SQLite 触发器/Pre-Tx1 零脏库/只读零写预检/实与悬空 NTFS 连接点/UNC 及 7 条零 `os.environ` CLI 实测）
8. `docs/development-status-plan-20261205-batch59.md`（新建：开发交接与真实测试证据，标明待 `QA-B59` 独立验收）
9. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B59-MKT02-MARKET-SYNC` 更新为 `review` 并补充自测证据；**严禁将 `B59-MKT02-MARKET-SYNC` 或 `QA-B59` 提前标为 `done`，也严禁提前改动主任务 `MKT-02` 状态**）
10. `docs/ACTIVE_CONTEXT.md`（使用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/contracts/**`（含 `scheduled_sessions.py`、`market_sample.py`、`market_snapshot.py`）
- `src/market_intel/adapters/market/**`（含 `tushare_sample.py`）
- `src/market_intel/pipeline/**`、`src/market_intel/store/**`、`src/market_intel/llm/**`、`src/market_intel/ops/**`、`src/market_intel/report/**`、`src/market_intel/review/**`
- `docs/contracts/mkt02-market-sync-v0.1.md` 及其他冻结契约
- `tests/test_batch59_mkt02_qa.py`、`docs/verification/batch-59-review.md`（保留给独立 QA `QA-B59` 独占写入）
- `data/live/**`（离线测试严禁读取或污染 `data/live`）

---

## 4. 关键实现要求与防踩坑铁律

1. **完整导出符号（`src/market_intel/market/__init__.py` 及子模块）**：
   - 常量：`MARKET_SYNC_RULES_VERSION = "mkt02-market-sync/0.1"`、`MARKET_LEDGER_FILENAME = "market-sync.db"`、`MARKET_CALENDAR_SPEC_SCHEMA = "market-calendar-spec/0.1"`、`MARKET_CALENDAR_VERSION_SCHEMA = "market-calendar-version/0.1"`、`MARKET_SYNC_BATCH_SCHEMA = "market-sync-batch/0.1"`、`MARKET_QUALITY_REPORT_SCHEMA = "market-quality-report/0.1"`、`MARKET_SNAPSHOT_REQUEST_SCHEMA = "market-snapshot-request/0.1"`、`MARKET_CALENDAR_RECORD_SCHEMA = "market-calendar-record/0.1"`、`MARKET_SYNC_RECORD_SCHEMA = "market-sync-record/0.1"`、`MARKET_SNAPSHOT_RECORD_SCHEMA = "market-snapshot-record/0.1"`、`MARKET_LEDGER_VERIFICATION_SCHEMA = "market-ledger-verification/0.1"`、`OBSERVATION_STATUSES`、`HARD_QUALITY_ERRORS`、`QUALITY_WARNING_CODES`；
   - `calendar.py`：`validate_market_calendar_spec`、`build_market_calendar_version`、`validate_market_calendar_version`、`export_evaluation_session_calendar`；
   - `quality.py`：`validate_market_sync_batch_envelope`、`validate_market_quality_report`、`validate_market_snapshot_request`、`audit_market_sync_batch`、`build_sync_batch_from_tushare_sample`、`assemble_review_market_snapshot`；
   - `ledger.py`：`validate_market_calendar_record`、`validate_market_sync_record`、`validate_market_snapshot_record`、`validate_market_ledger_verification`、`commit_market_calendar`、`commit_market_sync_batch`、`build_market_snapshot_from_ledger`、`freeze_market_snapshot_from_ledger`、`verify_market_ledger`、`read_market_calendar`、`export_calendar_from_ledger`、`list_market_calendar_chain`、`list_observation_revisions`、`read_frozen_market_snapshot`。
   - 公开错误码：`market_calendar_binding_mismatch`、`market_calendar_id_conflict`、`market_calendar_predecessor_invalid`、`market_calendar_missing`、`market_quality_rejected`、`market_sync_batch_id_conflict`、`market_observation_id_conflict`、`market_revision_predecessor_required`、`market_observation_predecessor_invalid`、`market_sync_clock_regressed`、`market_ledger_missing`、`market_snapshot_id_conflict`、`market_calendar_invalid`、`market_calendar_commit_invalid`、`market_quality_audit_invalid`、`market_sync_commit_invalid`、`market_snapshot_export_invalid`、`market_snapshot_freeze_invalid`、`market_ledger_invalid`。
2. **DST、假期、提前收市与精确算术铁律**：
   - DST 春进不存在本地时刻与秋退歧义本地时刻必须 fail-closed 拒收；`America/New_York` 3 月春进与 11 月秋退偏移 `-300 <-> -240` 与 `dst_transitions_count` 必须准确无误；
   - 价格/涨跌幅全程 `fractions.Fraction`，`price_jump_warning` 使用未舍入精确比较，零 `float`；
   - 缺失会话在快照导出时必须标 `provider_delayed`（严禁补 0 或造假）。
3. **不可变 `market-sync.db`、Pre-Tx1 零脏库与只读预检**：
   - 4 张 `WITHOUT ROWID` 表全部安装 `BEFORE UPDATE`/`BEFORE DELETE` `append_only` 触发器与 `BEFORE INSERT` 守卫触发器；
   - 所有失败前检（非法输入、缺失前驱、库不存在、质量不通过）必须在建目录/开写事务前拒绝（零脏库）；
   - 防历史快照回溯污染守卫：不得向已冻结历史快照覆盖的 `(scope, session_id)` 注入 `synced_at <= snapshot.available_at` 的新批次；
   - 只读接口预检 `_linked`、100 字节 SQLite 头、`header[18:20] == b"\x01\x01"`、零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空 NTFS 连接点），`?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY`，零字节/零 `mtime_ns` 变动。
4. **零环境变量纯 Python CLI**：
   - 7 条新命令在 `cli.py` `main()` 前置分派中以纯 Python 参数循环解析，禁用 `argparse`/`getopt`，全路径 `0` 次 `os.environ` 读取，文件上限 2 MiB，拒绝重复键/`NaN`/`Infinity`/UTF-8 BOM/UNC/链接/路径重叠与金丝雀回显。

---

## 5. 自测验收命令与交接要求

> 重要：使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络与模型请求、零触碰 `data/live`。

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 定向回归（含既有行情样例与 REV-01/02/03 QA 联接用例）
& $py -X utf8 -m unittest tests.market.test_mkt02_market_sync test_batch54_rev01_qa test_batch55_rev02_qa test_batch56_rev03_qa -v

# 2. 全量离线回归
./scripts/dev.ps1 test
```

确认全绿无回归后：
1. 将 `collaboration/task-board.json` 中 `B59-MKT02-MARKET-SYNC` 更新为 `review` 并填入真实测试证据（**勿标 `done`，勿改 `QA-B59` 或主任务 `MKT-02` 状态，勿推送 Batch59**）；
2. 写入 `docs/development-status-plan-20261205-batch59.md`（含 Step 0 Batch58 推送 SHA、修改清单、定向与全量真实测试数据及日志路径）；
3. 用上述 `$py` 运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
4. 回传 Step 0 提交 SHA、修改文件清单与完整测试证据，供 Antigravity 主控派发独立 QA 子 Agent（`QA-B59`）验收。
