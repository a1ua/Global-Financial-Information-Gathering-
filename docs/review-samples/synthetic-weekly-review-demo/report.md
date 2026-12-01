# 周度样本与结果报告

合成样本（`is_synthetic=true`）

## 披露

- These descriptive statistics do not prove causality or research validity\.
- judgment\_confidence is an uncalibrated model self\-assessment\, not a win probability\.
- Synthetic samples \(is\_synthetic\=true\) do not represent real market evaluations\.
- R07 counts each independent event family once across the week\, even when samples overlap\.
- Unmatured\, unavailable\, excluded and pending samples are omitted from CAR and hit rates\.

## 周区间与截点

| `字段` | `值` |
| --- | --- |
| `week_monday` | 2026\-11\-09 |
| `week_sunday` | 2026\-11\-15 |
| `as_of` | 2026\-11\-12T08\:00\:00Z |
| `display_timezone` | Asia\/Shanghai |
| `revision_policy` | latest\_as\_of |
| `results_ledger_present` | true |

## 全周样本与独立事件

| `字段` | `值` |
| --- | --- |
| `total_predictions` | 3 |
| `directional_predictions` | 2 |
| `neutral_or_mixed_predictions` | 1 |
| `abstained_predictions` | 0 |
| `matured_predictions` | 3 |
| `unmatured_predictions` | 0 |
| `complete_predictions` | 2 |
| `unavailable_predictions` | 0 |
| `excluded_predictions` | 0 |
| `pending_predictions` | 1 |
| `matured_pending_predictions` | 1 |
| `synthetic_predictions_count` | 3 |
| `real_predictions_count` | 0 |
| `independent_event_families` | 1 |
| `superseded_predictions_excluded_count` | 0 |
| `post_as_of_predictions_excluded_count` | 0 |
| `unsealed_predictions_excluded_count` | 0 |
| `revision_recalculations_applied_count` | 0 |
| `independent_event_family_ids` | event\_shared |
| `superseded_prediction_ids` | 无 |

## 协议分桶 1

| `字段` | `值` |
| --- | --- |
| `evaluation_protocol_id` | cn\_daily\_1 |
| `evaluation_protocol_sha256` | 70fabd6ad698bd9c39ef6a8622e42e66c80d22c29334398dc25b6d393ce73c4f |
| `protocol_version` | v1 |
| `is_synthetic` | true |
| `start_rule` | next\_session\_open\_strictly\_after\_committed\_at |
| `scoring_formula_version` | ar\-car\-open\-close\/0\.1 |
| `horizon_sessions` | 1 |
| `direction_basis` | absolute\_return |
| `currency` | CNY |
| `price_return_type` | price\_return |
| `adjustment_method` | unadjusted |
| `positive_threshold_bps` | 100 |
| `negative_threshold_bps` | \-100 |
| `total_predictions` | 2 |
| `directional_predictions` | 2 |
| `neutral_or_mixed_predictions` | 0 |
| `abstained_predictions` | 0 |
| `matured_predictions` | 2 |
| `unmatured_predictions` | 0 |
| `complete_predictions` | 1 |
| `unavailable_predictions` | 0 |
| `excluded_predictions` | 0 |
| `pending_predictions` | 1 |
| `matured_pending_predictions` | 1 |
| `directional_complete_predictions` | 1 |
| `directional_hit_count` | 1 |
| `directional_miss_count` | 0 |
| `completion_rate_bps` | 5000 |
| `matured_completion_rate_bps` | 5000 |
| `abstention_rate_bps` | 0 |
| `directional_hit_rate_bps` | 10000 |
| `independent_event_families` | 1 |
| `independent_event_family_ids` | event\_shared |
| `prediction_ids` | demo\_pending、demo\_positive |
| `confidence_low_count` | 1 |
| `confidence_medium_count` | 0 |
| `confidence_high_count` | 1 |
| `sample_count` | 1 |
| `min_car` | 0\.10000000 |
| `p25_car` | 0\.10000000 |
| `median_car` | 0\.10000000 |
| `p75_car` | 0\.10000000 |
| `max_car` | 0\.10000000 |
| `mean_car` | 0\.10000000 |

## 协议分桶 2

| `字段` | `值` |
| --- | --- |
| `evaluation_protocol_id` | synthetic\_daily\_2 |
| `evaluation_protocol_sha256` | 6834a4c99726ea8759d851111d6bde5db600388eac2b015964a3ae046047c69f |
| `protocol_version` | v1 |
| `is_synthetic` | true |
| `start_rule` | next\_session\_open\_strictly\_after\_committed\_at |
| `scoring_formula_version` | ar\-car\-open\-close\/0\.1 |
| `horizon_sessions` | 2 |
| `direction_basis` | absolute\_return |
| `currency` | CNY |
| `price_return_type` | price\_return |
| `adjustment_method` | unadjusted |
| `positive_threshold_bps` | 100 |
| `negative_threshold_bps` | \-100 |
| `total_predictions` | 1 |
| `directional_predictions` | 0 |
| `neutral_or_mixed_predictions` | 1 |
| `abstained_predictions` | 0 |
| `matured_predictions` | 1 |
| `unmatured_predictions` | 0 |
| `complete_predictions` | 1 |
| `unavailable_predictions` | 0 |
| `excluded_predictions` | 0 |
| `pending_predictions` | 0 |
| `matured_pending_predictions` | 0 |
| `directional_complete_predictions` | 0 |
| `directional_hit_count` | 0 |
| `directional_miss_count` | 0 |
| `completion_rate_bps` | 10000 |
| `matured_completion_rate_bps` | 10000 |
| `abstention_rate_bps` | 0 |
| `directional_hit_rate_bps` | null |
| `independent_event_families` | 1 |
| `independent_event_family_ids` | event\_shared |
| `prediction_ids` | demo\_neutral |
| `confidence_low_count` | 0 |
| `confidence_medium_count` | 1 |
| `confidence_high_count` | 0 |
| `sample_count` | 1 |
| `min_car` | 0\.03000000 |
| `p25_car` | 0\.03000000 |
| `median_car` | 0\.03000000 |
| `p75_car` | 0\.03000000 |
| `max_car` | 0\.03000000 |
| `mean_car` | 0\.03000000 |

## 逐条追溯

| `prediction_id` | `event_family_id` | `committed_at` | `review_result_id` | `effective_state` | `pending_reason` | `reason_codes` | `car` | `direction_hit` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| demo\_neutral | event\_shared | 2026\-11\-10T01\:31\:00Z | result\_demo\_neutral\_1 | evaluated | null | 无 | 0\.03000000 | null |
| demo\_pending | event\_shared | 2026\-11\-10T01\:31\:00Z | null | pending | awaiting\_evaluation | 无 | null | null |
| demo\_positive | event\_shared | 2026\-11\-10T01\:31\:00Z | result\_demo\_positive\_1 | evaluated | null | 无 | 0\.10000000 | true |
