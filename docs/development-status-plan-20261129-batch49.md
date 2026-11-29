# Batch49 开发交接（2026-11-29）

`B49-EXTERNAL-GATE-TOOLING` 开发自测完成，状态为 `review`。`QA-B49` 保持 `planned`，由 Antigravity 主控派发独立验收。Batch49 改动保留在本地工作区。已核验 Batch48 位于 GitHub `main`，用作源码和测试的比对基线。[Batch48 提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/ed780bf9ca66aa54ac915a86f76235f55468d1fe)

## 交付与文件范围

- `src/market_intel/contracts/external_gates.py` 校验 `external-gate-preflight/0.1` 和 `external-gate-evidence/0.1` 的精确字段、类型及跨字段状态。就绪标志、阻塞原因、预算余额、证据缺口及原因码由对应状态核对。行情覆盖、范围诊断、修订计数及相同样本哈希之间也做一致性校验。
- `src/market_intel/ops/external_gates.py` 实现只读预检、脱敏证据组装和确定性 Markdown。打开账本前检查 SQLite 文件头、WAL、日志辅助文件及链接。绑定账本的 UTC 日预算在只读事务中汇总，成功调用计已扣估算，失败和未决调用计预留。当前日账本币种与 CNY 不兼容时报告 `binding_error`，避免把其他币种的账目计入人民币预算。
- `src/market_intel/cli.py` 新增 `gate-readiness-preflight`（`0` 就绪、`2` 阻塞、`1` 输入错误）和 `assemble-gate-evidence`（`0` 成功、`1` 失败，支持 JSON／Markdown）。独立的参数解析入口避开通用解析器的本地化环境变量读取。只有已启用 NLP 轨道且显式指定 `--check-key-env` 的预检读取 `DEEPSEEK_API_KEY`，仅输出存在与格式布尔值。
- `tests/test_external_gates.py` 的 16 项测试覆盖双交易所、日历和样本校验、修订对比、账单声明取证、严格环境变量探针、WAL 和热日志预检、Windows NTFS 目录连接点、路径和数据脱敏，以及审计前后字节和 `mtime_ns` 一致性。

与 Batch48 发布快照比对，150 个 Python 源码和测试文件内容一致，`cli.py` 的差异仅用于新增入口。新增两个源码模块和一个测试模块。Batch49 冻结契约、外部闸门操作清单及任务单的哈希与开工记录一致。

## 开发实测

使用 Codex 捆绑的 Python。定向测试设置 `PYTHONPATH=src;tests` 并使用工作区测试临时目录。

```powershell
& $py -X utf8 -m unittest test_external_gates test_deepseek test_provider_receipt test_market_sample_audit test_szse_index_audit test_batch33_index_compare test_provider_preflight test_scheduled_sessions -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 67 | 67 | 0 | 0 | 7.725 秒 | `0` |
| 全量离线回归 | 824 | 820 | 4 | 0 | 207.754 秒 | `0` |

全量跳过项均来自既有 Windows 符号链接创建权限限制。Batch49 的 16 项测试均已实跑通过。日志保存在 `out/batch49-targeted.log` 和 `out/batch49-tests.log`。

## 独立 QA 验收结论（`QA-B49`：PASS）

- `QA-B49` 独立对抗审查（[test_batch49_external_gates_qa.py](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/tests/test_batch49_external_gates_qa.py)，12 个对抗测试方法，覆盖双纯契约校验器、13 组 `DEEPSEEK_API_KEY` 金丝雀与 8 组哨兵 OHLC 零泄漏、严格环境与网络隔离、SQLite WAL/热日志/空文件预检、10 类真实 Windows NTFS `mklink /J` 连接点与四类退出码）**零缺陷一次通过**（详见 [batch-49-review.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/docs/verification/batch-49-review.md)）：
  - 定向回归（`test_batch49_external_gates_qa` + `test_external_gates` + `test_deepseek` + `test_provider_receipt` + `test_market_sample_audit` + `test_szse_index_audit` + `test_batch33_index_compare` + `test_provider_preflight` + `test_scheduled_sessions`）：**79 项运行、79 通过、0 跳过、0 失败**（14.236s，退出码 `0`）；
  - 全量离线回归（`./scripts/dev.ps1 test`）：**836 项运行、832 通过、4 项 Windows 符号链接权限跳过、0 失败**（174.507s，退出码 `0`）。
- `B49-EXTERNAL-GATE-TOOLING` 与 `QA-B49` 已闭环更新为 `done`，交由 Codex 按 [PUBLISH-B49-task.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/collaboration/codex/PUBLISH-B49-task.md) 推送至 GitHub `main`。真实 DeepSeek `--live`、供应商账单认证及授权行情外部闸门可按 [external-gates-unlock-checklist-v0.1.md](file:///C:/Users/user/Documents/ChatGPT/市场信息抓取/docs/external-gates-unlock-checklist-v0.1.md) 在本机安全开展实测。
