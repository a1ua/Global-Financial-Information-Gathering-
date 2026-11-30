# Codex 实现任务单：Batch51（`B51-NLP02-EVAL-AND-SUPPORT-REVIEW`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B51`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提（请先执行）**：
  - 如 Batch50（`collaboration/codex/PUBLISH-B50-task.md`）尚未推送至 GitHub `main`，请**先严格按 `collaboration/codex/PUBLISH-B50-task.md` 的 14 个白名单文件提交并推送**，再在同一 `main` 基线上开展 Batch51 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/nlp02-eval-support-review-v0.1.md`（**本批冻结权威契约，四套 schema、双向跨字段不变量、整数基点比率、只读安全与 CLI 退出码严格以此为准**）
- `docs/contracts/nlp02-extraction-runner-v0.1.md`
- `src/market_intel/contracts/extraction_runner.py`、`src/market_intel/pipeline/process/evidence.py`
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件：

1. `src/market_intel/contracts/extraction_evaluation.py`（新建：四套纯契约校验器与冻结常量）
2. `src/market_intel/pipeline/process/evaluation.py`（新建：严格只读的人工支持度复核器、独立标注评测器与脱敏 Markdown 渲染器）
3. `src/market_intel/cli.py`（仅新增 `verify-support-review` 与 `evaluate-extraction-run` 两个只读子命令，采用 `getopt` 前置分派，不得改动任何既有命令行为）
4. `tests/evaluation/__init__.py`（新建）
5. `tests/evaluation/test_extraction_evaluation.py`（新建：完整单元、四套契约双向不变量对抗、篡改检出、全分母与零分母 `null`、时间早于执行拦截、`dev`/`validation`/`mock`/`live`/`synthetic`/`real` 闸门判定、NTFS 连接点/UNC、零 `os.environ` 与严格只读测试）
6. `docs/development-status-plan-20261129-batch51.md`（新建：实现交接摘要，标明待 `QA-B51` 独立验收）
7. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 更新为 `review` 并补充自测证据，**请勿将 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 或 `QA-B51` 提前标为 `done`，也请勿提前改动 `NLP-02` 状态**）
8. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/llm/**`
- `src/market_intel/contracts/extraction_runner.py`、`src/market_intel/pipeline/process/evidence.py`、`src/market_intel/pipeline/process/extract.py`（Batch50 已验收模块，保持 100% 不变，仅允许只读导入复用）
- `src/market_intel/ops/**`、`src/market_intel/report/**`、`src/market_intel/pipeline/process/cluster.py`
- `docs/contracts/nlp02-eval-support-review-v0.1.md`（冻结契约）
- `tests/test_batch51_extraction_evaluation_qa.py`、`docs/verification/batch-51-review.md`（保留给独立 QA `QA-B51` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/extraction_evaluation.py`**：
   - 导出冻结常量：`EVAL_SPLITS = ("dev", "validation")`、`SUPPORT_VERDICTS = ("supported", "partially_supported", "unsupported", "contradicted_or_hallucinated")`、`GATE_BLOCKING_REASONS`（精确 8 项）、`GATE_STATUSES`（精确 4 项）。
   - 实现四套纯内存、零 I/O、不修改入参、错误消息绝不回显不可信值/路径的校验器（全部拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`dict`/`list`/`str` 子类、孤立代理码点、非 ASCII 数字时间戳）：
     - `validate_extraction_label_set(payload)`（9 顶层字段 + 9 字段逐条标注；`index` 严格 `1..n`；`event_id`/`event_version_id` 唯一；`expected_abstain` 双向约束）。
     - `validate_support_review_input(payload)`（7 顶层字段 + 10 字段逐条复核；`index` 严格递增且 `1..10`；`event_id`/`event_version_id` 唯一；`0 <= locator_start < locator_end <= 1500` 且 `locator_end - locator_start <= 1000`；`review_note` 非空 `1..300` 字符且无 ASCII 控制字符）。
     - `validate_support_review_verification(payload)`（19 字段 + `reviewed + unreviewed == accepted`、`sum(verdict_counts) == reviewed`、`content_support_reviewed == (accepted > 0 and reviewed == accepted)`、`supported_rate_bps` 精确整除或零分母 `None`）。
     - `validate_extraction_evaluation_report(payload)`（29 顶层字段 + 12 字段 `support_review` + 19 字段 `per_item_diagnostics` + 5 字段 `gate_assessment`；全量从 `per_item_diagnostics` 重算并核对 `label_counts`/`outcome_counts`/`accuracy_counts`/`rates_bps`/`support_review`/`gate_assessment`；当 `data_status == "real"` 时禁止任一条目 `storage_policy == "full_text_fixture"`；当 `support_review.provided is True` 时强制 `instant(reviewed_at) >= instant(executed_at)`；校验 `actual_status` 早停顺序不变量与全部双向派生规则）。
2. **`src/market_intel/pipeline/process/evaluation.py`**：
   - 严格只读、零网络、零模型调用、零 `os.environ` 读取；所有输入路径复用 `_safe_path` / `_linked` 拒绝 UNC、符号链接及 Windows 实/悬空 NTFS 目录连接点。
   - 严格 JSON 加载（`result <= 8 MiB`、`labels <= 1 MiB`、`support-review <= 1 MiB`，拒绝重复键、`NaN`/`Infinity`/`-Infinity`），并记录各自原始字节的 SHA-256（`result_sha256`、`label_set_sha256`、`support_review_sha256`）。
   - `verify_support_review_file(replay_dir, result_path, support_review_path)`：
     - 先调用 `verify_extraction_run_file(replay_dir, result_path)` 核验抽取结果与回放一致性，同时核对同一轮读取的 `result` 原始字节哈希与 `result_sha256` 一致（防止 TOCTOU 漂移）；
     - 校验 `support_review_input`，强制 `run_id`、`result_sha256` 完全一致且 `instant(reviewed_at) >= instant(executed_at)`；
     - 逐条校验 `reviews[j]` 必须指向 `results[index - 1]` 且该条目 `status == "accepted"`，且 `event_id`、`event_version_id`、`raw_item_id`、`content_sha256`、`locator.start`、`locator.end` 以及 `sha256(proposal["quote"].encode("utf-8")).hexdigest() == quote_sha256` 逐项完全一致；
     - 返回通过 `validate_support_review_verification` 自检的回执。
   - `evaluate_extraction_run_files(replay_dir, result_path, labels_path, *, support_review_path=None)`：
     - 同样先核验 `replay` 与 `result` 一致性（含防 TOCTOU 字节哈希校验）；
     - 校验 `labels`（`input_manifest_sha256`、`replay_sha256`、`len(labels) == selected_count` 及逐条 `(index, event_id, event_version_id, raw_item_id, content_sha256)` 完全一致）；
     - 若提供 `support_review_path`，执行同等完整的人工复核交叉绑定校验；
     - 按全分母规则计算全部计数、整数基点 `*_bps`、`per_item_diagnostics`（零源正文/引文/备注原文/路径）与 `gate_assessment`，并通过 `validate_extraction_evaluation_report` 自检返回。
   - `render_extraction_evaluation_markdown(report)`：
     - 首步调用 `validate_extraction_evaluation_report(report)`，纯内存零 I/O，确定性输出脱敏中文 Markdown 摘要（绝不含宿主机路径、源正文、引文或人工备注原文）。
3. **`src/market_intel/cli.py`**：
   - 在 `main()` 前置分派新增 `verify-support-review` 与 `evaluate-extraction-run`（使用 `getopt`，零 `os.environ` 访问）。
   - 严格落实契约第 3.2 节参数、退出码（`0` / `1`）与固定错误 JSON（空 stdout + 安全 stderr JSON）。
4. **`tests/evaluation/test_extraction_evaluation.py`**：
   - 覆盖四套契约校验器正向与跨字段绕过拒绝测试；
   - 覆盖 `verify-support-review` 全量复核、部分复核、零已接受提案、`reviewed_at < executed_at`、指向非 `accepted` 条目、篡改 `result` 1 字节/篡改 `quote_sha256`/篡改 `locator` 拒绝；
   - 覆盖 `evaluate-extraction-run` 端到端全分母统计（含 `accepted`、`abstained`、`quarantined`、`model_failed`/`not_attempted` 早停、空回放零分母 `null`）、`markets` 顺序无关集合匹配、`gate_assessment` 全部 4 种 `gate_status` 与 8 项 `blocking_reasons` 组合（验证 `mock` / `synthetic` / `mixed` / `dev` / 早停 / 缺复核 / 隔离 / 不支持 均绝不能进入 `candidate_ready_for_human_gate_signoff`，仅真实 `live` + `real` + `validation` + `completed` + 100% 复核且 0 隔离 0 不支持时进入 `candidate_ready_for_human_gate_signoff` 且 `auto_closes_gate == False`）；
   - 覆盖严格只读（输入目录与文件字节及 `mtime_ns` 不变）、零 `os.environ` 读取、UNC 与 Windows 实/悬空 NTFS 连接点拒绝、重复 JSON 键与 `NaN`/`Infinity` 拒绝、JSON/Markdown CLI 实测。

---

## 5. 自测验收命令与交接要求

> 重要：全过程严格离线，零真实网络请求，剥离 `DEEPSEEK_API_KEY`。

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest tests.evaluation.test_extraction_evaluation test_extraction_runner test_batch50_extraction_runner_qa test_batch34_synthetic_extraction -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后：
   - 将 `collaboration/task-board.json` 中 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 更新为 `review` 并记录真实测试结果（勿提前标 `done`，勿推送 Batch51，勿改 `NLP-02` 状态）；
   - 写入 `docs/development-status-plan-20261129-batch51.md` 并运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
   - 回传真实文件清单与测试证据，供 Antigravity 主控启动 `QA-B51` 独立对抗验收。
