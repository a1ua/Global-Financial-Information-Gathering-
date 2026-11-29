# `NLP-01` 首次受控 DeepSeek 实网 Smoke 与控制台核对记录（2026-11-29）

- **验证日期（UTC）**：`2026-11-29`
- **工作区 SHA-256**：`743ca487ee0b1e3675de8637a761a4a462c6665ad2f99f24441c8c67f1825dd2`
- **绑定账本 ID**：`ledger_af2cc2513ee748fa853c85ac2eeedf5d`（`schema3`、`bound_ok`、币种 `CNY`）
- **安全合规确认**：全程通过本机临时环境变量 `DEEPSEEK_API_KEY` 执行，无密钥、原始路径、原始 HTTP 头或供应商原始响应 ID 写入本报告或仓库。

---

## 1. 预检与首次受控实网调用记录

1. **只读就绪预检（`gate-readiness-preflight --workspace data/live --check-key-env`）**：
   - 返回 `overall_ready: true`、`ready_for_controlled_smoke: true`、`blocking_reasons: []`、退出码 `0`。
2. **先验 401 失败路径实网观察（配置有效前的一次尝试）**：
   - 直连 `https://api.deepseek.com/chat/completions` 返回 `ModelError: deepseek_authentication_failed`（退出码 `1`）；
   - 错误输出零密钥泄漏；本地账本按契约记录 `day_failed_calls = 1` 并保留保守预留（`13576` micro-CNY），未释放失败预留；DeepSeek 控制台确认该次 401 未计入请求数或扣费。
3. **成功受控合成 `--live` smoke（`deepseek-smoke --workspace data/live --live`）**：
   - 退出码 `0`，`status: "validated_synthetic_smoke"`，`synthetic: true`；
   - **`call_id`**：`call_5ab2b38972464c39a265cce19dfa8313`；
   - **`cache_hit`**：`false`（真实全新实网调用）；
   - **供应商 / 模型**：`deepseek` / `deepseek-flash`（非思考模式 + `response_format: json_object`）；
   - **返回结构校验**：通过严格 JSON Schema，返回 `{"category": "other"}`；
   - **起止 UTC 时间**：`2026-11-29T12:32:42.004176Z` → `2026-11-29T12:32:42.710393Z`（耗时约 0.71 秒）；
   - **响应关联哈希**：`correlation_status: "recorded"`，`response_id_sha256: "97d90d94870298a5831fbe2f803505beed8664212418d423fe2224b6819c4b08"`；
   - **本地记录用量与估算**：`input_tokens = 115`、`output_tokens = 5`（合计 **`120` tokens**），`charged_cost_micro_units = 270`（约 ¥0.00027）。

---

## 2. 脱敏取证包与 DeepSeek 官方控制台人工核对

- 已通过只读命令 `assemble-gate-evidence --workspace data/live --call-id call_5ab2b38972464c39a265cce19dfa8313` 生成 `external-gate-evidence/0.1` 脱敏取证包（退出码 `0`）。
- 人工核对 DeepSeek 官方控制台（`2026-11-29`，调用类型 `API Key`）：
  - **API 请求次数**：`1 次`（与本地成功调用 1 次一致，401 失败未计费）；
  - **Tokens**：`120`（与本地账本 `115 + 5 = 120` 精确 1:1 一致）；
  - **消费金额**：`<¥0.01 CNY`（与本地估算 `270 micro-CNY ≈ ¥0.00027` 量级一致）。

---

## 3. 诚实边界与未验收项

- **本次已验证**：官方 TLS 端点连通性、`deepseek-flash` 实网非思考 JSON 输出与 Schema 校验、401 失败不泄漏密钥且保留预留、`response_id_sha256` 真实哈希关联、以及本地 token 统计与官方控制台 `120 tokens / 1 次 / <¥0.01 CNY` 的一致性。
- **尚未验证（因此 `invoice_verified`、`settlement_allowed`、`switch_allowed` 保持 `false`，`NLP-01` 保持 `in_progress`）**：
  - 控制台汇总页仅展示 `<¥0.01 CNY` 聚合金额，未提供精确到 micro-CNY 的逐调用签名账单与逐调用响应 ID 导出；
  - 账户级全局硬上限、终态财务结算、外部可信高水位与生产账本恢复切换仍属于外部运维/治理边界，未在本地 SQLite 内声称闭环。
- **下游解锁意义**：`deepseek-flash` 受控实网通道与预算守卫已完成首次真实端到端验证，具备开展 **Batch50（面向 `NLP-02` 的受控抽取与证据片段绑定流水线）** 的工程基础。
