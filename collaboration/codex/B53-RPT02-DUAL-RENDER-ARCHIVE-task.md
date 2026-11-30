# Codex 实现任务单：Batch53（`B53-RPT02-DUAL-RENDER-ARCHIVE`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B53`，待 Codex 交付 `review` 后由主控派发独立对抗验收）
- **基线前提（请先执行）**：
  - 如 Batch52（`collaboration/codex/PUBLISH-B52-task.md`）尚未推送至 GitHub `main`，请**先严格按 `collaboration/codex/PUBLISH-B52-task.md` 的 16 个白名单文件提交并推送**（`task-board.json` 与 `ACTIVE_CONTEXT.md` 仅纳入截至 Batch52 的发布快照，Batch53 文档与登记保留在本地），再在同一 `main` 基线上开展 Batch53 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/rpt02-dual-render-archive-v0.1.md`（**本批冻结权威契约，两套 schema、14 项 manifest 原因码/10 项降级码、双向跨字段不变量、确定性重渲染复核、原子归档与退出码 `0`/`2`/`1` 严格以此为准**）
- `docs/contracts/rpt01-selection-validation-v0.1.md`
- `src/market_intel/contracts/report_selection.py`、`src/market_intel/report/selection.py`、`src/market_intel/report/validation.py`
- `src/market_intel/contracts/session_brief.py`、`src/market_intel/report/session_brief.py`（参考 IANA 时区处理、HTML/Markdown 消毒与 Windows NTFS 原子发布习惯）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `RPT-02` 计划写入路径）：

1. `src/market_intel/contracts/report_render.py`（新建：两套纯契约校验器与冻结常量）
2. `src/market_intel/report/templates/__init__.py`（新建）
3. `src/market_intel/report/templates/html_template.py`（新建：纯内存确定性 HTML 模板渲染器，严格 HTML 转义、零 I/O、零 `os.environ`）
4. `src/market_intel/report/templates/markdown_template.py`（新建：纯内存确定性 Markdown 模板渲染器，严格 Markdown/HTML 注入消毒、零 I/O、零 `os.environ`）
5. `src/market_intel/report/render.py`（新建：`publish_dual_report` 引用门禁强阻断 + 降级状态派生 + 原子暂存归档 + 补版链路校验，`verify_published_dual_report` 只读全量与重渲染复核）
6. `src/market_intel/cli.py`（仅新增 `publish-dual-report` 与 `verify-dual-report` 两个纯 Python 参数解析子命令，零 `getopt`/零 `argparse`/零 `os.environ` 读取，不得改动任何既有命令行为）
7. `tests/report/test_render.py`（新建：完整单元、双模板字段披露与注入消毒、降级与正式发布、引用门禁强阻断零写入、发布失败不覆盖旧版与清理暂存目录、补版独立版本与旧版不变、确定性重渲染防篡改、WAL/NTFS 连接点/UNC、零 `os.environ` 与 CLI 退出码 `0`/`2`/`1` 测试）
8. `docs/development-status-plan-20261130-batch53.md`（新建：实现交接摘要，标明待 `QA-B53` 独立验收）
9. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B53-RPT02-DUAL-RENDER-ARCHIVE` 更新为 `review` 并补充自测证据，**请勿将 `B53-RPT02-DUAL-RENDER-ARCHIVE` 或 `QA-B53` 提前标为 `done`，也请勿提前改动主任务 `RPT-02` / `RPT-01` / `NLP-02` 状态**）
10. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`
- `src/market_intel/report/selection.py`、`src/market_intel/report/validation.py`、`src/market_intel/report/session_brief.py`、`src/market_intel/report/verify.py`、`src/market_intel/report/conflicts.py`、`src/market_intel/report/weekly_review.py`
- `src/market_intel/contracts/__init__.py`、`src/market_intel/contracts/report_selection.py`、`src/market_intel/contracts/session_brief.py`、`src/market_intel/contracts/extraction_runner.py`、`src/market_intel/contracts/extraction_evaluation.py`
- `docs/contracts/rpt02-dual-render-archive-v0.1.md`（冻结契约）
- `tests/test_batch53_rpt02_qa.py`、`docs/verification/batch-53-review.md`（保留给独立 QA `QA-B53` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/report_render.py`**：
   - 导出冻结常量：`DUAL_REPORT_SCHEMA_VERSION = "dual-report-manifest/0.1"`、`DUAL_REPORT_RULES_VERSION = "rpt02-dual-archive/0.1"`、`DUAL_REPORT_RENDERER_VERSION = "rpt02-renderer/0.1"`、`DUAL_REPORT_TEMPLATE_VERSION = "rpt02-dual-templates/0.1"`、`DUAL_REPORT_ARTIFACT_REFS = ["brief.html", "brief.md", "citation-gate.json", "draft.json"]`、`DEGRADATION_CODES`（精确 10 项）、`NON_DEGRADATION_AUDIT_CODES`（精确 4 项）、`ALL_MANIFEST_REASON_CODES`（精确 14 项）。
   - 实现两套纯内存、零 I/O、不修改入参、错误消息绝不回显不可信值/路径的校验器（拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`dict`/`list`/`str` 子类、非 ASCII 日期/时间戳/ID/时区、首尾空白时区如 `"UTC "`、孤立代理码点）：
     - `validate_dual_report_manifest(manifest, *, expected_report_id=None)`（27 字段 + 契约第 2.1 节全部 10 条双向跨字段不变量）。
     - `validate_dual_report_verification(payload)`（15 字段 + `market_data_as_of <= information_cutoff`、`supersedes_report_id != report_id`、4 键 `artifact_sha256`）。
2. **`src/market_intel/report/templates/html_template.py` 与 `markdown_template.py`**：
   - 提供 `render_dual_report_html(manifest, draft)` 与 `render_dual_report_markdown(manifest, draft)`：
     - 纯内存、确定性、零 I/O、零 `os.environ`；首步校验 `draft`（`validate_report_selection_draft`）与关键元信息合法性；
     - 完整呈现 `report_id`、`run_id`、`report_type`、`market_session_date`、`display_timezone`、`information_cutoff`（含本地时区换算）、`market_data_as_of`（空时明确显示 `不可用（null）`）、`status`、`reason_codes`、`source_mode`、`citation_check`、`content_support_check` 及可选 `supersedes_report_id`；
     - 严格分节展示「事实 / 解释 / 观察与风险事项」，空白类别不强填；多行 `quote` 妥善展示且安全转义；
     - `html_template` 全部动态字段严格 `html.escape(..., quote=True)`，绝不注入未转义脚本或标签；`markdown_template` 全部动态字段严格中和 Markdown/HTML 标记、换行与 `\u2028`/`\u2029`；均绝不泄露宿主机路径。
3. **`src/market_intel/report/render.py`**：
   - 实现 `publish_dual_report(archive_root, *, report_id, run_id, report_type, market_session_date, cutoff, display_timezone="Asia/Shanghai", market_data_as_of=None, supersedes_report_id=None, include_synthetic=False, retrospective=False, generated_at=None, workspace=None, replay_dir=None, result_path=None, support_review_path=None, draft_or_path=None)`：
     - 严格校验全部参数（`report_id`/`run_id` 纯 ASCII、合法公历 `market_session_date`、无首尾空白合法 `ZoneInfo` `display_timezone`、`market_data_as_of <= cutoff`、互斥来源 `workspace` vs `replay_dir`+`result_path`、严禁 `archive_root` 与任何输入路径重叠或互含、全路径拒绝 UNC/符号链接/Windows 实与悬空 NTFS 连接点）；
     - 校验 `archive_root / report_id` 不可已存在或为链接（`_linked`）-> 否则先拒绝 `ValueError("dual_report_already_exists")`，零写入；
     - 若 `supersedes_report_id` 非空：拒绝自引用，并先调用 `verify_published_dual_report(archive_root, supersedes_report_id)` 确认被替代旧版存在且完整有效；
     - 获取草稿：若未传 `draft_or_path`，调用 `select_report_inputs_from_store` / `select_report_inputs_from_extraction`；若传入 `draft_or_path`（文件 <= 8 MiB 严格 JSON，或内存 `dict`），核对 `draft["information_cutoff"] == cutoff`（若不一致且为文件/内存草稿，直接按参数/截点不匹配失败 `ValueError`），并**将解析后的 `dict` 传入 `validate_report_draft_for_publication(draft_dict, ...)`**，确保 `gate["draft_sha256"]` 严格等于归档的规范 `draft.json` 的 SHA-256（避免 pretty-printed 输入文件导致的哈希不一致！）；
     - **引用门禁强阻断**：若 `gate["publication_allowed"] is False`，立即返回 `{"schema_version": "dual-report-publish-blocked/0.1", "status": "blocked_by_citation_gate", "published": False, "report_id": report_id, "gate": gate}`，**严禁创建 `archive_root` 或任何子目录/暂存目录/`manifest.json`**；
     - 派生精确 `reason_codes` 与 `status`（`"published"` vs `"degraded"`），先渲染 `brief.html` 与 `brief.md`，构造并自检 `dual-report-manifest/0.1`，在 `archive_root` 下创建独占 `.staging-<report_id>-<hex>` 目录写入全部 5 份文件（`xb` + `flush` + `os.fsync`），验证落盘字节哈希后通过 `os.rename(staging_dir, target_dir)` 原子发布；异常时彻底清理暂存目录，绝不覆盖旧版或残留半成品。
   - 实现 `verify_published_dual_report(archive_root, report_id, *, workspace=None, replay_dir=None, result_path=None, support_review_path=None)`：
     - 严格只读、零 `os.environ`、零网络、零模型；完整执行契约第 2.3 节全部 7 项核验（含精确 5 文件清单、4 份产物 SHA-256、跨文件字段对齐、纯内存确定性重渲染 `brief.html`/`brief.md` 逐字节比对、补版前置旧版校验、可选底层源重验），返回通过 `validate_dual_report_verification` 自检的回执。
4. **`src/market_intel/cli.py`**：
   - 在 `main()` 前置分派新增 `publish-dual-report` 与 `verify-dual-report`，采用纯 Python 参数解析循环（零 `getopt`、零 `argparse`、零 `os.environ` 访问），严格落实契约第 3 节全部参数、开关（`--include-synthetic`、`--retrospective`）、退出码（`0`/`2`/`1`）与安全错误 JSON。
5. **`tests/report/test_render.py`**：
   - 覆盖 `store` 降级版（`model_unavailable` + `market_data_unavailable`）、`extraction_overlay` 降级版（缺行情/未复核/部分复核/metadata_only/回溯/空事实）与满足全部条件时的正式 `published` 版；
   - 覆盖 HTML 与 Markdown 同时包含 `information_cutoff`、`market_data_as_of`（含 `null` 明确标注）、`run_id`、`status`、`reason_codes`、三段分离与空白类别不强填，以及 HTML/Markdown 注入消毒与零路径泄漏；
   - 覆盖引用门禁阻断（传入篡改草稿/无效引文/无依托解释 -> CLI exit `2`，归档目录零创建零 `manifest.json`）；
   - 覆盖同 `report_id` 拒覆盖、模拟中途写入/rename 异常不覆盖旧版且无残留 `.staging-*`、补版 `supersedes_report_id` 独立归档且旧版字节与 `mtime_ns` 100% 不变（及指向不存在/损坏旧版被拒）；
   - 覆盖 `verify-dual-report` 检出任一文件 1 字节篡改、同时篡改 `brief.html`+`manifest.json`（被确定性重渲染捕获！）、多余文件、可选底层源重验；
   - 覆盖契约校验器双向跨字段绕过拒绝、WAL/NTFS 连接点/UNC/路径重叠拒绝、严格只读与全路径 0 次 `os.environ` 访问。

---

## 5. 自测验收命令与交接要求

> 重要：全过程严格离线，零真实网络请求，剥离 `DEEPSEEK_API_KEY`。

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest tests.report.test_render tests.report.test_selection tests.report.test_validation test_batch52_rpt01_qa test_session_brief test_batch40_session_brief_qa -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后：
   - 将 `collaboration/task-board.json` 中 `B53-RPT02-DUAL-RENDER-ARCHIVE` 更新为 `review` 并记录真实测试结果（勿提前标 `done`，勿推送 Batch53，勿改 `RPT-02` / `RPT-01` / `NLP-02` 状态）；
   - 写入 `docs/development-status-plan-20261130-batch53.md` 并运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
   - 回传真实文件清单与测试证据，供 Antigravity 主控启动 `QA-B53` 独立对抗验收。
