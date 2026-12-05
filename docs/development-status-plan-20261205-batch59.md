# Batch59 开发交接（2026-12-05）

`B59-MKT02-MARKET-SYNC` 已完成开发与离线回归，进入 `review`。`QA-B59` 与主任务 `MKT-02` 均为 `planned`。Batch59 保留在本地，等待 Antigravity 独立验收。

## Step 0 与冻结输入

回查 GitHub `main` 已发布 Batch58，完整 SHA 为 `f607c868d46d5b0c9b8d153638ab5fb312afca79`。回归隔离副本校验了 Batch58 Git 树，并逐字节覆盖本批 8 个代码、测试与样例文件。[Batch58 基线提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/f607c868d46d5b0c9b8d153638ab5fb312afca79)

冻结契约 `docs/contracts/mkt02-market-sync-v0.1.md` 的 SHA-256 为 `0bd41f04d47dead12462b296443991c8300468642148e15cf150d2465fd48ef3`。任务单为 `collaboration/codex/B59-MKT02-MARKET-SYNC-task.md`。复核 349 个受保护文件的 SHA-256 与开发前一致，既有 CLI 去除新增处理器和前置分派后与基线逐字节一致。隔离副本中没有 `data/live/`。

## 修改文件

| 路径 | 交付 |
| --- | --- |
| `src/market_intel/market/__init__.py` | 统一公开接口 |
| `src/market_intel/market/calendar.py` | 交易日历编译、DST 空洞与重叠校验、REV-01 导出 |
| `src/market_intel/market/quality.py` | Fraction 质量分类、Tushare 桥接、REV-02 快照装配 |
| `src/market_intel/market/ledger.py` | 四表不可变账本、修订链、历史冻结与只读核验 |
| `src/market_intel/cli.py` | 七条纯 Python 前置分派 |
| `tests/fixtures/market/us-2026-dst-early-close-calendar.synthetic.json` | 美股 DST 与提前收市合成样例 |
| `tests/fixtures/market/sse-2026-holiday-calendar.synthetic.json` | A 股节假日合成样例 |
| `tests/market/test_mkt02_market_sync.py` | 开发回归与 REV-01 → REV-02 → REV-03 联接 |
| `docs/development-status-plan-20261205-batch59.md` | 开发交接与实测证据 |
| `collaboration/task-board.json` | 开发包进入 review 并登记证据 |
| `docs/ACTIVE_CONTEXT.md` | 从任务板重新生成 |

## 验证边界

- 日历用 IANA 时区规则编译 UTC 会话。明确校验春进空洞、秋退重叠、提前收市与假期边界，使用标准库时区数据加载器。
- 价格质量和涨跌幅使用 `Fraction` 精确算术。同步封装接收结构合法的价格文本，由质量审计将无效数串归入 `invalid_price_format`。供应商修订使用同步时间进行点位筛选，缺失观察保留为 `provider_delayed`。冻结覆盖范围内，同步时间不晚于冻结截点的新增观察被拒绝。
- REV-01 日历和 REV-02 行情快照均由既有规范校验，离线联接测试进入 REV-03 周度归档。真实行情来源与交易日历生产验收仍待后续授权。
- 按 ID 读取日历和冻结快照时返回校验后的原始对象，未知 ID 返回 `None`。日历链查询未知根时返回空列表。

## 离线回归

使用 Python 3.12.14，测试前移除 `DEEPSEEK_API_KEY`，真实外网及模型请求均为 0。临时目录位于工作区 `out/`，Windows 控制台使用 UTF-8。

```powershell
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"
& $py -X utf8 -m unittest tests.market.test_mkt02_market_sync test_batch54_rev01_qa test_batch55_rev02_qa test_batch56_rev03_qa -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败 | 错误 | 耗时（秒） | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 49 | 49 | 0 | 0 | 0 | 38.099 | 0 |
| 全量离线回归 | 1082 | 1078 | 4 | 0 | 0 | 382.725 | 0 |

现有全量发现器仅递归带包标记的目录。任务单新增测试位于未加包标记的 `tests/market/`，本批新增 13 项全部在定向回归执行。 全量 4 项跳过来自既有 Windows 符号链接创建权限限制。[定向日志](../out/batch59-targeted.log) · [全量日志](../out/batch59-full.log)
