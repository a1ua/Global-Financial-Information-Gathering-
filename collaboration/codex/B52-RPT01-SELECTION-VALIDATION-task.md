# Codex 实现任务单：Batch52（`B52-RPT01-SELECTION-VALIDATION`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B52`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提（请先执行）**：
  - 如 Batch51（`collaboration/codex/PUBLISH-B51-task.md`）尚未推送至 GitHub `main`，请**先严格按 `collaboration/codex/PUBLISH-B51-task.md` 的 14 个白名单文件提交并推送**（`task-board.json` 与 `ACTIVE_CONTEXT.md` 仅纳入截至 Batch51 的发布快照，Batch52 文档与登记保留在本地），再在同一 `main` 基线上开展 Batch52 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/rpt01-selection-validation-v0.1.md`（**本批冻结权威契约，两套 schema、10 项观察码、11 项引用违规码、双向跨字段不变量、严格只读与退出码 `0`/`2`/`1` 严格以此为准**）
- `docs/contracts-v0.1.md`（第 3.4 节、第 4 节 R01/R02/R03）
- `src/market_intel/contracts/__init__.py`、`src/market_intel/contracts/extraction_runner.py`、`src/market_intel/contracts/extraction_evaluation.py`
- `src/market_intel/pipeline/process/evidence.py`、`src/market_intel/pipeline/process/evaluation.py`
- `src/market_intel/report/session_brief.py`（参考安全路径、Markdown 消毒与回滚数据库校验习惯）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `RPT-01` 计划写入路径）：

1. `src/market_intel/contracts/report_selection.py`（新建：两套纯契约校验器与冻结常量）
2. `src/market_intel/report/selection.py`（新建：证据库与抽取叠加双源严格截点选择器、三段隔离构造与消毒 Markdown 渲染器）
3. `src/market_intel/report/validation.py`（新建：Fail-Closed 正式报告发布引用门禁校验器）
4. `src/market_intel/cli.py`（仅新增 `select-report-inputs` 与 `validate-report-citations` 两个严格只读子命令，使用纯 Python 参数解析循环，零 `getopt`/零 `argparse`/零 `os.environ` 读取，不得改动既有命令行为）
5. `tests/report/__init__.py`（新建）
6. `tests/report/test_selection.py`（新建：R01/R02/R03 严格截点、`store` 与 `extraction_overlay` 双模式、滞后 `executed_at > cutoff` 与 `reviewed_at > cutoff`、三段隔离与无主题不强填、全部 10 项观察码、Markdown 消毒、零 `os.environ`、严格只读与 WAL/NTFS 连接点拒绝测试）
7. `tests/report/test_validation.py`（新建：全部 11 项 `CITATION_VIOLATION_CODES` 阻断发布验证、exit `0`/`2`/`1` CLI 实测、两套纯契约双向跨字段绕过拒绝测试、篡改与 TOCTOU 防护测试）
8. `docs/development-status-plan-20261130-batch52.md`（新建：实现交接摘要，标明待 `QA-B52` 独立验收）
9. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B52-RPT01-SELECTION-VALIDATION` 更新为 `review` 并补充自测证据，**请勿将 `B52-RPT01-SELECTION-VALIDATION` 或 `QA-B52` 提前标为 `done`，也请勿提前改动主任务 `RPT-01` 或 `NLP-02` 状态**）
10. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/llm/**`
- `src/market_intel/pipeline/**`（Batch50/51 已验收模块，保持 100% 不变，仅允许只读导入复用）
- `src/market_intel/ops/**`
- `src/market_intel/report/session_brief.py`、`src/market_intel/report/verify.py`、`src/market_intel/report/conflicts.py`、`src/market_intel/report/weekly_review.py`
- `src/market_intel/contracts/__init__.py`、`src/market_intel/contracts/extraction_runner.py`、`src/market_intel/contracts/extraction_evaluation.py`、`src/market_intel/contracts/session_brief.py`
- `docs/contracts/rpt01-selection-validation-v0.1.md`（冻结契约）
- `tests/test_batch52_rpt01_qa.py`、`docs/verification/batch-52-review.md`（保留给独立 QA `QA-B52` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/report_selection.py`**：
   - 导出冻结常量：`REPORT_SELECTION_RULES_VERSION = "rpt01-strict-cutoff/0.1"`、`REPORT_CITATION_GATE_RULES_VERSION = "rpt01-citation-gate/0.1"`、`WATCH_CODE_SEVERITIES`（精确 10 项固定映射）、`CITATION_VIOLATION_CODES`（精确 11 项）、`INTERPRETATION_BASIS_TYPES`。
   - 实现纯内存、零 I/O、不修改入参、错误消息绝不回显不可信值/路径的校验器（严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`dict`/`list`/`str` 子类、孤立代理码点、非 ASCII 时间戳、ASCII 控制字符）：
     - `validate_report_selection_draft(payload)`（23 顶层字段 + 22 字段 `facts[i]` + 5 字段 `interpretations[i]` + 5 字段 `watch_items[i]` + 全部双向跨字段不变量，严格核验排序、截点、`metadata_only`、`citations[0]` 切片长度与 `quote_sha256`、`input_manifest` 闭包与哈希、`section_counts`、`categories_present`、`content_support_check`、`interpretations` 事实依托、`watch_items` 精确派生与 `reason_codes` 精确派生）。
     - `validate_report_citation_gate(payload)`（17 顶层字段 + 4 字段 `violations[i]` + `violation_count == len(violations)`、`publication_allowed == (violation_count == 0)`、`citation_check` 与 `reason_codes` 精确派生）。
2. **`src/market_intel/report/selection.py`**：
   - 严格只读、零网络、零模型调用、零 `os.environ` 读取；所有路径拒绝 UNC、符号链接及 Windows 实/悬空 NTFS 目录连接点（复用 `_linked`）。
   - `select_report_inputs_from_store(workspace, cutoff, *, include_synthetic=False)`：
     - 读取 `market.db` 前先执行非链接 + 100 字节 SQLite 头 + `header[18:20] == b"\x01\x01"` + 无 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点）预检，单只读事务 `PRAGMA query_only=ON` + `BEGIN` + `PRAGMA user_version in (4,5)` + `integrity_check` + `foreign_key_check`；
     - 严格 R01/R02/R03 截点过滤：`first_seen_at <= T`、`fetched_at <= T`、`persisted_at <= T`、`available_at <= T`、`processed_at <= T`、`evidence.available_at <= T` 及非合成 `availability_receipts.committed_at <= T`；同一 `event_id` 取 `<= T` 可见最高 `version`（记入 `excluded_counts.superseded_older_versions`）；
     - 逐条核验 `raw/{content_sha256}.txt` 存在、非链接、字节与哈希匹配及 `normalized_text[start:end] == quote`；
     - 构造严格三段隔离的 `report-selection-draft/0.1`（`interpretations=[]`，`empty_topics_omitted=True`，自动派生 `watch_items` 与 `reason_codes`），返回前通过 `validate_report_selection_draft` 自检。
   - `select_report_inputs_from_extraction(replay_dir, result_path, cutoff, *, support_review_path=None, include_synthetic=False)`：
     - 复用 Batch50 `verify_extraction_run_file`（含防 TOCTOU 字节哈希校验）与可选 Batch51 `verify_support_review_file`；
     - 严格截点规则：若 `support_review_path` 提供且 `instant(reviewed_at) > T`，拒绝（`ValueError("report_selection_review_after_cutoff")`）；若 `instant(run_result["executed_at"]) > T` 或 `instant(replay_manifest["cutoff"]) > T`，严格模式下整批不纳入 `facts`（将全部 `selected_count` 计入 `excluded_counts.after_cutoff`，`facts=[]`）；否则逐条检查 `first_seen_at <= T`、`effective_available_at <= T`、合成许可、仅 `status == "accepted"` 纳入（其余计 `extraction_not_accepted`）、若复核裁决为 `unsupported`/`contradicted_or_hallucinated` 则排除（计 `rejected_by_support_review`）；
     - 返回通过 `validate_report_selection_draft` 自检的 `report-selection-draft/0.1`。
   - `render_report_selection_markdown(draft)`：首步调用 `validate_report_selection_draft(draft)`，纯内存零 I/O，对全部来自来源/模型的文本字段执行严格 Markdown/HTML 转义消毒，清晰分节展示「事实 / 解释 / 观察事项」，无事实不强填空白主题，绝不泄漏宿主机路径。
3. **`src/market_intel/report/validation.py`**：
   - `validate_report_draft_for_publication(draft_or_path, *, workspace=None, replay_dir=None, result_path=None, support_review_path=None)`：
     - 严格只读、零网络、零模型调用、零 `os.environ` 读取；`draft_or_path` 可为本地 JSON 文件路径（<= 8 MiB，拒绝重复键/`NaN`/`Infinity`/UNC/链接，计算原始字节 `draft_sha256`）或内存 `dict`（计算 `canonical_json` `draft_sha256`）；
     - 严禁同时传入 `workspace` 与 `replay_dir`/`result_path`；
     - 校验草稿可构成门禁头（`dict` + 合法 UTC `Z` `information_cutoff` + 合法 64 位小写 hex `input_manifest_sha256`），否则抛出 `ValueError`；
     - 全面检查并返回 `report-citation-gate/0.1`（通过 `validate_report_citation_gate` 自检）：
       - 草稿内部结构与不变量检查（违规记 `draft_schema_invalid` / `manifest_hash_mismatch` / `ungrounded_interpretation` / `metadata_only_violation` 等）；
       - 底层数据源对照复核（`store` 模式核对 `market.db` + `raw/*.txt` + `availability_receipts`；`extraction_overlay` 模式核对冻结 `replay` + `result` + 可选 `support_review`）：逐条检出 `source_provenance_mismatch`、`after_cutoff_input`、`missing_or_late_receipt`、`dangling_citation`、`content_hash_mismatch`、`quote_mismatch`、`metadata_only_violation`、`ungrounded_interpretation`、`rejected_proposal_in_facts`。
     - 任一违规即 `publication_allowed=False`、`citation_check="failed"`，绝不放行发布。
4. **`src/market_intel/cli.py`**：
   - 在 `main()` 前置分派新增 `select-report-inputs` 与 `validate-report-citations`，采用与 Batch51 修复后一致的纯 Python 参数解析循环（零 `getopt`、零 `argparse`、零 `os.environ` 访问，支持 `-h`/`--help`、`--flag VALUE`、`--flag=VALUE` 与开关 `--include-synthetic`），严格落实退出码 `0`/`2`/`1` 与固定安全 stderr JSON。
5. **`tests/report/test_selection.py` 与 `tests/report/test_validation.py`**：
   - 覆盖 R01（08:00 发布、09:00 首次采集、08:30 截点必须排除；下一截点纳入且保留 `source_published_at` 与 `first_seen_at`）、R02（08:10 v1、10:00 修订 v2，08:30 仅见 v1，10:00 后见 v2 且 v1 不变）、R03（后期新增证据/版本不改变旧截点结果）；
   - 覆盖 `extraction_overlay` 模式（`executed_at > cutoff` 严格不纳入、`reviewed_at > cutoff` 拒绝、`abstained`/`quarantined`/`model_failed` 排除、`unsupported`/`contradicted_or_hallucinated` 排除、`supported`/`partially_supported` 保留）；
   - 覆盖全部 10 项 `WATCH_CODE_SEVERITIES`、无事实不强填（`facts=[]`、`categories_present=[]`、`empty_topics_omitted=True`）、`interpretations` 与 `facts` 严格分离、Markdown/HTML 注入消毒；
   - 覆盖全部 11 项 `CITATION_VIOLATION_CODES` 阻断发布（exit `2`）、两套契约双向跨字段绕过拒绝、WAL/悬空 NTFS 连接点/UNC 拒绝、严格只读（字节与 `mtime_ns` 不变）与全路径 0 次 `os.environ` 访问。

---

## 5. 自测验收命令与交接要求

> 重要：全过程严格离线，零真实网络请求，剥离 `DEEPSEEK_API_KEY`。

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest tests.report.test_selection tests.report.test_validation tests.evaluation.test_extraction_evaluation test_batch51_extraction_evaluation_qa test_session_brief test_batch40_session_brief_qa -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后：
   - 将 `collaboration/task-board.json` 中 `B52-RPT01-SELECTION-VALIDATION` 更新为 `review` 并记录真实测试结果（勿提前标 `done`，勿推送 Batch52，勿改 `RPT-01` 或 `NLP-02` 状态）；
   - 写入 `docs/development-status-plan-20261130-batch52.md` 并运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
   - 回传真实文件清单与测试证据，供 Antigravity 主控启动 `QA-B52` 独立对抗验收。
