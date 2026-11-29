# Codex 实现任务单：Batch47（`B47-SESSION-CONFLICT-VIEW`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B47`，待 Codex 实现完成并交付 `review` 后由主控启动独立对抗审查，遵循“实现者不作为唯一验收者”规则）
- **基线前提**：
  - 如 Batch46（`B46-OPS-GUARDED-BRIEF` + `QA-B46`）尚未推送至 GitHub `main`，请先按 `collaboration/codex/QA-PUBLISH-B46-task.md` 复核并推送 Batch46，再在同一 `main` 基线上实现 Batch47。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/session-brief-conflicts-v0.1.md`（**本批冻结权威契约，所有字段、枚举、排序、错误行为严格以此为准**）
- `src/market_intel/contracts/session_brief.py`
- `src/market_intel/contracts/candidate_snapshot.py`（复用 `payload_sha256`）
- `src/market_intel/report/session_brief.py`（复用 `verify_session_brief`、路径安全与快照读取口径）
- `src/market_intel/pipeline/process/cluster.py`（参考同标题/精确重复确定性分组口径）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件：

1. `src/market_intel/contracts/session_brief_conflicts.py`（新建）
2. `src/market_intel/report/conflicts.py`（新建）
3. `src/market_intel/cli.py`（仅新增 `inspect-session-brief-conflicts` 子命令，不得改动既有命令行为）
4. `tests/test_session_brief_conflicts.py`（新建，开发者单元与 CLI 测试）
5. `docs/development-status-plan-20261127-batch47.md`（新建，实现交接摘要，标明待 `QA-B47` 独立验收）
6. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B47-SESSION-CONFLICT-VIEW` 状态更新为 `review` 并补充自测证据，**请勿将 `B47-SESSION-CONFLICT-VIEW` 或 `QA-B47` 提前标为 `done`**）
7. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/contracts/session_brief.py`、`src/market_intel/report/session_brief.py`（必须 100% 保持 `session-brief/0.1` 向后兼容）
- `src/market_intel/ops/**`、`src/market_intel/pipeline/process/cluster.py`
- `docs/contracts/session-brief-conflicts-v0.1.md`（如发现契约缺口或歧义，先向主控提出契约变更建议，不私自改契约）
- `tests/test_batch47_session_brief_conflicts_qa.py`、`docs/verification/batch-47-review.md`（保留给独立 QA `QA-B47` 独占写入）

---

## 4. 关键实现要求与边界检查点

1. **`src/market_intel/contracts/session_brief_conflicts.py`**：
   - 实现 `validate_session_brief_conflicts_report(payload)`：
     - 纯函数、零 I/O、不修改入参；
     - 严格校验 `docs/contracts/session-brief-conflicts-v0.1.md` §2 全部顶层字段、子结构精确键集合、类型（拒绝 `bool` 冒充 `int`）、严格 ASCII 日期、UTC `Z` 时间戳、`available_at <= information_cutoff`、排序顺序、唯一性、全部算术不变量以及 `reason_codes` 精确派生集合；
     - 错误消息不得回显不可信文本值。
2. **`src/market_intel/report/conflicts.py`**：
   - 实现 `inspect_session_brief_conflicts(db, workspace, report_id, *, reports_root=None)`：
     - 首步执行 `verify_session_brief(db, workspace, report_id, reports_root=reports_root)`；
     - 拒绝 `db.in_transaction`；
     - 单次只读事务（`BEGIN ... finally: db.rollback()`）加载已发布版本及同 `event_id` 的历史可见版本（严格满足 `version <= published_version`、`raw/event/evidence.available_at <= cutoff`、非合成记录要求 `availability_receipts.committed_at <= cutoff`、通过 `validate_bundle` 且原文件 SHA-256 校验通过且非符号链接）；
     - 任何 `available_at` 或 `committed_at` 晚于 `cutoff` 1 微秒的记录均严格排除；
     - 保留早期可见版本的 `contradicts` 证据（`scope="prior_visible_revision"` + `superseded_contradiction_preserved`）；
     - 跨事件 `cross_event_same_title_groups` 与 `cross_event_exact_duplicate_groups` 仅基于已发布 `selected` 版本计算；
     - JSON 报告中严禁包含任何 `title`、`fact_summary`、`quote`、`normalized_text` 或原始路径；
     - 返回前调用 `validate_session_brief_conflicts_report(report)` 自检。
   - 实现 `render_session_brief_conflicts_markdown(report)`：
     - 首步调用 `validate_session_brief_conflicts_report(report)`；
     - 纯内存确定性输出简洁清晰的中文 Markdown 审计视图（元数据、统计表、直接冲突列表、修订谱系链、跨事件重叠组、原因码），不写盘、无额外 DB 查询。
3. **`src/market_intel/cli.py`**：
   - 新增 `inspect-session-brief-conflicts`：
     - 参数：`--workspace`（默认 `data/live`）、`--report-id`（必填）、`--format`（`json` | `markdown`，默认 `json`）；
     - 强制通过只读 URI `?mode=ro` 打开 `market.db`（与 `validate-report`、`verify-session-brief` 一致）；
     - 失败时标准输出为空、标准错误输出固定结构 JSON、退出码 `1`。
4. **`tests/test_session_brief_conflicts.py`**：
   - 至少覆盖以下场景：
     - 正常无冲突、发布版本含 `contradicts`、早期可见版本含 `contradicts` 而发布版本已改为 `supports`（验证 `superseded_contradiction_preserved` 与 `revision_chains`）；
     - 截点后 1 微秒新增修订或 `contradicts` 版本绝不泄漏进历史简报审计（防前视）；
     - 非合成记录缺回执或回执晚于截点 1 微秒被排除；
     - 跨事件同标题不同内容（含冲突标记）与跨事件精确重复分组；
     - 空截点简报（`no_published_events`）；
     - `validate_session_brief_conflicts_report` 拒绝伪造统计、乱序、截点后时间戳、多余/缺失字段、`bool` 冒充 `int` 与错误 `reason_codes`；
     - JSON 零原始正文/标题/引文泄漏校验；
     - CLI `--format json` 与 `--format markdown` 端到端测试及严格只读性（DB/目录字节与 `mtime_ns` 不变）。

---

## 5. 自测验收命令与交接要求

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest test_session_brief_conflicts test_session_brief test_batch40_session_brief_qa -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认无回归后，将 `B47-SESSION-CONFLICT-VIEW` 状态更新为 `review`，写入 `docs/development-status-plan-20261127-batch47.md`，刷新 `docs/ACTIVE_CONTEXT.md`，暂不推送 Batch47（待 Antigravity 主控启动 `QA-B47` 独立对抗验收通过后再统一发布）。
