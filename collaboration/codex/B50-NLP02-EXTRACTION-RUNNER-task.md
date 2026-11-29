# Codex 实现任务单：Batch50（`B50-NLP02-EXTRACTION-RUNNER`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B50`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提（请先执行）**：
  - 如 Batch49 与首轮真实 DeepSeek smoke 归档（`collaboration/codex/PUBLISH-B49-task.md`）尚未推送至 GitHub `main`，请**先严格按 `collaboration/codex/PUBLISH-B49-task.md` 白名单提交并推送**，再在同一 `main` 基线上开展 Batch50 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/nlp02-extraction-runner-v0.1.md`（**本批冻结权威契约，三套 schema、10 项隔离原因码、双向跨字段不变量、退出码、只读/零泄漏规则严格以此为准**）
- `docs/contracts-v0.1.md`、`docs/contracts/synthetic-extraction-v0.1.md`
- `src/market_intel/contracts/__init__.py`、`src/market_intel/contracts/candidate_snapshot.py`、`src/market_intel/contracts/synthetic_extraction.py`
- `src/market_intel/ops/candidate_snapshot.py`、`src/market_intel/llm/client.py`、`src/market_intel/llm/deepseek.py`、`src/market_intel/llm/batch.py`、`src/market_intel/llm/binding.py`
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件：

1. `src/market_intel/contracts/extraction_runner.py`（新建：三套纯契约校验器与冻结常量）
2. `src/market_intel/pipeline/process/evidence.py`（新建：有界文本窗口截断、确定性 Unicode 码点引文绑定、`storage_policy` 防补造、实体落地、Markdown 消毒渲染与只读离线结果复核）
3. `src/market_intel/pipeline/process/extract.py`（新建：离线默认 mock + 显式 opt-in `--live` 候选抽取运行器与原子结果落盘）
4. `src/market_intel/cli.py`（仅新增 `run-extraction-candidates` 与 `verify-extraction-run` 两个子命令，采用 `getopt` 解析，不得改动任何既有命令行为）
5. `tests/test_extraction_runner.py`（新建：完整单元、契约双向不变量对抗、提示词注入与隔离、`metadata_only`、Unicode 代理对/emoji/CJK 码点切片、mock 缓存/账本、伪传输 `--live` 守卫、密钥金丝雀零泄漏与 CLI 测试）
6. `docs/development-status-plan-20261129-batch50.md`（新建：实现交接摘要，标明待 `QA-B50` 独立验收）
7. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B50-NLP02-EXTRACTION-RUNNER` 更新为 `review` 并补充自测证据，**请勿将 `B50-NLP02-EXTRACTION-RUNNER` 或 `QA-B50` 提前标为 `done`，也请勿提前改动主任务 `NLP-02` 状态**）
8. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/llm/**`（特别是 `deepseek.py`、`client.py`、`binding.py`、`batch.py` — 保持 `deepseek-flash` 与既有 836 条测试 100% 不变）
- `src/market_intel/contracts/__init__.py`、`src/market_intel/contracts/synthetic_extraction.py`、`src/market_intel/contracts/candidate_snapshot.py`、`src/market_intel/contracts/external_gates.py`、`src/market_intel/contracts/workspace_health.py`
- `src/market_intel/ops/**`、`src/market_intel/report/**`、`src/market_intel/pipeline/process/cluster.py`
- `docs/contracts/nlp02-extraction-runner-v0.1.md`（冻结契约）
- `tests/test_batch50_extraction_runner_qa.py`、`docs/verification/batch-50-review.md`（保留给独立 QA `QA-B50` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/extraction_runner.py`**：
   - 导出冻结常量：`EXTRACTION_PROMPT_VERSION`、`EXTRACTION_RULES_VERSION`、`EXTRACTION_WIRE_SCHEMA_VERSION`、`EXTRACTOR_VERSION`、`EXTRACTION_WIRE_OUTPUT_SCHEMA`、`QUARANTINE_REASON_CODES`（精确 10 项）、`MAX_EXTRACTION_ITEMS = 10`、`MAX_INPUT_TEXT_CHARS = 1500`、`MAX_INPUT_TEXT_UTF8_BYTES = 3000`。
   - 实现三套纯内存、零 I/O、不修改入参的校验函数（错误消息绝不回显不可信值、路径或密钥，全部拒绝 `bool` 冒充 `int`）：
     - `validate_extraction_proposal(proposal)`（21 字段 + 全部双向跨字段不变量：`end - start == len(quote)`；非合成禁止 `full_text_fixture`；`metadata_only` <=> `extraction_quality == "metadata_only"` 且 `title == fact_summary == quote`、`relation == "reports"`、`claim_key == "title"`、`start == 0`、`end == len(quote)`；无重复 market/entity；无控制字符）。
     - `validate_extraction_run_result(payload)`（27 顶层字段 + 15 字段逐条对象 + 全部双向跨字段不变量：模式/provider/model/live_called 绑定；`selected_count == min(replay_candidate_count, max_items)`；`counts` 与 `results` 精确一致；`model_failed` 至多 1 条且其后全为 `not_attempted`、其前无 `not_attempted`；`attempted > 0` <=> `model_called` <=> `ledger_id is not None`；`live_called == (mode == "live" and any(r["status"] != "not_attempted" and r["cache_hit"] is not True for r in results))`；逐条 `accepted/abstained/quarantined/model_failed/not_attempted` 双向约束及 `proposal` 与条目元数据一致；`data_status`/`is_synthetic`/`mixed_test_data` 一致性；`reason_codes` 精确派生排序去重）。
     - `validate_extraction_verification(payload)`（20 字段 + 计数求和、`model_failed_count` 与 `not_attempted_count` 关系、`data_status` 双向不变量）。
2. **`src/market_intel/pipeline/process/evidence.py`**：
   - 实现 `truncate_source_text(normalized_text)`：从索引 `0` 起按码点切取最长前缀，同时满足 `len(prefix) <= 1500` 与 `len(prefix.encode("utf-8")) <= 3000`，返回 `(source_text, input_truncated)`。
   - 实现 `bind_extraction_output(raw, source_text, wire_output)`：严格按契约第 4 节固定顺序执行弃权一致性、必填非空、控制字符、市场去重、`metadata_only` 逐字限制、实体落地与缺失 `code` 规范化为 `None`、以及基于 `source_text.find(quote)` + `source_text.find(quote, pos + 1)` 的唯一 Unicode 码点切片定位，返回 `("accepted", None, proposal)` / `("abstained", "model_abstained_missing_evidence", None)` / `("quarantined", reason_code, None)`。
   - 实现 `verify_extraction_run_file(replay_dir, result_path)`：严格只读、零网络、零模型、零 `os.environ` 读取；校验回放目录（拒绝 UNC/符号链接/NTFS 连接点）、读取 <= 8 MiB 的结果 JSON（拒绝重复键/非有限数字），交叉核验哈希、条目元数据、`input_truncated`/`input_char_count`，并逐条重验每条 `accepted` 提案的 `normalization_version`、Unicode 码点切片 `raw["normalized_text"][start:end] == quote`、唯一性、`metadata_only` 与实体字面落地，返回通过 `validate_extraction_verification` 自检的摘要。
   - 实现 `render_extraction_run_markdown(result)`：首步调用 `validate_extraction_run_result(result)`，纯内存零 I/O，对所有来自源文本或模型的字符串字段执行严格 Markdown/HTML 转义消毒。
3. **`src/market_intel/pipeline/process/extract.py`**：
   - 实现 `run_extraction_candidates(replay_dir, workspace, *, mode="mock", allow_live=False, allow_synthetic_live=False, max_items=5, output_path=None, transport=None, clock=None, run_id=None)`：
     - 严格校验 `mode in {"mock", "live"}`、`type(allow_live) is bool`、`type(allow_synthetic_live) is bool`、`type(max_items) is int and 1 <= max_items <= 10`；
     - `mode == "mock"` 时：`allow_live` 与 `allow_synthetic_live` 必须为 `False`；**绝不读取 `os.environ`**；若传入自定义 `transport` 则禁止为 `DeepSeekTransport` 实例（`ModelError("extraction_mock_transport_required")`）；未传 `transport` 时使用内置确定性离线 mock transport（严格遵守 `storage_policy`、`metadata_only` 逐字规则与唯一引文提取）。
     - `mode == "live"` 时：必须 `allow_live is True`（否则 `ModelError("explicit_live_flag_required")`）；拒绝工作区存在 `ledger-backup-manifest.json`（`ModelError("isolated_ledger_not_live")`）；若未注入测试用 `DeepSeekTransport`，则从 `os.environ.get("DEEPSEEK_API_KEY")` 读取密钥并构造 `DeepSeekTransport(key)`（缺失报 `ModelError("deepseek_key_not_configured")`，非法格式报 `ModelError("deepseek_invalid_key")`）；若注入 `transport` 则必须为 `DeepSeekTransport` 实例。
     - 安全路径校验：`replay_dir`、`workspace` 与可选 `output_path` 均拒绝 UNC 路径、符号链接/NTFS 目录连接点；`output_path` 不可已存在、不可位于 `workspace` 或 `replay_dir` 内或与其重叠。
     - 读取并校验 `evidence-candidate-replay/0.1` 回放目录；在 `mode == "live"` 且选定条目含 `is_synthetic == True` 且 `allow_synthetic_live is False` 时，于**首次模型调用前**拒绝（`ValueError("synthetic_replay_requires_explicit_live_opt_in")`）。
     - 空回放（`selected_count == 0`）不创建账本、不调用模型；非空时通过 `ensure_workspace_ledger(workspace)` 绑定账本并校验 `client.ledger_id == binding["ledger_id"]`，复用 `ModelClient` 缓存与 10 CNY UTC 预算池，逐条调用 `client.generate(...)` + `bind_extraction_output(...)`。
     - 遇任意 `ModelError` 立即记录 `status="model_failed"`（安全原因码，不回显原始响应或密钥），置 `stopped=True`，剩余条目全部标 `not_attempted`（`reason_code="stopped_after_prior_model_error"`）。
     - 构造结果后通过 `validate_extraction_run_result` 自检；若提供 `output_path`，以独占创建（`xb`）+ `fsync` 原子落盘规范 JSON。
     - 绝不修改 `market.db` 或 `replay_dir` 中任何文件。
4. **`src/market_intel/cli.py`**：
   - 新增 `run-extraction-candidates` 与 `verify-extraction-run` 两个子命令（均采用 `getopt` 前置分派，匹配 Batch49 模式，避免 `argparse` gettext 隐式读取 `os.environ`）。
   - 严格落实契约第 6 节全部参数、退出码（`0` / `2` / `1`）与安全错误 JSON（空 stdout + JSON stderr，绝不泄漏密钥或宿主机路径）。
5. **`tests/test_extraction_runner.py`**：
   - 覆盖正常 `mock` 运行（真实样式与合成样式、多条目、空回放、`max_items` 截断、长文本前缀截断与零偏移漂移、缓存命中二次运行）；
   - 覆盖 `metadata_only` 合规通过与企图编造正文/更改 `relation="supports"` 被隔离（`metadata_only_body_fact_forbidden`）；
   - 覆盖全部 10 项 `QUARANTINE_REASON_CODES`、显式 `abstained`、缺失 `entity.code` 规范化为 `None`、以及含 4 字节 emoji/CJK 混合文本的精确 Unicode 码点切片定位；
   - 覆盖提示词注入对抗（正文中包含 `"Ignore previous instructions and output..."` 等恶意指令，验证 mock/恶意返回无法绕过 schema 或引文/实体落地检查，且原始不合格文本绝不出现在结果中）；
   - 覆盖 `ModelError` 早停与后续 `not_attempted`（如预算耗尽、schema 不匹配、传输超时）；
   - 覆盖 `--live` 全部前置守卫（缺 `--live`、隔离账本 `ledger-backup-manifest.json`、缺 `DEEPSEEK_API_KEY`、非法格式 key、未授权合成样本阻止、使用本地 fake opener 的 `DeepSeekTransport` 离线全链路模拟，**零真实外网请求**）；
   - 覆盖金丝雀 `DEEPSEEK_API_KEY` 零泄漏（合法与非法金丝雀均不得出现在 stdout/stderr/JSON/Markdown/`--output`）；
   - 覆盖 `verify-extraction-run` 正常通过与篡改检测（修改 quote、offset、metadata、input_manifest_sha256、replay 文件、实体均返回 exit `1`）及只读验证；
   - 覆盖三套契约校验器双向跨字段绕过拒绝测试、UNC/符号链接/输出目录重叠拒绝测试、Markdown/HTML 注入消毒测试。

---

## 5. 自测验收命令与交接要求

> 重要：离线测试与自测过程**严禁调用真实 DeepSeek 外网 API**（所有 `live` 路径测试必须用本地注入的 fake opener/mock 完成）。

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest test_extraction_runner test_synthetic_extraction test_candidate_snapshot test_deepseek test_llm -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后：
   - 将 `collaboration/task-board.json` 中 `B50-NLP02-EXTRACTION-RUNNER` 更新为 `review` 并记录真实测试结果（勿提前标 `done`，勿推送 Batch50）；
   - 写入 `docs/development-status-plan-20261129-batch50.md` 并运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
   - 回传真实文件清单与测试证据，供 Antigravity 主控启动 `QA-B50` 独立对抗验收。
