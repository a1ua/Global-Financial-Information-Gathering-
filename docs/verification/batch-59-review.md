# Batch59 `MKT-02` 独立对抗性验收报告（`QA-B59` Round-1）

- **审查对象**：Codex Batch59 `B59-MKT02-MARKET-SYNC`（`MKT-02` 行情与交易日历版本化同步）
- **冻结契约**：`docs/contracts/mkt02-market-sync-v0.1.md`
- **独立测试文件**：`tests/test_batch59_mkt02_qa.py`（11 项独立对抗测试，覆盖日历/DST/质量门禁/不可变账本/防回溯/REV 联接/7 条纯 Python CLI）
- **验收结论**：**PASS**（未发现 `BLOCKING` / `HIGH` / `MEDIUM` / `LOW` 级别缺陷）

---

## 1. 审查范围与写边界核对

按选择性审查清单核对以下实现文件与冻结契约：
- `src/market_intel/market/__init__.py`（统一导出常量、校验器与操作接口）
- `src/market_intel/market/calendar.py`（版本化交易日历编译、DST 双向校验、REV-01 导出）
- `src/market_intel/market/quality.py`（同步批次校验、精确 `Fraction` 质量审计、Tushare 离线桥接、REV-02 快照装配）
- `src/market_intel/market/ledger.py`（四表追加式不可变 `market-sync.db`、触发器守卫、修订链、防回溯守卫、严格只读核验）
- `src/market_intel/cli.py`（`_MARKET_SYNC_COMMANDS` 与 `_market_sync_command` 7 条零环境变量前置分派子命令）
- `docs/development-status-plan-20261205-batch59.md`

全程离线运行（移除 `DEEPSEEK_API_KEY`，零外网、零模型调用、零触碰 `data/live/`）；审查仅新增 `tests/test_batch59_mkt02_qa.py` 与本报告。

---

## 2. 对抗性审计结果汇总

| 审计域 | 验证项 | 结论 |
| --- | --- | --- |
| **1. 日历与 DST (`calendar.py`)** | `market-calendar-spec/0.1`（12 字段）与 `market-calendar-version/0.1`（17 字段、10 字段会话）严格类型校验（拒 `dict`/`list`/`int`/`str` 子类、`bool` 冒充 `int`、非 ASCII 数字/ID/日期/时间、控制字符、非法时区及 `..` 段）；`America/New_York` 2026 春进（`2026-03-08`, -300→-240）与秋退（`2026-11-01`, -240→-300、`dst_transitions_count=2`）、感恩节休市（`2026-11-26`）及次日提前收市（`2026-11-27` 09:30–13:00）；春进不存在空洞与秋退歧义重叠（含 `America/New_York` `_unique_utc` 直接校验及 `Africa/Cairo` 工作日空洞/重叠 fail-closed 拒收，以及 `Asia/Jerusalem` 盘中 DST 切换）；周末/节假日提前收市、`close_local >= regular_close_local` 及篡改会话/计数/哈希均被拒收；`export_evaluation_session_calendar` 通过 `review.protocol.validate_session_calendar` 且 `evaluation_calendar_sha256` 精确匹配。 | **PASS** |
| **2. 质量门禁与精确 `Fraction` (`quality.py`)** | `market-sync-batch/0.1`（14 字段、11 字段观测）、`market-quality-report/0.1`（16 字段、8 字段结果）、`market-snapshot-request/0.1`（12 字段）双向不变量；全部 7 项 `HARD_QUALITY_ERRORS` 正确隔离（`commit_eligible=False`、空 issues/warnings、`daily_move_bps=None`）；全部 5 项 `SESSION_ISSUE_CODES` + `adjusted_corporate_action` + `price_jump_warning` 准确分类；未舍入 `Fraction` 边界检验（`4999.6` bps 与银行家舍入 `4999.5` bps 均舍入为 `5000` 但不触发 `max_daily_move_bps=5000` 告警，精确 `5000.0` bps 触发告警，`max_daily_move_bps=None` 抑制告警且篡改报告被拒）；`build_sync_batch_from_tushare_sample` 离线桥接保留精确价格串且非交易日行在审计时归入 `non_trading_session`。 | **PASS** |
| **3. 不可变账本与防回溯 (`ledger.py`)** | 四张表 `BEFORE UPDATE`/`BEFORE DELETE`（`append_only`）及 `BEFORE INSERT` 守卫触发器生效（含外部连接 `PRAGMA recursive_triggers=OFF` 下 `INSERT OR REPLACE`、原始 SQL 注入 `commit_eligible=false`、同范围双根、跨范围前驱、分叉日历/观测链）；Pre-Tx1 零脏目录/零建库与 `market_quality_rejected` 零写入；供应商修订链 `obs_1(T1) -> msnap_v1(T1) -> obs_2(T2>T1)` 下历史冻结快照与 `as_of=T1` 重放保持 `obs_1` 不变、`as_of=T2` 见 `obs_2`、缺失会话产出 `provider_delayed` 零补零；防回溯污染守卫拦截 `synced_at <= frozen.available_at`（含小数秒等价时间戳与缺失 bar 会话）；WAL 头（`b"\x02\x02"`）、`-wal`/`-shm`/`-journal` 实/悬空 Windows NTFS 连接点与 UNC 路径全部拒收；只读核验与读取后数据库字节与 `mtime_ns` 100% 不变且零旁路文件；全链路打通 `REV-01 -> REV-02 (first_evaluation + revision_recalculation) -> REV-03`。 | **PASS** |
| **4. 七条零环境 CLI (`cli.py`)** | 全部 7 条子命令在禁用 `os.environ`（`_ForbiddenEnv`）下通过正常流程、`--help` 及非法参数验证，确认零 `os.environ` 读取；`audit-market-sync-batch` 退出码精确区分 `0`（clean/flagged）/ `2`（rejected 且 stdout 输出完整合法报告）/ `1`（输入/参数错误）；拒绝重复 JSON 键、`NaN`、UTF-8 BOM、`>2 MiB` 文件及目录/文件重叠；stderr 仅输出安全 JSON，零金丝雀泄露。 | **PASS** |

---

## 3. 缺陷清单

无（0 项 `BLOCKING`，0 项 `HIGH`，0 项 `MEDIUM`，0 项 `LOW`）。

---

## 4. 实测命令与真实结果

测试解释器：`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`（Python 3.12.14）；运行前已移除 `DEEPSEEK_API_KEY`，设置 `MARKET_INTEL_PYTHON`。

1. **定向回归**：
   ```powershell
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest tests.market.test_mkt02_market_sync test_batch59_mkt02_qa test_batch54_rev01_qa test_batch55_rev02_qa test_batch56_rev03_qa -v
   ```
   - **结果**：`Ran 60 tests in 36.334s` — **60 通过，0 失败，0 错误，0 跳过，退出码 0**（含 `tests.market.test_mkt02_market_sync` 13 项、`test_batch59_mkt02_qa` 11 项、`REV-01/02/03` QA 共 36 项）。
2. **全量离线回归**：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **结果**：`Ran 1093 tests in 345.184s` — **1089 通过，4 跳过（既有 Windows 符号链接权限限制），0 失败，0 错误，退出码 0**。

---

## 5. 结论与未验证边界

- **最终结论**：**PASS**。Batch59 `MKT-02` 离线版本化行情与交易日历同步模块、不可变账本、质量门禁、7 条纯 Python CLI 及 `REV-01/02/03` 联接均符合冻结契约 `mkt02-market-sync-v0.1`。
- **未验证项**：真实外部行情/日历网络抓取与 `MKT-01` 授权后真源联调不在本批离线验收范围内。
