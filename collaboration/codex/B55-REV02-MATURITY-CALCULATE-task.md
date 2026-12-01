# Codex 实现任务单：Batch55（`B55-REV02-MATURITY-CALCULATE`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结 `docs/contracts/rev02-maturity-ar-car-v0.1.md` 与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B55`，待 Codex 交付 `review` 后由主控派发独立对抗验收）

---

## Step 0（基线前提，请先核对并执行）

1. 先核对 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支最新提交 SHA（已知 Batch53 基线为 `d713000d8513becd40fc52fa894ff5dcbc6584f3`）。
2. **若 Batch54 尚未推送至 `main`**：请**先严格按 `collaboration/codex/PUBLISH-B54-task.md` 的 16 个白名单文件提交并推送 Batch54**（注意：`collaboration/task-board.json` 与 `docs/ACTIVE_CONTEXT.md` 仅纳入截至 Batch54 收尾的发布快照，Batch55 契约、任务单与任务板新增登记保留在本地工作区，不混入 Batch54 提交），并记录推送后的 Batch54 `main` 提交 SHA。
3. **若 Batch54 已推送至 `main`**：记录当前 `main` 提交 SHA，直接开展下方 Batch55 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/review-protocol.md`（正式评价协议与判断冻结规范）
- `docs/contracts/rev01-protocol-predictions-v0.1.md`（上游 REV-01 冻结契约）
- `docs/contracts/rev02-maturity-ar-car-v0.1.md`（**本批冻结权威契约，五套 schema、R05 成熟队列优先级、精确 `Fraction` AR/CAR、整数 bps 命中判定、R06 追加式 `review-results.db` 与触发器、只读重算校验及四条零 env CLI 严格以此为准**）
- `docs/contracts-v0.1.md`（§7、§8 R05–R07）
- `src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py`（复用校验原语与只读账本预检逻辑，**严禁修改**）
- `src/market_intel/contracts/abnormal_return.py`、`src/market_intel/contracts/market_snapshot.py`（参考 8 位小数 `Fraction` 格式化与收盘可用时间守卫，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `REV-02` 计划写入路径）：

1. `src/market_intel/review/maturity.py`（新建：`review-market-snapshot/0.1`、`maturity-queue-entry/0.1`、`maturity-queue/0.1` 纯契约校验器、`build_review_market_snapshot`、R05 `classify_prediction_maturity` 与单事务只读 `build_maturity_queue`）
2. `src/market_intel/review/calculate.py`（新建：`review-result/0.1`、`review-evaluation-outcome/0.1`、`review-results-ledger-verification/0.1` 纯契约校验器、`compute_review_input_manifest_sha256`、纯内存 `calculate_review_result`、R06 独立追加式账本 `review-results.db` schema 1 建表/触发器、`evaluate_and_record_prediction`、`verify_review_results_ledger`、`read_review_result`、`list_prediction_review_chain`）
3. `src/market_intel/cli.py`（仅在 `main()` 前置分派中新增 `freeze-market-snapshot`、`build-maturity-queue`、`evaluate-prediction`、`verify-review-results-ledger` 四条纯 Python 参数解析子命令，零 `argparse`/零 `getopt`/零 `os.environ` 读取，不得改动任何既有命令行为）
4. `tests/review/test_maturity.py`（新建：快照与成熟队列契约双向不变量、R05 全状态矩阵——日历不足/未收盘/供应商延迟/永久缺失/首会话开盘缺失/停牌/未复权公司行动/复权序列放行、防前视过滤未来提交与未来更正与未来快照、收盘前 bar 拒绝、`ar-car-open-close/0.1` vs `ar-car-close-close/0.1`、只读与零 `os.environ`、`freeze-market-snapshot` 与 `build-maturity-queue` CLI 实测）
5. `tests/review/test_calculate.py`（新建：手算精确 `Fraction` 8 位小数与银行家舍入校验、首段开盘到收盘+后续收盘到收盘、`ar-car-close-close/0.1` 全收盘段、`benchmark_relative` vs `absolute_return`、整数 bps 阈值精确边界含 0 bps 严格正负与正/负阈值死区、`neutral`/`mixed`/`uncertain` `direction_hit=None`、R05 未成熟与延迟零写入退出码 `2`、R06 `first_evaluation` 不可变与价格修订 `revision_recalculation` 追加链及幂等重放/冲突/分叉/时钟回退/pre-Tx1 零脏库、SQLite `UPDATE`/`DELETE`/`INSERT OR REPLACE` 触发器阻断、只读 `verify_review_results_ledger` 篡改 `car`/`direction_hit`/DDL/WAL/旁路文件与实/悬空 NTFS 连接点检出、零 `os.environ` 与 `evaluate-prediction` / `verify-review-results-ledger` CLI 实测）
6. `docs/development-status-plan-20261201-batch55.md`（新建：开发交接与真实测试证据，标明待 `QA-B55` 独立验收）
7. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B55-REV02-MATURITY-CALCULATE` 更新为 `review` 并补充自测证据；**严禁将 `B55-REV02-MATURITY-CALCULATE` 或 `QA-B55` 提前标为 `done`，也严禁提前改动主任务 `REV-02` 状态**）
8. `docs/ACTIVE_CONTEXT.md`（使用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/review/__init__.py`、`src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py`（保持 Batch54 验收基线 100% 不变）
- `src/market_intel/contracts/**`（特别是 `abnormal_return.py`、`market_snapshot.py`、`prediction_input.py`、`evaluation_window.py`）
- `src/market_intel/store/**`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/report/**`
- `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`、`docs/contracts/rev02-maturity-ar-car-v0.1.md`（冻结规范与契约）
- `tests/review/test_protocol.py`、`tests/test_batch54_rev01_qa.py`、`docs/verification/batch-54-review.md`
- `tests/test_batch55_rev02_qa.py`、`docs/verification/batch-55-review.md`（保留给独立 QA `QA-B55` 独占写入）
- `data/live/**`（离线测试严禁读取或污染 `data/live`）

---

## 4. 关键实现要求与防踩坑铁律

1. **五套纯契约与导出符号（完全对齐 `rev02-maturity-ar-car-v0.1.md`）**：
   - `maturity.py` 导出：`REVIEW_MARKET_SNAPSHOT_SCHEMA`、`MATURITY_QUEUE_ENTRY_SCHEMA`、`MATURITY_QUEUE_SCHEMA`、`SESSION_ISSUE_CODES`、`CORPORATE_ACTION_FLAGS`、`MATURITY_STATES`、`PENDING_REASON_CODES`、`UNAVAILABLE_REASON_CODES`、`EXCLUDED_REASON_CODES`、`ALL_MATURITY_REASON_CODES`、`validate_review_market_snapshot`、`build_review_market_snapshot`、`validate_maturity_queue_entry`、`validate_maturity_queue`、`classify_prediction_maturity`、`build_maturity_queue`。
   - `calculate.py` 导出：`RESULTS_LEDGER_FILENAME = "review-results.db"`、`REVIEW_RESULT_SCHEMA`、`REVIEW_EVALUATION_OUTCOME_SCHEMA`、`REVIEW_RESULTS_VERIFICATION_SCHEMA`、`REVIEW_ALGORITHM_VERSION = "rev02-ar-car/0.1"`、`EVALUATION_KINDS`、`REVIEW_RESULT_STATES`、`LOCKED_REVISION_CONTEXT_FIELDS`、`validate_review_result`、`validate_review_evaluation_outcome`、`validate_review_results_verification`、`compute_review_input_manifest_sha256`、`calculate_review_result`、`evaluate_and_record_prediction`、`verify_review_results_ledger`、`read_review_result`、`list_prediction_review_chain`。
   - 全部校验器纯内存、零 I/O、零 `os.environ`、不修改入参、拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`dict`/`list`/`str`/`int` 子类、非 ASCII 数字/日期/时间戳/价格/收益/哈希、孤立代理码点、错误消息零回显不可信值/路径。
2. **精确有理数与零补 0 铁律**：
   - 全程使用 `fractions.Fraction`，**严禁任何 `float` 运算**；
   - 先逐段累加精确 `Fraction` 得到 `exact_target`、`exact_benchmark`、`exact_car`，再按 `round(val * 10**8)`（银行家舍入）格式化为 8 位小数，绝不出现 `"-0.00000000"`；
   - `direction_hit` 使用**未舍入的精确 `Fraction` `exact_car`** 与 `Fraction(threshold_bps, 10000)` 比较（`0 bps` 严格 `>` / `<`，非零阈值 `>=` / `<=`）；`neutral`/`mixed`/`uncertain` 与全部非 `evaluated` 状态 `direction_hit` 必须为 `None`；
   - 任何缺失、延迟、停牌、未复权公司行动或未成熟窗口均**绝不补 `0`**、**绝不误判为方向未命中**。
3. **Pre-Tx1 校验铁律（吸取 `DEFECT-B54-01` 教训）**：
   - `evaluate_and_record_prediction` 在创建目录或打开 `review-results.db` 写事务前，必须完成全部路径/参数/显式 `calculated_at`（格式错 `review_clock_invalid`，`< as_of` 报 `review_clock_regressed`）/只读预测核验/快照绑定校验；
   - `state == "pending"` 时**零写入**返回 `pending_not_recorded`（CLI 退出码 `2`），不建脏库、不占 `first_evaluation` 槽位；
   - 已存在结果的幂等重放也必须校验显式 `calculated_at` 合法性及前驱时钟下界。
4. **Windows 悬空 NTFS 连接点与 SQLite 严格只读预检**：
   - 全部路径（`review_dir`、DB 文件、输入 JSON、`-wal`/`-shm`/`-journal` 旁路文件）统一用 `_safe_path` 与 `src/market_intel/ops/backup.py` 的 `_linked(path)` 校验；
   - 打开 `review-predictions.db` 与 `review-results.db` 只读前均预检非链接、100 字节 SQLite 头、`header[18:20] == b"\x01\x01"`、零 sidecar（含悬空连接点），再以 `?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY` 读取，确保字节与 `mtime_ns` 零变化；
   - `verify_review_results_ledger` 必须对每条落盘结果用冻结预测/协议/日历与快照**独立重算精确 AR/CAR 与 `direction_hit`**，任何篡改必检出。
5. **零环境变量纯 Python CLI**：
   - 四条新命令必须在 `cli.py` `main()` 前置分派中以纯 Python 参数循环解析，**禁用 `argparse` 与 `getopt`**，保证成功/失败/`--help`/`-h` 全路径 `0` 次 `os.environ` 读取，严格限制 JSON 字节上限（单文件 1 MiB、`--snapshots` 2 MiB），拒绝重复键/`NaN`/`Infinity`/UTF-8 BOM 与路径重叠。

---

## 5. 自测验收命令与交接要求

> 重要：使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络与模型请求、零触碰 `data/live`。

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 定向回归
& $py -X utf8 -m unittest tests.review.test_maturity tests.review.test_calculate tests.review.test_protocol test_batch54_rev01_qa test_abnormal_return test_market_snapshot -v

# 2. 全量离线回归
./scripts/dev.ps1 test
```

确认全绿无回归后：
1. 将 `collaboration/task-board.json` 中 `B55-REV02-MATURITY-CALCULATE` 更新为 `review` 并填入真实测试证据（**勿标 `done`，勿改 `QA-B55` 或主任务 `REV-02` 状态，勿推送 Batch55**）；
2. 写入 `docs/development-status-plan-20261201-batch55.md`（包含 Step 0 核对/推送结果、修改清单、定向与全量真实测试数据与日志路径）；
3. 用上述 `$py` 运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
4. 回传修改文件清单、Step 0 提交 SHA 与完整测试证据，供 Antigravity 主控派发独立 QA 子 Agent（`QA-B55`）验收。
