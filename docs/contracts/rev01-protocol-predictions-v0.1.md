# REV-01 评价协议与判断冻结契约 v0.1（`rev01-protocol-predictions-v0.1`）

- **状态**：冻结（Batch54 `B54-DESIGN` 权威契约）
- **所属任务**：推进 `REV-01`（冻结判断与评价协议，面向 `G4`）
- **基线前提**：保持既有 `src/market_intel/store/predictions.py` 与 `src/market_intel/contracts/prediction_input.py`（Batch17/25/26 合成原型）100% 不变；本批在独立包 `src/market_intel/review/` 与独立追加账本 `review-predictions.db` 中落地正式 `EvaluationProtocol`、`Prediction` 冻结账本、R04 窗口规划器与零 `os.environ` 只读核验，全程**离线确定性、零网络、零模型调用**。

---

## 1. 五套冻结 Schema 与双向跨字段不变量

纯契约校验器位于 `src/market_intel/review/protocol.py`（由 `src/market_intel/contracts/review_protocol.py` 导出或共用）：零 I/O、不修改入参、错误消息绝不回显不可信值/路径/密钥、全部整数字段拒绝 `bool`、全部布尔字段要求 `type(v) is bool`、拒绝 `dict`/`list`/`str` 子类、非 ASCII 数字日期/时间戳/ID、首尾空白时区与孤立代理码点。

### 1.1 `evaluation-protocol/0.1`（`validate_evaluation_protocol`）

精确包含 **20 个顶层字段**：
1. `schema_version`（`"evaluation-protocol/0.1"`）
2. `protocol_id`（纯 ASCII 合法 ID）
3. `protocol_version`（纯 ASCII 合法 ID）
4. `is_synthetic`（`bool`）
5. `created_at`（纯 ASCII UTC `Z`）
6. `start_rule`（`"next_session_open_strictly_after_committed_at" | "next_session_close_strictly_after_committed_at"`）
7. `horizon_sessions`（`int`, `1..5`）
8. `direction_basis`（`"benchmark_relative" | "absolute_return"`）
9. `target_instrument_id`（纯 ASCII 合法 ID）
10. `benchmark_instrument_id`（纯 ASCII 合法 ID 或 `null`）
11. `currency`（`"CNY" | "USD" | "HKD"`）
12. `price_return_type`（`"price_return" | "total_return"`）
13. `adjustment_method`（`"unadjusted" | "forward_adjusted" | "backward_adjusted"`）
14. `positive_threshold_bps`（`int`, `0..10000`）
15. `negative_threshold_bps`（`int`, `-10000..0`）
16. `missing_data_policy`（固定 `"mark_unavailable_no_zero_fill"`）
17. `corporate_action_policy`（`"exclude_unadjusted_split_or_dividend" | "use_adjusted_series"`）
18. `overlap_policy`（固定 `"count_independent_event_family_once"`）
19. `scoring_formula_version`（`"ar-car-open-close/0.1" | "ar-car-close-close/0.1"`）
20. `protocol_sha256`（64 位小写 hex）

**强制双向跨字段不变量**：
1. `start_rule == "next_session_open_strictly_after_committed_at"` <=> `scoring_formula_version == "ar-car-open-close/0.1"`；`start_rule == "next_session_close_strictly_after_committed_at"` <=> `scoring_formula_version == "ar-car-close-close/0.1"`。
2. `direction_basis == "absolute_return"` <=> `benchmark_instrument_id is None`；`direction_basis == "benchmark_relative"` <=> `benchmark_instrument_id is not None` 且 `benchmark_instrument_id != target_instrument_id`。
3. `adjustment_method == "unadjusted"` <=> `corporate_action_policy == "exclude_unadjusted_split_or_dividend"`（`forward_adjusted`/`backward_adjusted` <=> `"use_adjusted_series"`）。
4. `protocol_sha256 == payload_sha256({k: v for k, v in protocol.items() if k != "protocol_sha256"})`。

---

### 1.2 `evaluation-session-calendar/0.1`（`validate_session_calendar`）

精确包含 **7 个顶层字段**：
`schema_version`（`"evaluation-session-calendar/0.1"`）、`calendar_snapshot_id`（纯 ASCII ID）、`exchange`（`"SSE" | "SZSE" | "US" | "GLOBAL"`）、`timezone`（纯 ASCII 无首尾空白且 `ZoneInfo` 合法的 IANA 时区）、`is_synthetic`（`bool`）、`sessions`（列表，长度 `1..500`）、`calendar_snapshot_sha256`（64 位小写 hex，等于去掉该字段后的 `payload_sha256`）。

每条 `sessions[i]` 精确 **4 字段**：`session_id`（列表内唯一纯 ASCII ID）、`session_date`（合法公历纯 ASCII `YYYY-MM-DD`，列表内严格升序不重复）、`opens_at`（纯 ASCII UTC `Z`）、`closes_at`（纯 ASCII UTC `Z`）。
必须满足：`opens_at < closes_at`；相邻会话满足 `sessions[i].opens_at > sessions[i-1].closes_at`；`opens_at` 与 `closes_at` 转换到 `ZoneInfo(timezone)` 后的日期均等于 `session_date`。

---

### 1.3 `frozen-prediction/0.1`（`validate_frozen_prediction`）

精确包含 **26 个顶层字段**：
1. `schema_version`（`"frozen-prediction/0.1"`）
2. `prediction_id`（纯 ASCII 合法 ID）
3. `prediction_family_id`（纯 ASCII 合法 ID）
4. `event_family_id`（纯 ASCII 合法 ID）
5. `event_version_ids`（非空排序去重纯 ASCII ID 列表，`1..100`）
6. `evidence_ids`（非空排序去重纯 ASCII ID 列表，`1..100`）
7. `cluster_version_id`（纯 ASCII ID 或 `null`）
8. `model_call_id`（`call_[0-9a-f]{32}` 或 `null`）
9. `created_at`（纯 ASCII UTC `Z`）
10. `evidence_cutoff`（纯 ASCII UTC `Z`）
11. `target_instrument_id`（纯 ASCII ID）
12. `benchmark_instrument_id`（纯 ASCII ID 或 `null`）
13. `direction`（`"positive" | "negative" | "neutral" | "mixed" | "uncertain"`）
14. `direction_basis`（`"benchmark_relative" | "absolute_return"`）
15. `judgment_confidence`（`"low" | "medium" | "high"`）
16. `reasoning`（非空字符串，`1..2000` 字符，无 ASCII 控制字符）
17. `counter_evidence`（排序去重列表，每项必须属于 `evidence_ids`）
18. `abstention_reason`（非空字符串 `1..500` 无 ASCII 控制字符，或 `null`）
19. `evaluation_protocol_id`（纯 ASCII ID）
20. `evaluation_protocol_sha256`（64 位小写 hex）
21. `calendar_snapshot_id`（纯 ASCII ID）
22. `calendar_snapshot_sha256`（64 位小写 hex）
23. `rules_version`（固定 `"rev01-prediction-freeze/0.1"`）
24. `input_manifest_sha256`（64 位小写 hex）
25. `supersedes_prediction_id`（纯 ASCII ID 或 `null`，不得等于 `prediction_id`）
26. `is_synthetic`（`bool`）

**强制双向跨字段不变量**：
1. `instant(evidence_cutoff) <= instant(created_at)`。
2. `direction == "uncertain"` <=> `abstention_reason is not None`。
3. `direction_basis == "absolute_return"` <=> `benchmark_instrument_id is None`；`direction_basis == "benchmark_relative"` <=> `benchmark_instrument_id is not None` 且 `benchmark_instrument_id != target_instrument_id`。
4. `counter_evidence` 为 `evidence_ids` 子集且严格排序去重。
5. 提交绑定时还必须校验：`prediction` 与 `protocol` 的 `evaluation_protocol_id`/`evaluation_protocol_sha256`/`target_instrument_id`/`benchmark_instrument_id`/`direction_basis`/`is_synthetic` 逐项一致；与 `calendar` 的 `calendar_snapshot_id`/`calendar_snapshot_sha256`/`is_synthetic` 逐项一致；且 `instant(protocol["created_at"]) <= instant(prediction["created_at"])`。

---

### 1.4 `evaluation-window-plan/0.1`（`validate_evaluation_window_plan` & `plan_evaluation_window`）

精确包含 **17 个顶层字段**：
`schema_version`（`"evaluation-window-plan/0.1"`）、`prediction_id`、`prediction_family_id`、`event_family_id`、`content_sha256`（64 位小写 hex）、`committed_at`（纯 ASCII UTC `Z`）、`evaluation_protocol_id`、`evaluation_protocol_sha256`、`calendar_snapshot_id`、`calendar_snapshot_sha256`、`start_rule`、`horizon_sessions`（`1..5`）、`status`（`"planned" | "pending_insufficient_calendar"`）、`scoring_bucket`（`"directional" | "neutral_or_mixed" | "abstained"`）、`excluded_pre_commit_sessions_count`（非负 `int`）、`sessions`（列表，每项为 4 字段会话对象）、`is_synthetic`（`bool`）。

**R04 窗口规划硬规则**：
- `plan_evaluation_window(prediction, receipt, protocol, calendar)` 严格校验 4 份输入及其哈希绑定与 `instant(receipt["committed_at"]) >= instant(prediction["created_at"])`；
- 筛选 `calendar["sessions"]` 中满足 **`instant(session["opens_at"]) > instant(committed_at)`**（严格大于，等于开盘时刻同样排除！）的会话，记录被排除的截点前/进行中会话数为 `excluded_pre_commit_sessions_count`；
- 取前 `horizon_sessions` 个合格会话：数量等于 `horizon_sessions` 时 `status = "planned"`，否则 `status = "pending_insufficient_calendar"`；
- `scoring_bucket`：`positive`/`negative` -> `"directional"`，`neutral`/`mixed` -> `"neutral_or_mixed"`，`uncertain` -> `"abstained"`；
- 校验器强制验证 `sessions` 内每条均满足 `opens_at > committed_at`、严格递增不重叠，且 `(len(sessions) == horizon_sessions) == (status == "planned")`。

---

### 1.5 `prediction-ledger-verification/0.1`（`validate_prediction_ledger_verification`）

精确包含 **14 个顶层字段**：
`schema_version`（`"prediction-ledger-verification/0.1"`）、`status`（`"verified"`）、`read_only`（`true`）、`network_called`（`false`）、`model_called`（`false`）、`db_schema_version`（固定 `1`）、`predictions_count`、`sealed_receipts_count`、`prediction_families_count`、`event_families_count`、`corrections_count`、`synthetic_count`、`real_count`、`all_sealed`（`bool`）。

**强制双向跨字段不变量**：
- `synthetic_count + real_count == predictions_count`；
- `sealed_receipts_count <= predictions_count` 且 `all_sealed == (sealed_receipts_count == predictions_count)`；
- `prediction_families_count + corrections_count == predictions_count`；
- `predictions_count == 0` <=> `prediction_families_count == 0` 且 `event_families_count == 0` 且 `corrections_count == 0`；`predictions_count > 0` => `1 <= event_families_count <= predictions_count`。

---

## 2. 追加式不可变判断账本（`review-predictions.db`，schema 1）

位于 `src/market_intel/review/predictions.py`，在调用方指定的 `--review-dir` 下维护独立 SQLite 数据库 `review-predictions.db`（绝不修改 `market.db`）：

1. **四张核心表（均带 `BEFORE UPDATE` / `BEFORE DELETE` `RAISE(ABORT,'append_only')` 触发器）**：
   - `evaluation_protocols(protocol_sha256 TEXT PRIMARY KEY, protocol_id TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID`
   - `evaluation_calendars(calendar_snapshot_sha256 TEXT PRIMARY KEY, calendar_snapshot_id TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID`
   - `frozen_predictions(id TEXT PRIMARY KEY, family_id TEXT NOT NULL, event_family_id TEXT NOT NULL, predecessor_id TEXT UNIQUE REFERENCES frozen_predictions(id), protocol_sha256 TEXT NOT NULL REFERENCES evaluation_protocols(protocol_sha256), calendar_snapshot_sha256 TEXT NOT NULL REFERENCES evaluation_calendars(calendar_snapshot_sha256), content_sha256 TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID` + 唯一部分索引 `prediction_family_root ON frozen_predictions(family_id) WHERE predecessor_id IS NULL` + `BEFORE INSERT` 守卫触发器（拦截重复 `id`、重复 `predecessor_id`、同族双根、前驱未封存或上下文不一致的更正！）
   - `prediction_commit_receipts(prediction_id TEXT PRIMARY KEY REFERENCES frozen_predictions(id), content_sha256 TEXT NOT NULL, committed_at TEXT NOT NULL) WITHOUT ROWID` + `BEFORE INSERT` 守卫触发器（校验 `content_sha256` 匹配及前驱已封存）
2. **两阶段提交与幂等性**：
   - 锁定的历史更正不可变上下文字段：`prediction_family_id`、`event_family_id`、`target_instrument_id`、`benchmark_instrument_id`、`direction_basis`、`evaluation_protocol_id`、`evaluation_protocol_sha256`、`calendar_snapshot_id`、`calendar_snapshot_sha256`、`is_synthetic`。
   - 同 `prediction_id` + 相同规范内容重复提交为幂等返回（保留原 `committed_at` 不变）；同 `prediction_id` + 任何字段差异抛出 `ValueError("prediction_id_conflict")`。
   - `committed_at` 必须为纯 UTC `Z` 且满足 `committed_at >= created_at`；若存在前驱，还必须满足 `committed_at >= predecessor.committed_at`（时钟回退抛出 `ValueError("prediction_clock_regressed")`）。
   - 返回封存记录 `frozen-prediction-record/0.1`（精确 5 字段：`schema_version`、`prediction`、`receipt`（4 字段 `prediction-commit-receipt/0.1`：`schema_version`/`prediction_id`/`content_sha256`/`committed_at`）、`window_plan`、`content_sha256`）。
3. **严格只读核验与路径安全**：
   - 全路径拒绝 UNC、符号链接及 Windows 实/悬空 NTFS 连接点（`_linked`）。
   - `verify_prediction_ledger`、`read_frozen_prediction`、`list_prediction_family_chain` 严格只读：打开 `review-predictions.db` 前预检非链接 + 100 字节 SQLite 头 + 回滚日志模式（`header[18:20] == b"\x01\x01"`）+ 禁 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点），以 `?mode=ro` + `PRAGMA query_only=ON` 核验 schema DDL/触发器一致性、`integrity_check`、`foreign_key_check`、全部对象契约、哈希与无环不分叉的更正链条。

---

## 3. CLI 子命令（纯 Python 参数解析，零 `getopt` / 零 `argparse` / 零 `os.environ` 读取）

1. **`freeze-evaluation-protocol`**：
   ```powershell
   python -m market_intel freeze-evaluation-protocol --input <protocol_json>
   ```
   - 严格只读（<= 1 MiB 严格 JSON，拒绝重复键/`NaN`/`Infinity`）；若输入缺少 `protocol_sha256` 则按规范计算补齐后经 `validate_evaluation_protocol` 校验输出，若已含 `protocol_sha256` 则严格核验匹配后输出规范 JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"evaluation_protocol_invalid"}`）。
2. **`commit-prediction`**：
   ```powershell
   python -m market_intel commit-prediction --review-dir <dir> --protocol <file> --calendar <file> --prediction <file> [--committed-at <UTC_Z>]
   ```
   - 校验三份输入（各 <= 1 MiB 严格 JSON，拒绝 UNC/链接及 `--review-dir` 与输入路径重叠），提交封存并返回 `frozen-prediction-record/0.1` JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"prediction_commit_invalid"}`）。
3. **`verify-prediction-ledger`**：
   ```powershell
   python -m market_intel verify-prediction-ledger --review-dir <dir>
   ```
   - 严格只读校验 `review-predictions.db`，输出 `prediction-ledger-verification/0.1` JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"prediction_ledger_invalid"}`）。
