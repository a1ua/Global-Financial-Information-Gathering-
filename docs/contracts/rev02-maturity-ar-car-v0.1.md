# REV-02 成熟队列与 AR/CAR 精确核对契约 v0.1（`rev02-maturity-ar-car-v0.1`）

- **状态**：冻结（Batch55 `B55-DESIGN` 权威契约）
- **所属任务**：推进 `REV-02`（实现成熟队列与 AR/CAR 核对，面向 `G4`）
- **上游依赖与基线**：
  - 严格复用 Batch54 已验收的 `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`、`src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py` 与只读 `review-predictions.db`（schema 1）。
  - 保持 Batch54 的 `review/protocol.py`、`review/predictions.py` 以及既有合成原型 `contracts/abnormal_return.py`、`contracts/market_snapshot.py`、`store/predictions.py` **100% 不变**。
  - 本批在 `src/market_intel/review/maturity.py` 与 `src/market_intel/review/calculate.py` 落地正式成熟队列（R05）、精确 `Fraction` 8 位小数 AR/CAR 与整数 bps 命中判定、以及独立追加式重算账本 `review-results.db`（R06，schema 1），全程**离线确定性、零网络、零模型调用、不代表授权真实行情已接入或模型研究有效性已验证**。

---

## 1. 通用校验铁律（零歧义）

全部 5 套纯契约校验器必须满足：
1. **纯内存、零 I/O、零 `os.environ` 读取、绝不修改入参**（返回新对象或仅做校验）。
2. **严格类型检查**：
   - 对象必须满足 `type(v) is dict` 且全部键满足 `type(k) is str`（拒绝 `dict`/`str` 子类、缺键、多键）；
   - 列表必须满足 `type(v) is list`；
   - 布尔必须满足 `type(v) is bool`（拒绝 `0`/`1`）；
   - 整数必须满足 `type(v) is int`（拒绝 `bool` 与 `int` 子类）；
   - 字符串必须满足 `type(v) is str` 且 UTF-8 可编码（拒绝孤立代理码点 `\ud800..\udfff`）；
   - ID、日期、时间戳、哈希、价格与固定小数收益必须为纯 ASCII（拒绝全角/非 ASCII 数字与空白）。
3. **错误消息安全**：校验失败抛出 `ContractError`（或模块规定公开 `ValueError` 错误码），**绝不回显**不可信输入值、文件路径或任何密钥。
4. **价格与固定小数格式**：
   - 正价格字符串正则：`^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,8})?$` 且 `Fraction(value) > 0`（拒绝 `0`、`0.00`、负号、前导 `+`、前导冗余 `0` 如 `"0010"`、科学计数法、非 ASCII 数字）。
   - 8 位固定小数收益字符串正则：`^-?(?:0|[1-9][0-9]*)\.[0-9]{8}$` 且禁止 `"-0.00000000"`（零值固定为 `"0.00000000"`）。
   - 严禁将缺失值 `null` 转为 `0` 或 `"0.00000000"`。

---

## 2. 五套冻结 Schema 与双向跨字段不变量

### 2.1 `review-market-snapshot/0.1`（`validate_review_market_snapshot` & `build_review_market_snapshot`）

位于 `src/market_intel/review/maturity.py`，表示单一标的在给定 `available_at` 截点冻结的版本化 OHLC 行情快照（支持 `is_synthetic=true` 与 `is_synthetic=false`，真实/合成严禁混用）。

精确包含 **16 个顶层字段**：
1. `schema_version`：固定 `"review-market-snapshot/0.1"`
2. `market_snapshot_id`：纯 ASCII 合法 ID
3. `instrument_id`：纯 ASCII 合法 ID
4. `is_synthetic`：`bool`
5. `available_at`：纯 ASCII UTC `Z`（快照整体冻结可用时间）
6. `provider_id`：纯 ASCII 合法 ID
7. `instrument_master_version`：纯 ASCII 合法 ID
8. `calendar_snapshot_id`：纯 ASCII 合法 ID
9. `calendar_snapshot_sha256`：64 位小写 hex
10. `currency`：`"CNY" | "USD" | "HKD"`
11. `price_return_type`：`"price_return" | "total_return"`
12. `adjustment_method`：`"unadjusted" | "forward_adjusted" | "backward_adjusted"`
13. `requested_session_ids`：非空去重纯 ASCII ID 列表（`1..500`，保持交易会话时间顺序）
14. `bars`：列表（长度 `0..len(requested_session_ids)`），每项精确 **10 个字段**：
    - `bar_version_id`：纯 ASCII 合法 ID（`bars` 内唯一）
    - `session_id`：纯 ASCII 合法 ID（必须属于 `requested_session_ids`，且按 `requested_session_ids` 下标严格递增、不重复）
    - `session_date`：纯 ASCII 合法公历 `YYYY-MM-DD`（`bars` 内严格递增）
    - `available_at`：纯 ASCII UTC `Z`（必须满足 `instant(bar["available_at"]) <= instant(snapshot["available_at"])`）
    - `open`：正价格字符串或 `null`
    - `high`：正价格字符串
    - `low`：正价格字符串
    - `close`：正价格字符串
    - `corporate_action_flag`：`"none" | "split" | "dividend" | "split_and_dividend"`
    - `bar_sha256`：64 位小写 hex，等于去掉 `bar_sha256` 后的 `payload_sha256(bar)`
15. `session_issues`：列表（长度 `0..1000`），每项精确 **2 个字段**：
    - `session_id`：纯 ASCII 合法 ID（必须属于 `requested_session_ids`）
    - `issue_code`：`"provider_delayed" | "permanently_missing" | "suspended" | "missing_open" | "unadjusted_corporate_action"`
    - 列表必须按 `(requested_index[session_id], issue_code)` 严格递增排序且无重复对。
16. `manifest_sha256`：64 位小写 hex，等于去掉 `manifest_sha256` 后的 `payload_sha256(snapshot)`。

**强制双向跨字段不变量**：
1. 每条 `bar` 必须满足 `Fraction(low) <= Fraction(close) <= Fraction(high)`；若 `open is not None`，还必须满足 `Fraction(low) <= Fraction(open) <= Fraction(high)`。
2. `requested_session_ids` 中**未出现在 `bars` 里的每个 `session_id`**，在 `session_issues` 中**必须至少携带** `{"provider_delayed", "permanently_missing", "suspended"}` 之一（禁止静默缺失）。
3. **出现在 `bars` 里的 `session_id`**，在 `session_issues` 中**严禁携带** `"provider_delayed"` 或 `"permanently_missing"`（允许在停牌有平盘 K 线时携带 `"suspended"`）。
4. `"missing_open"` 出现在某 `session_id` 的 `session_issues` 中 **<=>** 该 `session_id` 存在 `bar` 且 `bar["open"] is None`。
5. `"unadjusted_corporate_action"` 出现在某 `session_id` 的 `session_issues` 中 **<=>** `snapshot["adjustment_method"] == "unadjusted"` 且该 `session_id` 存在 `bar` 且 `bar["corporate_action_flag"] != "none"`。
6. `build_review_market_snapshot(spec)`：在深拷贝上自动补齐缺失的 `bar_sha256` / `manifest_sha256`（若调用方已提供则严格校验匹配），并经 `validate_review_market_snapshot` 校验后返回。

**绑定校验（与冻结 `protocol`、`calendar`、`as_of` 交叉绑定时）**：
- `snapshot["instrument_id"] == expected_instrument_id`；
- `snapshot["is_synthetic"] == protocol["is_synthetic"]`；
- `snapshot["currency"] == protocol["currency"]`、`snapshot["price_return_type"] == protocol["price_return_type"]`、`snapshot["adjustment_method"] == protocol["adjustment_method"]`；
- `snapshot["calendar_snapshot_id"] == calendar["calendar_snapshot_id"]` 且 `snapshot["calendar_snapshot_sha256"] == calendar["calendar_snapshot_sha256"]`；
- `instant(snapshot["available_at"]) <= instant(as_of)`（防未来快照泄露）；
- `snapshot["requested_session_ids"]` 全部存在于 `calendar["sessions"]` 且按日历会话顺序严格递增；
- 每条 `bar` 的 `session_date` 必须等于对应日历会话的 `session_date`，且 **`instant(bar["available_at"]) >= instant(calendar_session["closes_at"])`**（日频收盘 K 线不可能在对应交易会话收盘前可用！）。

---

### 2.2 `maturity-queue-entry/0.1` 与 `maturity-queue/0.1`

#### `maturity-queue-entry/0.1`（`validate_maturity_queue_entry`，精确 **22 个顶层字段**）
1. `schema_version`：`"maturity-queue-entry/0.1"`
2. `prediction_id`
3. `prediction_family_id`
4. `event_family_id`
5. `content_sha256`（64 位小写 hex）
6. `committed_at`（纯 ASCII UTC `Z`）
7. `evaluation_protocol_id`
8. `evaluation_protocol_sha256`（64 位小写 hex）
9. `calendar_snapshot_id`
10. `calendar_snapshot_sha256`（64 位小写 hex）
11. `scoring_formula_version`（`"ar-car-open-close/0.1" | "ar-car-close-close/0.1"`）
12. `direction_basis`（`"benchmark_relative" | "absolute_return"`）
13. `scoring_bucket`（`"directional" | "neutral_or_mixed" | "abstained"`）
14. `horizon_sessions`（`int`, `1..5`）
15. `start_session_id`（纯 ASCII ID 或 `null`）
16. `end_session_id`（纯 ASCII ID 或 `null`）
17. `window_closes_at`（纯 ASCII UTC `Z` 或 `null`）
18. `required_session_ids`（纯 ASCII ID 列表，去重）
19. `state`（`"pending" | "eligible" | "unavailable" | "excluded"`）
20. `reason_codes`（严格升序去重字符串列表）
21. `superseded_by_prediction_id`（纯 ASCII ID 或 `null`，不得等于 `prediction_id`）
22. `is_synthetic`（`bool`）

**三类封闭原因码集合**：
- `PENDING_REASON_CODES` = `{"window_calendar_incomplete", "close_exit_calendar_incomplete", "window_not_closed", "target_snapshot_missing", "benchmark_snapshot_missing", "target_provider_delayed", "benchmark_provider_delayed"}`
- `UNAVAILABLE_REASON_CODES` = `{"target_permanently_missing", "benchmark_permanently_missing", "target_missing_open", "benchmark_missing_open"}`
- `EXCLUDED_REASON_CODES` = `{"target_suspended", "benchmark_suspended", "target_unadjusted_corporate_action", "benchmark_unadjusted_corporate_action"}`

**强制双向跨字段不变量**：
1. 日历不完整判定：
   - `reason_codes in {["window_calendar_incomplete"], ["close_exit_calendar_incomplete"]}` **<=>** `start_session_id is None` 且 `end_session_id is None` 且 `window_closes_at is None` 且 `required_session_ids == []`；
   - 否则 `start_session_id`、`end_session_id`、`window_closes_at` 均非空，`required_session_ids[0] == start_session_id`，`required_session_ids[-1] == end_session_id`，且 `len(required_session_ids)` 等于：
     - `horizon_sessions`（当 `scoring_formula_version == "ar-car-open-close/0.1"`）；
     - `horizon_sessions + 1`（当 `scoring_formula_version == "ar-car-close-close/0.1"`）。
2. `close_exit_calendar_incomplete` 仅允许在 `scoring_formula_version == "ar-car-close-close/0.1"` 出现；`window_not_closed` 若出现则 `reason_codes == ["window_not_closed"]`。
3. `benchmark_*` 原因码在 `direction_basis == "absolute_return"` 下严格禁止；`*_missing_open` 原因码在 `scoring_formula_version == "ar-car-close-close/0.1"` 下严格禁止。
4. 状态与原因码双向绑定：
   - `state == "eligible"` **<=>** `reason_codes == []` 且 `start_session_id is not None`；
   - `state == "pending"` **<=>** `len(reason_codes) >= 1` 且 `set(reason_codes) <= PENDING_REASON_CODES`；
   - `state == "unavailable"` **<=>** `bool(set(reason_codes) & UNAVAILABLE_REASON_CODES)` 且 `not (set(reason_codes) & EXCLUDED_REASON_CODES)` 且 `start_session_id is not None` 且不含日历/未收盘/`*_snapshot_missing` 码；
   - `state == "excluded"` **<=>** `bool(set(reason_codes) & EXCLUDED_REASON_CODES)` 且 `start_session_id is not None` 且不含日历/未收盘/`*_snapshot_missing` 码。

#### `maturity-queue/0.1`（`validate_maturity_queue`，精确 **14 个顶层字段**）
1. `schema_version`：`"maturity-queue/0.1"`
2. `as_of`（纯 ASCII UTC `Z`）
3. `read_only`（固定 `true`）
4. `network_called`（固定 `false`）
5. `model_called`（固定 `false`）
6. `market_data_checked`（`bool`）
7. `total_entries`（非负 `int`）
8. `pending_count`（非负 `int`）
9. `eligible_count`（非负 `int`）
10. `unavailable_count`（非负 `int`）
11. `excluded_count`（非负 `int`）
12. `post_as_of_predictions_excluded_count`（非负 `int`）
13. `unsealed_predictions_excluded_count`（非负 `int`）
14. `entries`（`maturity-queue-entry/0.1` 列表，按 `(instant(committed_at), prediction_id)` 严格升序排列且 `prediction_id` 唯一）

**强制双向跨字段不变量**：
- `pending_count + eligible_count + unavailable_count + excluded_count == total_entries == len(entries)`，且各项精确等于 `entries` 中对应状态数量；
- 每条 `entry` 均满足 `instant(entry["committed_at"]) <= instant(as_of)`；
- 若 `market_data_checked is False`：任何 `entry` 均不得携带快照派生原因码（`*_snapshot_missing`、`*_provider_delayed`、`*_permanently_missing`、`*_missing_open`、`*_suspended`、`*_unadjusted_corporate_action`），因此 `unavailable_count == 0` 且 `excluded_count == 0`。

---

### 2.3 `review-result/0.1`（`validate_review_result`，精确 **37 个顶层字段**）

位于 `src/market_intel/review/calculate.py`，表示针对已成熟窗口并绑定精确行情快照的不可变评价结果（持久化于 `review-results.db`）。

1. `schema_version`：`"review-result/0.1"`
2. `review_result_id`：纯 ASCII 合法 ID
3. `prediction_id`：纯 ASCII 合法 ID
4. `prediction_family_id`：纯 ASCII 合法 ID
5. `event_family_id`：纯 ASCII 合法 ID
6. `overlap_event_family_ids`：非空排序去重纯 ASCII ID 列表（`1..100`，必须包含 `event_family_id`；`REV-02` 生成时固定为 `[prediction["event_family_id"]]`）
7. `prediction_content_sha256`：64 位小写 hex
8. `committed_at`：纯 ASCII UTC `Z`
9. `evaluation_protocol_id`：纯 ASCII 合法 ID
10. `evaluation_protocol_sha256`：64 位小写 hex
11. `calendar_snapshot_id`：纯 ASCII 合法 ID
12. `calendar_snapshot_sha256`：64 位小写 hex
13. `algorithm_version`：固定 `"rev02-ar-car/0.1"`
14. `scoring_formula_version`：`"ar-car-open-close/0.1" | "ar-car-close-close/0.1"`
15. `direction`：`"positive" | "negative" | "neutral" | "mixed" | "uncertain"`
16. `direction_basis`：`"benchmark_relative" | "absolute_return"`
17. `scoring_bucket`：`"directional" | "neutral_or_mixed" | "abstained"`
18. `horizon_sessions`：`int`（`1..5`）
19. `target_market_snapshot_id`：纯 ASCII 合法 ID
20. `target_market_snapshot_sha256`：64 位小写 hex
21. `benchmark_market_snapshot_id`：纯 ASCII 合法 ID 或 `null`
22. `benchmark_market_snapshot_sha256`：64 位小写 hex 或 `null`
23. `input_manifest_sha256`：64 位小写 hex，**精确等于**以下 12 键对象的 `payload_sha256`：
    ```json
    {
      "algorithm_version": "rev02-ar-car/0.1",
      "benchmark_market_snapshot_id": "...",
      "benchmark_market_snapshot_sha256": "...",
      "calendar_snapshot_id": "...",
      "calendar_snapshot_sha256": "...",
      "committed_at": "...",
      "evaluation_protocol_id": "...",
      "evaluation_protocol_sha256": "...",
      "prediction_content_sha256": "...",
      "prediction_id": "...",
      "target_market_snapshot_id": "...",
      "target_market_snapshot_sha256": "..."
    }
    ```
24. `evaluation_kind`：`"first_evaluation" | "revision_recalculation"`
25. `supersedes_review_result_id`：纯 ASCII 合法 ID 或 `null`
26. `as_of`：纯 ASCII UTC `Z`
27. `calculated_at`：纯 ASCII UTC `Z`
28. `state`：`"evaluated" | "unavailable" | "excluded"`（**严禁将未成熟 `pending` 写入 `review-result/0.1`**）
29. `reason_codes`：严格升序去重字符串列表
30. `start_session_id`：纯 ASCII 合法 ID
31. `end_session_id`：纯 ASCII 合法 ID
32. `segments`：列表（每项精确 **8 个字段**：`session_id`、`session_date`、`basis`（`"open_to_close" | "close_to_close"`）、`target_bar_version_id`、`benchmark_bar_version_id`（`str | null`）、`target_return`（8 位小数）、`benchmark_return`（8 位小数或 `null`）、`abnormal_return`（8 位小数））
33. `target_return`：8 位小数或 `null`
34. `benchmark_return`：8 位小数或 `null`
35. `car`：8 位小数或 `null`
36. `direction_hit`：`bool | null`
37. `is_synthetic`：`bool`

**强制双向跨字段不变量**：
1. `scoring_bucket` 与 `direction` 严格匹配（`positive`/`negative` <=> `directional`；`neutral`/`mixed` <=> `neutral_or_mixed`；`uncertain` <=> `abstained`）。
2. `(direction_basis == "absolute_return")` **<=>** `benchmark_market_snapshot_id is None` 且 `benchmark_market_snapshot_sha256 is None`；`benchmark_relative` 下两者均非空。
3. `(evaluation_kind == "first_evaluation")` **<=>** `supersedes_review_result_id is None`；`revision_recalculation` 下 `supersedes_review_result_id` 非空且 `!= review_result_id`。
4. `instant(committed_at) <= instant(as_of) <= instant(calculated_at)`。
5. `input_manifest_sha256` 严格等于由上述 12 个字段重新计算的 `payload_sha256`。
6. `(start_session_id == end_session_id)` **<=>** `(scoring_formula_version == "ar-car-open-close/0.1" and horizon_sessions == 1)`。
7. 状态、原因码与计算字段双向绑定：
   - `state == "evaluated"` **<=>** `reason_codes == []` 且 `len(segments) == horizon_sessions` 且 `target_return is not None` 且 `car is not None` 且 `(benchmark_return is not None) == (direction_basis == "benchmark_relative")`；
   - `state == "unavailable"` **<=>** `bool(set(reason_codes) & UNAVAILABLE_REASON_CODES)` 且 `not (set(reason_codes) & EXCLUDED_REASON_CODES)` 且 `set(reason_codes) <= (UNAVAILABLE_REASON_CODES | {"target_provider_delayed", "benchmark_provider_delayed"})` 且 `segments == []` 且 `target_return is None` 且 `benchmark_return is None` 且 `car is None` 且 `direction_hit is None`；
   - `state == "excluded"` **<=>** `bool(set(reason_codes) & EXCLUDED_REASON_CODES)` 且 `set(reason_codes) <= (EXCLUDED_REASON_CODES | UNAVAILABLE_REASON_CODES | {"target_provider_delayed", "benchmark_provider_delayed"})` 且 `segments == []` 且 `target_return is None` 且 `benchmark_return is None` 且 `car is None` 且 `direction_hit is None`；
   - `benchmark_*` 原因码在 `absolute_return` 下禁用；`*_missing_open` 原因码在 `ar-car-close-close/0.1` 下禁用。
8. `(direction_hit is not None)` **<=>** `(state == "evaluated" and scoring_bucket == "directional")`。
9. 当 `state == "evaluated"` 时，`segments` 满足：
   - `session_date` 严格递增、`session_id` 唯一；
   - 每段 `(benchmark_bar_version_id is not None) == (benchmark_return is not None) == (direction_basis == "benchmark_relative")`；
   - 若 `direction_basis == "absolute_return"`，每段 `abnormal_return == target_return`；
   - 若 `scoring_formula_version == "ar-car-open-close/0.1"`：`segments[0]["basis"] == "open_to_close"`、后续段均为 `"close_to_close"`、`segments[0]["session_id"] == start_session_id`、`segments[-1]["session_id"] == end_session_id`；
   - 若 `scoring_formula_version == "ar-car-close-close/0.1"`：全部段均为 `"close_to_close"`、`start_session_id` 不在 `segments` 的 `session_id` 中、`segments[-1]["session_id"] == end_session_id`。

---

### 2.4 `review-evaluation-outcome/0.1`（`validate_review_evaluation_outcome`，精确 **6 个顶层字段**）

1. `schema_version`：`"review-evaluation-outcome/0.1"`
2. `status`：`"recorded" | "pending_not_recorded"`
3. `persisted`：`bool`
4. `idempotent_replay`：`bool`
5. `maturity_entry`：`maturity-queue-entry/0.1`
6. `review_result`：`review-result/0.1 | null`

**强制双向跨字段不变量**：
- `status == "recorded"` **<=>** `persisted is True` 且 `review_result is not None` 且 `maturity_entry["state"] in {"eligible", "unavailable", "excluded"}`；
- `status == "pending_not_recorded"` **<=>** `persisted is False` 且 `idempotent_replay is False` 且 `review_result is None` 且 `maturity_entry["state"] == "pending"`；
- 当 `review_result is not None` 时：
  - `(maturity_entry["state"] == "eligible")` **<=>** `(review_result["state"] == "evaluated")`；
  - 若 `maturity_entry["state"] in {"unavailable", "excluded"}`，则 `review_result["state"] == maturity_entry["state"]` 且 `review_result["reason_codes"] == maturity_entry["reason_codes"]`；
  - 二者的 `prediction_id`、`prediction_family_id`、`event_family_id`、`content_sha256`/`prediction_content_sha256`、`committed_at`、`evaluation_protocol_id/sha256`、`calendar_snapshot_id/sha256`、`scoring_formula_version`、`direction_basis`、`scoring_bucket`、`horizon_sessions`、`start_session_id`、`end_session_id`、`is_synthetic` 必须逐项相等。

---

### 2.5 `review-results-ledger-verification/0.1`（`validate_review_results_verification`，精确 **17 个顶层字段**）

1. `schema_version`：`"review-results-ledger-verification/0.1"`
2. `status`：固定 `"verified"`
3. `read_only`：固定 `true`
4. `network_called`：固定 `false`
5. `model_called`：固定 `false`
6. `db_schema_version`：固定 `1`
7. `snapshots_count`（非负 `int`）
8. `results_count`（非负 `int`）
9. `first_evaluations_count`（非负 `int`）
10. `revision_recalculations_count`（非负 `int`）
11. `evaluated_count`（非负 `int`）
12. `unavailable_count`（非负 `int`）
13. `excluded_count`（非负 `int`）
14. `synthetic_count`（非负 `int`）
15. `real_count`（非负 `int`）
16. `distinct_predictions_count`（非负 `int`）
17. `distinct_event_families_count`（非负 `int`）

**强制双向跨字段不变量**：
- `first_evaluations_count + revision_recalculations_count == results_count`；
- `evaluated_count + unavailable_count + excluded_count == results_count`；
- `synthetic_count + real_count == results_count`；
- `distinct_predictions_count == first_evaluations_count`；
- `results_count == 0` **<=>** `distinct_event_families_count == 0`；
- `results_count > 0` => `1 <= distinct_event_families_count <= distinct_predictions_count` 且 `snapshots_count >= 1`。

---

## 3. R05 成熟队列判定优先级与防前视规则

在 `src/market_intel/review/maturity.py` 中实现：

1. **账本截点过滤（`build_maturity_queue(review_dir, *, as_of, snapshots=None)`）**：
   - 在**单次只读事务**（`?mode=ro` + `PRAGMA query_only=ON`）中完整核验 `review-predictions.db`（复用 Batch54 全部 schema/integrity/FK/hash/chain 校验）并读取全部冻结记录及其绑定的 `protocol` 与 `calendar`；
   - 未封存记录（`receipt is None`）不入队，计入 `unsealed_predictions_excluded_count`；
   - `instant(receipt["committed_at"]) > instant(as_of)` 的未来提交记录不入队，计入 `post_as_of_predictions_excluded_count`；
   - `superseded_by_prediction_id` 仅使用同家族内满足 `committed_at <= as_of` 的直接后继计算（**绝不泄露晚于 `as_of` 提交的未来更正**！）。
2. **快照匹配（当 `snapshots is not None`）**：
   - `snapshots` 必须为 `list`（长度 `0..200`），每项通过 `validate_review_market_snapshot` 且 `instant(snapshot["available_at"]) <= instant(as_of)`（任何未来快照直接拒绝并抛出 `ValueError("maturity_queue_invalid")`！）；
   - `market_snapshot_id` 列表内唯一；且六元组 `(instrument_id, calendar_snapshot_sha256, currency, price_return_type, adjustment_method, is_synthetic)` 在列表内唯一（拒绝歧义重复快照）；
   - 绑定到某条预测的快照还必须通过日历顺序、`session_date` 对齐与 `bar.available_at >= session.closes_at` 校验（任一违规直接 fail-closed 报错）。
3. **四步确定性成熟状态机（`classify_prediction_maturity`）**：
   - **Step 1（窗口日历完备性）**：
     - 依据 `plan_evaluation_window` 得到 `[S_1, ..., S_H]`；若 `window_plan["status"] == "pending_insufficient_calendar"` -> `state = "pending"`、`reason_codes = ["window_calendar_incomplete"]`；
     - 若 `scoring_formula_version == "ar-car-close-close/0.1"`，查找 `calendar["sessions"]` 中紧随 `S_H` 的下一会话 `S_{H+1}`；若不存在 -> `state = "pending"`、`reason_codes = ["close_exit_calendar_incomplete"]`；
     - 否则确定 `required_session_ids`（`open-close` 为 `[S_1..S_H]`，`close-close` 为 `[S_1..S_{H+1}]`）、`start_session_id = S_1`、`end_session_id = required[-1]`、`window_closes_at = end_session["closes_at"]`。
   - **Step 2（收盘成熟门禁）**：
     - 若 `instant(as_of) < instant(window_closes_at)` -> `state = "pending"`、`reason_codes = ["window_not_closed"]`（未收盘窗口永远不得提前评分）。
   - **Step 3（未提供行情快照的纯日历成熟模式）**：
     - 若 `market_data_checked is False`（即 `snapshots is None`） -> `state = "eligible"`、`reason_codes = []`。
   - **Step 4（已绑定行情快照的 R05 细粒度分级，严格优先级）**：
     - 若所需标的快照未提供或其 `requested_session_ids` 未覆盖全部 `required_session_ids`：记录 `target_snapshot_missing` / `benchmark_snapshot_missing`（归入 `pending`）；
     - 否则扫描 `required_session_ids` 范围内的 `session_issues`（其中 `*_missing_open` 仅在 `ar-car-open-close/0.1` 且仅针对首会话 `S_1` 触发！）：
       - 收集全部命中代码为 `issues`；
       - **优先级 1（结构性排除 `excluded`）**：若 `issues & EXCLUDED_REASON_CODES` 非空 -> `state = "excluded"`、`reason_codes = sorted(issues)`；
       - **优先级 2（永久/开盘缺失 `unavailable`）**：否则若 `issues & UNAVAILABLE_REASON_CODES` 非空 -> `state = "unavailable"`、`reason_codes = sorted(issues)`；
       - **优先级 3（瞬态延迟/快照缺失 `pending`）**：否则若 `issues & PENDING_REASON_CODES` 非空 -> `state = "pending"`、`reason_codes = sorted(issues)`；
       - **优先级 4（可评分 `eligible`）**：否则 `state = "eligible"`、`reason_codes = []`。

---

## 4. 精确 `Fraction` AR/CAR 计算与整数 bps 方向命中规则

在 `src/market_intel/review/calculate.py` 中实现（严禁使用 `float`）：

1. **逐段精确有理数收益**：
   - `ar-car-open-close/0.1`（`H = horizon_sessions`，`required = [S_1, ..., S_H]`）：
     - 第 `1` 段（`S_1`，`basis = "open_to_close"`）：`r_1 = Fraction(close_1) / Fraction(open_1) - 1`；
     - 第 `k` 段（`k = 2..H`，`S_k`，`basis = "close_to_close"`）：`r_k = Fraction(close_k) / Fraction(close_{k-1}) - 1`。
   - `ar-car-close-close/0.1`（`H = horizon_sessions`，`required = [S_1, ..., S_{H+1}]`）：
     - 第 `k` 段（`k = 1..H`，输出会话为 `S_{k+1}`，`basis = "close_to_close"`）：`r_k = Fraction(close_{k+1}) / Fraction(close_k) - 1`（全程不引用任何 `open` 价）。
   - 超额收益 `AR_k`：
     - `benchmark_relative`：`AR_k = target_r_k - benchmark_r_k`；
     - `absolute_return`：`AR_k = target_r_k`（`benchmark_return = null`）。
2. **先精确求和再舍入（8 位固定小数）**：
   - `exact_target = sum(target_r_k)`；
   - `exact_benchmark = sum(benchmark_r_k)`（仅 `benchmark_relative`，否则 `None`）；
   - `exact_car = sum(AR_k)`；
   - 格式化函数：`scale = 10**8`，`scaled = round(exact_fraction * scale)`（Python 精确有理数银行家舍入 round-half-to-even），`sign = "-" if scaled < 0 else ""`（杜绝 `"-0.00000000"`），输出 `f"{sign}{whole}.{fractional:08d}"`。
3. **整数 bps 精确方向命中判定（使用未舍入的精确 `Fraction` `exact_car`！）**：
   - `scoring_bucket in {"neutral_or_mixed", "abstained"}`（即 `neutral` / `mixed` / `uncertain`）：`direction_hit = None`（绝不进入正负命中分母，仍保留 `segments`/`target_return`/`benchmark_return`/`car` 供描述性统计）；
   - `direction == "positive"`：
     - 当 `positive_threshold_bps == 0`：`direction_hit = (exact_car > Fraction(0))`；
     - 当 `positive_threshold_bps > 0`：`direction_hit = (exact_car >= Fraction(positive_threshold_bps, 10000))`。
   - `direction == "negative"`：
     - 当 `negative_threshold_bps == 0`：`direction_hit = (exact_car < Fraction(0))`；
     - 当 `negative_threshold_bps < 0`：`direction_hit = (exact_car <= Fraction(negative_threshold_bps, 10000))`。

---

## 5. 追加式评价与重算账本（`review-results.db`，schema 1，R06）

位于 `--review-dir/review-results.db`（与 `review-predictions.db` 物理分离，绝不修改 `review-predictions.db` 或 `market.db`）：

1. **两张 `WITHOUT ROWID` 核心表（`PRAGMA user_version = 1`、`foreign_keys = ON`、`recursive_triggers = ON`、`journal_mode = DELETE`）**：
   - `review_market_snapshots(manifest_sha256 TEXT PRIMARY KEY, market_snapshot_id TEXT NOT NULL, instrument_id TEXT NOT NULL, calendar_snapshot_sha256 TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID`
   - `review_results(id TEXT PRIMARY KEY, prediction_id TEXT NOT NULL, evaluation_protocol_id TEXT NOT NULL, algorithm_version TEXT NOT NULL, target_market_snapshot_sha256 TEXT NOT NULL REFERENCES review_market_snapshots(manifest_sha256), benchmark_market_snapshot_sha256 TEXT REFERENCES review_market_snapshots(manifest_sha256), input_manifest_sha256 TEXT NOT NULL UNIQUE, evaluation_kind TEXT NOT NULL, predecessor_id TEXT UNIQUE REFERENCES review_results(id), calculated_at TEXT NOT NULL, result_sha256 TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID`
   - 部分唯一索引：`CREATE UNIQUE INDEX review_results_first_eval_root ON review_results(prediction_id) WHERE predecessor_id IS NULL`。
   - **不可变与守卫触发器**：
     - 两表均设 `BEFORE UPDATE` 与 `BEFORE DELETE` 触发器（`RAISE(ABORT,'append_only')`）；
     - 两表均设 `BEFORE INSERT` 守卫触发器（阻止关闭 `recursive_triggers` 时的 `INSERT OR REPLACE` 覆盖、阻止非法 JSON / 列与 JSON 不一致、阻止重复 `id` / 重复 `input_manifest_sha256` / 同预测双 `first_evaluation` / 分叉 `predecessor_id` / `revision_recalculation` 违反 12 项 `LOCKED_REVISION_CONTEXT_FIELDS`）。
2. **事务前校验（pre-Tx1 铁律，防止建脏库或锁死链条）**：
   - `evaluate_and_record_prediction(...)` 在创建目录/打开 `review-results.db` 写事务前，必须完成：
     - 全部路径安全校验（`_safe_path`，拒 UNC、符号链接、实/悬空 NTFS 连接点）；
     - `review_result_id`、`prediction_id`、`evaluation_kind`、`supersedes_review_result_id`、`as_of`、显式 `calculated_at`（格式错报 `review_clock_invalid`，`< as_of` 报 `review_clock_regressed`）与 `clock` 合法性校验；
     - 严格只读核验并读取 `review-predictions.db` 中的目标已封存预测（缺失/未封存报 `review_prediction_not_found`，`as_of < committed_at` 报 `review_as_of_before_commit`）；
     - 若提供行情快照，完成完整契约与交叉绑定校验（含 `available_at <= as_of`、`bar.available_at >= session.closes_at`；若已成熟但缺少必需快照或快照未覆盖 `required_session_ids`，直接报 `review_evaluation_invalid`）；
     - 若 `classify_prediction_maturity` 判定 `state == "pending"`：立即返回 `review-evaluation-outcome/0.1`（`status="pending_not_recorded"`, `persisted=False`, `idempotent_replay=False`, `review_result=None`），**零字节写入 `review-results.db`**；
     - 若 `evaluation_kind == "revision_recalculation"` 但 `review-results.db` 尚不存在：在建库前直接报 `review_predecessor_invalid`。
3. **原子落盘、幂等与 R06 重算链**：
   - 单次 `BEGIN IMMEDIATE` 事务内：
     - 若已存在同 `id` 且同 `input_manifest_sha256` 的记录：校验 `evaluation_kind`、`supersedes_review_result_id`、计算结果一致且显式 `calculated_at`（若提供且为重算）未早于前驱 `calculated_at`，通过后幂等返回既有记录（保留原 `calculated_at` 与 `as_of`，`idempotent_replay=True`）；
     - 同 `id` 携带不同输入/字段 -> `ValueError("review_result_id_conflict")`；
     - 不同 `id` 携带已存在的相同 `input_manifest_sha256` -> `ValueError("review_input_already_evaluated")`；
     - `first_evaluation` 若该 `prediction_id` 已有记录 -> `ValueError("review_first_evaluation_exists")`；
     - `revision_recalculation` 校验前驱存在、同 `prediction_id` 与 12 项锁定上下文一致、无既有后继（禁分叉），且采样/显式 `calculated_at >= max(as_of, predecessor.calculated_at)`（时钟错误报 `review_clock_invalid`，回退报 `review_clock_regressed`）；
     - 写入快照与不可变结果，返回 `persisted=True`, `idempotent_replay=False`。
4. **严格只读核验与独立重算比对（`verify_review_results_ledger`、`read_review_result`、`list_prediction_review_chain`）**：
   - 打开 `review-predictions.db` 与 `review-results.db` 前均执行严格预检：非链接（`_linked`）、100 字节 SQLite 头、回滚日志头 `header[18:20] == b"\x01\x01"`、零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空 NTFS 连接点），再以 `?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY` 打开；
   - `verify_review_results_ledger` 核对 schema DDL 与参考内存库完全一致、`integrity_check`、`foreign_key_check`、全部快照与结果契约及 `result_sha256`、每条结果关联已封存预测、线性无环不分叉重算链与单调 `calculated_at`，并**逐条独立重算精确 AR/CAR 与 `direction_hit` 比对落盘值**（任何数值篡改必检出），返回通过自检的 `review-results-ledger-verification/0.1`。

---

## 6. CLI 子命令（纯 Python 参数循环，零 `argparse` / 零 `getopt` / 零 `os.environ` 读取）

在 `src/market_intel/cli.py` 的 `main()` 前置分派中新增 4 条子命令（均拒绝 UNC、符号链接、实/悬空 NTFS 连接点、重复 JSON 键、`NaN`/`Infinity`、UTF-8 BOM 及 `--review-dir` 与输入文件路径重叠）：

1. **`freeze-market-snapshot`**（输入文件 <= 1 MiB）：
   ```powershell
   python -m market_intel freeze-market-snapshot --input <snapshot_json>
   ```
   - 严格只读，输出规范 `review-market-snapshot/0.1` JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"review_market_snapshot_invalid"}`）。
2. **`build-maturity-queue`**（`--snapshots` 可选，<= 2 MiB JSON 数组）：
   ```powershell
   python -m market_intel build-maturity-queue --review-dir <dir> --as-of <UTC_Z> [--snapshots <snapshots_json>]
   ```
   - 严格只读，输出规范 `maturity-queue/0.1` JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"maturity_queue_invalid"}`）。
3. **`evaluate-prediction`**（`--target-snapshot` 与 `--benchmark-snapshot` 各 <= 1 MiB）：
   ```powershell
   python -m market_intel evaluate-prediction --review-dir <dir> --prediction-id <id> --as-of <UTC_Z> --review-result-id <id> [--target-snapshot <file>] [--benchmark-snapshot <file>] [--evaluation-kind first_evaluation|revision_recalculation] [--supersedes <result_id>] [--calculated-at <UTC_Z>]
   ```
   - 输出规范 `review-evaluation-outcome/0.1` JSON；退出码：
     - `0`：`status == "recorded"`（成功落盘或幂等重放）；
     - `2`：`status == "pending_not_recorded"`（未成熟或供应商延迟，零写入 `review-results.db`）；
     - `1`：失败（stderr `{"status":"failed","error_type":"ValueError","reason":"review_evaluation_invalid"}`，零写入）。
4. **`verify-review-results-ledger`**：
   ```powershell
   python -m market_intel verify-review-results-ledger --review-dir <dir>
   ```
   - 严格只读核验双账本并独立重算比对，输出规范 `review-results-ledger-verification/0.1` JSON。退出码 `0` / `1`（stderr `{"status":"failed","error_type":"ValueError","reason":"review_results_ledger_invalid"}`）。
