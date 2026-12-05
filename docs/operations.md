# Windows 单机调度与恢复手册

本手册适用于 `OPS-01` 离线运维。工作区保存 SQLite 与运行台账，归档目录保存已校验的 HTML 和 Markdown 报告。两者必须是互不包含的本地路径。运行时拒绝 UNC、符号链接和 NTFS 连接点，包括悬空连接点。

## 首次核查

在仓库根目录打开 PowerShell，使用已验证的 Python 3.12.14。离线演练采用单独的合成工作区。

```powershell
$py = 'C:\Path\To\Python312\python.exe'
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = Join-Path $PWD 'src'
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
./scripts/dev.ps1 demo
& $py -X utf8 -m market_intel ops-status-report --workspace out/demo --format markdown
& $py -X utf8 -m market_intel ops-windows-templates --action verify --dir scripts/windows
./scripts/windows/install-tasks.ps1
```

将示例解释器路径替换为已验证的本机路径。`ops-status-report` 和模板核验只读。安装脚本默认执行 `-DryRun`，打印两条注册命令供人工审阅。

## 盘前与盘后模板

| 任务 | 默认时间 | 运行约束 |
| --- | --- | --- |
| `pre_market` | 工作日 08:30 | 回看盘前槽位，发布时使用对应会话日期与 UTC 截点 |
| `post_market` | 工作日 16:30 | 回看盘后槽位，发布时使用对应会话日期与 UTC 截点 |

XML 沿用上游 Windows 工作日模板，并标注 `Asia/Shanghai`。任务计划程序按主机本地时间解释触发器，实际交易日及补跑槽位以已核实的交易日历为准。模板的任务与触发器默认禁用，使用 `IgnoreNew` 和 `StartWhenAvailable=true`。XML 保留上游的只读 `ops-status` 动作和 `%MARKET_INTEL_PYTHON%`，其中工作区是相对路径，部署时须核实任务运行身份与工作路径。

`run-job.ps1` 是显式执行双模板作业的入口，接收 `-Job`、`-SessionDate`、`-Cutoff`、`-RunId`、`-ReportId`，并可传 `-ScheduledFor`、`-IncludeSynthetic`、`-RetrospectiveCatchup`。脚本使用生成时绑定的工作区与归档路径，移除当前进程的 `DEEPSEEK_API_KEY` 并保留命令退出码。仓库默认模板绑定 `data/live` 和 `out/dual-reports`。在合成演练中直接指定 `out/demo` 与独立归档目录，或导出绑定合成路径的新模板包。

`install-tasks.ps1 -Apply` 是显式人工注册入口。它先核验模板文件，再注册禁用的任务。导出、核验、默认预览和本批测试均不调用任务注册。未验证实际 Windows 注册、启用或重复触发前，应将模板视为部署前供审阅的配置。

## 显式发布与补跑

先用已核实的会话日期或只读日历文件查看漏跑。会话日期列表与日历文件互斥，日历文件应位于工作区之外。

```powershell
& $py -X utf8 -m market_intel ops-status-report --workspace out/demo --session-dates 2026-11-23,2026-11-24 --now 2026-11-24T09:00:00Z --format markdown
& $py -X utf8 -m market_intel ops-run-dual-brief --workspace out/demo --archive-dir out/dual-reports-demo --job pre_market --session-date 2026-11-24 --cutoff 2026-11-24T00:30:00Z --scheduled-for 2026-11-24T00:30:00Z --run-id demo_backfill_20261124_01 --report-id demo_pre_20261124_01 --include-synthetic --retrospective-catchup
```

按实际会话日期与可用证据选择截点。漏跑报告里的建议命令是审阅提示，规划器不会执行补跑。每次尝试使用新 `run_id`，每份新归档使用新 `report_id`。已有报告需要补充时使用新报告 ID 并显式传 `--supersedes` 追溯原报告。补跑发布固定记为 `degraded` 并披露 `retrospective_catchup`，断网、锁冲突或失败会继续记录实际结果。

## 从状态定位故障

| 作业结果 | 退出码 | 核查与恢复 |
| --- | --- | --- |
| `succeeded`、`degraded` | 0 | 核对归档与台账，阅读降级原因 |
| `skipped_locked` | 2 | 当前锁仍在使用，或过期锁恢复被禁用。等待持有者释放后，以新运行 ID 核对是否仍需执行 |
| `blocked_by_citation_gate` | 2 | 台账记为 `failed_runtime`，检查引用证据及截点后再用新运行 ID 处理 |
| `blocked_corrupt_lock` | 1 | 保持锁文件原样并取证，核对运行进程与文件出处后由维护人员处理 |
| `failed_network`、`failed_runtime` | 1 | 台账保留故障分类。检查数据准备、归档验证与锁状态后以新 ID 重试 |
| 参数或预检错误 | 1 | 修正路径、时间、目标目录或台账冲突后重新执行 |

单实例锁位于 `ops/run.lock`，运行台账位于 `ops/runs.jsonl`。过期锁恢复会先在 `ops/stale-locks/` 归档旧锁，再尝试获取新锁。只有匹配的持有者可以释放锁。进程崩溃时先核对状态、TTL 和进程存活情况。发现损坏台账时先保留原文件及备份，再安排修复。

状态报告会列出锁、最近运行、断网或运行失败计数、重复触发和漏跑槽位。电脑关机或休眠后，用真实交易日历和当前 UTC 截点查看漏跑，再人工决定各槽位是否补跑。调度模板的 `StartWhenAvailable` 不能替代该核对。

## 运行观察边界

开发回归和模板核验使用离线合成工件，隔离 `data/live`，不会连接数据供应商或模型服务。真实 Windows 任务部署以及盘前、盘后连续运行与故障恢复观察，留待 `QA-02` 七交易日运行验收。
