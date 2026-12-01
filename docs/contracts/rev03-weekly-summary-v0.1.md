# REV-03 周度样本与结果报告契约 v0.1（`rev03-weekly-summary-v0.1`）

- **状态**：冻结（Batch56 `B56-DESIGN` 权威契约）
- **所属任务**：推进 `REV-03`（实现周度样本与结果报告，闭环 `G4` 评价层代码）
- **上游依赖与基线**：
  - 严格复用 Batch54 `REV-01`（`review-predictions.db` schema 1、`review/protocol.py`、`review/predictions.py`）与 Batch55 `REV-02`（`review-results.db` schema 1、`review/maturity.py`、`review/calculate.py`）。
  - 保持 Batch54/Batch55 的全部已有源码与既有合成周报原型 `contracts/weekly_review.py` **100% 不变**。
  - 本批在 `src/market_intel/review/summary.py` 落地正式周度样本汇总（R07 独立事件家族去重计数、全分母逐条追溯、按协议/币种/收益类型/复权口径/合成标志严格分桶、精确 `Fraction` CAR 分布与整数 bps 比率、零分母 `null`）、非因果/非有效性诚实披露、纯内存安全 HTML/Markdown 双渲染器、原子非覆盖归档发布器与严格只读重渲染/账本复核验证器，全程**离线确定性、零网络、零模型调用、不代表授权真实行情已接入或模型研究有效性已验证**。

---

## 1. 通用校验与精确算术铁律

1. **纯内存、零 I/O、零 `os.environ` 读取、不修改入参**：全部纯契约校验器与双模板渲染器均不得触碰文件系统或环境变量，错误消息绝不回显不可信值、路径或密钥。
2. **严格类型检查**：
   - 对象 `type(v) is dict` 且全部键 `type(k) is str`（拒绝子类、缺键、多键）；
   - 列表 `type(v) is list`；布尔 `type(v) is bool`；整数 `type(v) is int`（拒 `bool` 与 `int` 子类）；字符串 `type(v) is str` 且 UTF-8 可编码（拒孤立代理码点）；
   - ID、日期、时间戳、哈希、8 位固定小数收益必须为纯 ASCII；
   - 文本披露字符串（`non_claims`）长度 `1..500`，禁止 ASCII 控制字符 `[\x00-\x1f\x7f]`。
3. **精确比率与零分母 `null`（严禁 `float`）**：
   - 全部比率使用整数基点 `0..10000`：`round(Fraction(numerator, denominator) * 10000)`（Python 精确有理数银行家舍入 round-half-to-even）；
   - **零分母铁律**：当 `denominator == 0` 时，对应 `*_rate_bps` 字段**必须为 `null`（`None`）**，严禁填 `0`。
4. **精确 CAR 分布（严禁 `float`）**：
   - 仅在同质协议分桶内针对 `effective_state == "evaluated"` 的全部结果计算，将各结果已冻结的 8 位小数 `car` 解析为 `Fraction(car)` 并升序排列为 `v[0..n-1]`；
   - 若 `n == 0`：`min_car`、`p25_car`、`median_car`、`p75_car`、`max_car`、`mean_car` 全部为 `null`（`None`），严禁填 `0`；
   - 若 `n >= 1`：
     - `min_car = _decimal_text(v[0])`、`max_car = _decimal_text(v[-1])`、`mean_car = _decimal_text(sum(v) / n)`；
     - 分位数（`p = 25, 50, 75`）采用精确 `R-7` 线性插值：
       `idx = Fraction(p, 100) * (n - 1)`，`lo = math.floor(idx)`，`hi = math.ceil(idx)`，
       `q = v[lo] + (idx - lo) * (v[hi] - v[lo])`，输出 `_decimal_text(q)`（8 位固定小数，银行家舍入，绝不输出 `"-0.00000000"`）。

---

## 2. 样本入选、防前视与 R06/R07 规则

`summarize_weekly_review(review_dir, *, week_monday, as_of, display_timezone="Asia/Shanghai", revision_policy="latest_as_of")` 严格只读执行：

1. **周区间与参数校验**：
   - `week_monday` 必须为纯 ASCII 合法公历 `YYYY-MM-DD` 且为星期一（`weekday() == 0`）；`week_sunday = (monday + timedelta(days=6)).isoformat()`；
   - `display_timezone` 必须为纯 ASCII、无首尾空白、无 `.`/`..` 段且 `ZoneInfo` 合法的 IANA 时区；
   - `as_of` 为纯 ASCII UTC `Z`；
   - `revision_policy` 仅允许 `"latest_as_of"` 或 `"first_evaluation_only"`。
2. **双账本只读一致性核验**：
   - 若 `<review_dir>/review-results.db` 存在（含链接检测 `_linked` 或任意 `-wal`/`-shm`/`-journal` 旁路文件）：必须按 Batch55 规则先固定结果账本快照、完成 `review-results.db` 全量核验与独立 AR/CAR 重算，再读取 `review-predictions.db`（`results_ledger_present = True`）；任一损坏/篡改/WAL/悬空连接点均 fail-closed 抛出 `ValueError("weekly_review_invalid")`；
   - 若 `<review_dir>/review-results.db` 不存在且无链接与任何旁路文件：仍必须对 `<review_dir>/review-predictions.db` 执行完整只读核验（`results_ledger_present = False`，结果集合为空）。
3. **防前视队列筛选与家族更正去重**：
   - 未封存预测（`receipt is None`）不入选，计入 `unsealed_predictions_excluded_count`；
   - `instant(receipt["committed_at"]) > instant(as_of)` 的未来提交不入选，计入 `post_as_of_predictions_excluded_count`；
   - 对剩余已封存且 `committed_at <= as_of` 的记录，计算 `committed_local_date = instant(committed_at).astimezone(ZoneInfo(display_timezone)).date()`：
     - 仅 `week_monday <= committed_local_date <= week_sunday` 的记录属于本周候选项；
     - 若某条本周候选项 `p` 在同 `prediction_family_id` 家族中存在直接后继 `child` 且 `child` 已封存且 `instant(child["committed_at"]) <= instant(as_of)`，则 `p` 截至 `as_of` 已被更正替代：**不计入**本周活跃样本分母，将其 `prediction_id` 记入 `superseded_prediction_ids` 并计入 `superseded_predictions_excluded_count`（绝不重复计入同一判断家族的多个版本，也绝不泄露 `committed_at > as_of` 的未来更正！）。
4. **R06 评价结果版本选择（防前视）**：
   - 对每条活跃预测 `p`，仅考虑 `review-results.db` 中 `prediction_id == p.prediction_id` 且 **`instant(r["calculated_at"]) <= instant(as_of)`** 的评价链前缀（自动保证 `r["as_of"] <= r["calculated_at"] <= as_of`，绝不泄露未来重算！）；
   - `revision_policy == "latest_as_of"`：取合格前缀的最后一条；若该条 `evaluation_kind == "revision_recalculation"`，`revision_recalculations_applied_count += 1`；
   - `revision_policy == "first_evaluation_only"`：仅取合格前缀的首条（`first_evaluation`）；此时 `revision_recalculations_applied_count` 恒为 `0`；
   - 若合格前缀为空：调用 `classify_prediction_maturity(..., as_of=as_of, market_data_checked=False)` 判定窗口是否收盘：
     - 窗口未收盘或日历不足 -> `effective_state = "pending"`, `matured = False`, `pending_reason` 为 `"window_not_closed"` / `"window_calendar_incomplete"` / `"close_exit_calendar_incomplete"`；
     - 窗口已收盘但尚无截至 `as_of` 的评价记录 -> `effective_state = "pending"`, `matured = True`, `pending_reason = "awaiting_evaluation"`。
5. **R07 独立事件家族去重与协议分桶隔离**：
   - 每条活跃预测保留独立 `trace_records` 行；
   - 严格按 `evaluation_protocol_sha256` 分桶（天然隔离 `evaluation_protocol_id`、`protocol_version`、`start_rule`、`scoring_formula_version`、`horizon_sessions`、`direction_basis`、`currency`、`price_return_type`、`adjustment_method`、`positive_threshold_bps`、`negative_threshold_bps` 与 `is_synthetic`），**严禁跨桶混算 CAR 或命中率**；
   - 桶内 `independent_event_families` 为桶内去重 `event_family_id` 数量；顶层 `independent_event_families` 为全周活跃样本的**并集去重** `event_family_id` 数量（绝非各桶 `independent_event_families` 简单相加！例：R07 同一事件 5 标的 × 2 窗口 = 10 条预测、2 个桶，每桶 `independent_event_families = 1`，顶层 `total_predictions = 10`、`independent_event_families = 1`）。

---

## 3. 三套冻结 Schema 与双向跨字段不变量

### 3.1 `weekly-review-summary/0.1`（`validate_weekly_review_summary`，精确 **35 个顶层字段**）

1. `schema_version`：`"weekly-review-summary/0.1"`
2. `summary_version`：固定 `"rev03-weekly-summary/0.1"`
3. `week_monday`（纯 ASCII 星期一 `YYYY-MM-DD`）
4. `week_sunday`（纯 ASCII `YYYY-MM-DD`，`== week_monday + 6d`）
5. `display_timezone`（合法 ASCII IANA 时区）
6. `as_of`（纯 ASCII UTC `Z`）
7. `revision_policy`（`"latest_as_of" | "first_evaluation_only"`）
8. `read_only`（固定 `true`）
9. `network_called`（固定 `false`）
10. `model_called`（固定 `false`）
11. `results_ledger_present`（`bool`）
12. `total_predictions`（非负 `int`）
13. `directional_predictions`（非负 `int`）
14. `neutral_or_mixed_predictions`（非负 `int`）
15. `abstained_predictions`（非负 `int`）
16. `matured_predictions`（非负 `int`）
17. `unmatured_predictions`（非负 `int`）
18. `complete_predictions`（非负 `int`）
19. `unavailable_predictions`（非负 `int`）
20. `excluded_predictions`（非负 `int`）
21. `pending_predictions`（非负 `int`）
22. `matured_pending_predictions`（非负 `int`）
23. `synthetic_predictions_count`（非负 `int`）
24. `real_predictions_count`（非负 `int`）
25. `independent_event_families`（非负 `int`）
26. `independent_event_family_ids`（严格升序去重纯 ASCII ID 列表）
27. `superseded_predictions_excluded_count`（非负 `int`）
28. `superseded_prediction_ids`（严格升序去重纯 ASCII ID 列表）
29. `post_as_of_predictions_excluded_count`（非负 `int`）
30. `unsealed_predictions_excluded_count`（非负 `int`）
31. `revision_recalculations_applied_count`（非负 `int`）
32. `disclosures`（精确 **5 字段**：`descriptive_only=True`、`proves_causality=False`、`proves_research_validity=False`、`confidence_is_calibrated_probability=False`、`non_claims` 非空字符串列表 `1..20`）
33. `buckets`（列表，按 `(evaluation_protocol_id, evaluation_protocol_sha256)` 严格升序且 `evaluation_protocol_sha256` 唯一；每项精确 **36 字段**）
34. `trace_records`（列表，按 `(instant(committed_at), prediction_id)` 严格升序且 `prediction_id` 唯一；每项精确 **25 字段**）
35. `summary_sha256`（64 位小写 hex，等于去掉 `summary_sha256` 后的 `payload_sha256(summary)`）

#### 子结构 `buckets[i]`（精确 **36 字段**）
- 协议元数据（13 字段）：`evaluation_protocol_id`、`evaluation_protocol_sha256`、`protocol_version`、`is_synthetic`、`start_rule`、`scoring_formula_version`、`horizon_sessions`、`direction_basis`、`currency`、`price_return_type`、`adjustment_method`、`positive_threshold_bps`、`negative_threshold_bps`（与 `rev01` 协议规则一致，如 `start_rule` <=> `scoring_formula_version`）。
- 样本与方向分母（14 字段）：`total_predictions`（`>= 1`）、`directional_predictions`、`neutral_or_mixed_predictions`、`abstained_predictions`、`matured_predictions`、`unmatured_predictions`、`complete_predictions`、`unavailable_predictions`、`excluded_predictions`、`pending_predictions`、`matured_pending_predictions`、`directional_complete_predictions`、`directional_hit_count`、`directional_miss_count`。
- 精确 bps 比率（4 字段，`0..10000` 或零分母 `null`）：
  - `completion_rate_bps` = `round(Fraction(complete_predictions, total_predictions) * 10000)`；
  - `matured_completion_rate_bps` = `round(Fraction(complete_predictions, matured_predictions) * 10000)`（`matured_predictions == 0` 时 `null`）；
  - `abstention_rate_bps` = `round(Fraction(abstained_predictions, total_predictions) * 10000)`；
  - `directional_hit_rate_bps` = `round(Fraction(directional_hit_count, directional_complete_predictions) * 10000)`（`directional_complete_predictions == 0` 时 `null`）。
- R07 追溯与置信度/分布（5 字段）：
  - `independent_event_families`（`>= 1`）、`independent_event_family_ids`（升序去重，`len == independent_event_families`）、`prediction_ids`（升序去重，`len == total_predictions`）；
  - `confidence_counts`（精确 3 键 `{"low": int, "medium": int, "high": int}`，三者之和 `== total_predictions`）；
  - `car_distribution`（精确 7 键：`sample_count`、`min_car`、`p25_car`、`median_car`、`p75_car`、`max_car`、`mean_car`；`sample_count == complete_predictions`；`sample_count == 0` <=> 六项 CAR 均为 `null`；`sample_count >= 1` => 均为合法 8 位固定小数且 `min <= p25 <= median <= p75 <= max` 且 `min <= mean <= max`）。

#### 子结构 `trace_records[j]`（精确 **25 字段**）
`prediction_id`、`prediction_family_id`、`event_family_id`、`committed_at`、`committed_local_date`、`evaluation_protocol_id`、`evaluation_protocol_sha256`、`target_instrument_id`、`benchmark_instrument_id`、`direction`、`direction_basis`、`scoring_bucket`、`judgment_confidence`、`horizon_sessions`、`is_synthetic`、`matured`、`effective_state`（`"evaluated" | "unavailable" | "excluded" | "pending"`）、`pending_reason`（`"window_calendar_incomplete" | "close_exit_calendar_incomplete" | "window_not_closed" | "awaiting_evaluation" | null`）、`review_result_id`、`first_evaluation_id`、`evaluation_kind`（`"first_evaluation" | "revision_recalculation" | null`）、`reason_codes`、`car`、`direction_hit`、`input_manifest_sha256`。

**顶层、分桶与逐条追溯强制双向不变量**：
1. 顶层全部计数字段精确等于从 `trace_records` 聚合的值，且：
   - `directional + neutral_or_mixed + abstained == total_predictions == len(trace_records)`；
   - `complete + unavailable + excluded + pending == total_predictions`；
   - `matured + unmatured == total_predictions` 且 `pending == unmatured + matured_pending`；
   - `synthetic_predictions_count + real_predictions_count == total_predictions`；
   - `len(independent_event_family_ids) == independent_event_families` 且集合精确等于 `{r["event_family_id"] for r in trace_records}` 以及所有桶 `independent_event_family_ids` 的并集；
   - `len(superseded_prediction_ids) == superseded_predictions_excluded_count`，且与活跃 `prediction_id` 集合互不相交；
   - 若 `results_ledger_present is False`，则 `complete == unavailable == excluded == revision_recalculations_applied_count == 0`；
   - 若 `revision_policy == "first_evaluation_only"`，则 `revision_recalculations_applied_count == 0` 且任何 `trace_records` 均不得有 `evaluation_kind == "revision_recalculation"`。
2. 每个桶的 `prediction_ids` 互不相交且并集精确等于 `trace_records` 的全部 `prediction_id`；桶内所有计数字段、bps 比率、`confidence_counts` 与 `car_distribution` 均必须与桶内对应 `trace_records` 精确重算一致！
3. 每条 `trace_record`：`committed_local_date == instant(committed_at).astimezone(ZoneInfo(display_timezone)).date().isoformat()` 且处于 `[week_monday, week_sunday]` 且 `instant(committed_at) <= instant(as_of)`；状态与 `pending_reason`/`review_result_id`/`first_evaluation_id`/`evaluation_kind`/`reason_codes`/`car`/`direction_hit`/`input_manifest_sha256` 严格双向匹配。
4. `disclosures.non_claims` 必须包含全部必需声明：
   - 固定声明（恒包含）：描述性统计不构成因果或研究有效性证明；`judgment_confidence` 为未校准模型自评非胜率概率；
   - 条件声明（按样本实际条件确定性生成）：当 `synthetic_predictions_count > 0` 包含合成样本披露；当 `total_predictions > independent_event_families` 包含 R07 事件重叠披露；当 `complete_predictions < total_predictions` 包含未成熟/缺失/排除未计入 CAR 与命中率的披露。

---

### 3.2 `weekly-review-manifest/0.1`（`validate_weekly_review_manifest`，精确 **17 个顶层字段**）

1. `schema_version`：`"weekly-review-manifest/0.1"`
2. `report_id`（纯 ASCII ID，且非 Windows 保留设备名 `CON`/`PRN`/`AUX`/`NUL`/`COM1..9`/`LPT1..9`）
3. `summary_version`：固定 `"rev03-weekly-summary/0.1"`
4. `renderer_version`：固定 `"rev03-weekly-renderer/0.1"`
5. `week_monday`（星期一 `YYYY-MM-DD`）
6. `week_sunday`（`== week_monday + 6d`）
7. `display_timezone`（合法 ASCII IANA 时区）
8. `as_of`（纯 ASCII UTC `Z`）
9. `generated_at`（纯 ASCII UTC `Z`，满足 `instant(generated_at) >= instant(as_of)`）
10. `revision_policy`（`"latest_as_of" | "first_evaluation_only"`）
11. `summary_sha256`（64 位小写 hex）
12. `total_predictions`（非负 `int`）
13. `independent_event_families`（非负 `int`，`0 <= independent_event_families <= total_predictions` 且 `(total_predictions == 0) == (independent_event_families == 0)`）
14. `has_synthetic`（`bool`）
15. `has_real`（`bool`；`(total_predictions == 0) => (not has_synthetic and not has_real)`；`(total_predictions > 0) => (has_synthetic or has_real)`）
16. `artifacts`（精确 3 键 `"summary_json"`、`"report_md"`、`"report_html"`，每项精确 3 键：`filename` 分别固定为 `"summary.json"`/`"report.md"`/`"report.html"`、`sha256` 64 位小写 hex、`size_bytes` 正整数）
17. `manifest_sha256`（64 位小写 hex，等于去掉该字段后的 `payload_sha256(manifest)`）

---

### 3.3 `weekly-review-verification/0.1`（`validate_weekly_review_verification`，精确 **12 个顶层字段**）

1. `schema_version`：`"weekly-review-verification/0.1"`
2. `status`：固定 `"verified"`
3. `read_only`：固定 `true`
4. `network_called`：固定 `false`
5. `model_called`：固定 `false`
6. `report_id`
7. `manifest_sha256`（64 位小写 hex）
8. `summary_sha256`（64 位小写 hex）
9. `ledger_recomputed`（`bool`）
10. `rerender_parity_verified`（固定 `true`）
11. `total_predictions`（非负 `int`）
12. `independent_event_families`（非负 `int`，满足与 `total_predictions` 的双向关系）

---

## 4. 安全双渲染、原子非覆盖归档与只读核验

1. **纯内存安全渲染**：
   - `render_weekly_review_markdown(summary)` 与 `render_weekly_review_html(summary)` 均先调用 `validate_weekly_review_summary(summary)`，零 I/O、零 `os.environ`、完全确定性；
   - 必须完整渲染：周区间与截点/时区/修订口径、合成/真实样本状态、全部分母与 R07 `independent_event_families` 披露、全部 `disclosures.non_claims`、按协议分桶表格（明确展示币种/收益类型/复权口径/公式/窗口/分母/bps 比率/CAR 分布/`low`/`medium`/`high` 计数而非胜率百分比）以及逐条追溯明细（含 `prediction_id`/`event_family_id`/`review_result_id`/`effective_state`/`car`/`direction_hit`）；
   - 所有动态文本与 ID 必须严格转义（HTML `escape(..., quote=True)` + 控制字符清理；Markdown 转义特殊字符 + 控制字符清理）并做敏感凭证脱敏，杜绝 `<script>` / XSS / Markdown 注入；统一 UTF-8 LF（`\n`）换行。
2. **原子非覆盖归档（`publish_weekly_review`）**：
   - **Pre-write 校验**：校验 `review_dir` 与 `archive_dir` 安全路径（`_safe_path`，拒 UNC/符号链接/实或悬空 NTFS 连接点）且二者不互含重叠；校验 `report_id`（拒绝 Windows 保留设备名）、`week_monday`、`as_of`、`display_timezone`、`revision_policy`、显式 `generated_at`（格式错报 `weekly_review_clock_invalid`，`< as_of` 报 `weekly_review_clock_regressed`）与 `clock`；检查 `<archive_dir>/<report_id>` 不存在且非链接（已存在直接报 `weekly_review_report_exists`，零修改既有归档！）；
   - 先执行只读 `summarize_weekly_review(...)` 与纯内存渲染，全部校验通过后才在 `archive_dir` 下创建临时 staging 目录写入 `summary.json`、`report.md`、`report.html`、`manifest.json`，再以非覆盖重命名原子落位至 `<archive_dir>/<report_id>`（任何异常均清理 staging 且不留下半成品目标目录）。
3. **严格只读归档与账本复核（`verify_weekly_review_archive(archive_dir, report_id, *, review_dir=None)`）**：
   - 校验路径与目录内全部条目非链接（`_linked`），目录内**精确只允许 4 个常规文件**（`manifest.json`、`summary.json`、`report.md`、`report.html`，发现任何多余文件、子目录或连接点即拒收）；
   - 字节上限：单文件 <= 8 MiB；严格 JSON 校验（拒重复键/`NaN`/`Infinity`/UTF-8 BOM）；
   - 核验 `manifest.json` 与 `summary.json` 契约及全部交叉字段、全部 3 文件 `sha256` 与 `size_bytes`、重新渲染 `report.md` 与 `report.html` 逐字节一致；
   - 若传入 `review_dir`（须与 `archive_dir` 不重叠）：执行只读 `summarize_weekly_review(review_dir, ...)` 并要求与归档 `summary.json` **100% 全等**（`ledger_recomputed = True`），否则 `ledger_recomputed = False`。

---

## 5. CLI 子命令（纯 Python 参数循环，零 `argparse` / 零 `getopt` / 零 `os.environ` 读取）

在 `src/market_intel/cli.py` 的 `main()` 前置分派中新增 3 条子命令（退出码 `0` / `1`，错误输出安全 JSON 到 stderr，零回显不可信值/路径）：

1. **`summarize-weekly-review`**（严格只读）：
   ```powershell
   python -m market_intel summarize-weekly-review --review-dir <dir> --week-monday <YYYY-MM-DD> --as-of <UTC_Z> [--display-timezone <IANA>] [--revision-policy latest_as_of|first_evaluation_only] [--format json|markdown|html]
   ```
   - `--format` 默认 `json`（输出规范 `weekly-review-summary/0.1` JSON）；`markdown`/`html` 输出对应安全渲染正文。错误 `reason = "weekly_review_invalid"`。
2. **`publish-weekly-review`**（原子非覆盖发布）：
   ```powershell
   python -m market_intel publish-weekly-review --review-dir <dir> --archive-dir <dir> --report-id <id> --week-monday <YYYY-MM-DD> --as-of <UTC_Z> [--display-timezone <IANA>] [--revision-policy latest_as_of|first_evaluation_only] [--generated-at <UTC_Z>]
   ```
   - 输出规范 `weekly-review-manifest/0.1` JSON。错误 `reason = "weekly_review_publish_invalid"`。
3. **`verify-weekly-review`**（严格只读核验）：
   ```powershell
   python -m market_intel verify-weekly-review --archive-dir <dir> --report-id <id> [--review-dir <dir>]
   ```
   - 输出规范 `weekly-review-verification/0.1` JSON。错误 `reason = "weekly_review_verification_invalid"`。
