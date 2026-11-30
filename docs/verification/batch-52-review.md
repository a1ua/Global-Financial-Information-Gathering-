# Batch52 独立验收记录（QA-B52）

- **审查任务**：`QA-B52`（独立对抗审查 `B52-RPT01-SELECTION-VALIDATION`：两套纯契约校验器 `report-selection-draft/0.1` / `report-citation-gate/0.1`、双源严格截点选择器 `select_report_inputs_from_store` / `select_report_inputs_from_extraction`、消毒 Markdown 渲染器 `render_report_selection_markdown`、Fail-Closed 发布引用门禁 `validate_report_draft_for_publication` 及 CLI 子命令 `select-report-inputs` / `validate-report-citations`）
- **审查日期**：2026-11-30（Round-1 独立对抗检出 1 项 High/Medium 契约违反缺陷 `DEFECT-B52-01` 并打回修复；Round-2 独立复验全部通过）
- **契约版本**：`rpt01-selection-validation-v0.1`（冻结权威契约 `docs/contracts/rpt01-selection-validation-v0.1.md`）与派发任务单 `collaboration/codex/B52-RPT01-SELECTION-VALIDATION-task.md`
- **最终验收结论**：**PASS（Round-2 复验通过，零剩余阻塞缺陷；定向 83 项 82 通过 / 1 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`；全量 927 项离线回归 923 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **独立 QA 写入范围（严格守界）**：仅维护 `tests/test_batch52_rpt01_qa.py`（15 个独立对抗测试方法，覆盖两套纯契约精确键数与冻结常量、严格类型/子类/代理码点/控制字符/金丝雀零回显、全量双向跨字段不变量绕过、多行 `quote` 在证据库与抽取叠加双链路及 `metadata_only`/长度/代理/空白边界回归、R01/R02/R03 严格截点与微秒边界、schema 4/5 兼容性、历史 `metadata_only` `claim_key` 规范化与防篡改、WAL/旁路文件/悬空 NTFS 目录连接点与 UNC 只读预检、Markdown 消毒与路径隐藏、双模式全 11 项 `CITATION_VIOLATION_CODES` 阻断发布、14 项不可变事实字段逐项篡改与跨模式伪造、exit `0`/`2`/`1` 边界、纯 Python CLI 解析器边界与全路径 0 次 `os.environ` 读取）与本验收报告 `docs/verification/batch-52-review.md`；未修改 `src/**`、`docs/contracts/**`、`collaboration/**` 或 `tests/report/**`。

---

## 一、两轮验收历史与实测证据

全部测试均使用本机经验证的 Python 3.12.14 解释器，执行前显式剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络请求、零真实 DeepSeek API 调用：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

### Round-1（初审：FAIL — 检出 1 项 High/Medium 阻塞缺陷 `DEFECT-B52-01`）

1. **定向回归（83 项：独立 QA `test_batch52_rpt01_qa` 15 项 + 作者 `tests.report.test_selection` 9 项 + `tests.report.test_validation` 5 项 + 关联模块 54 项）**：
   - **真实结果**：**83 运行 / 80 通过 / 1 既有权限跳过 / 0 失败 / 2 错误**，耗时 **67.662s**，退出码 **`1`**。
   - **2 项错误**：`test_multiline_quote_allowed_by_contract_in_store_mode` 与 `test_multiline_quote_allowed_by_contract_in_extraction_overlay_mode` 均在 `src/market_intel/contracts/report_selection.py:268 -> :154` 抛出 `ContractError: fact.quote: invalid_text`，复现 `DEFECT-B52-01`。
2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   - **真实结果**：**927 运行 / 921 通过 / 4 既有权限跳过 / 0 失败 / 2 错误**，耗时 **270.363s**，退出码 **`1`**（既有 912 项 0 回归，唯一 2 项错误即 `DEFECT-B52-01`）。

### Round-2（修复后独立复验：PASS — 全部清零）

逐行核查 Codex 按 `B52-FIX-task.md` 完成的最小化修复并校验文件修改边界：
- **改动核实**：仅 `src/market_intel/contracts/report_selection.py`（`:151-154, 267-270`）及作者测试 `tests/report/test_selection.py`、`tests/report/test_validation.py` 有更新；`src/market_intel/report/selection.py`、`src/market_intel/report/validation.py`、`src/market_intel/cli.py`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、冻结契约 `docs/contracts/rpt01-selection-validation-v0.1.md` 与 QA 独占文件均未被修改。
- **修复逻辑核实**：`_text(value, path, maximum=None, *, no_controls=True)` 默认保持 `no_controls=True`，对 `normalization_version`、`title`（`<=300`）、`fact_summary`（`<=600`）、`interpretations[i].statement`（`<=600`）、`interpretations[i].uncertainty_note`（`<=300`）、`watch_items[i].summary`（`<=300`）继续严格拒绝全部 ASCII 控制字符；仅对 `fact["quote"]` 传入 `no_controls=False`（保留 `text()` 非空与合法 UTF-8/拒孤立代理码点校验及 `<=1000` 长度限制），且 `metadata_only` 事实因强制 `title == fact_summary == quote` 且 `title` 禁控制字符，仍自动拒绝含控制字符的元数据引文。
- **Round-2 QA 加固补充**：在 `tests/test_batch52_rpt01_qa.py::test_multiline_quote_allowed_by_contract_in_store_mode` 新增回归防线，验证 `quote` 仍拒绝纯空白 `"\n\t  "`、孤立代理码点 `\ud800`（且不回显金丝雀）与 `1001` 字符超长，`normalization_version` 仍拒绝 `\n`，以及 `metadata_only` 事实在 `title == quote` 与 `title != quote` 两种情形下均拒绝含 `\n` 的 `quote`。

重跑全部测试：

1. **定向回归（独立 QA `test_batch52_rpt01_qa` 15 项 + 作者 `tests.report.test_selection` 9 项 + `tests.report.test_validation` 5 项 + 关联模块 `tests.evaluation.test_extraction_evaluation` / `test_batch51_extraction_evaluation_qa` / `test_session_brief` / `test_batch40_session_brief_qa` 54 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest test_batch52_rpt01_qa tests.report.test_selection tests.report.test_validation tests.evaluation.test_extraction_evaluation test_batch51_extraction_evaluation_qa test_session_brief test_batch40_session_brief_qa -v
   ```
   - **真实结果**：共运行 **83** 项，**82 项通过、1 项跳过**（既有 Windows `SeCreateSymbolicLinkPrivilege` 权限限制跳过 `test_batch40_session_brief_qa.test_symlink_rejected_when_supported`）、**0 失败、0 错误**，耗时 **68.241s**，退出码 **`0`**。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\dev.ps1 test
   ```
   - **真实结果**：共运行 **927** 项，**923 项通过、4 项跳过**（均为既有 Windows `SeCreateSymbolicLinkPrivilege` 符号链接权限跳过）、**0 失败、0 错误**，耗时 **274.183s**，退出码 **`0`**。

---

## 二、首轮检出项与二轮闭环状态

| 编号 | 严重级别 | 定位 | 问题描述 | 闭环状态 |
| :--- | :---: | :--- | :--- | :---: |
| **DEFECT-B52-01** | **High / Medium（阻塞）** | `src/market_intel/contracts/report_selection.py:151-154, 267-270` | 原 `validate_report_selection_draft` 对 `fact["quote"]` 无条件禁止全部 ASCII 控制字符（含 `\n`），与冻结契约 `docs/contracts/rpt01-selection-validation-v0.1.md` §2.1（第 56 行仅要求 `quote` 非空 `<=1000`）及 Batch50 字面引文契约（`contracts/extraction_runner.py:154`）冲突，导致包含合法跨行引文的 `store` 全文证据包与 Batch50 已验证 `extraction_overlay` 抽取提案均抛出 `ContractError: fact.quote: invalid_text`。 | **已修复并复验通过**（`_text` 增加 `no_controls=True` 参数，仅对 `fact["quote"]` 传 `no_controls=False`；`store` 与 `extraction_overlay` 跨行引文、Markdown 换行转义消毒、`quote` 空白/孤立代理/`>1000` 拒绝、`normalization_version`/`title`/`fact_summary`/`interpretations`/`watch_items` 禁控制字符及 `metadata_only` 禁多行引文全部实测通过） |

---

## 三、分域对抗审查最终核查详情

| 审查域 | 结论 | 实测覆盖与核查结果 |
| :--- | :---: | :--- |
| 1. 两套纯契约校验器（`contracts/report_selection.py`） | **通过** | 精确字段数（23 / 6 / 4 / 6 / 3 / 22 / 4 / 1×5 / 4 / 5 / 5 与 17 / 4）、冻结常量（10 项 `WATCH_CODE_SEVERITIES`、11 项 `CITATION_VIOLATION_CODES`、3 项 `INTERPRETATION_BASIS_TYPES`）、严格类型（拒 `bool` 冒充 `int`、`0`/`1` 冒充 `bool`、拒 `dict`/`list`/`str`/`int` 子类及字典键子类）、非 ASCII 时间戳、非 UTC 偏移、非法日期、大写 SHA-256、孤立代理码点 `\ud800`、`title`/`fact_summary`/`normalization_version`/`interpretations`/`watch_items` ASCII 控制字符与长度上限、`quote` 支持合法跨行 `\n` 同时拒空白/孤立代理/`>1000` 字符、双向跨字段不变量（`store` vs `extraction_overlay`、`effective_available_at` 微秒级解析排序、`first_seen_at <= effective_available_at <= cutoff`、回执与合成边界、`metadata_only` 7 项等价且自动禁多行引文、Unicode 码点切片长度与 `quote_sha256`、`input_manifest` 闭包与哈希、`mixed` 需 `>=2` 条、`content_support_check` 全 4 态、`interpretations` 事实依托、`watch_items` 与 `reason_codes` 精确派生）、零入参修改及 `ContractError` 零金丝雀回显均全部通过。 |
| 2. 双源截点选择与 Markdown 渲染（`report/selection.py`） | **通过** | `store` 模式：R01（08:00 来源发布 / 09:00 首次采集 / 08:30 严格排除、09:00 纳入且保留双时间）、微秒截点边界（`.000001Z` 排除、`.000000Z` 纳入）、R02/R03（v1/v2/v3 高版本替换与回放旧截点不变、`superseded_older_versions == 2`）、多行正文引文端到端通过、schema 4 兼容与 schema 3/6 拒绝、缺回执/晚回执排除、历史 `metadata_only`（`evidence.claim_key="fact_summary"`）规范化为 `"title"` 且不掩盖草稿篡改、SQLite 只读预检（WAL 头 `\x02\x02`、`-wal`/`-shm`/`-journal` 含悬空 NTFS 目录连接点在 `sqlite3.connect` 前拦截）、`workspace` 与 `raw/` NTFS 目录连接点拒绝、UNC 路径拒绝、100% 字节与 `mtime_ns` 不变均通过。<br>`extraction_overlay` 模式：多行抽取引文端到端通过、`executed_at > cutoff` 与 `replay_manifest.cutoff > cutoff` 整批计入 `after_cutoff`（`facts=[]`）、`reviewed_at > cutoff` 拒绝（`report_selection_review_after_cutoff`）、4 种非接受状态（`abstained`/`quarantined`/`model_failed`/`not_attempted`）排除、`unsupported`/`contradicted_or_hallucinated` 排除、`supported`/`partially_supported` 保留与 `partial_reviewed` 派生、`include_synthetic` 过滤与双读 TOCTOU 绑定均通过。<br>`render_report_selection_markdown`：首步校验契约、零 I/O、零 `os.environ`、零入参修改、完整消毒 `<script>`/`[x](javascript:...)`/`|`/`#`/`*`/`_`/`~`/`` ` ``/`\n`/`\u2028`/`\u2029`、隐藏 Windows/POSIX/UNC 宿主机路径、空主题不强填均通过。 |
| 3. Fail-Closed 引用门禁与 CLI（`report/validation.py`、`cli.py`） | **通过** | `store` 与 `extraction_overlay` 双模式全面验证全部 11 项 `CITATION_VIOLATION_CODES` 阻断发布（exit `2`）；合法带 `interpretations` 草稿与多行正文引文草稿均放行（exit `0`）；跨模式伪造（`store` <-> `extraction_overlay`）返回实际 `source_mode` 并记 `source_provenance_mismatch`；14 项不可变事实字段逐项篡改（`title`/`fact_summary`/`category`/`markets`/`relation`/`claim_key`/`source_tier`/`first_seen_at`/`source_published_at`/`effective_available_at`/`raw_item_id`/`content_sha256`/`extraction_call_id`/`support_verdict`）、已取代旧版本 `v1` 在 `T1000` 复用、`raw/*.txt` 缺失/篡改、滞后回执、滞后复核、以及 `abstained`/`quarantined`/`unsupported`/`contradicted_or_hallucinated` 强塞入 `facts`（含叠加 `after_cutoff` 场景）均被精准阻断；exit `2`（合法草稿头 + 结构/引用违规）vs exit `1`（缺文件/非对象/缺或非法截点或哈希/重复键/`NaN`/`Infinity`/`1e309`/坏 UTF-8/> 8 MiB/WAL/连接点/UNC）边界精确。纯 Python CLI 解析器在 `_StrictNoEnv` 下全程 **0 次 `os.environ` 读取**、零文件写入、零金丝雀回显。 |
| 4. 修改边界合规核查 | **通过** | Round-1 与 Round-2 均确认 `src/market_intel/cli.py` 仅新增 `select-report-inputs` / `validate-report-citations` 前置分派与子命令定义，既有命令未受影响；`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/report/{session_brief,verify,conflicts,weekly_review}.py` 与冻结契约 `docs/contracts/rpt01-selection-validation-v0.1.md` 均未被改动。 |

---

## 四、诚实边界与未验证项

- 本次独立 QA（Round-1 与 Round-2）全程离线运行，未发起任何真实网络请求或真实 DeepSeek API 调用；真实冻结证据库与真实 `--live` 抽取运行上的正式报告端到端发布尚未纳入本批自动化测试范围。
- Windows 非提权环境下符号链接权限限制导致的 4 项既有跳过未在提权环境复测（Windows NTFS 实/悬空目录连接点已通过 `mklink /J` 实测验证）。
- `RPT-01` 当前交付严格截点选择、Fail-Closed 引用门禁与消毒基础渲染，正式报告模板编排与人工复核发布流程仍待后续任务推进。

---

## 五、验收交接结论

- **`B52-RPT01-SELECTION-VALIDATION` 独立 QA Round-2 最终验收结论：PASS**。
- 可由主控将 `B52-RPT01-SELECTION-VALIDATION` 与 `QA-B52` 更新为 `done`，刷新 `docs/ACTIVE_CONTEXT.md`，并安排 Batch52 归档发布。
