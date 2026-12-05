# MKT-02 行情与交易日历版本化同步契约 v0.1（`mkt02-market-sync-v0.1`）

- **状态**：冻结（Batch59 `B59-DESIGN` 权威契约）
- **所属任务**：推进 `MKT-02`（实现行情与日历的版本化同步，补齐 `G4` 最后一块离线业务代码模块，无缝接通 `REV-01` / `REV-02` / `REV-03`）
- **上游依赖与基线**：
  - 严格保持所有既有模块 100% 字节不变：`src/market_intel/contracts/{scheduled_sessions,market_sample,market_snapshot}.py`、`src/market_intel/adapters/market/tushare_sample.py`、`src/market_intel/pipeline/market_sample_audit.py`、`src/market_intel/ops/market_replay.py` 及 `src/market_intel/review/*`。
  - 直接导出已冻结的 `evaluation-session-calendar/0.1`（经 `review.protocol.validate_session_calendar` 校验，无缝供给 `REV-01` `commit_frozen_prediction`）与 `review-market-snapshot/0.1`（经 `review.maturity.validate_review_market_snapshot` 校验，无缝供给 `REV-02` `build_maturity_queue` / `evaluate_and_record_prediction` 与 `REV-03` 周度总结）。
  - 全程**离线确定性、零网络、零模型调用、零触碰 `data/live/`**；待后续 `MKT-01` 授权真行情与真日历源通过后，同一套不可变账本与质量门禁可直接承接真实批次。

---

## 1. 通用校验、时区 DST 与精确算术铁律

1. **纯内存、零 I/O、零 `os.environ` 读取、不修改入参**：全部纯契约校验器、日历编译器、质量检查器与适配器转换函数绝不触碰文件系统或环境变量，错误消息绝不回显不可信值、路径或密钥。
2. **严格类型与字符检查**：
   - 对象 `type(v) is dict` 且全部键 `type(k) is str`（拒绝子类、缺键、多键）；
   - 列表 `type(v) is list`；布尔 `type(v) is bool`；整数 `type(v) is int`（拒 `bool` 与 `int` 子类）；字符串 `type(v) is str` 且 UTF-8 可编码（拒孤立代理码点 `\ud800..\udfff`）；
   - ID（符合 `contracts.ID`：`[A-Za-z0-9][A-Za-z0-9_.-]{0,127}`）、日期 `YYYY-MM-DD`、本地时间 `HH:MM:SS`、UTC `Z` 时间戳、SHA-256、价格串必须为纯 ASCII；非 ID 文本字段（如 `reason`）禁止 ASCII 控制字符 `[\x00-\x1f\x7f]`。
3. **IANA 时区与 DST 零歧义转换**：
   - 时区校验与 `review.protocol._timezone` 完全一致（正则 `[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*`，拒绝 `.` / `..` 路径段，且 `zoneinfo.ZoneInfo(tz)` 可加载）；
   - 每个交易日本地时间 `dt = datetime(y, m, d, H, M, S)` 转换为 UTC 时必须执行双向 DST 完整性检验：
     - `dt0 = dt.replace(tzinfo=zone, fold=0)`、`dt1 = dt.replace(tzinfo=zone, fold=1)`；
     - 若 `dt0.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != dt` -> 落入春进 DST 不存在时间空洞，立即 fail-closed 拒收；
     - 若 `dt0.utcoffset() != dt1.utcoffset()` -> 落入秋退 DST 歧义重叠段，立即 fail-closed 拒收；
     - 否则唯一映射至 `opens_at` / `closes_at`（`YYYY-MM-DDTHH:MM:SSZ`）与整数分钟偏移 `int(dt0.utcoffset().total_seconds() // 60)`，且要求 `opens_at < closes_at` 与 `opens_at.astimezone(zone).date() == closes_at.astimezone(zone).date() == session_date`。
4. **精确 `Fraction` 价格与单日涨跌幅检查（严禁 `float`）**：
   - 合法正价格正则：纯 ASCII `(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?\Z` 且 `Fraction(value) > 0`（与 `review/maturity.py` 完全一致）；
   - 单日绝对涨跌幅 bps：`daily_move_bps = round(abs(close - prev_close) * 10000 / prev_close)`（使用 `fractions.Fraction` 精确除法与 Python 银行家舍入）；
   - `price_jump_warning` 判定使用**未舍入**精确不等式：`abs(close - prev_close) / prev_close >= Fraction(max_daily_move_bps, 10000)`（严禁先舍入再比较阈值）。
5. **路径与只读 SQLite 防护**：
   - 所有路径经 `pipeline.process.evidence._safe_path` 与 `ops.backup._linked` 校验（拒 UNC、符号链接、Windows 实/悬空 NTFS 连接点，拒 `--market-dir` 与输入文件路径重叠）；
   - 打开 `market-sync.db` 只读前严格预检非链接、100 字节 SQLite 头、`header[18:20] == b"\x01\x01"`、零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点），再以 `?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY` 打开，确保零字节/零 `mtime_ns` 变化。

---

## 2. 模块布局与导出契约（`src/market_intel/market/`）

`src/market_intel/market/` 拆分为 4 个高内聚模块（并在 `__init__.py` 统一重导出全部公开常量与函数）：

1. **`src/market_intel/market/calendar.py`**：版本化交易日历（假期、DST、提前收市）、契约校验与 `evaluation-session-calendar/0.1` 导出；
2. **`src/market_intel/market/quality.py`**：同步批次封装校验、价格/范围/会话/时序/缺失/停牌/公司行动质量检查（`market-quality-report/0.1`）、Tushare 离线样本转换辅助函数（调用既有 `adapters/market/tushare_sample.py` 而不修改之）与 `review-market-snapshot/0.1` 确定性装配；
3. **`src/market_intel/market/ledger.py`**：追加式不可变 SQLite 账本 `market-sync.db`（schema 1）、Pre-Tx1 零脏库防护、供应商修订链、防回溯注入守卫、历史快照冻结与严格只读查询/核验；
4. **`src/market_intel/market/__init__.py`**：重导出全部公开常量、校验器与操作函数。

---

## 3. 冻结 Schema 与双向跨字段不变量

### 3.1 `market-calendar-spec/0.1`（`validate_market_calendar_spec`，精确 **12** 个顶层字段）

1. `schema_version`：固定 `"market-calendar-spec/0.1"`
2. `calendar_snapshot_id`：纯 ASCII ID
3. `supersedes_calendar_snapshot_id`：纯 ASCII ID 或 `null`（不得等于 `calendar_snapshot_id`）
4. `exchange`：`"SSE" | "SZSE" | "US" | "GLOBAL"`
5. `timezone`：合法 IANA 时区名
6. `is_synthetic`：`bool`
7. `start_date`：`"YYYY-MM-DD"`（有效公历日期，年份 `1900..9998`）
8. `end_date`：`"YYYY-MM-DD"`（`start_date <= end_date` 且 `(end_date - start_date).days <= 730`）
9. `regular_open_local`：纯 ASCII `"HH:MM:SS"`（`00:00:00`..`23:59:59`）
10. `regular_close_local`：纯 ASCII `"HH:MM:SS"`（`regular_open_local < regular_close_local`）
11. `holidays`：列表（`0..200` 项），按 `date` 严格升序；每项精确 **2** 字段：`date`（`start_date <= date <= end_date`）、`reason`（`1..120` 字符非空无控制字符文本）
12. `early_closes`：列表（`0..100` 项），按 `date` 严格升序；每项精确 **4** 字段：`date`（`start_date <= date <= end_date`，必须为工作日 `weekday() < 5` 且不在 `holidays` 中）、`open_local`（`"HH:MM:SS"`）、`close_local`（`"HH:MM:SS"`，必须满足 `open_local < close_local < regular_close_local`）、`reason`（`1..120` 字符非空无控制字符文本）

### 3.2 `market-calendar-version/0.1`（`build_market_calendar_version` / `validate_market_calendar_version`，精确 **17** 个顶层字段）

1. `schema_version`：固定 `"market-calendar-version/0.1"`
2. `rules_version`：固定 `"mkt02-market-sync/0.1"`
3. `calendar_snapshot_id`：纯 ASCII ID
4. `supersedes_calendar_snapshot_id`：纯 ASCII ID 或 `null`（不得等于 `calendar_snapshot_id`）
5. `exchange`：`"SSE" | "SZSE" | "US" | "GLOBAL"`
6. `timezone`：合法 IANA 时区名
7. `is_synthetic`：`bool`
8. `start_date`：`"YYYY-MM-DD"`
9. `end_date`：`"YYYY-MM-DD"`
10. `regular_open_local`：`"HH:MM:SS"`
11. `regular_close_local`：`"HH:MM:SS"`
12. `holidays`：列表（`0..200` 项），按 `date` 严格升序，每项精确 **2** 字段（`date`、`reason`）
13. `early_closes_count`：非负 `int`（`== sum(1 for s in sessions if s["is_early_close"])`）
14. `dst_transitions_count`：非负 `int`（`== sum(1 for s in sessions if s["open_utc_offset_minutes"] != s["close_utc_offset_minutes"]) + sum(1 for i in range(1, len(sessions)) if sessions[i]["open_utc_offset_minutes"] != sessions[i - 1]["close_utc_offset_minutes"])`）
15. `sessions`：列表（`1..500` 项），按 `session_date` 严格升序且每项 `opens_at > prev.closes_at`；每项精确 **10** 字段：
    - `session_id`：固定 `f"{exchange.lower()}_{session_date}"`
    - `session_date`：`"YYYY-MM-DD"`
    - `opens_at`：纯 ASCII UTC `Z`（`YYYY-MM-DDTHH:MM:SSZ`）
    - `closes_at`：纯 ASCII UTC `Z`（`YYYY-MM-DDTHH:MM:SSZ`，`opens_at < closes_at`）
    - `open_local`：`"HH:MM:SS"`
    - `close_local`：`"HH:MM:SS"`（`open_local < close_local`）
    - `open_utc_offset_minutes`：`int`（`-1440 < v < 1440`）
    - `close_utc_offset_minutes`：`int`（`-1440 < v < 1440`）
    - `is_early_close`：`bool`（`True` <=> `close_local < regular_close_local`）
    - `early_close_reason`：非空无控制字符文本（`1..120` 字符）当 `is_early_close` 为 `True`，否则 `null`
16. `evaluation_calendar_sha256`：64 位小写 hex（等于 `export_evaluation_session_calendar(v)["calendar_snapshot_sha256"]`）
17. `version_sha256`：64 位小写 hex（等于去掉 `version_sha256` 后的 `payload_sha256(v)`）

**强制双向跨字段不变量**：
- 重新枚举 `[start_date, end_date]` 内所有 `weekday() < 5` 且不在 `holidays` 中的日期，必须精确等于 `[s["session_date"] for s in sessions]`（且数量在 `1..500`）；
- 若 `not s["is_early_close"]`，则 `s["open_local"] == regular_open_local`、`s["close_local"] == regular_close_local`、`s["early_close_reason"] is None`；若 `s["is_early_close"]`，则 `s["open_local"] < s["close_local"] < regular_close_local` 且 `s["early_close_reason"]` 非空；
- 逐会话验证本地时间通过 `ZoneInfo(timezone)` 无 DST 空洞/歧义地精确映射至 `opens_at`、`closes_at`、`open_utc_offset_minutes`、`close_utc_offset_minutes`；
- `export_evaluation_session_calendar(v)` 产出精确 7 字段的 `evaluation-session-calendar/0.1` 并通过 `review.protocol.validate_session_calendar`，其 `calendar_snapshot_sha256 == v["evaluation_calendar_sha256"]`；
- `version_sha256` 自校验精确一致。

---

### 3.3 `market-sync-batch/0.1`（`validate_market_sync_batch_envelope`，精确 **14** 个顶层字段）

1. `schema_version`：固定 `"market-sync-batch/0.1"`
2. `sync_batch_id`：纯 ASCII ID
3. `instrument_id`：纯 ASCII ID
4. `is_synthetic`：`bool`
5. `provider_id`：纯 ASCII ID
6. `instrument_master_version`：纯 ASCII ID
7. `calendar_snapshot_id`：纯 ASCII ID
8. `calendar_snapshot_sha256`：64 位小写 hex（对应绑定日历的 `evaluation_calendar_sha256`）
9. `currency`：`"CNY" | "USD" | "HKD"`
10. `price_return_type`：`"price_return" | "total_return"`
11. `adjustment_method`：`"unadjusted" | "forward_adjusted" | "backward_adjusted"`
12. `synced_at`：纯 ASCII UTC `Z`（系统同步入库可用时刻）
13. `source_response_sha256`：64 位小写 hex（原始供应商响应或离线 fixture 的 SHA-256 摘要）
14. `observations`：列表（`1..500` 项），批次内 `observation_id` 唯一、`session_id` 唯一，且任一 `supersedes_observation_id` 不得指向同批次内的 `observation_id`；每项精确 **11** 字段：
    1. `observation_id`：纯 ASCII ID（`status == "ok"` 导出为 `review-market-snapshot/0.1` 的 `bar_version_id`）
    2. `supersedes_observation_id`：纯 ASCII ID 或 `null`（不得等于 `observation_id`）
    3. `session_id`：纯 ASCII ID
    4. `session_date`：`"YYYY-MM-DD"`（有效公历日期；是否在交易日历内由质量检查核验）
    5. `provider_available_at`：纯 ASCII UTC `Z`（供应商发布时刻）
    6. `status`：`"ok" | "provider_delayed" | "permanently_missing" | "suspended"`
    7. `open`：`str`（`<= 32` 字符、UTF-8 有效、无控制字符）或 `null`
    8. `high`：同上（`str` 或 `null`）
    9. `low`：同上（`str` 或 `null`）
    10. `close`：同上（`str` 或 `null`）
    11. `corporate_action_flag`：`"none" | "split" | "dividend" | "split_and_dividend"`

### 3.4 `market-quality-report/0.1`（`audit_market_sync_batch` / `validate_market_quality_report`，精确 **16** 个顶层字段）

`audit_market_sync_batch(calendar_version, batch, *, max_daily_move_bps=5000, prior_close_by_session=None)` 先校验 `calendar_version`（`validate_market_calendar_version`）、`batch`（`validate_market_sync_batch_envelope`）及三项绑定（`calendar_snapshot_id`、`calendar_snapshot_sha256 == calendar_version["evaluation_calendar_sha256"]`、`is_synthetic`；不匹配抛出 `ValueError("market_calendar_binding_mismatch")`），随后按 `(session_date, session_id, observation_id)` 升序逐条执行质量规则：

- **硬错误码 `HARD_QUALITY_ERRORS`（命中任一项 -> `outcome = "quarantined"`、`commit_eligible = False`）**：
  1. `"non_trading_session"`：`session_id` 不在绑定日历中，或 `session_date != calendar_session["session_date"]`；
  2. `"premature_availability"`：`provider_available_at > batch["synced_at"]`；或（当会话在日历内时）`status == "ok"` 且 `provider_available_at < calendar_session["closes_at"]`，或 `status != "ok"` 且 `provider_available_at < calendar_session["opens_at"]`；
  3. `"missing_required_price"`：`status == "ok"` 且 `high`/`low`/`close` 任一为 `null`；
  4. `"unexpected_price_on_absent_status"`：`status in {"provider_delayed", "permanently_missing", "suspended"}` 且 `open`/`high`/`low`/`close` 任一非 `null` 或 `corporate_action_flag != "none"`；
  5. `"invalid_price_format"`：`status == "ok"` 且任一非空价格串不匹配纯 ASCII `-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?\Z`；
  6. `"non_positive_price"`：`status == "ok"` 且任一匹配十进制格式的价格串满足 `Fraction(v) <= 0`；
  7. `"ohlc_range_violation"`：`status == "ok"` 且 `high`/`low`/`close`（及非空 `open`）均为正数但不满足 `low <= close <= high` 或（`open` 非空时）`low <= open <= high`。
- **有效质量标记（仅当 `hard_errors` 为空时产生）**：
  - `session_issue_codes`（子集于 `review.maturity.SESSION_ISSUE_CODES`）：
    - `status in {"provider_delayed", "permanently_missing", "suspended"}` -> `[status]`；
    - `status == "ok"` 且 `open is None` -> 加入 `"missing_open"`；
    - `status == "ok"` 且 `adjustment_method == "unadjusted"` 且 `corporate_action_flag != "none"` -> 加入 `"unadjusted_corporate_action"`；
  - `warnings`（子集于 `QUALITY_WARNING_CODES = {"adjusted_corporate_action", "price_jump_warning"}`）：
    - `status == "ok"` 且 `adjustment_method in {"forward_adjusted", "backward_adjusted"}` 且 `corporate_action_flag != "none"` -> 加入 `"adjusted_corporate_action"`；
    - `status == "ok"` 且存在前序有效收盘价 `prev_close`（优先取 `prior_close_by_session.get(session_id)`，否则取本批次按日期升序的前一条未隔离 `"ok"` 观测的 `close`）：计算精确 `daily_move_bps = round(abs(close - prev_close) * 10000 / prev_close)`；当 `max_daily_move_bps is not None` 且精确未舍入比值 `abs(close - prev_close) / prev_close >= Fraction(max_daily_move_bps, 10000)` -> 加入 `"price_jump_warning"`。

**顶层精确 16 字段**：
1. `schema_version`：固定 `"market-quality-report/0.1"`
2. `rules_version`：固定 `"mkt02-market-sync/0.1"`
3. `sync_batch_id`：纯 ASCII ID
4. `instrument_id`：纯 ASCII ID
5. `calendar_snapshot_id`：纯 ASCII ID
6. `calendar_snapshot_sha256`：64 位小写 hex
7. `synced_at`：纯 ASCII UTC `Z`
8. `max_daily_move_bps`：`int`（`1..100000`）或 `null`
9. `overall_status`：`"clean" | "flagged" | "rejected"`
10. `commit_eligible`：`bool`（`True` <=> `quarantined_count == 0`）
11. `observations_count`：正整数（`== len(observation_results)`）
12. `clean_count`：非负 `int`
13. `flagged_count`：非负 `int`
14. `quarantined_count`：非负 `int`（`clean_count + flagged_count + quarantined_count == observations_count`）
15. `observation_results`：列表，按 `(session_date, session_id, observation_id)` 严格升序；每项精确 **8** 字段：`observation_id`、`session_id`、`session_date`、`outcome`（`"clean" | "flagged" | "quarantined"`）、`hard_errors`（升序去重）、`session_issue_codes`（升序去重）、`warnings`（升序去重）、`daily_move_bps`（非负 `int` 或 `null`）
16. `report_sha256`：64 位小写 hex（去掉 `report_sha256` 后的 `payload_sha256`）

**双向跨字段不变量**：
- `outcome == "quarantined"` <=> `bool(hard_errors)`（此时 `session_issue_codes == []`、`warnings == []`、`daily_move_bps is None`）；
- `outcome == "flagged"` <=> `not hard_errors and (bool(session_issue_codes) or bool(warnings))`；
- `outcome == "clean"` <=> `not hard_errors and not session_issue_codes and not warnings`；
- `overall_status == "rejected"` <=> `quarantined_count > 0`；`overall_status == "flagged"` <=> `quarantined_count == 0 and flagged_count > 0`；`overall_status == "clean"` <=> `quarantined_count == 0 and flagged_count == 0`；
- 若 `max_daily_move_bps is None` 则严禁出现 `"price_jump_warning"`；若出现 `"price_jump_warning"` 则 `max_daily_move_bps is not None`、`daily_move_bps is not None` 且 `daily_move_bps >= max_daily_move_bps`；
- `report_sha256` 自校验精确一致。

---

### 3.5 请求与账本回执 Schema

1. **`market-snapshot-request/0.1`**（`validate_market_snapshot_request`，精确 **12** 顶层字段）：
   `schema_version`（`"market-snapshot-request/0.1"`）、`market_snapshot_id`、`instrument_id`、`is_synthetic`、`provider_id`、`instrument_master_version`、`calendar_snapshot_id`、`currency`、`price_return_type`、`adjustment_method`、`as_of`（UTC `Z`）、`requested_session_ids`（`1..500` 唯一 ASCII ID 列表）。
2. **`market-calendar-record/0.1`**（`validate_market_calendar_record`，精确 **6** 顶层字段）：
   `schema_version`（`"market-calendar-record/0.1"`）、`calendar_snapshot_id`、`version_sha256`、`evaluation_calendar_sha256`、`idempotent_replay`（`bool`）、`calendar`（完整已校验 `market-calendar-version/0.1`，字段与顶层精确一致）。
3. **`market-sync-record/0.1`**（`validate_market_sync_record`，精确 **7** 顶层字段）：
   `schema_version`（`"market-sync-record/0.1"`）、`sync_batch_id`、`batch_sha256`、`idempotent_replay`（`bool`）、`observations_stored_count`（正整数）、`revisions_count`（`0 <= revisions_count <= observations_stored_count`）、`quality_report`（完整已校验 `market-quality-report/0.1` 且 `commit_eligible == True`、`sync_batch_id` 与 `observations_count` 精确一致）。
4. **`market-snapshot-record/0.1`**（`validate_market_snapshot_record`，精确 **5** 顶层字段）：
   `schema_version`（`"market-snapshot-record/0.1"`）、`market_snapshot_id`、`manifest_sha256`、`idempotent_replay`（`bool`）、`snapshot`（完整已校验 `review-market-snapshot/0.1`，ID 与 `manifest_sha256` 精确一致）。
5. **`market-ledger-verification/0.1`**（`validate_market_ledger_verification`，精确 **14** 顶层字段）：
   `schema_version`（`"market-ledger-verification/0.1"`）、`status`（`"verified"`）、`read_only`（`true`）、`network_called`（`false`）、`model_called`（`false`）、`db_schema_version`（`1`）、`calendars_count`、`calendar_revisions_count`（`<= calendars_count`）、`sync_batches_count`、`observations_count`、`observation_revisions_count`（`<= observations_count`）、`frozen_snapshots_count`、`synthetic_calendars_count`、`real_calendars_count`（`synthetic_calendars_count + real_calendars_count == calendars_count`；当 `calendars_count == 0` 时，批次数/观测数/快照数均必为 `0`）。

---

## 4. 追加式不可变行情账本（`market-sync.db`，schema 1）

位于 `--market-dir/market-sync.db`（独立于 `market.db`、`review-predictions.db`、`review-results.db`、`cluster-snapshots.db`）：

1. **表结构（`PRAGMA user_version = 1`、`foreign_keys = ON`、`recursive_triggers = ON`、`journal_mode = DELETE`）**：
   ```sql
   CREATE TABLE market_calendars(
       calendar_snapshot_id TEXT PRIMARY KEY,
       predecessor_id TEXT UNIQUE REFERENCES market_calendars(calendar_snapshot_id),
       exchange TEXT NOT NULL,
       is_synthetic INTEGER NOT NULL CHECK(is_synthetic IN (0, 1)),
       evaluation_calendar_sha256 TEXT NOT NULL UNIQUE,
       version_sha256 TEXT NOT NULL,
       payload TEXT NOT NULL,
       UNIQUE(calendar_snapshot_id, evaluation_calendar_sha256)
   ) WITHOUT ROWID;

   CREATE TABLE market_sync_batches(
       sync_batch_id TEXT PRIMARY KEY,
       instrument_id TEXT NOT NULL,
       is_synthetic INTEGER NOT NULL CHECK(is_synthetic IN (0, 1)),
       provider_id TEXT NOT NULL,
       instrument_master_version TEXT NOT NULL,
       calendar_snapshot_id TEXT NOT NULL,
       calendar_snapshot_sha256 TEXT NOT NULL,
       currency TEXT NOT NULL,
       price_return_type TEXT NOT NULL,
       adjustment_method TEXT NOT NULL,
       synced_at TEXT NOT NULL,
       batch_sha256 TEXT NOT NULL,
       payload TEXT NOT NULL,
       quality_report_payload TEXT NOT NULL,
       FOREIGN KEY(calendar_snapshot_id, calendar_snapshot_sha256)
           REFERENCES market_calendars(calendar_snapshot_id, evaluation_calendar_sha256)
   ) WITHOUT ROWID;

   CREATE TABLE market_observations(
       observation_id TEXT PRIMARY KEY,
       sync_batch_id TEXT NOT NULL REFERENCES market_sync_batches(sync_batch_id),
       predecessor_id TEXT UNIQUE REFERENCES market_observations(observation_id),
       scope_key TEXT NOT NULL,
       session_id TEXT NOT NULL,
       session_date TEXT NOT NULL,
       provider_available_at TEXT NOT NULL,
       synced_at TEXT NOT NULL,
       status TEXT NOT NULL,
       payload TEXT NOT NULL
   ) WITHOUT ROWID;

   CREATE UNIQUE INDEX market_observation_root
       ON market_observations(scope_key, session_id)
       WHERE predecessor_id IS NULL;

   CREATE TABLE frozen_market_snapshots(
       market_snapshot_id TEXT PRIMARY KEY,
       instrument_id TEXT NOT NULL,
       calendar_snapshot_id TEXT NOT NULL,
       calendar_snapshot_sha256 TEXT NOT NULL,
       available_at TEXT NOT NULL,
       manifest_sha256 TEXT NOT NULL,
       payload TEXT NOT NULL,
       FOREIGN KEY(calendar_snapshot_id, calendar_snapshot_sha256)
           REFERENCES market_calendars(calendar_snapshot_id, evaluation_calendar_sha256)
   ) WITHOUT ROWID;
   ```
   其中 `scope_key = payload_sha256({"instrument_id", "is_synthetic", "provider_id", "instrument_master_version", "calendar_snapshot_id", "calendar_snapshot_sha256", "currency", "price_return_type", "adjustment_method"})`（9 项范围键精确对应 `review-market-snapshot/0.1`）。

2. **四表触发器保护**：
   - 四张表全部安装 `BEFORE UPDATE` 与 `BEFORE DELETE` -> `RAISE(ABORT,'append_only')`；
   - 四张表全部安装 `BEFORE INSERT` 守卫触发器：拦截 `INSERT OR REPLACE`（即便外部连接关闭 `recursive_triggers`）、非法 JSON、列与 JSON 不一致、主键重复、自引用、日历前驱不存在/分叉/跨 `exchange` 或 `is_synthetic`、质量报告 `commit_eligible != 1`、观测同 `(scope_key, session_id)` 双根或跨范围/跨会话前驱或分叉前驱。

3. **写入规则、修订链与防回溯注入**：
   - **`commit_market_calendar(market_dir, calendar_version)`**：
     - Pre-Tx1 校验 `validate_market_calendar_version` 与 `_safe_path(market_dir)`；若存在 `supersedes_calendar_snapshot_id` 且库尚不存在 -> 抛 `ValueError("market_calendar_predecessor_invalid")` 零建脏库；
     - 同 `calendar_snapshot_id` 且规范 JSON 全等 -> 幂等返回 `idempotent_replay=True`；差异 -> `ValueError("market_calendar_id_conflict")`；
     - 存在前驱时要求前驱存在、尚无后继（禁分叉）、`exchange` 与 `is_synthetic` 一致，否则 `ValueError("market_calendar_predecessor_invalid")`。
   - **`commit_market_sync_batch(market_dir, batch, *, max_daily_move_bps=5000)`**：
     - Pre-Tx1 校验 `validate_market_sync_batch_envelope`、`max_daily_move_bps`（`None` 或 `int` `1..100000`）与 `_safe_path(market_dir)`；若库尚不存在 -> 抛 `ValueError("market_calendar_missing")` 零建脏库；
     - 核对绑定日历存在且 `(calendar_snapshot_id, evaluation_calendar_sha256, is_synthetic)` 一致，否则抛 `ValueError("market_calendar_missing")` 或 `ValueError("market_calendar_binding_mismatch")`；
     - 运行 `audit_market_sync_batch(calendar_version, batch, max_daily_move_bps=max_daily_move_bps)`；若 `not quality_report["commit_eligible"]` -> 抛 `ValueError("market_quality_rejected")`（零写入！）；
     - 幂等与冲突：若 `sync_batch_id` 已存在且 `batch` 与 `quality_report` 规范 JSON 均全等 -> 返回 `idempotent_replay=True`；有差异 -> 抛 `ValueError("market_sync_batch_id_conflict")`；
     - 新批次逐条校验观测：
       - 若 `observation_id` 已存在 -> 抛 `ValueError("market_observation_id_conflict")`；
       - 若 `supersedes_observation_id is None`：同 `(scope_key, session_id)` 严禁已有根观测（已有则抛 `ValueError("market_revision_predecessor_required")`）；
       - 若 `supersedes_observation_id is not None`：前驱必须存在、同 `(scope_key, session_id)`、尚无后继（禁分叉，否则 `ValueError("market_observation_predecessor_invalid")`），且必须满足严格单调 `instant(batch["synced_at"]) > instant(pred.synced_at)` 及 `instant(obs["provider_available_at"]) >= instant(pred.provider_available_at)`（违背抛 `ValueError("market_sync_clock_regressed")`）；
       - **防历史快照回溯污染守卫**：若 `frozen_market_snapshots` 中已存在同 9 项范围且 `requested_session_ids` 覆盖该 `session_id` 的冻结快照，则本批次必须满足 `instant(batch["synced_at"]) > instant(snapshot["available_at"])`，否则抛 `ValueError("market_sync_clock_regressed")`！确保任何已冻结的历史快照在 `as_of` 重放时数学上永不漂移。
   - **`build_market_snapshot_from_ledger(market_dir, request)`**（严格只读）与 **`freeze_market_snapshot_from_ledger(market_dir, request)`**（原子冻结）：
     - 校验 `validate_market_snapshot_request(request)`；加载绑定日历并校验 `is_synthetic` 一致、`requested_session_ids` 全在日历内且严格按日历会话顺序排列；
     - 对每个 `session_id` 在 `market_observations` 中严格筛选 `scope_key == target_scope_key` 且 `instant(obs.synced_at) <= instant(request["as_of"])` 的可见观测，取 `synced_at` 最大者（由于每条修订链 `synced_at` 严格递增且单根不分叉，可见最新修订唯一确定！）；
     - 若无可见观测 -> 不造假、不补零，在 `session_issues` 写入 `{"session_id": sid, "issue_code": "provider_delayed"}`；
     - 若最新可见观测为 `status == "ok"` -> 组装 `bars` 项（`bar_version_id = obs["observation_id"]`、`available_at = obs["synced_at"]` 系统可用时刻、原样 `open`/`high`/`low`/`close`/`corporate_action_flag`），并按 `missing_open`（`open is None`）与 `unadjusted_corporate_action`（`adjustment_method == "unadjusted"` 且 `corporate_action_flag != "none"`）补充 `session_issues`；
     - 若最新可见观测为 `status in {"provider_delayed", "permanently_missing", "suspended"}` -> 无 bar，写入 `{"session_id": sid, "issue_code": status}`；
     - 经 `review.maturity.build_review_market_snapshot` 与 `validate_review_market_snapshot` 冻结 `bar_sha256` 与 `manifest_sha256`；
     - `freeze_market_snapshot_from_ledger` 将其追加写入 `frozen_market_snapshots`（同 `market_snapshot_id` 且规范 JSON 全等 -> `idempotent_replay=True`；有差异 -> `ValueError("market_snapshot_id_conflict")`），返回 `market-snapshot-record/0.1`。

4. **严格只读查询与全库核验**：
   - `verify_market_ledger(market_dir)`：预检非链接 + 100 字节头 + `header[18:20] == b"\x01\x01"` + 零 `-wal`/`-shm`/`-journal`（含悬空 NTFS 连接点），`?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY`，校验 `sqlite_schema` DDL 与参考内存库完全一致、`integrity_check`、`foreign_key_check`、全部日历校验与无环单调链、全部同步批次复跑 `audit_market_sync_batch` 与 `quality_report_payload` 全等及 `commit_eligible == True`、全部观测链无环单调及无分叉、全部冻结快照 `validate_review_market_snapshot` 及按 `snapshot["available_at"]` 点位重放精确一致，返回 `market-ledger-verification/0.1`。
   - 配套只读读取函数：`read_market_calendar(market_dir, calendar_snapshot_id)`、`export_calendar_from_ledger(market_dir, calendar_snapshot_id)`、`list_market_calendar_chain(market_dir, root_calendar_snapshot_id)`、`list_observation_revisions(market_dir, *, instrument_id, is_synthetic, provider_id, instrument_master_version, calendar_snapshot_id, currency, price_return_type, adjustment_method, session_id)`、`read_frozen_market_snapshot(market_dir, market_snapshot_id)`。

5. **Tushare 离线样本桥接辅助（纯内存，位于 `src/market_intel/market/quality.py`）**：
   - `build_sync_batch_from_tushare_sample(raw_bytes, calendar_version, *, expected_symbol, sync_batch_id, instrument_id, provider_id, instrument_master_version, currency, price_return_type, adjustment_method, synced_at, provider_available_at, observation_id_prefix, is_synthetic=None)`：直接调用 `adapters.market.tushare_sample.parse_index_daily_sample`（不修改原适配器），计算 `source_response_sha256 = sha256(raw_bytes).hexdigest()`，将解析出的 OHLC 行映射为规范 `market-sync-batch/0.1`（缺失/未知日期映射到对应 `session_id` 或保留非交易日日期以供 `audit_market_sync_batch` 检出）。

---

## 5. CLI 子命令（纯 Python 参数循环，零 `argparse` / 零 `getopt` / 零 `os.environ` 读取）

在 `src/market_intel/cli.py` `main()` 前置分派中新增 7 条子命令（复用 `_ops01_parse` 与 `_read_review_input`，文件上限 2 MiB，拒绝重复键/`NaN`/`Infinity`/UTF-8 BOM/UNC/链接/路径重叠，stderr 安全 JSON 零金丝雀回显）：

1. **`build-market-calendar`**（严格只读）：
   ```powershell
   python -m market_intel build-market-calendar (--spec <file> | --market-dir <dir> --calendar-snapshot-id <id>) [--export-evaluation-calendar]
   ```
   - 输出 `market-calendar-version/0.1`（或指定 `--export-evaluation-calendar` 时输出 `evaluation-session-calendar/0.1`）。错误 `reason = "market_calendar_invalid"`。
2. **`commit-market-calendar`**：
   ```powershell
   python -m market_intel commit-market-calendar --market-dir <dir> --calendar <file>
   ```
   - 输出 `market-calendar-record/0.1`。错误 `reason = "market_calendar_commit_invalid"`。
3. **`audit-market-sync-batch`**（严格只读）：
   ```powershell
   python -m market_intel audit-market-sync-batch --calendar <file> --batch <file> [--max-daily-move-bps <int>]
   ```
   - 输出 `market-quality-report/0.1`；退出码 `0`（`clean`/`flagged`）、`2`（`rejected` 且 stdout 输出完整合法报告）、`1`（结构/IO/参数错误）。错误 `reason = "market_quality_audit_invalid"`。
4. **`commit-market-sync-batch`**：
   ```powershell
   python -m market_intel commit-market-sync-batch --market-dir <dir> --batch <file> [--max-daily-move-bps <int>]
   ```
   - 输出 `market-sync-record/0.1`。错误 `reason = "market_sync_commit_invalid"`。
5. **`export-market-snapshot`**（严格只读）：
   ```powershell
   python -m market_intel export-market-snapshot --market-dir <dir> (--snapshot-id <id> | --request <file>)
   ```
   - 输出 `review-market-snapshot/0.1`。错误 `reason = "market_snapshot_export_invalid"`。
6. **`freeze-market-sync-snapshot`**：
   ```powershell
   python -m market_intel freeze-market-sync-snapshot --market-dir <dir> --request <file>
   ```
   - 输出 `market-snapshot-record/0.1`。错误 `reason = "market_snapshot_freeze_invalid"`。
7. **`verify-market-ledger`**（严格只读）：
   ```powershell
   python -m market_intel verify-market-ledger --market-dir <dir>
   ```
   - 输出 `market-ledger-verification/0.1`。错误 `reason = "market_ledger_invalid"`。
