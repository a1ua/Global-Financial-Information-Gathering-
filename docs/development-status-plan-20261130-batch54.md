# Batch54 开发交接（2026-11-30）

`B54-REV01-PROTOCOL-PREDICTIONS` 已通过 Round-1 缺陷修复后的开发复测，状态恢复为 `review`。Batch54 保留在本地，待 Antigravity 安排 `QA-B54` Round-2 独立复验。开发基线为 Batch53 的 GitHub `main` 提交 `d713000d8513becd40fc52fa894ff5dcbc6584f3`。[Batch53 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/d713000d8513becd40fc52fa894ff5dcbc6584f3)

## 修改路径

| 路径 | 交付内容 |
| --- | --- |
| `src/market_intel/review/__init__.py` | 正式评价协议与预测账本包。 |
| `src/market_intel/review/protocol.py` | 五套纯契约、回执和冻结记录的绑定校验、协议与日历构建，以及 R04 窗口规划。 |
| `src/market_intel/review/predictions.py` | 独立的 `review-predictions.db` schema 1、追加守卫、两阶段封存、只读核验与家族链查询。 |
| `src/market_intel/cli.py` | 三条新命令使用纯 Python 参数循环。文件输入限 1 MiB，读取前核对路径与账本目录范围。 |
| `tests/review/__init__.py` | 正式评价的离线测试包。 |
| `tests/review/test_protocol.py` | 15 项开发测试，覆盖跨字段校验、R04、账本幂等和更正、只读路径预检及三条 CLI。 |
| `docs/development-status-plan-20261130-batch54.md` | 本交接与真实测试证据。 |
| `collaboration/task-board.json` | 更新 Batch54 实现状态与开发证据。 |
| `docs/ACTIVE_CONTEXT.md` | 由 `scripts/build-active-context.py` 生成的状态快照。 |

## 实现行为

- 协议与会话日历绑定规范 JSON 的 SHA-256。开盘与收盘作为不同评分协议，收盘协议单独使用协议 ID。两种协议均按 R04 排除 `opens_at <= committed_at` 的会话，合格会话不足时返回 `pending_insufficient_calendar`。
- 写入分两次事务。先提交冻结内容、协议与日历，后写不可变回执。相同内容重试保留原 `committed_at`，回执尚未写入时可以重新封存。更正通过新 ID 追加，同族十项上下文锁定，禁止分叉与未封存前驱。触发器也阻止关闭递归触发器的外部连接通过 `REPLACE` 覆盖既有记录。
- 核验与查询打开数据库前检查回滚日志头、WAL 和旁路文件、UNC 与实或悬空链接。核验使用只读事务与参考内存库比较 DDL，并核对外键、内容哈希和更正链。未封存记录计入只读核验的总数，精确读取返回 `None`，家族查询返回已封存链。
- 可写初始化可恢复无旁路文件的零字节账本或 schema 0 空库。只读核验将两者判为无效。测试只使用离线工件，真实行情接入和收益结果验收留待后续。

## 初次开发回归

测试进程移除了 `DEEPSEEK_API_KEY`。全程离线，真实网络和模型请求为 0 次。

```powershell
& $py -X utf8 -m unittest tests.review.test_protocol test_prediction_input test_prediction_store test_evaluation_window test_abnormal_return -v
./scripts/dev.ps1 test
```

| 检查 | 执行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 定向回归 | 42 | 42 | 0 | 0 | 0 | 3.211 秒 | `0` |
| 全量离线回归 | 964 | 960 | 4 | 0 | 0 | 299.335 秒 | `0` |

Batch54 新增 15 项全部执行并通过，实连接点及悬空 NTFS 连接点均已实测。全量跳过项源于既有 Windows 符号链接创建权限限制。日志位于 `out/batch54-targeted.log` 和 `out/batch54-tests.log`。冻结规范、契约、任务单和受保护文件均通过开发前后哈希核验，CLI 除三条新命令的接入外与 Batch53 发布版一致。

## Round-1 修复与离线复测

修复前使用独立 QA 的 `test_08a`、`test_08b`、`test_08c` 复现 `DEFECT-B54-01` 的 8 处断言失败。修复后，三项均通过。

- `src/market_intel/review/predictions.py` 在建目录与 Tx1 前校验显式 `committed_at` 的类型、UTC `Z` 格式及创建时点下界。格式或类型错误返回 `prediction_clock_invalid`，时间回退返回 `prediction_clock_regressed`。已封存记录的重试也经过此校验。
- 更正在 Tx1 中读取已封存前驱，并在插入前检查前驱提交时点下界。非法更正不会写入未封存行或占用前驱槽位。动态时钟仍于 Tx2 采样，合法重试保留原回执。
- `tests/review/test_protocol.py` 共 17 项，新增和补强了非法显式时间零写入、已封存重试的错误码、微秒边界，以及失败更正后的独立后继追加。

移除 `DEEPSEEK_API_KEY` 后运行以下命令。真实网络和模型请求均为 0 次。

```powershell
& $py -X utf8 -m unittest test_batch54_rev01_qa tests.review.test_protocol test_prediction_input test_prediction_store test_evaluation_window test_abnormal_return -v
./scripts/dev.ps1 test
```

| 检查 | 执行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 定向回归（含独立 QA 用例） | 57 | 57 | 0 | 0 | 0 | 9.025 秒 | `0` |
| 全量离线回归 | 979 | 975 | 4 | 0 | 0 | 299.531 秒 | `0` |

独立 QA 用例 13 项和本批开发用例 17 项均通过。跳过项来自既有 Windows 符号链接创建权限限制。日志位于 `out/batch54-fix-repro.log`、`out/batch54-fix-targeted.log` 和 `out/batch54-fix-tests.log`。独立 QA 文件、冻结文档及其他受保护文件已通过修复前后哈希核对。

## 独立验收交接

`QA-B54` 为 `in_progress`，主任务 `REV-01` 为 `planned`。独立验收保留路径为 `tests/test_batch54_rev01_qa.py` 与 `docs/verification/batch-54-review.md`。
