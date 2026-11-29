# Batch47 独立验收记录（QA-B47）

- **审查任务**：`QA-B47`（独立对抗审查 `B47-SESSION-CONFLICT-VIEW`：已发布双模板简报只读冲突与修订谱系审计视图）
- **审查日期**：2026-11-27
- **契约版本**：`session-brief-conflicts/0.1`（`docs/contracts/session-brief-conflicts-v0.1.md`）、`session-brief-manifest/0.1`
- **最终验收结论**：**PASS（零阻断缺陷；独立对抗 QA 21 项、定向回归 62 项及全量 773 项离线回归全部通过，严格只读与防前视不变量全部满足）**
- **独立 QA 测试文件**：`tests/test_batch47_session_brief_conflicts_qa.py`（21 项独立对抗测试；严格遵守写入边界，未修改 `src/market_intel/**`、`tests/test_session_brief_conflicts.py`、`docs/contracts/**`、`collaboration/task-board.json` 或 `docs/ACTIVE_CONTEXT.md`）

## 一、实测命令与真实结果

使用本机经验证的 Python 解释器：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

1. **定向回归（独立 QA 21 项 + 作者 11 项 + Batch40 `session_brief` 30 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:PYTHONPATH = "src;tests"
   $env:TEMP = "$PWD\out\test-temp"
   $env:TMP = "$PWD\out\test-temp"
   & $py -X utf8 -m unittest test_batch47_session_brief_conflicts_qa test_session_brief_conflicts test_session_brief test_batch40_session_brief_qa -v
   ```
   - **真实结果**：共运行 **62** 项，**61 项通过、1 项跳过**（既有 Batch40 `test_symlink_rejected_when_supported` 因 Windows `SeCreateSymbolicLinkPrivilege` 权限跳过；本批独立 QA 21/21 含 Windows NTFS 连接点测试全部实跑通过）、**0 失败、0 错误**，耗时 **16.893s**，退出码 **0**。

2. **全量离线回归**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   $env:MARKET_INTEL_PYTHON = $py
   powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：共运行 **773** 项，**769 项通过、4 项跳过**（均为既有 Windows `SeCreateSymbolicLinkPrivilege` 符号链接权限受限跳过）、**0 失败、0 错误**，耗时 **138.727s**，退出码 **0**。

## 二、四大独立对抗审查域核查摘要

| 审查域 | 状态 | 实测覆盖与核查结果 |
| --- | --- | --- |
| 1. 契约合规与纯校验器（`validate_session_brief_conflicts_report`） | **通过** | 精确验证 15 个顶层字段、`counts` 7 字段、`relation_breakdown` 3 字段及全部算术不变量（`published_contradictions + prior_revision_contradictions == direct_contradictions`、`published_contradictions == relation_breakdown["contradicts"]`、`sum(relation_breakdown.values()) == published_events`、`events_with_revision_chains <= published_events`、`published_events == 0` 时禁止非零 `direct_contradictions`）。覆盖全部 `reason_codes` 派生组合（空事件含/不含合成、无冲突、仅发布版冲突、历史冲突保留、无冲突修订链、同标题重叠、精确重复、全标志同时开启）。确认拒绝 `bool` 冒充 `int`（覆盖全部 7 项 `counts`、`relation_breakdown`、`version`、`visible_version_count`、`relation_summary`）、全角非 ASCII 日期（`2026-１１-06`、`２０２６-11-06`）、无效日历日期（`2026-02-29`、`2026-04-31`）、尾随换行日期、非 UTC/全角时间戳、`available_at > information_cutoff`、各类数组乱序或重复 ID、`published_event_version_id != versions[-1]`、`supersedes_event_version_id == event_version_id`、`read_only != True`、`visible_version_count < 2`、`has_contradiction_in_chain` / `has_contradiction` / `relation_summary` 不一致；不修改入参，异常消息不回显敏感/不可信值。 |
| 2. 防前视、历史不可变与损坏故障关闭 | **通过** | 已发布 `v2`（`supports`，替代截点前 `v1` `contradicts`）后，向数据库追加晚于截点 1 微秒的 `v3`/`v4`/`v5`（分别触发 `raw`/`event`/`evidence.available_at` 晚 1 微秒）、截点后新事件、以及所有时间戳均 `<= cutoff` 但 `version > published_version` 的回填高版本 `v6`，冲突报告完全不变；低于发布版本的 `v1`/`v2`/`v3` 只要 `raw`/`event`/`evidence.available_at` 任一晚于截点 1 微秒即被排除；非合成记录（`excerpt_metadata`）缺失 `availability_receipts` 或回执 `committed_at` 晚 1 微秒均被严格排除，精确等于截点的早期 `contradicts` 正确保留为 `scope="prior_visible_revision"` + `superseded_contradiction_preserved`；早期可见版本原始文件 1 字节篡改、删除、DB 内 bundle 破坏（引文失配）或重复同版本号均故障关闭（绝不静默跳过）；验证 `mixed_test_data` 报告正常审计且不误标 `synthetic_fixture`。 |
| 3. 跨事件确定性重叠分组、隐私与 Markdown 渲染 | **通过** | `cross_event_same_title_groups` 准确归组同 `(category, sorted(markets), title)` 且不同 `content_sha256` 的不同逻辑事件（含输入 `markets` 乱序 `["US","A"]` vs `["A","US"]` 归一化为 `["A","US"]`），不同 `category` 或不同 `markets` 不归组；纯精确重复对仅进入 `cross_event_exact_duplicate_groups` 不单独落入 `same_title`；三事件混合组（同标题中含两篇精确重复与一篇不同正文冲突）精确产出 `relation_summary` 与 `has_contradiction`；不同 `normalization_version` 不归入精确重复组；历史早期版本的旧标题不污染跨事件重叠组（仅限已发布版本集合）。向 `title`/`fact_summary`/`quote`/`normalized_text`/`entities`/`original_url` 与工作区路径注入金丝雀串，确认 JSON 与 Markdown 输出零泄漏。验证 `render_session_brief_conflicts_markdown` 首步调用契约校验、拒绝非法输入、零文件系统与 SQLite I/O（打桩 `builtins.open`/`Path.open`/`sqlite3.connect` 实测）且 100% 确定性（含打乱 `reason_codes` 顺序仍产出完全相同字节）。 |
| 4. 严格只读、WAL/热日志防护、篡改拦截与路径安全 | **通过** | `inspect_session_brief_conflicts` 拒绝 `db.in_transaction` 且不回滚调用方事务。实测 CLI `inspect-session-brief-conflicts`（`--format json` 与 `--format markdown`）在 `demo` + `session-brief`、普通 `session-brief`、`ops-run-session-brief` 以及含空格和 `#` 的工作区路径上均正常通过，工作区全部文件/目录字节与 `mtime_ns` 零变化，零 `-wal`/`-shm`/`-journal` 侧车文件生成；旧版 `demo_A_pre_v3`（非 `session-brief-manifest/0.1`）故障关闭。确认 `store.connect()` 默认使用回滚日志模式（文件头 `\x01\x01`），不会误拦正常项目工作区；真正切换为 WAL 模式（`\x02\x02`）的数据库在连接前即故障关闭且零创建侧车文件，切回 `DELETE` 后恢复正常；空/截断数据库、存在热回滚日志 `market.db-journal`、不存在的工作区均故障关闭（退出码 `1`、stdout 为空、stderr 输出固定结构 JSON、零新建/改写文件）。篡改当前报告或补版链被替代旧版（v1）中任意 `brief.html`/`brief.md`/`manifest.json` 均返回退出码 `1`、空 stdout 与固定 JSON stderr。UNC 路径（`\\server\share\ws`、`\\?\C:\Temp\ws`）、`report_id` 路径穿越以及真实 Windows NTFS 目录连接点（`mklink /J` 覆盖工作区本身、`reports/`、`raw/`、`market.db`）全部干净拦截。 |

## 三、代码审查备注（非阻断观察）

1. **写入边界核查**：`B47-SESSION-CONFLICT-VIEW` 仅新增 `src/market_intel/contracts/session_brief_conflicts.py`、`src/market_intel/report/conflicts.py`、`tests/test_session_brief_conflicts.py`、`docs/development-status-plan-20261127-batch47.md`，并在 `src/market_intel/cli.py` 新增 `inspect-session-brief-conflicts` 子命令；冻结契约 `docs/contracts/session-brief-conflicts-v0.1.md` 及既有 `session_brief.py` 等受保护模块保持未改。
2. **可选纵深加固建议（非阻断）**：`inspect_session_brief_conflicts` 在调用只读 `verify_session_brief` 后重新读取 `manifest.json` 并通过 `_check_verified_snapshot` 将发布快照与 `verified["artifact_sha256"]` 再次绑定；若未来进一步防御极端并发文件系统 TOCTOU（在两次读取间隙改写 `manifest.json`、跨不同 `category` 颠倒 `event_version_ids` 顺序并重算 `input_manifest_sha256`），可在 `conflicts.py` 中补充 `manifest["input_manifest"]["event_version_ids"] == sorted(...)` 检查。该场景需外部进程在单次只读审计中途并发替换已归档文件，不影响本批离线契约验收。

## 四、未验证项与边界说明

- 本次独立验收覆盖离线合成样本与受限元数据口径下的只读冲突与修订谱系审计。
- 真实模型冲突判定、跨事件语义裁决与人工正文支撑度复核仍待 `NLP-02` / `NLP-03` 真实数据前置解锁。
- `B47-SESSION-CONFLICT-VIEW` 已满足独立 QA 验收要求（**PASS**），可由主控更新任务板状态为 `done`、刷新 `docs/ACTIVE_CONTEXT.md` 并统一归档发布。
