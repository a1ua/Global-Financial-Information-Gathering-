# 离线运行与故障恢复操作手册（草案 v0.1）

> **状态声明**：本手册对应当前已完成独立验收的离线确定性流水线（Batch01–Batch48）。当前尚未接入真实 DeepSeek API 生产凭证、授权行情数据源及系统级 Windows 任务计划自动安装；所有盘前/盘后简报均为显式标注的离线降级版（`status="degraded"`）。

## 1. 环境准备

- 推荐通过 `./scripts/dev.ps1 test` 验证本地离线环境；当系统 `PATH` 未注册 Python 3.11+ 时，设置环境变量 `MARKET_INTEL_PYTHON` 指向已验证的 Python 3.12 解释器路径。
- 严禁将 API 密钥、凭证文件或 `data/`、`out/` 运行数据提交至 Git 仓库。

## 2. 日常离线盘前/盘后受锁运行流程

1. **受锁生成并只读复验双模板简报**（自动处理单实例锁、过期锁归档、双产物验证与台账写入）：
   ```powershell
   python -X utf8 -m market_intel ops-run-session-brief `
     --workspace data/live `
     --report-type pre_market `
     --session-date 2026-11-27 `
     --cutoff 2026-11-27T00:30:00Z
   ```
   - 退出码 `0`：发布成功并通过 `?mode=ro` 复验（`degraded`），锁已释放；
   - 退出码 `2`：存在活跃锁（`skipped_locked`），未覆盖任何报告与锁，台账已记录；
   - 退出码 `1`：锁损坏（`blocked_corrupt_lock`）或运行失败（`failed_runtime`，本人锁已释放，需人工排查）。
2. **只读核查简报冲突证据与修订谱系**（零写盘、`?mode=ro`）：
   ```powershell
   python -X utf8 -m market_intel inspect-session-brief-conflicts `
     --workspace data/live `
     --report-id <report_id> `
     --format markdown
   ```
3. **每日或发布前统一只读工作区体检**（零写盘）：
   ```powershell
   python -X utf8 -m market_intel ops-workspace-audit `
     --workspace data/live `
     --session-dates 2026-11-27 `
     --format markdown
   ```
   - 退出码 `0`：离线健康（无告警、无严重故障）；
   - 退出码 `2`：存在告警（如过期锁、残留 `.staging-*`、漏跑槽、简报冲突或历史失败运行）；
   - 退出码 `3`：存在严重完整性问题（如数据库/证据/报告/锁/台账损坏），须立即停用并按第 4 节排查恢复。

## 3. 漏跑检测、补跑与补版修订

1. **只读检查漏跑槽**（绝不自动外发或执行）：
   ```powershell
   python -X utf8 -m market_intel ops-plan-recovery `
     --workspace data/live `
     --calendar-file <scheduled-session-snapshot.json>
   ```
2. **执行受锁补跑**：按规划器给出的日期与截点执行 `ops-run-session-brief ... --retrospective-catchup`。
3. **生成补版修订（不覆盖旧版）**：使用 `--supersedes <old_report_id>` 生成独立新目录，并通过 `verify-session-brief` 校验证据闭包与补版链防环。
4. **导出可审阅 Windows 任务计划模板（dry-run，不自动安装）**：
   ```powershell
   python -X utf8 -m market_intel ops-render-task-template `
     --job pre_market `
     --task-name market_intel_pre_market `
     --trigger-time 08:30 `
     --workspace-rel data/live
   ```

## 4. 常见故障处置清单

| 故障现象 / Finding | 处置原则 | 核验命令 |
| :--- | :--- | :--- |
| `ops_lock_corrupt` | 人工检查 `ops/run.lock` 内容并确认无活跃进程后手工移走归档，严禁盲目覆盖 | `ops-status` |
| `ops_lock_expired` | 确认旧进程已退出；下次 `ops-run-session-brief` 会自动归档至 `ops/stale-locks/` | `ops-status` |
| `database_unsupported_journal_mode` | 确认无进程写入后，以正常连接关闭并切换回 rollback journal，勿强制删除 `-wal`/`-journal` | `ops-workspace-audit` |
| `raw_evidence_hash_mismatch` / `report_verification_failed` | 立即隔离当前工作区，从最近经 `verify-backup` 通过的备份恢复至**全新目录** | `verify-backup` → `restore` → `ops-workspace-audit` |
| `orphaned_report_staging_dir` | 确认无并发渲染进程后手工清理 `reports/.staging-*` 临时目录 | `ops-workspace-audit` |

## 5. 备份、独立恢复与确定性重放

```powershell
# 1. 创建一致备份（含 SQLite 快照、原始证据、全部 legacy 与 session-brief 双模板报告）
python -X utf8 -m market_intel backup --workspace data/live --destination out/backups/b_20261127

# 2. 只读核验备份完整性
python -X utf8 -m market_intel verify-backup --backup out/backups/b_20261127

# 3. 恢复至全新隔离目录（绝不覆盖原工作区）
python -X utf8 -m market_intel restore --backup out/backups/b_20261127 --destination out/restored_20261127

# 4. 在独立目录执行字节级确定性重放
python -X utf8 -m market_intel replay-session-brief --workspace out/restored_20261127 --report-id <report_id> --destination out/replay_check
```

## 6. 尚未解锁的生产前置条件（诚实边界）

- `NLP-01` / `NLP-02`：本地配置 `DEEPSEEK_API_KEY` 完成单次 `--live` smoke、真实用量/账单核对及人工标注验证；
- `MKT-01` / `MKT-02`：授权真实行情样本与真实交易会话日历核验；
- `OPS-01` / `QA-02`：正式启用 Windows 计划任务与连续至少 7 个交易日完整运行观察记录。
