# Batch58 开发交接（2026-12-05）

`B58-NLP03-CLUSTER-CONFLICT` 已完成开发及离线回归，进入 `review`。`QA-B58` 和主任务 `NLP-03` 均为 `planned`。Batch58 保留在本地，等待 Antigravity 独立对抗验收。

## Step 0 与输入版本

Batch57 以 Batch56 为父提交，在干净隔离副本按发布任务单的 19 个文件生成提交。发布快照中的任务板和活跃上下文截至 Batch57。回查 GitHub `main` 完整 SHA 为 `816e2b432ec5bbdb51bcaa8dfa45bf20dbbaf28e`，Batch58 在同一快照上实现并运行回归。[Batch57 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/816e2b432ec5bbdb51bcaa8dfa45bf20dbbaf28e)

| 输入 | SHA-256 |
| --- | --- |
| `docs/contracts/synthetic-event-cluster-v0.1.md` | `4ab2e9d00e116d93bba0b667595730b2e2ca4cdcbe09ddfb16527b99d6b7e6ee` |
| `docs/contracts/nlp03-cluster-conflict-v0.1.md` | `94d830037485e324ae0622c60af4499dedeb4c686a4e08cc47dad0129d285ecc` |

派发任务单为 `collaboration/codex/B58-NLP03-CLUSTER-CONFLICT-task.md`。对比开发前后 340 个受保护文件的 SHA-256，两份契约和既有测试字节一致。Batch42–45 的整个旧聚类模块字节作为新模块的原始前缀保留。既有 CLI 源码去除新增处理程序与分派后和发布快照逐字节一致。

## 修改文件

| 路径 | 交付 |
| --- | --- |
| `src/market_intel/pipeline/process/cluster.py` | 四套冻结契约的校验器、双入口聚类、歧义裁决、冲突保留、精确评测与独立追加式 SQLite 账本 |
| `src/market_intel/cli.py` | 四条前置分派命令、严格本地 JSON 读取、固定错误回执 |
| `tests/clustering/test_nlp03_cluster.py` | 12 项离线开发回归 |
| `docs/development-status-plan-20261205-batch58.md` | 本交接和回归证据 |
| `collaboration/task-board.json` | 仅调整 Batch58 开发包状态，登记开发证据及快照摘要 |
| `docs/ACTIVE_CONTEXT.md` | 从任务板重新生成 |

同为真实或同为合成的事件版本通过版本链和精确去重边建立连通组，再从剩余同范围成员对提取标题和实体歧义。裁决为 `different_event` 的成员对一旦被传递合并，构建以 `cluster_adjudication_contradiction` 失败。新增版本与进展证据完整保留，矛盾证据显式标记为 `preserved_unresolved`。跨簇未决边在两端簇各记录一次。

标准 bundle 和冻结抽取入口均按截点过滤。首次集成复验发现冻结回放还带有回执字段，错误地将它作为证据记录读取。最终实现只从 `raw`、`event`、`evidence` 取可用时间，并在抽取入口叠加 `executed_at`。两入口的成员摘要绑定同样三个标准 bundle 对象，回放摘要绑定冻结回执，抽取结果摘要绑定提案。首轮失败日志为 `out/batch58-targeted-attempt1.log`。

评测沿用上游标注的两个事件版本 ID 和布尔 `same_event`，仅按显式标注计算精确规则和最终分组的误合并、漏合并与 `Fraction` bps。分母为零时返回 `null`。快照账本读取返回校验后的 `cluster-snapshot-record/0.1`，未知版本返回 `None`，未知根或非根版本的链查询返回空列表。

标准 bundle 校验复用上游 `validate_bundle`，其中命名时区继续使用系统时区数据。

## 离线回归

使用 Python 3.12.14，测试进程已移除 `DEEPSEEK_API_KEY`。定向与全量测试均在 Batch57 发布快照的隔离副本上运行，仅覆盖上述 3 个代码与测试文件并逐字节复核。临时路径位于工作区 `out/`，Windows 控制台采用 UTF-8。测试使用合成与模拟数据，真实外网及模型请求均为 0。隔离副本中没有 `data/live/`。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"
& $py -X utf8 -m unittest tests.clustering.test_nlp03_cluster tests.clustering.test_batch42_synthetic_cluster tests.clustering.test_batch43_cluster_evaluation tests.clustering.test_batch44_title_review_coverage tests.clustering.test_batch45_title_adjudication test_batch50_extraction_runner_qa test_batch54_rev01_qa -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败 | 错误 | 耗时（秒） | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 61 | 61 | 0 | 0 | 0 | 33.489 | 0 |
| 全量离线回归 | 1074 | 1070 | 4 | 0 | 0 | 369.525 | 0 |

新增 12 项回归在定向与全量两轮全部通过。4 项跳过来自既有 Windows 符号链接创建权限限制。Batch58 新增的实与悬空 NTFS 连接点用例均执行通过。[定向日志](../out/batch58-targeted.log) · [全量日志](../out/batch58-full.log)
