# Codex 实现任务单：Batch48（`B48-WORKSPACE-HEALTH-AUDIT`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结、离线运维手册草案与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B48`，待 Codex 实现交付 `review` 后由主控启动独立对抗审查，严格遵循“实现者不作为唯一验收者”规则）
- **基线前提**：
  - 如 Batch47（`PUBLISH-B47-task.md`）尚未推送至 GitHub `main`，请先按 `collaboration/codex/PUBLISH-B47-task.md` 仅按白名单提交并推送 Batch47，再在同一 `main` 基线上开展 Batch48 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/ops-workspace-health-v0.1.md`（**本批冻结权威契约，所有字段、算术不变量、finding 枚举、退出码、脱敏与只读约束严格以此为准**）
- `docs/operations-runbook-offline-v0.1.md`（离线运行与恢复操作手册草案）
- `src/market_intel/report/verify.py`、`src/market_intel/report/session_brief.py`、`src/market_intel/report/conflicts.py`
- `src/market_intel/ops/scheduler.py`、`src/market_intel/ops/session_runner.py`、`src/market_intel/ops/backup.py`
- `src/market_intel/llm/binding.py`（复用只读 `check_workspace_ledger`，**注意必须丢弃其返回的原始路径字段 `ledger`，严禁泄漏到体检报告中**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件：

1. `src/market_intel/contracts/workspace_health.py`（新建）
2. `src/market_intel/ops/workspace_health.py`（新建）
3. `src/market_intel/cli.py`（仅新增 `ops-workspace-audit` 子命令，不得改动既有命令行为）
4. `tests/test_workspace_health.py`（新建，单元与 CLI 测试）
5. `tests/integration/__init__.py`（新建，确保 `unittest discover -s tests` 自动发现）
6. `tests/integration/test_offline_e2e_fault_matrix.py`（新建，面向 `QA-01` 的离线端到端纵贯故障与时间边界回归套件）
7. `docs/development-status-plan-20261129-batch48.md`（新建，实现交接摘要，标明待 `QA-B48` 独立验收）
8. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B48-WORKSPACE-HEALTH-AUDIT` 状态更新为 `review` 并补充自测证据，**请勿将 `B48-WORKSPACE-HEALTH-AUDIT` 或 `QA-B48` 提前标为 `done`**）
9. `docs/ACTIVE_CONTEXT.md`（运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/contracts/session_brief.py`、`src/market_intel/contracts/session_brief_conflicts.py`、`src/market_intel/contracts/ops_schedule.py`
- `src/market_intel/report/**`、`src/market_intel/ops/scheduler.py`、`src/market_intel/ops/session_runner.py`、`src/market_intel/ops/backup.py`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`
- `docs/contracts/ops-workspace-health-v0.1.md`、`docs/operations-runbook-offline-v0.1.md`（如发现契约缺口或歧义，先向主控提出建议，勿私自修改冻结契约）
- `tests/test_batch48_workspace_health_qa.py`、`docs/verification/batch-48-review.md`（保留给独立 QA `QA-B48` 独占写入）

---

## 4. 关键实现要求与验收检查点

1. **`src/market_intel/contracts/workspace_health.py`**：
   - 实现纯函数 `validate_workspace_health_report(payload)`：
     - 零 I/O、不修改入参；
     - 严格校验 `docs/contracts/ops-workspace-health-v0.1.md` §2 全部顶层与 6 大子对象精确键集合、类型（拒绝 `bool` 冒充 `int`）、`workspace_sha256`、`evaluated_at` UTC `Z`、`overall_status` 与 `counts` 的精确双向关系、`findings` 排序与去重及允许码表、`reason_codes` 精确派生规则；
     - 错误消息不得回显不可信文本值或路径。
2. **`src/market_intel/ops/workspace_health.py`**：
   - 实现 `audit_workspace_health(workspace, *, now_utc=None, scheduled_dates=None, display_timezone="Asia/Shanghai", pre_market_local="08:30", post_market_local="16:30")`：
     - **前置校验**：拒绝不存在的工作区、非目录工作区、UNC 路径、符号链接/NTFS 目录连接点工作区或祖先，以及非法 `now_utc`/`display_timezone`/`pre_market_local`/`post_market_local`/`scheduled_dates`（直接抛 `ValueError`/`ContractError`）；
     - **全程严格只读**：不得创建/修改任何文件或 SQLite `-wal`/`-shm`/`-journal` 辅助文件；连接 `market.db` 与 `llm-state.db` 前先做 100 字节 SQLite 头校验（拒绝空文件、WAL `\x02`、以及同目录存在 `-wal`/`-shm`/`-journal`）；
     - **组件级故障隔离审计**：
       - `database`：`PRAGMA integrity_check`、`PRAGMA foreign_key_check`、`PRAGMA user_version`（`1..5`）及 4 表计数；
       - `raw_evidence`：按 DB `raw_items` 检查去重 `content_ref` 文件是否存在、非符号链接且 SHA-256 精确匹配；
       - `reports`：扫描 `reports/`（排除 `.staging-*` 但准确计数 `orphaned_staging_dirs_count`）；对 `report-manifest/0.1` 调 `verify_report`，对 `session-brief-manifest/0.1` 同时调 `verify_session_brief` 与 `inspect_session_brief_conflicts` 并汇总冲突计数；合法报告失败记入 `failed_report_ids` + `report_verification_failed`，非法条目记入 `invalid_entries_count` + `report_directory_invalid`；
       - `ops`：只读检查锁状态、台账、`stale-locks/` 及残留 `.lock-staging-*`/`.stale-recovery.lock`/`.runs-journal.lock` 计数；
       - `recovery`：仅当传入 `scheduled_dates`（或 calendar snapshot dict）且台账可用时，只读调用 `plan_missed_runs`；
       - `llm_ledger`：仅当存在 `llm-state.db` 或 `llm-binding.json` 时做只读 WAL/链接预检 + `check_workspace_ledger`，严格脱敏不输出原始路径，绝不读环境变量；
     - 返回前调用 `validate_workspace_health_report(report)` 自检。
   - 实现 `render_workspace_health_markdown(report)`：
     - 首步调用 `validate_workspace_health_report(report)`；
     - 纯内存确定性输出简洁清晰的中文 Markdown 体检报告，零 I/O，零路径/原文泄漏。
3. **`src/market_intel/cli.py`**：
   - 新增 `ops-workspace-audit`：
     - 参数：`--workspace`（默认 `data/live`）、`--now`（可选）、互斥组 `--session-dates` / `--calendar-file`（可选）、`--display-timezone`（默认 `Asia/Shanghai`）、`--pre-market-local`（默认 `08:30`）、`--post-market-local`（默认 `16:30`）、`--format`（`json` | `markdown`，默认 `json`）；
     - 精确退出码：`healthy_offline_degraded` → `0`、`degraded_warnings` → `2`、`unhealthy` → `3`、前置/参数/路径错误 → `1`（标准输出为空，标准错误输出固定 JSON）。
4. **`tests/test_workspace_health.py` 与 `tests/integration/test_offline_e2e_fault_matrix.py`**：
   - `test_workspace_health.py`：覆盖健康工作区、各类告警（过期锁、残留 `.staging-*`、残留临时锁、漏跑、简报冲突、历史失败运行、未绑定账本）、各类严重故障（缺库、WAL 库、热日志、损坏原始证据、篡改 legacy/session-brief 报告、损坏锁、损坏台账、损坏账本绑定）、多组件同时损坏汇总不中断、零原文/路径泄漏、严格只读（字节与 `mtime_ns` 零变更）及 CLI 四类退出码（`0`/`2`/`3`/`1`）。
   - `tests/integration/test_offline_e2e_fault_matrix.py`：面向 `QA-01` 的离线端到端纵贯回归，完整跑通：
     1. 多日入库（含合法版本、早期 `contradicts` 修订版本、截点后 1 微秒版本）→ `ops-run-session-brief`（盘前+补版+盘后）→ `inspect-session-brief-conflicts` → `ops-workspace-audit`（核实冲突告警与防前视）；
     2. 并发锁冲突（`skipped_locked`）→ 过期锁自动归档恢复 → 漏跑规划与补跑闭环 → `ops-workspace-audit`；
     3. 备份恢复纵贯演练：`backup` → `verify-backup` → `restore`（新目录）→ `replay-session-brief`（字节哈希一致）→ 对恢复后的新工作区执行 `ops-workspace-audit` 通过；
     4. 故障注入后体检精准定位：`brief.md` 1 字节篡改、`raw/<sha>.txt` 1 字节篡改、WAL 模式切换、残留 `.staging-*` 与损坏 `run.lock` 全部被精准报告为对应 finding 且零副作用。

---

## 5. 自测验收命令与交接要求

完成后请运行并返回真实结果：
1. 定向测试：
   ```powershell
   & $py -X utf8 -m unittest test_workspace_health integration.test_offline_e2e_fault_matrix test_ops_session_runner test_session_brief_conflicts -v
   ```
2. 全量离线回归：
   ```powershell
   ./scripts/dev.ps1 test
   ```
3. 确认全绿无回归后，将 `B48-WORKSPACE-HEALTH-AUDIT` 状态更新为 `review`（勿提前标 `done`，勿推送 Batch48），落盘 `docs/development-status-plan-20261129-batch48.md` 并刷新 `docs/ACTIVE_CONTEXT.md`，回传真实测试结果供 Antigravity 主控启动 `QA-B48` 独立对抗验收。
