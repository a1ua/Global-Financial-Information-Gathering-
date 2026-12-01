# Codex 实现任务单：Batch54（`B54-REV01-PROTOCOL-PREDICTIONS`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成协议文档 `docs/review-protocol.md`、契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B54`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提（请先执行）**：
  - 如 Batch53（`collaboration/codex/PUBLISH-B53-task.md`）尚未推送至 GitHub `main`，请**先严格按 `collaboration/codex/PUBLISH-B53-task.md` 的 15 个白名单文件提交并推送**（`task-board.json` 与 `ACTIVE_CONTEXT.md` 仅纳入截至 Batch53 的发布快照，Batch54 文档与登记保留在本地），再在同一 `main` 基线上开展 Batch54 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/review-protocol.md`（**正式评价协议与判断冻结规范**）
- `docs/contracts/rev01-protocol-predictions-v0.1.md`（**本批冻结权威契约，五套 schema、R04 窗口硬规则、四张追加不可变表与触发器、只读预检与 CLI 严格以此为准**）
- `docs/contracts-v0.1.md`（§6、§7、§8 R04–R07）
- `src/market_intel/store/predictions.py`、`src/market_intel/contracts/prediction_input.py`、`src/market_intel/contracts/evaluation_window.py`（参考追加触发器、两阶段提交与窗口规划习惯，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `REV-01` 计划写入路径）：

1. `src/market_intel/review/__init__.py`（新建）
2. `src/market_intel/review/protocol.py`（新建：五套纯契约校验器、`build_evaluation_protocol`、`build_session_calendar` 与 R04 `plan_evaluation_window`）
3. `src/market_intel/review/predictions.py`（新建：独立追加账本 `review-predictions.db` schema 1 建表与触发器、`commit_frozen_prediction` 两阶段提交与幂等/追加更正、`verify_prediction_ledger`、`read_frozen_prediction`、`list_prediction_family_chain`）
4. `src/market_intel/cli.py`（仅新增 `freeze-evaluation-protocol`、`commit-prediction`、`verify-prediction-ledger` 三个纯 Python 参数解析子命令，零 `getopt`/零 `argparse`/零 `os.environ` 读取，不得改动既有命令行为）
5. `tests/review/__init__.py`（新建）
6. `tests/review/test_protocol.py`（新建：五套契约正向与跨字段绕过拒绝、R04 09:29 生成/09:31 提交禁止 09:30 开盘及 `committed_at == opens_at` 顺延、缺字段拒收、SQLite `UPDATE`/`DELETE` 触发器阻断、同 ID 幂等与冲突、追加更正链保留旧版且上下文锁定与禁分叉、WAL/NTFS 连接点/UNC/路径重叠、只读与零 `os.environ`、CLI 实测）
7. `docs/development-status-plan-20261130-batch54.md`（新建：实现交接摘要，标明待 `QA-B54` 独立验收）
8. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B54-REV01-PROTOCOL-PREDICTIONS` 更新为 `review` 并补充自测证据，**请勿将 `B54-REV01-PROTOCOL-PREDICTIONS` 或 `QA-B54` 提前标为 `done`，也请勿提前改动主任务 `REV-01` 状态**）
9. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/store/**`（特别是 `store/predictions.py` 与 `store/__init__.py`，保持 schema 5 与既有测试 100% 不变）
- `src/market_intel/contracts/**`（特别是 `prediction_input.py`、`evaluation_window.py`、`abnormal_return.py`）
- `src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/report/**`
- `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`（冻结规范与契约）
- `tests/test_batch54_rev01_qa.py`、`docs/verification/batch-54-review.md`（保留给独立 QA `QA-B54` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/review/protocol.py`**：
   - 导出冻结常量：`EVALUATION_PROTOCOL_SCHEMA`、`SESSION_CALENDAR_SCHEMA`、`FROZEN_PREDICTION_SCHEMA`、`PREDICTION_RECEIPT_SCHEMA`、`EVALUATION_WINDOW_PLAN_SCHEMA`、`PREDICTION_LEDGER_VERIFICATION_SCHEMA`、`FROZEN_PREDICTION_RECORD_SCHEMA`、`PREDICTION_FREEZE_RULES_VERSION = "rev01-prediction-freeze/0.1"`、`START_RULES`、`SCORING_FORMULAS`、`DIRECTIONS`、`DIRECTION_BASES`、`CONFIDENCES`、`LOCKED_CORRECTION_CONTEXT_FIELDS`。
   - 实现纯内存、零 I/O、不修改入参、错误消息绝不回显不可信值/路径的五套校验器（严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`dict`/`list`/`str` 子类、非 ASCII 数字/ID/日期/时间戳、首尾空白时区、非法公历日期、孤立代理码点、ASCII 控制字符）：
     - `validate_evaluation_protocol(protocol)`（20 字段 + 全部 4 条双向跨字段不变量与 `protocol_sha256` 自检）与 `build_evaluation_protocol(spec)`；
     - `validate_session_calendar(calendar)`（7 顶层字段 + 4 字段会话列表，校验 `ZoneInfo(timezone)` 本地日期对齐、严格 `opens_at < closes_at` 与相邻非重叠）与 `build_session_calendar(spec)`；
     - `validate_frozen_prediction(prediction)`（26 字段 + `evidence_cutoff <= created_at`、`uncertain` <=> `abstention_reason`、`direction_basis` <=> `benchmark_instrument_id`、`counter_evidence <= evidence_ids`、`supersedes != prediction_id`）；
     - `validate_evaluation_window_plan(plan)`（17 字段 + 全部 `sessions` 严格满足 `opens_at > committed_at` 且与 `status`/`horizon_sessions` 一致）与 `plan_evaluation_window(prediction, receipt, protocol, calendar)`（严格执行 **R04**：`opens_at > committed_at`，相等也排除！）；
     - `validate_prediction_ledger_verification(payload)`（14 字段 + 全部双向计数不变量）。
2. **`src/market_intel/review/predictions.py`**：
   - 安全路径校验：所有路径拒绝 UNC、符号链接及 Windows 实/悬空 NTFS 目录连接点（`_linked`）；`review_dir` 不得与输入文件路径重叠/互含。
   - SQLite 独立账本 `review-predictions.db`（`PRAGMA user_version = 1`、`PRAGMA foreign_keys = ON`、`PRAGMA recursive_triggers = ON`、回滚日志模式 `journal_mode=DELETE`）：
     - 四张 `WITHOUT ROWID` 表（`evaluation_protocols`、`evaluation_calendars`、`frozen_predictions`、`prediction_commit_receipts`）均设 `BEFORE UPDATE` 与 `BEFORE DELETE` `append_only` 触发器；
     - `frozen_predictions` 设部分唯一索引 `prediction_family_root` 与 `BEFORE INSERT` 守卫触发器（验证 JSON、`id`/`family_id`/`event_family_id`/`predecessor_id` 匹配、禁止重复 ID/分叉前驱/同族双根、前驱已封存且全部 10 项 `LOCKED_CORRECTION_CONTEXT_FIELDS` 完全一致）；
     - `prediction_commit_receipts` 设 `BEFORE INSERT` 守卫触发器（禁止重复回执、校验 `content_sha256` 与前驱已封存）。
   - `commit_frozen_prediction(review_dir, prediction, protocol, calendar, *, clock=None, committed_at=None)`：
     - 校验三份对象契约及全部交叉绑定（含 `protocol.created_at <= prediction.created_at`、`is_synthetic` 一致、`target`/`benchmark`/`direction_basis`/`protocol_id`/`protocol_sha256`/`calendar_snapshot_id`/`calendar_snapshot_sha256` 一致）；
     - 事务 1：幂等写入 `evaluation_protocols`、`evaluation_calendars` 与 `frozen_predictions`（若 `prediction_id` 已存在且规范内容完全一致且已封存，直接返回既有记录，保持原 `committed_at` 不变；若内容有任意字段差异抛出 `ValueError("prediction_id_conflict")`；若前驱缺失/未封存/上下文不符/已有后继抛出 `ValueError("prediction_predecessor_invalid")`）；
     - 事务 2：采样或校验 `committed_at`（严格 UTC `Z`、`>= created_at` 且若存在前驱 `>= predecessor.committed_at`，否则 `ValueError("prediction_clock_regressed")`），写入 `prediction_commit_receipts`；
     - 计算 `window_plan = plan_evaluation_window(...)`，返回规范 `frozen-prediction-record/0.1`（5 字段）。
   - `verify_prediction_ledger(review_dir)`、`read_frozen_prediction(review_dir, prediction_id)`、`list_prediction_family_chain(review_dir, prediction_family_id)`：
     - 严格只读、零 `os.environ`、零写副作用；打开 `review-predictions.db` 前预检非链接 + 100 字节 SQLite 头 + `header[18:20] == b"\x01\x01"` + 无 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点）；
     - `verify_prediction_ledger` 核对 `sqlite_schema` DDL 与参考内存库完全一致、`integrity_check`、`foreign_key_check`、全部行契约与哈希、无环不分叉家族链及单调 `committed_at`，返回通过 `validate_prediction_ledger_verification` 自检的回执。
3. **`src/market_intel/cli.py`**：
   - 在 `main()` 前置分派新增 `freeze-evaluation-protocol`、`commit-prediction`、`verify-prediction-ledger`，全部采用纯 Python 参数解析循环（零 `getopt`/零 `argparse`/零 `os.environ` 读取），严格校验 JSON 上限 1 MiB、拒绝重复键/`NaN`/`Infinity`、返回契约规定的固定退出码与安全错误 JSON。
4. **`tests/review/test_protocol.py`**：
   - 覆盖五套契约全部正向与双向跨字段绕过拒绝测试；
   - 覆盖 **R04**（09:29 生成、09:31 提交不能用 09:30 开盘；`committed_at == opens_at` 同样排除；`horizon_sessions` 充足 -> `planned`、不足 -> `pending_insufficient_calendar`）；
   - 覆盖 `positive`/`negative`/`neutral`/`mixed`/`uncertain` 全部方向与 `scoring_bucket`、`benchmark_relative` vs `absolute_return`、`open-close` vs `close-close`；
   - 覆盖缺字段拒收、幂等重提交保持 `committed_at`、同 ID 改内容报 `prediction_id_conflict`、直接 SQL `UPDATE`/`DELETE` 被触发器阻断、追加更正链保留旧版且拦截跨协议/跨标的/分叉/时钟回退；
   - 覆盖 `verify-prediction-ledger` 检出篡改/缺失触发器/WAL、UNC 与 Windows 实/悬空 NTFS 连接点、严格只读（字节与 `mtime_ns` 不变）、零 `os.environ` 与三条 CLI 实测。

---

## 5. 自测验收命令与交接要求

> 重要：全过程严格离线，零真实网络请求，剥离 `DEEPSEEK_API_KEY`。

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest tests.review.test_protocol test_prediction_input test_prediction_store test_evaluation_window test_abnormal_return -v
   ```
   （注：如仓库中既有预测/窗口测试模块名不同，请按 `tests/` 实际模块名运行对应回归。）
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后：
   - 将 `collaboration/task-board.json` 中 `B54-REV01-PROTOCOL-PREDICTIONS` 更新为 `review` 并记录真实测试结果（勿提前标 `done`，勿推送 Batch54，勿改 `REV-01` 状态）；
   - 写入 `docs/development-status-plan-20261130-batch54.md` 并运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
   - 回传真实文件清单与测试证据，供 Antigravity 主控启动 `QA-B54` 独立对抗验收。
