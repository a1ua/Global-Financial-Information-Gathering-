# Batch56 开发交接（2026-12-01）

`B56-REV03-WEEKLY-SUMMARY` 已完成开发与离线自测，进入 `review`。依赖 `B56-DESIGN`。下一验收由 Antigravity 主控派发 `QA-B56`。

## Step 0 与输入版本

Batch55 已依据 `PUBLISH-B55-task.md` 的 13 个白名单路径发布。共享任务板和活跃上下文在隔离副本中裁至 Batch55，发布后的远端 `main` 回查 SHA 为 `abbf7d306883a1fcab000e932166dd1543e9d562`。Batch56 以此为基线并保留在本地。[Batch55 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/abbf7d306883a1fcab000e932166dd1543e9d562)

- 正式规范 `docs/review-protocol.md`、上游 `rev01-protocol-predictions-v0.1` 和 `rev02-maturity-ar-car-v0.1`，双账本 schema 1。
- 本批冻结契约 `rev03-weekly-summary-v0.1`，文件 SHA-256 为 `ec1b6e615986bd4822b85bff993b0af55fd10b10face29f14332226da1604383`。
- 派发任务单 `collaboration/codex/B56-REV03-WEEKLY-SUMMARY-task.md`。冻结契约及受保护路径共 320 个文件的前后 SHA-256 一致。

## 修改文件

| 路径 | 交付 |
| --- | --- |
| `src/market_intel/review/summary.py` | 三套契约、历史截点汇总、精确分桶统计、HTML 和 Markdown、原子非覆盖发布、只读重渲染与双账本复算 |
| `src/market_intel/cli.py` | `summarize-weekly-review`、`publish-weekly-review`、`verify-weekly-review` 纯 Python 前置分派 |
| `tests/review/test_summary.py` | 20 项开发回归与样例账本复现夹具 |
| `docs/review-samples/synthetic-weekly-review-demo/summary.json` | 按合成双账本生成的周报 |
| `docs/review-samples/synthetic-weekly-review-demo/report.md` | Markdown 周报 |
| `docs/review-samples/synthetic-weekly-review-demo/report.html` | HTML 周报 |
| `docs/review-samples/synthetic-weekly-review-demo/manifest.json` | 文件哈希、大小与归档元数据 |
| `docs/development-status-plan-20261201-batch56.md` | 本交接及测试证据 |
| `collaboration/task-board.json` | 将开发包置为 `review` 并登记证据 |
| `docs/ACTIVE_CONTEXT.md` | 由任务板重新生成 |

R07 按冻结协议哈希分桶，顶层按全周活跃 `event_family_id` 并集去重。REV-01 协议哈希绑定标的和基准，因此实际 5 标的 × 2 窗口的夹具产生 10 个协议哈希桶，10 条结果保留逐条追溯，顶层独立事件家族为 1。纯契约同时检查同一哈希下标的与基准的一致性。CAR 分布按各桶已冻结的 8 位小数用 `Fraction` 做 R-7 插值，比率按整数 bps 半偶舍入，零分母返回 `null`。

归档落位前再次核对完整暂存文件集和字节。只读核验覆盖摘要、清单和双模板的交叉绑定，传入评估目录时追加一次双账本全等复算。Windows 使用非覆盖重命名，Linux 与 macOS 路径采用各自的原生非覆盖操作。本次发布与核验实验在 Windows 执行。

## 合成样例

由 `publish_weekly_review` 从确定性的合成双账本生成，使用同一账本执行 `verify_weekly_review_archive`。3 条活跃记录全部为 `is_synthetic=true`，其中 2 条已评价、1 条已成熟待评价，共 1 个独立事件家族。核验回执中 `ledger_recomputed=true` 与 `rerender_parity_verified=true`，清单摘要为 `b50bfc1b4dea258c81a913506c50d9a6ceca031d77fdd7e9c676b7148df474fa`。回执见 `out/batch56-sample-verification.log`，最终回归同时验证从夹具重新生成的账本与样例一致。

## 开发自测

Python 3.12.14，测试前移除 `DEEPSEEK_API_KEY`。所有回归使用离线夹具与模拟调用，真实外网与模型请求均为 0。全量回归在短路径隔离副本上运行，以 Batch55 发布提交为底并逐字节核对 7 个 Batch56 源码、测试及样例文件。测试进程采用 UTF-8 Windows 控制台代码页。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:PYTHONPATH = "src;tests"
& $py -X utf8 -m unittest tests.review.test_summary tests.review.test_calculate tests.review.test_maturity tests.review.test_protocol test_batch55_rev02_qa test_batch54_rev01_qa test_weekly_review -v
$env:MARKET_INTEL_PYTHON = $py
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 98 | 98 | 0 | 0 | 0 | 32.053 秒 | 0 |
| 全量离线回归 | 1042 | 1038 | 4 | 0 | 0 | 369.163 秒 | 0 |

20 项 Batch56 新增用例全部通过。四项跳过来自既有 Windows 符号链接权限限制，实与悬空 NTFS 连接点相关的 Batch56 用例已执行。日志位于 `out/batch56-final-targeted.log` 与 `out/batch56-final-full.log`。

## 待验收

`QA-B56` 和 `REV-03` 均为 `planned`。本批证据覆盖离线实现、合成样例与 Windows 运行。正式独立 QA、真实数据验证与研究有效性评估待后续安排。
