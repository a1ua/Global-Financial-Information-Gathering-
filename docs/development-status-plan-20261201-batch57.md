# Batch57 开发交接（2026-12-03）

`B57-OPS01-JOBS-STATUS-WINDOWS` 已完成开发与离线回归，进入 `review`。Antigravity 主控随后安排 `QA-B57` 独立对抗验收。

## Step 0 与输入版本

Batch56 从干净的 Batch55 隔离快照按 15 个白名单路径发布。发布快照中任务板和活跃上下文截至 Batch56 收尾。GitHub `main` 回查 SHA 为 `3cc4463fa7eff9c1a85d9e4a6dcdabeba3ed21e8`，Batch57 以该提交为基线并保留在本地。[Batch56 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/3cc4463fa7eff9c1a85d9e4a6dcdabeba3ed21e8)

- 上游 `ops-schedule-v0.1`，文件 SHA-256 为 `570192a2bc60b5b13c42cf5f56347fb47b2c144335d03c95be89d70ac6460820`。
- 冻结契约 `ops01-jobs-status-v0.1`，文件 SHA-256 为 `5b5509ed3fa143c8e96b468217f04604ac4ff5f4e7977f17bd646e8cb20077b5`。
- 派发任务单 `collaboration/codex/B57-OPS01-JOBS-STATUS-WINDOWS-task.md`。

两份契约哈希与开发前一致。保护范围中 322 个与发布基线共有的文件，在归一 Windows 换行后逐文件对比一致。Batch57 的独立 QA 文件由验收方保留。

## 修改文件

| 路径 | 交付 |
| --- | --- |
| `src/market_intel/ops/jobs.py` | 加锁前预检、锁保护双模板作业与台账、Windows 模板包导出和只读核验 |
| `src/market_intel/ops/status.py` | 只读状态与漏跑报告、转义脱敏 Markdown |
| `src/market_intel/cli.py` | `ops-run-dual-brief`、`ops-status-report` 和 `ops-windows-templates` 前置分派 |
| `scripts/windows/pre_market.xml` | 默认禁用的盘前模板 |
| `scripts/windows/post_market.xml` | 默认禁用的盘后模板 |
| `scripts/windows/run-job.ps1` | 显式执行离线双模板作业的包装脚本 |
| `scripts/windows/install-tasks.ps1` | 默认仅打印审阅命令的安装脚本 |
| `scripts/windows/manifest.json` | 模板参数、字节数与 SHA-256 |
| `docs/operations.md` | Windows 运维、检查和恢复手册 |
| `tests/ops/test_jobs.py` | 23 项定向开发回归 |
| `docs/development-status-plan-20261201-batch57.md` | 本交接及测试证据 |
| `collaboration/task-board.json` | 开发包进入 `review` 并登记证据 |
| `docs/ACTIVE_CONTEXT.md` | 由任务板重新生成 |

加锁前校验参数、路径与台账，重复运行 ID 和既有归档目标直接拦截。已损坏的锁原样保留。占用锁、断网模拟与发布故障写入对应台账结果，获取的锁在 `finally` 释放。成功补跑发布写为 `degraded` 并记录 `retrospective_catchup`，运行失败和引用门禁继续按实际结果记账。覆盖层路径在加锁前核验，覆盖层内容由发布器在执行时校验，损坏内容会记为运行失败。

## Windows 模板核验

`scripts/windows/` 的 5 个文件由 `export_windows_task_templates` 生成，经 `verify_windows_task_templates` 和 CLI 重新核验，模板包摘要为 `ccd21c74fc61b32a9bd72eb8a40ddbee91033fc9a1489b3bdc0493e8b97cea7a`。核对了两份 XML 的禁用状态、`IgnoreNew`、`StartWhenAvailable=true`、`%MARKET_INTEL_PYTHON%`。默认安装脚本仅打印两条审阅命令，本轮未注册或启用任务。XML 保留上游只读状态动作，双模板发布通过 `run-job.ps1` 显式执行。模板核验回执见 `out/batch57-windows-template-verification.log`。

## 开发自测

使用已验证 Python 3.12.14，运行前移除 `DEEPSEEK_API_KEY`。测试在离线、合成和模拟场景执行，零真实外网或模型请求，未访问 `data/live`。上次全量日志因会话中断未留下结果，本次从头执行。全量隔离副本以发布的 Batch56 为底，覆盖 10 个 Batch57 源码、测试、模板及手册文件，并确认逐文件字节一致。为兼容沙箱祖先路径权限，临时工作区放在仓库 `out/`，测试控制台代码页设为 UTF-8。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"
& $py -X utf8 -m unittest tests.ops.test_jobs test_ops_scheduler test_ops_session_runner test_batch41_ops_scheduler_qa test_batch46_ops_session_runner_qa test_batch48_workspace_health_qa test_batch53_rpt02_qa -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 95 | 95 | 0 | 0 | 0 | 82.699 秒 | 0 |
| 全量离线回归 | 1053 | 1049 | 4 | 0 | 0 | 386.292 秒 | 0 |

Batch57 新增 23 项全部在定向回归执行并通过。现有全量发现器未收录没有 `__init__.py` 的 `tests/ops` 子目录。四项全量跳过来自既有 Windows 符号链接创建权限限制，Batch57 的实与悬空 NTFS 连接点用例已执行。日志位于 `out/batch57-final-targeted.log` 与 `out/batch57-final-full.log`。

## 待验收

`QA-B57` 和 `OPS-01` 均为 `planned`。正式独立 QA、实际 Windows 计划任务注册与七交易日运行观察待后续验收。

## Round-1 阻断缺陷修复（2026-12-04）

按 `collaboration/codex/B57-FIX-task.md` 修复 `B57-QA-01`。独立 Round-1 结论及原始用例见 `docs/verification/batch-57-review.md` 和 `tests/test_batch57_ops01_qa.py`。

复现使用 Windows PowerShell 5.1.26100.6899 和 Python 3.12.14。修复前独立 `test_08` 在 `install-tasks.ps1` 与 `run-job.ps1` 的两个 `-File` 子用例中因 `param(...)` 阶段 `$PSScriptRoot` 为空而失败，错误为 `ParameterArgumentValidationErrorEmptyStringNotAllowed`。

`src/market_intel/ops/jobs.py` 的两份脚本模板现在将 `RepositoryRoot` 默认设为 `''`，由脚本正文检查 `$PSBoundParameters`，省略参数时计算仓库根目录，显式空字符串或空白字符串会拒绝。由导出接口生成后，同步 `scripts/windows/run-job.ps1`、`scripts/windows/install-tasks.ps1` 和 `scripts/windows/manifest.json`。只读核验将全部 5 文件和重新渲染的字节逐一比对，模板包摘要为 `1171b7f1d28dafe6f95f559a5ca68bf0ee5dc14050f5b7b29f8363590718561a`。两份 XML 及其余纳入核对的 344 个受保护文件的前后 SHA-256 一致。

`tests/ops/test_jobs.py` 新增两项真实 PowerShell 5.1 `-File` 开发回归。安装脚本省略根路径时仅打印两条注册预览命令，作业脚本省略根路径时在离线合成工作区发布并只读核验归档。两份脚本均验证显式空值和仅含空格的值会被拒绝。

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 修复前独立 `test_08` | 1 | 0 | 0 | 2 个子用例失败 | 4.596 秒 | 1 |
| 修复后独立 `test_08` 与新增开发回归 | 3 | 3 | 0 | 0 | 12.309 秒 | 0 |
| 含 `test_batch57_ops01_qa` 的定向回归 | 106 | 106 | 0 | 0 | 89.698 秒 | 0 |
| 全量 `./scripts/dev.ps1 test` | 1062 | 1058 | 4 | 0 | 356.383 秒 | 0 |

日志位于 `out/batch57-fix-repro.log`、`out/batch57-fix-file-smoke.log`、`out/batch57-fix-targeted.log`、`out/batch57-fix-full.log` 和 `out/batch57-fix-template-verification.log`。全量回归基于 Batch56 的隔离副本，已比对修复代码、模板和独立 QA 文件的字节。全量跳过项来自既有 Windows 符号链接创建权限限制。测试前移除 `DEEPSEEK_API_KEY`，真实网络和模型请求均为 0，Windows 计划任务注册为 0，测试工件与 `data/live` 隔离。

`B57-OPS01-JOBS-STATUS-WINDOWS` 已恢复为 `review`，`QA-B57` 仍为 `in_progress`，`OPS-01` 仍为 `planned`。Batch57 保留在本地，等待 Antigravity 独立 Round-2 复验。
