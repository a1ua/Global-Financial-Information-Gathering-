# Codex 实现任务单：Batch56（`B56-REV03-WEEKLY-SUMMARY`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结 `docs/contracts/rev03-weekly-summary-v0.1.md` 与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B56`，待 Codex 交付 `review` 后由主控派发独立对抗验收）

---

## Step 0（基线前提，请先核对并执行）

1. 先核对 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支最新提交 SHA（已知 Batch54 基线为 `cf5067156ffa10d7daf344edab8a3856b7f98f32`）。
2. **若 Batch55 尚未推送至 `main`**：请**先严格按 `collaboration/codex/PUBLISH-B55-task.md` 的 13 个白名单文件提交并推送 Batch55**（注意：`collaboration/task-board.json` 与 `docs/ACTIVE_CONTEXT.md` 仅纳入截至 Batch55 收尾的发布快照，Batch56 契约、任务单与任务板新增登记保留在本地工作区，不混入 Batch55 提交），并记录推送后的 Batch55 `main` 提交 SHA。
3. **若 Batch55 已推送至 `main`**：记录当前 `main` 提交 SHA，直接开展下方 Batch56 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/review-protocol.md`（正式评价协议与判断冻结规范）
- `docs/contracts/rev01-protocol-predictions-v0.1.md`（上游 REV-01 冻结契约）
- `docs/contracts/rev02-maturity-ar-car-v0.1.md`（上游 REV-02 冻结契约）
- `docs/contracts/rev03-weekly-summary-v0.1.md`（**本批冻结权威契约，三套 schema、R07 独立事件家族去重计数、全分母逐条追溯、协议/币种/收益类型/复权/合成严格分桶、精确 `Fraction` R-7 分位数 CAR 分布与整数 bps 比率、非因果/非有效性诚实披露、安全 HTML/Markdown 双渲染、原子非覆盖归档、只读重渲染与账本核验及三条零 env CLI 严格以此为准**）
- `docs/contracts-v0.1.md`（§7、§8 R07）
- `src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py`、`src/market_intel/review/maturity.py`、`src/market_intel/review/calculate.py`（复用校验原语、只读双账本核验与成熟判定，**严禁修改**）
- `src/market_intel/report/templates/html_template.py`、`src/market_intel/report/templates/markdown_template.py`（参考安全转义与脱敏规范，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `REV-03` 计划写入路径）：

1. `src/market_intel/review/summary.py`（新建：三套纯契约校验器、严格只读 `summarize_weekly_review`、纯内存安全 `render_weekly_review_markdown` / `render_weekly_review_html`、原子非覆盖 `publish_weekly_review` 与严格只读 `verify_weekly_review_archive`）
2. `src/market_intel/cli.py`（仅在 `main()` 前置分派中新增 `summarize-weekly-review`、`publish-weekly-review`、`verify-weekly-review` 三条纯 Python 参数解析子命令，零 `argparse`/零 `getopt`/零 `os.environ` 读取，不得改动任何既有命令行为）
3. `tests/review/test_summary.py`（新建：三套契约双向不变量、R07 5 标的 × 2 窗口 = 10 结果但顶层 `independent_event_families == 1`、协议/币种/收益类型/复权/合成严禁混算、零分母 `null` 与 `Fraction` R-7 分位数 CAR 分布与整数 bps 比率手算一致、R06 `latest_as_of` vs `first_evaluation_only` 与防前视不泄露未来提交/未来更正/未来重算、无 `review-results.db` 时纯 `pending` 队列汇总、非因果/非有效性及未校准置信度披露与 XSS/Markdown 注入转义、原子非覆盖归档、只读重渲染一致性与篡改/多余文件/NTFS 连接点/UNC/WAL 检出、零 `os.environ` 与三条 CLI 实测、并核验合成样例归档）
4. `docs/review-samples/synthetic-weekly-review-demo/`（新建：由 `publish_weekly_review` 生成且经 `verify_weekly_review_archive` 通过的明确标注 `is_synthetic=true` 的合成周报样例 4 文件：`summary.json`、`report.md`、`report.html`、`manifest.json`）
5. `docs/development-status-plan-20261201-batch56.md`（新建：开发交接与真实测试证据，标明待 `QA-B56` 独立验收）
6. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B56-REV03-WEEKLY-SUMMARY` 更新为 `review` 并补充自测证据；**严禁将 `B56-REV03-WEEKLY-SUMMARY` 或 `QA-B56` 提前标为 `done`，也严禁提前改动主任务 `REV-03` 状态**）
7. `docs/ACTIVE_CONTEXT.md`（使用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/review/__init__.py`、`src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py`、`src/market_intel/review/maturity.py`、`src/market_intel/review/calculate.py`（保持 Batch54/Batch55 验收基线 100% 不变）
- `src/market_intel/contracts/**`（特别是 `weekly_review.py`、`abnormal_return.py`、`market_snapshot.py`）
- `src/market_intel/store/**`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/report/**`
- `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`、`docs/contracts/rev02-maturity-ar-car-v0.1.md`、`docs/contracts/rev03-weekly-summary-v0.1.md`
- `tests/review/test_protocol.py`、`tests/review/test_maturity.py`、`tests/review/test_calculate.py`、`tests/test_batch54_rev01_qa.py`、`tests/test_batch55_rev02_qa.py`、`docs/verification/batch-54-review.md`、`docs/verification/batch-55-review.md`
- `tests/test_batch56_rev03_qa.py`、`docs/verification/batch-56-review.md`（保留给独立 QA `QA-B56` 独占写入）
- `data/live/**`（离线测试严禁读取或污染 `data/live`）

---

## 4. 关键实现要求与防踩坑铁律

1. **完整导出符号（`src/market_intel/review/summary.py`）**：
   - 常量：`WEEKLY_REVIEW_SUMMARY_SCHEMA = "weekly-review-summary/0.1"`、`WEEKLY_REVIEW_MANIFEST_SCHEMA = "weekly-review-manifest/0.1"`、`WEEKLY_REVIEW_VERIFICATION_SCHEMA = "weekly-review-verification/0.1"`、`WEEKLY_SUMMARY_VERSION = "rev03-weekly-summary/0.1"`、`WEEKLY_RENDERER_VERSION = "rev03-weekly-renderer/0.1"`、`REVISION_POLICIES = frozenset({"latest_as_of", "first_evaluation_only"})`、`EFFECTIVE_STATES = frozenset({"evaluated", "unavailable", "excluded", "pending"})`、`PENDING_SUMMARY_REASONS = frozenset({"window_calendar_incomplete", "close_exit_calendar_incomplete", "window_not_closed", "awaiting_evaluation"})`。
   - 函数：`validate_weekly_review_summary`、`validate_weekly_review_manifest`、`validate_weekly_review_verification`、`summarize_weekly_review`、`render_weekly_review_markdown`、`render_weekly_review_html`、`publish_weekly_review`、`verify_weekly_review_archive`。
   - 公开错误码：`summarize_weekly_review` -> `"weekly_review_invalid"`；`publish_weekly_review` -> `"weekly_review_report_exists"` / `"weekly_review_clock_invalid"` / `"weekly_review_clock_regressed"` / `"weekly_review_publish_invalid"`；`verify_weekly_review_archive` -> `"weekly_review_verification_invalid"`。
2. **严格 R07 与零混算铁律**：
   - 严格按 `evaluation_protocol_sha256` 分桶（自动隔离协议、币种、收益类型、复权口径、开收盘公式、窗口、阈值与 `is_synthetic`），顶层绝不输出跨桶 CAR 或跨桶命中率；
   - 顶层 `independent_event_families` 必须是全周活跃样本 `event_family_id` 的并集去重数（绝非各桶简单相加）；
   - 所有比率用精确 `Fraction` 银行家舍入至整数 bps `0..10000`，**零分母必须为 `None`**；所有 CAR 分位数（`R-7` 线性插值 `p25`/`median`/`p75`）与 `min`/`max`/`mean` 均用精确 `Fraction` 计算并格式化为 8 位小数（杜绝 `"-0.00000000"`），零样本时全部为 `None`；全程禁用 `float`。
3. **防前视与双账本只读一致性**：
   - 按 Batch55 验证过的顺序：若 `review-results.db` 存在（或有链接/旁路文件），先固定只读核验 `review-results.db` 并独立重算，再核验 `review-predictions.db`；若 `review-results.db` 确实不存在且无任何链接/旁路文件，仅只读核验 `review-predictions.db` 并以空结果集汇总；
   - 严格按 `committed_at <= as_of` 与 `calculated_at <= as_of` 截断：绝不泄露未来提交、未来家族更正替代关系或未来 R06 重算结果；
   - 家族内截至 `as_of` 已被更正替代的旧版本记入 `superseded_prediction_ids` 而不计入活跃分母。
4. **安全渲染、原子非覆盖与路径防护**：
   - HTML 与 Markdown 渲染器必须先校验 `summary`、完整展示非因果/非有效性/未校准置信度披露与条件披露、严禁将 `low`/`medium`/`high` 渲染成百分比胜率、严格转义 HTML/Markdown 注入与控制字符并脱敏凭证；
   - `publish_weekly_review` 全部 pre-write 校验（含显式 `generated_at >= as_of`、Windows 保留设备名、路径重叠、目标目录已存在报 `weekly_review_report_exists`）在建 staging 目录前完成；staging 原子重命名落位，失败清理不留残局；
   - `verify_weekly_review_archive` 严格只读（零写入、零 `os.environ`），拒 UNC、符号链接、实/悬空 NTFS 连接点（`_linked`）、多余文件/子目录、BOM/重复键/`NaN`/`Infinity` 与 8 MiB 超限，强制校验全部哈希、重渲染逐字节一致及可选 `review_dir` 账本全等复算。
5. **零环境变量纯 Python CLI**：
   - `summarize-weekly-review`、`publish-weekly-review`、`verify-weekly-review` 三条命令在 `cli.py` `main()` 前置分派中采用纯 Python 参数循环，禁用 `argparse`/`getopt`，全路径（成功/失败/`--help`/`-h`）`0` 次 `os.environ` 读取，拒绝重复 flag、未知参数与畸形输入。

---

## 5. 自测验收命令与交接要求

> 重要：使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络与模型请求、零触碰 `data/live`。

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 定向回归
& $py -X utf8 -m unittest tests.review.test_summary tests.review.test_calculate tests.review.test_maturity tests.review.test_protocol test_batch55_rev02_qa test_batch54_rev01_qa test_weekly_review -v

# 2. 全量离线回归
./scripts/dev.ps1 test
```

确认全绿无回归后：
1. 将 `collaboration/task-board.json` 中 `B56-REV03-WEEKLY-SUMMARY` 更新为 `review` 并填入真实测试证据（**勿标 `done`，勿改 `QA-B56` 或主任务 `REV-03` 状态，勿推送 Batch56**）；
2. 写入 `docs/development-status-plan-20261201-batch56.md`（含 Step 0 Batch55 推送 SHA、修改清单、合成样例验证结果、定向与全量真实测试数据及日志路径）；
3. 用上述 `$py` 运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
4. 回传修改文件清单、Step 0 提交 SHA 与完整测试证据，供 Antigravity 主控派发独立 QA 子 Agent（`QA-B56`）验收。
