# Batch53 独立对抗验收报告（`QA-B53` / `B53-RPT02-DUAL-RENDER-ARCHIVE`）

- **验收结论**：`PASS`（零阻塞/高危/中危契约缺陷）
- **被测任务**：`B53-RPT02-DUAL-RENDER-ARCHIVE`（推进 `RPT-02`：双模板正式/降级渲染与原子归档）
- **权威契约**：`docs/contracts/rpt02-dual-render-archive-v0.1.md`（冻结 v0.1）
- **验收执行方**：独立 QA 子 Agent（`QA-B53`）
- **QA 专属产物**：
  - `tests/test_batch53_rpt02_qa.py`（11 个综合对抗测试方法，覆盖 100+ 子用例）
  - `docs/verification/batch-53-review.md`（本验收报告）
- **验证隔离条件**：全程离线执行，剥离 `DEEPSEEK_API_KEY`，patch 阻断 `market_intel.llm.deepseek._NetworkOpener.open`，核心路径与 CLI 解析均在 `_StrictNoEnv`（0 次 `os.environ` 读取）下实测；使用已验证解释器 Python 3.12.14。

---

## 1. 审计范围与文件所有权边界核验

已逐行审计全部 Batch53 交付文件：
1. `src/market_intel/contracts/report_render.py`（250 行）
2. `src/market_intel/report/templates/__init__.py`（79 行）
3. `src/market_intel/report/templates/html_template.py`（63 行）
4. `src/market_intel/report/templates/markdown_template.py`（60 行）
5. `src/market_intel/report/render.py`（301 行）
6. `src/market_intel/cli.py`（`publish-dual-report` 与 `verify-dual-report` 前置分派与 `_dual_report_command`，lines 493–565）
7. `tests/report/test_render.py`（400 行，11 项开发测试）

**受保护路径与状态纪律核验**：
- `src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、Batch52 模块（`contracts/report_selection.py`、`report/selection.py`、`report/validation.py`）、既有 `report/*.py`、`contracts/__init__.py` 及冻结契约 `docs/contracts/rpt02-dual-render-archive-v0.1.md` 均未在 Batch53 开发阶段被修改（mtime 均早于 `rpt02-dual-render-archive-v0.1.md` 冻结时间）。
- `collaboration/task-board.json` 中 `B53-RPT02-DUAL-RENDER-ARCHIVE` 为 `review`，`QA-B53` 为 `planned`，`RPT-02` 为 `planned`，`RPT-01`/`NLP-02` 为 `in_progress`，符合协作纪律。

---

## 2. 对抗审计逐项结论

### 2.1 纯契约校验器（`src/market_intel/contracts/report_render.py`）— PASS
- **冻结常量与精确字段数**：
  - `dual-report-manifest/0.1` 精确 27 个顶层字段、`section_counts` 精确 3 键、`artifact_refs` 固定有序 4 项 `["brief.html", "brief.md", "citation-gate.json", "draft.json"]`、`artifact_sha256` 精确 4 键；`DEGRADATION_CODES` 精确 10 项、`NON_DEGRADATION_AUDIT_CODES` 精确 4 项、两者互不相交且并集为 14 项 `ALL_MANIFEST_REASON_CODES`。
  - `dual-report-verification/0.1` 精确 15 个顶层字段、`artifact_sha256` 精确 4 键。
  - 任一缺键或多键均稳定抛 `ContractError`。
- **严格类型与格式拒绝**：
  - 拒绝 `bool` 冒充 `int`（`facts_count`/`interpretations_count`/`watch_items_count`）、`0`/`1` 冒充 `bool`（`retrospective`/`is_synthetic`/`mixed_test_data`/`read_only`/`network_called`/`model_called`/`source_reverified`）、负数与 `_IntSub`。
  - 拒绝 `dict`/`list`/`str` 子类（含顶层对象、嵌套对象、列表元素与字典键）。
  - 拒绝非 ASCII 数字/字符（如 `٢٠٢٦-11-06`、`٢٠٢٦-11-06T00:30:00Z`）、超长/空/含换行 `report_id`（验证 128 字符通过、129 字符拒绝）、非公历日期（`2026-02-29`、`2026-02-30`；合法闰日 `2024-02-29` 通过）、含首尾空白/换行/`..` 的 `display_timezone`（`"UTC "`、`" Asia/Shanghai"`、`"Asia/Shanghai\n"`、`"Asia/.."`）、大写/短 SHA-256、孤立代理码点 `\ud800`。
- **全部 10 条双向跨字段不变量（契约 §2.1）**：
  - 已在 `test_03_all_ten_bidirectional_cross_field_invariants` 中双向验证全部 10 条规则（含 `market_data_as_of` 比 `information_cutoff` 晚 1 微秒即拒绝、10 项 `DEGRADATION_CODES` 逐一强制 `degraded`、4 项 `NON_DEGRADATION_AUDIT_CODES` 逐一保持 `published`、`facts_count == 0` 禁止项及全拒收 `reviewed_with_rejections` 合法边界、`mixed` 要求 `facts_count >= 2`、`store` 模式禁止提取专用码与非 `not_performed` 支持状态）。
- **零入参修改 & 零金丝雀回显**：所有正常与异常调用均未修改入参，且 `ContractError` 消息不含任何不可信 canary 值。

### 2.2 双模板渲染器（`src/market_intel/report/templates/`）— PASS
- **纯净确定性**：`render_dual_report_html` 与 `render_dual_report_markdown` 纯内存、零 I/O、`_StrictNoEnv` 下 0 次 `os.environ` 读取、重复渲染逐字节一致、不修改入参，且先严格校验 `draft`（`validate_report_selection_draft`）与 `manifest`（`validate_dual_report_manifest`），篡改 `draft` 或 `manifest` 均抛 `ContractError`。
- **关键元信息完整披露**：在 `brief.html` 与 `brief.md` 均验证了 `report_id`、`run_id`、`report_type`、`market_session_date`、`display_timezone`、`information_cutoff`（UTC `Z` + 本地展示时区换算，实测 `Asia/Shanghai` `+08:00` 与 `America/New_York` `-05:00`）、`market_data_as_of`（空时明确显示 `不可用（null）`，非空时精确展示）、`status`、`reason_codes`、`source_mode`、`citation_check`、`content_support_check` 及可选 `supersedes_report_id`（空时不输出、非空时显式披露）。
- **三段分离与无主题不强填**：事实 / 解释 / 观察与风险事项严格分节；空类别不强填；多行 `\r\n` 引文在 HTML 中安全转为 `<br>\n`（无 `\r`），在 Markdown 中安全收敛为单行引用块，无法逃逸注入顶层标题。
- **对抗注入与脱敏**：向 `title`/`fact_summary`/`quote`/`statement`/`uncertainty_note` 注入 `<script>`、`<img onerror=...>`、`<svg onload=...>`、`[click](javascript:...)`、`| col |`、`# heading`、`\u2028`/`\u2029`、Windows/POSIX/UNC 路径、`sk-...`、`DEEPSEEK_API_KEY=...`、`Bearer ...`、`https://user:pass@...`：
  - 使用 Python `html.parser.HTMLParser` 结构化解析 `brief.html`，确认 0 个注入标签（`script`/`img`/`svg`/`iframe`/`a`）且 0 个 `on*` 事件属性；
  - `brief.md` 全部 HTML/Markdown 标记与换行均被中和；
  - `brief.html`、`brief.md`、`manifest.json`、`citation-gate.json` 均零宿主机路径与零凭证泄漏。

### 2.3 发布器、原子归档、补版链与只读复核器（`src/market_intel/report/render.py`）— PASS
- **引用门禁强阻断**：篡改引文、悬空引文（删除物理原文）、无依托解释均返回 `dual-report-publish-blocked/0.1`（`published=False`，CLI 退出码 `2`）；通过 patch `Path.mkdir` 与目录快照证实**零目录创建（含不存在的 `archive_root`）、零 `.staging-*`、零 `manifest.json`**。
- **Pretty-printed `--draft` 对齐与截点校核**：缩进格式化的有效 `--draft` 文件通过解析后的规范对象送入 `validate_report_draft_for_publication`，`gate["draft_sha256"] == manifest["artifact_sha256"]["draft.json"] == sha256(draft.json)` 且通过 `verify_published_dual_report`；`--draft` 截点不匹配、非 UTF-8、畸形 JSON 或超 8 MiB 均以 `ValueError("dual_report_publish_invalid")`（CLI 退出码 `1`）拒绝且零写入。
- **正式 `published` 与全量 `degraded` 派生矩阵**：
  - 实测完整 `extraction_overlay`（真实数据 + `market_data_as_of <= cutoff` + 100% 复核支持 + 非回溯 + 非 `metadata_only` + 零排除）生成 `status == "published"`；
  - 实测叠加非降级审计码（`supplement_revision`、`extraction_conflict_or_contradiction`）仍保持 `status == "published"`；
  - 实测 `store` 降级、`mixed_test_data`（1 实 + 1 合成）、`extraction_not_accepted_items_present`、全提案拒收（`facts_count == 0` 且 `reviewed_with_rejections`）、缺行情/未复核/部分复核/metadata_only/回溯/空事实均诚实降级为 `degraded`。
- **防覆盖、故障清理与并发竞争**：
  - 重复 `report_id`（含 Windows 大小写碰撞）、已存在同名普通文件、实 NTFS 目录连接点与悬空 NTFS 目录连接点均以 `ValueError("dual_report_already_exists")` 拒绝，原目录字节与 `mtime_ns` 100% 不变；
  - 模拟 `os.fsync` 中途失败、`os.rename` 失败与并发写者抢先创建目标目录，`finally` 彻底清理 `.staging-*`，零残留半成品且不触碰兄弟版本。
- **独立补版链（`supersedes_report_id`）**：
  - 多跳补版 `v1 -> v2 -> v3` 均独立落盘，旧版目录字节与 `mtime_ns` 100% 不变；
  - 自引用、缺失旧版、旧版 `brief.html` 被 1 字节篡改均在写入新版前被 `verify_published_dual_report` 拦截。
- **只读复核器（`verify_published_dual_report`）**：
  - 严格只读（归档与数据源树字节与 `mtime_ns` 100% 不变，`_StrictNoEnv` 下 0 次 `os.environ` 读取）；
  - 成功检出：5 份文件任一缺失、多余文件、多余子目录、任一文件 1 字节篡改、非规范 JSON、**同时篡改 `brief.html`/`brief.md` 与 `manifest.json` 的 `artifact_sha256`（由纯内存确定性重渲染逐字节比对捕获）**、篡改 `manifest` 元信息（`display_timezone`）、伪造 `citation-gate.json` `publication_allowed=False` 并重算哈希、Windows 错误大小写 `report_id`、前驱 `manifest.json` 损坏与补版环 `v1 <-> v2`；
  - 可选底层源重验（`source_reverified=True`）成功检出 `workspace` 原文篡改、`replay` `candidate-replay-inputs.json` / `result.json` / `review.json` 篡改、缺失 `support_review_path` 及跨模式误传。
- **路径与数据库安全**：拒绝 UNC（`\\server\share` 与 `//server/share`）、`archive_root` 与所有输入路径互含/重叠、全部输入与归档角色上的实/悬空 NTFS 连接点、普通文件充当 `archive_root`；WAL 模式 `market.db` 在调用 `sqlite3.connect` 前即被拦截。

### 2.4 纯 Python CLI（`src/market_intel/cli.py`）— PASS
- `publish-dual-report` 与 `verify-dual-report` 均在 `main()` 入口前置分派，使用纯 Python 循环解析参数，零 `getopt`、零 `argparse`、在 `_StrictNoEnv` 下全路径（正常/帮助/阻断/错误）0 次 `os.environ` 读取。
- 实测 21 类对抗参数边界（缺值、空值、`--draft --help`、`--help=1`、`-h=1`、`--`、空串、位置参数、`--include-synthetic=1`、`--retrospective=1`、未知短/长参数含 canary、`--workspace` 与 `--replay`/`--result`/`--support-review` 混用、缺必填参数等），均返回退出码 `1`、空 stdout 及固定安全 stderr JSON，零 canary 回显。
- 真实子进程（剥离 `DEEPSEEK_API_KEY`）实测退出码：`0`（发布与验证成功）、`2`（引用门禁阻断，零目录创建）、`1`（重复发布失败，空 stdout + 安全 stderr JSON）。

---

## 3. 发现的缺陷与非阻塞观察

- **阻塞 / 高危 / 中危缺陷**：**0 项**。
- **非阻塞轻微观察（不违反契约，供后续批次参考）**：
  1. **直接调用模板函数时的跨对象绑定**：`render_dual_report_html(manifest, draft)` 与 `render_dual_report_markdown(manifest, draft)` 分别校验 `draft` 和 `manifest` 合法性，未在模板内部再做 `manifest` 与 `draft` 交叉字段一致性检查；但在全部官方入口（`publish_dual_report` 与 `verify_published_dual_report`）均先执行 `_validate_bindings(manifest, draft, gate)`，契约闭环完整。
  2. **`--draft` 与 `--include-synthetic` 组合语义**：当显式传入 `--draft` 时，`_get_draft` 按契约核对 `draft["information_cutoff"] == cutoff`，而合成样本作用域沿用 `draft["include_synthetic"]`，未强制与 CLI `--include-synthetic` 标志交叉比对；若未来需要 CLI 显式禁止通过 `--draft` 导入合成草稿，可作为增强项补充。
  3. **多跳历史补版体字节复核范围**：按契约 §2.3 第 6 项，发布新补版时对直接前驱执行完整 `verify_published_dual_report`（含 HTML/MD 哈希与重渲染），而 `verify_published_dual_report` 校验历史补版链时按契约核验各前驱的 5 文件结构、非链接、环路检测与 `manifest.json` 合法性，未递归重渲染全部更早历史版本。符合冻结契约，亦控制了长补版链复核开销。

---

## 4. 实际执行命令与真实测试结果

全部命令均使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY` 执行，零真实网络请求、零真实模型 API 调用：

1. **定向回归（含新增 `test_batch53_rpt02_qa`）**：
   ```powershell
   $env:DEEPSEEK_API_KEY = $null
   $env:PYTHONPATH = "src;tests"
   & "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe" -X utf8 -m unittest test_batch53_rpt02_qa tests.report.test_render tests.report.test_selection tests.report.test_validation test_batch52_rpt01_qa test_session_brief test_batch40_session_brief_qa -v
   ```
   - **真实结果**：`Ran 81 tests in 50.583s — OK (skipped=1)`（80 通过，1 跳过，0 失败，0 错误，退出码 `0`）。
   - **新增 QA 套件明细**：`test_batch53_rpt02_qa` 11/11 全部通过（0 跳过）。
   - **唯一跳过原因**：既有 `test_batch40_session_brief_qa.ReplayAndPathSafetyQATests.test_symlink_rejected_when_supported` 因当前 Windows 会话无创建文件/目录符号链接特权（`WinError 1314`）；Batch53 与 Batch40/52 的 Windows 实/悬空 NTFS 连接点（`mklink /J`）测试均已真实执行通过。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   $env:DEEPSEEK_API_KEY = $null
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：`Ran 949 tests in 296.168s — OK (skipped=4)`（945 通过，4 跳过，0 失败，0 错误，退出码 `0`；较 Codex 交付前 938 项净增本批 11 项独立 QA 测试，零回归）。

---

## 5. 诚实未验证项（显式声明）

1. **真实外部来源与真实人工发布验收**：本批 `published` 与 `degraded` 链路均基于离线确定性本地数据库与受控抽取复现工件验证，**不等同于**真实数据源接入后的端到端人工发布验收（`G3` 外部准入仍需真实抓取证据、真实抽取复核样本与受控行情源时点齐备）。
2. **Windows 原生符号链接权限**：本机非提权会话无法执行 `os.symlink`（`WinError 1314`），故既有 4 项 `symlink` 专项测试跳过；但等价的 Windows NTFS 实目录连接点与悬空目录连接点（`FILE_ATTRIBUTE_REPARSE_POINT` / `mklink /J`）已在全部 6 类路径角色上实测拦截通过。
3. **跨操作系统（Linux/macOS）文件系统原子性**：本验收在 Windows NTFS 环境下完成；POSIX 文件系统下的目录 `fsync` 与 symlink 行为尚未在 Linux 宿主机实测。

---

## 6. 最终判定

`B53-RPT02-DUAL-RENDER-ARCHIVE` 满足 `docs/contracts/rpt02-dual-render-archive-v0.1.md` 全部功能、契约不变量、安全边界与退出码要求，**独立对抗验收结论：`PASS`**。
