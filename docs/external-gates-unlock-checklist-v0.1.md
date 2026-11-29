# 外部生产闸门（`NLP-01 / G3` 与 `MKT-01 / G4`）安全解锁操作清单（v0.1）

> **安全红线**：严禁在聊天记录、Git 仓库、任务单、日志文件或共享报告中粘贴 `DEEPSEEK_API_KEY`、供应商原始响应 ID、完整 HTTP 头或受许可限制的原始行情 JSON。所有凭据仅在本地终端环境变量中临时注入，所有原始供应商响应仅保存在非版本管理的 `out/` 目录。

---

## 轨道 A：解锁 `NLP-01 / G3`（DeepSeek 受控单次 `--live` smoke 与账单声明比对）

### 步骤 1：工作区体检与账本固定绑定（纯离线）
```powershell
# 1) 确认工作区健康（退出码 0 或 2；若为 3 须先修复）
python -X utf8 -m market_intel ops-workspace-audit --workspace data/live

# 2) 初始化并固定绑定工作区独立模型账本（仅首次执行，绝不为绕过预算另建新账本）
python -X utf8 -m market_intel ledger-bind --workspace data/live
```

### 步骤 2：在本地当前终端临时注入密钥并执行只读预检（零费用、零外发）
```powershell
# 仅在当前 PowerShell 会话生效，不落盘
$env:DEEPSEEK_API_KEY = "<在本地手工输入你的 DeepSeek API Key>"

# 只读预检：验证非隔离恢复副本、账本绑定、当日 10 元 UTC 预算余量及密钥格式（绝不打印密钥）
python -X utf8 -m market_intel gate-readiness-preflight --workspace data/live --check-key-env
```
- 确认输出中 `nlp01_deepseek.ready_for_controlled_smoke == true` 且退出码为 `0` 后，方可进入步骤 3。

### 步骤 3：执行单次受控合成 `--live` smoke（实际产生极小额调用）
```powershell
python -X utf8 -m market_intel deepseek-smoke --workspace data/live --live
```
- 记录返回的 `call_id`（形如 `call_<32位十六进制>`）与 `cache_hit`（须为 `false` 才构成真实新调用）。
- 若发生失败：立刻停止，**切勿重复执行 `--live` 刷重试**；先运行 `ops-workspace-audit` 与 `model-call-info` 核查账本与失败原因码。

### 步骤 4：核对供应商控制台并准备本地声明（可选但推荐）
1. 登录 DeepSeek 控制台查看该次调用的响应 ID、模型名、UTC 日期、实际 token 用量及人民币扣费金额（换算为 micro-CNY，1 元 = `1000000` micro-CNY）。
2. 将供应商原始响应 ID 暂存至本地非受控单行文件 `out/provider-response-id.local.txt`，本地计算哈希后立即删除明文文件：
   ```powershell
   Get-Content -LiteralPath out/provider-response-id.local.txt | python -X utf8 -m market_intel hash-provider-response-id
   ```
3. 按 [provider-receipt-v0.1.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/docs/contracts/provider-receipt-v0.1.md) 在 `out/receipt-claim.json` 填入声明。

### 步骤 5：生成可归档的脱敏取证包（零密钥、零原始路径）
```powershell
python -X utf8 -m market_intel assemble-gate-evidence `
  --workspace data/live `
  --call-id <步骤3返回的call_id> `
  --receipt-claim out/receipt-claim.json `
  --format markdown
```
- 将脱敏后的 Markdown 输出交由独立 QA 审查并落盘 `docs/verification/`；在外部可信账单认证与可信高水位机制完成前，`invoice_verified`、`settlement_allowed` 与 `switch_allowed` 诚实保持 `false`。

---

## 轨道 B：解锁 `MKT-01 / G4`（授权上交所 / 深交所行情样本导入与修订核对）

### 步骤 1：保存授权原始响应至本地非受控目录
- 按有效供应商授权（如 Tushare `index_daily`）获取上交所（如 `000300.SH`）或深交所（如 `399300.SZ`）固定区间日线 JSON，保存至 `out/sse-sample-before.json`（不纳入 Git），记录抓取 UTC 时间与许可留存条款。

### 步骤 2：执行只读预检与样本覆盖审计
```powershell
python -X utf8 -m market_intel gate-readiness-preflight `
  --workspace data/live `
  --market-exchange SSE `
  --calendar-file config/sse-2026-scheduled-days.example.json `
  --sample-file out/sse-sample-before.json `
  --symbol 000300.SH `
  --start-date 2026-10-07 `
  --end-date 2026-10-09
```
- 退出码 `0` 表示 `sample_audit_status == "complete"`；退出码 `2` 时检查 `scope_diagnostics` 定位区间外日期或非计划交易日。

### 步骤 3：二次取样比对并生成脱敏取证包（零 OHLC 价格明细）
```powershell
python -X utf8 -m market_intel assemble-gate-evidence `
  --market-exchange SSE `
  --calendar-file config/sse-2026-scheduled-days.example.json `
  --sample-file out/sse-sample-before.json `
  --sample-after-file out/sse-sample-after.json `
  --symbol 000300.SH `
  --start-date 2026-10-07 `
  --end-date 2026-10-09 `
  --format markdown
```
- 结合供应商真实开盘/到达时间语义、历史修订策略与许可留存条款一并交由独立 QA 审查，确认全部缺口闭合后再将 `MKT-01` 升级为 `done`。
