# Batch55 开发交接（2026-12-01）

`B55-REV02-MATURITY-CALCULATE` 由 `codex_dev` 完成开发和自测，进入 `review`。依赖 `B55-DESIGN` 冻结的 `rev02-maturity-ar-car-v0.1`。下一验收为 Antigravity 的 `QA-B55` 独立对抗复验。

## 基线与契约

Step 0 回查 GitHub `main`，确认 Batch54 已发布至 `cf5067156ffa10d7daf344edab8a3856b7f98f32`，直接开展 Batch55 本地开发。本批保留在本地。[Batch54 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/cf5067156ffa10d7daf344edab8a3856b7f98f32)

- 上游 `rev01-protocol-predictions-v0.1` 与 schema 1 的 `review-predictions.db`。
- 本批冻结契约 `rev02-maturity-ar-car-v0.1`，文件 SHA-256 为 `f6d47732b6b2d33e1c2aee0500746728cc11ebac1d31537eb1594964968cd82e`。
- 派发任务单 `collaboration/codex/B55-REV02-MATURITY-CALCULATE-task.md`。

## 修改清单

| 路径 | 交付 |
| --- | --- |
| `src/market_intel/review/maturity.py` | 行情快照冻结和绑定、R05 状态判定、预测账本单事务只读核验及按 `as_of` 生成队列 |
| `src/market_intel/review/calculate.py` | 精确 `Fraction` AR/CAR、整数基点命中、schema 1 追加式结果账本和只读重算核验 |
| `src/market_intel/cli.py` | 四条前置分派命令 `freeze-market-snapshot`、`build-maturity-queue`、`evaluate-prediction`、`verify-review-results-ledger` |
| `tests/review/test_maturity.py` | 13 项开发回归 |
| `tests/review/test_calculate.py` | 18 项开发回归，含双账本并发追加读取顺序 |
| `docs/development-status-plan-20261201-batch55.md` | 本交接与证据 |
| `collaboration/task-board.json` | 工作包进入 `review` 并登记证据 |
| `docs/ACTIVE_CONTEXT.md` | 由任务板重新生成 |

完整快照覆盖后，结构性排除、永久或开盘缺失、供应商延迟依序决定 R05 状态。所需快照缺失或覆盖不足时，队列返回 `pending`。评价窗口已收盘时，写入入口将此类输入拒绝为 `review_evaluation_invalid`。这一处理让队列条目满足 §2.2 对 `unavailable` 和 `excluded` 原因码的限制。

§5 引用了 12 项重算锁定字段。实现采用判断 ID、判断家族 ID、事件家族 ID、判断内容哈希、封存时刻、协议 ID 与哈希、日历 ID 与哈希、算法版本、计分公式版本及合成标记。同批集成复核发现两本账本读取间的追加时序可导致误判。核验器现先固定结果快照，再验证预测账本并重算。新增回归在核验期间封存新预测及追加结果，验证前后两次快照均完整。

## 开发自测证据

Windows、Python 3.12.14，运行前移除 `DEEPSEEK_API_KEY`。测试使用离线合成工件及模拟接口。唯一的 GitHub 查询用于开发前确认发布基线。全量测试从 Batch54 发布提交导出短路径隔离副本，叠加上述五个源码及测试文件，逐文件核对 SHA-256 后运行。首轮全量测试的一个既有 Batch47 连接点用例遇到 Windows 子进程输出解码错误。最终全量测试中该用例通过。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:PYTHONPATH = "src;tests"
& $py -X utf8 -m unittest tests.review.test_maturity tests.review.test_calculate tests.review.test_protocol test_batch54_rev01_qa test_abnormal_return test_market_snapshot -v
$env:MARKET_INTEL_PYTHON = $py
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 73 | 73 | 0 | 0 | 0 | 11.492 秒 | 0 |
| 全量离线回归 | 1010 | 1006 | 4 | 0 | 0 | 347.282 秒 | 0 |

跳过项为 Windows 符号链接权限限制。Batch55 的 31 项开发用例全部执行并通过，包含实连接点和悬空连接点。日志位于 `out/batch55-final-targeted.log` 和 `out/batch55-final-full.log`。

## 待验收

`QA-B55` 为 `planned`，正式独立验收由 Antigravity 主控派发。`REV-02` 主任务状态为 `planned`。授权真实行情接入及真实收益验收待后续任务。

