# 评价协议与判断冻结规范（`REV-01` 基线）

- **状态**：冻结（Batch54 `B54-DESIGN` 基线；面向 `G4` 评价层）
- **适用范围**：单机、单用户、A 股优先的日频市场情报研究系统。本协议定义判断提交冻结、防前视起点、收益窗口、阈值、弃权、缺失与历史更正规则，**不代表授权真实行情已接入或模型研究有效性已验证**。
- **关联契约**：[contracts-v0.1.md](contracts-v0.1.md)（§6、§7、§8 R04–R07）、[rev01-protocol-predictions-v0.1.md](contracts/rev01-protocol-predictions-v0.1.md)。

---

## 1. 主评价协议（A 股日频开盘至收盘 AR/CAR）

1. **防前视起点（R04 硬规则）**：
   - 模型调用开始时间（`created_at` 或推理开始时间）**绝不**作为评价起点。
   - 评价起点固定为**开盘时间严格晚于校验并提交成功的 `committed_at`** 的下一个交易会话开盘（`session.opens_at > committed_at`；若 `committed_at == opens_at`，该会话已开盘，必须顺延至下一会话）。
   - 例（R04）：判断于 `09:29` 开始生成、`09:31` 校验提交成功，绝不允许以当日 `09:30` 开盘评分，必须落入下一交易会话开盘。
2. **固定窗口与分段收益**：
   - 窗口长度 `horizon_sessions` 取整数 `1..5`（主协议支持 1 会话与 5 会话窗口）。
   - 首段收益（第 1 会话）：`(close_1 - open_1) / open_1`。
   - 后续各段（第 `k >= 2` 会话）：`(close_k - close_{k-1}) / close_{k-1}`。
   - 超额收益 `AR_k`：`benchmark_relative` 口径为 `target_return_k - benchmark_return_k`；`absolute_return` 口径为 `target_return_k`。
   - 累计超额收益 `CAR`：各段 `AR_k` 逐段求和（`sum(AR_k)`）。持有期复合收益差如未来启用须单独命名，绝不与 `CAR` 混淆。
3. **开盘缺失与收盘协议分离（R05 硬规则）**：
   - 主协议下开盘价缺失记为 `unavailable`，绝不补 `0`、绝不静默改用前收替代，也不误判为方向未命中。
   - 若未来启用纯收盘协议（`start_rule = "next_session_close_strictly_after_committed_at"`、`scoring_formula_version = "ar-car-close-close/0.1"`），必须使用独立 `protocol_id` 并与主协议分开汇总。
4. **币种、复权与公司行动**：
   - 币种（`CNY` / `USD` / `HKD`）、收益类型（`price_return` / `total_return`）与复权口径（`unadjusted` / `forward_adjusted` / `backward_adjusted`）在协议提交时冻结；不同币种、收益类型或协议的结果不得混算。
   - 未复权序列（`unadjusted`）强制配对 `exclude_unadjusted_split_or_dividend`；复权序列配对 `use_adjusted_series`。

---

## 2. 方向语义、阈值、置信度与弃权分母

1. **方向枚举与分母归属（`scoring_bucket`）**：
   - `positive` / `negative`：计入方向性判断分母（`directional`）；要求 `abstention_reason` 为 `null`。
   - `neutral` / `mixed`：归入 `neutral_or_mixed`，**不进入**普通正负方向命中率分母；要求 `abstention_reason` 为 `null`。
   - `uncertain`：归入 `abstained`，必须提供非空 `abstention_reason`，**不进入**正负方向命中率分母。
2. **正负判定阈值**：
   - 使用精确整数基点：`positive_threshold_bps`（`0..10000`）与 `negative_threshold_bps`（`-10000..0`），避免浮点误差。
3. **模型自评置信度**：
   - `judgment_confidence` 仅允许 `low` / `medium` / `high`，明确非已校准概率，展示时禁止渲染成百分比胜率。
4. **独立事件家族计数（R07 硬规则）**：
   - 每条判断必须绑定 `event_family_id` 与 `overlap_policy = "count_independent_event_family_once"`。同一事件拆出多个标的或多个窗口时各自独立归档评价结果，但汇总时独立事件家族仅计 1 次并显式披露分母。

---

## 3. 提交冻结、缺失拒收与追加更正

1. **缺失字段拒收**：判断提交缺少任一协议/日历/证据/输入哈希/必填字段，或字段违反跨字段不变量时，整条拒收，绝不降级补造。
2. **提交回执不可变**：成功落盘后在独立事务写入不可变 `prediction_commit_receipts`（记录 `committed_at` 与 `content_sha256`）。同 `prediction_id` 以完全相同内容重复提交为幂等返回（保持原 `committed_at` 不变）；同 `prediction_id` 携带任何字段差异立即报冲突拒绝。
3. **历史更正仅允许追加**：任何 `UPDATE` / `DELETE` 由 SQLite 触发器强阻断（`append_only`）。更正必须创建新 `prediction_id` 并通过 `supersedes_prediction_id` 指向已封存前驱，且前驱必须属于同一 `prediction_family_id`、`event_family_id`、`target_instrument_id`、`benchmark_instrument_id`、`direction_basis`、`evaluation_protocol_id/sha256` 与 `calendar_snapshot_id/sha256`（防止借更正悄悄替换标的、基准或协议），链条严禁分叉或成环。
