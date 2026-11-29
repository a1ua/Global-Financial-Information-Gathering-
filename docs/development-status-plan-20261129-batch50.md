# Batch50 开发交接（2026-11-29）

`B50-NLP02-EXTRACTION-RUNNER` 已通过 Round-1 缺陷修复后的开发回归，状态恢复为 `review`。`QA-B50` 保持 `in_progress`，由 Antigravity 主控安排 Round-2 独立复验。Batch50 改动保留在本地。

GitHub `main` 的基线为 `d6c2c601cc9ed5a70bfca26ef01aaccfb0176c05`。该提交在已发布的 Batch49 之上补入首轮实网 smoke 的脱敏记录及三份白名单发布元数据。发布快照中的任务板和活跃上下文仅纳入截至 Batch49 的记录。[GitHub 基线提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/d6c2c601cc9ed5a70bfca26ef01aaccfb0176c05)

## 实际修改路径

- `src/market_intel/contracts/extraction_runner.py` 实现 `extraction-proposal/0.1`、`extraction-run-result/0.1`、`extraction-run-verification/0.1` 纯校验器、冻结 wire schema 和派生规则。
- `src/market_intel/pipeline/process/evidence.py` 实现有界前缀、Unicode 码点引文与实体绑定、10 类隔离原因、脱敏渲染和严格只读工件复核。
- `src/market_intel/pipeline/process/extract.py` 从 `evidence-candidate-replay/0.1` 选取最多 10 条候选，默认执行离线 mock。显式 live 接入已有 DeepSeek 传输与固定账本，校验合成数据许可，过滤响应中的已知密钥后再交给账本客户端。模型错误后停止处理后续项。结果先写入同目录的独占临时文件并同步，再以独占方式发布完整 JSON。输出文件的父目录需已存在。
- `src/market_intel/cli.py` 新增 `run-extraction-candidates` 和 `verify-extraction-run`。两条命令前置使用 `getopt` 解析，执行结果使用固定退出码和脱敏错误 JSON。
- `tests/test_extraction_runner.py` 新增 19 项开发测试，覆盖 mock 缓存、截断、Unicode 输入、`metadata_only`、全部隔离原因、提示词注入、早停、live 前置守卫和 fake opener、敏感值落盘防护、复核篡改、只读属性和输出原子性。
- `docs/development-status-plan-20261129-batch50.md`、`collaboration/task-board.json`、`docs/ACTIVE_CONTEXT.md` 记录交接、任务状态和测试证据。

与 Batch49 发布快照比对，154 个既有 Python 源码和测试文件内容一致。既有源码的差异集中在两条 CLI 的新增分派。Batch50 冻结契约和任务单的哈希与开工记录一致。独立 QA 路径仍为 `tests/test_batch50_extraction_runner_qa.py` 和 `docs/verification/batch-50-review.md`。

## 开发实测

使用本机 Codex 捆绑的 Python。定向测试设置 `PYTHONPATH=src;tests`，合成抽取模块使用仓库实际名称 `test_batch34_synthetic_extraction`。测试进程移除了继承的 `DEEPSEEK_API_KEY`。Batch50 的 live 测试使用本地 fake opener，测试夹具拦截了默认 DeepSeek 网络 opener。

```powershell
& $py -X utf8 -m unittest test_extraction_runner test_batch34_synthetic_extraction test_candidate_snapshot test_candidate_snapshot_artifacts test_deepseek test_llm -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 116 | 115 | 1 | 0 | 17.104 秒 | `0` |
| 全量离线回归 | 855 | 851 | 4 | 0 | 175.501 秒 | `0` |

跳过项源于既有 Windows 符号链接创建权限限制。Batch50 新增的 19 项测试均已执行并通过，包括真实 NTFS 目录连接点拒绝。日志保存在 `out/batch50-targeted.log` 与 `out/batch50-tests.log`。

## Round-1 修复与开发复测

- `src/market_intel/pipeline/process/extract.py` 复用 `_linked(marker)`，让 live 隔离守卫识别悬空 NTFS 目录连接点。原独立 QA 用例修复前复现失败，修复后通过，断言返回 `isolated_ledger_not_live`、fake opener 零请求并且账本未创建。
- `src/market_intel/cli.py` 在 `int()` 前用 `[0-9]+` 完整匹配 `--max-items`，保留原有数值范围。`tests/test_extraction_runner.py` 补充非 ASCII 数字、下划线、空白的拒绝断言，以及 ASCII 数字的成功断言。
- 独立 QA 测试、Round-1 报告和冻结契约的哈希与修复前一致。六个 `llm/**` Python 源文件与发布基线一致。

测试进程剥离 `DEEPSEEK_API_KEY`。Live 路径使用本地 fake opener，真实 DeepSeek 外网调用为 0 次。

```powershell
& $py -X utf8 -m unittest test_batch50_extraction_runner_qa test_extraction_runner test_batch34_synthetic_extraction test_candidate_snapshot test_candidate_snapshot_artifacts test_deepseek test_llm -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归（含独立 QA 用例） | 134 | 133 | 1 | 0 | 27.752 秒 | `0` |
| 全量离线回归 | 873 | 869 | 4 | 0 | 183.147 秒 | `0` |

跳过项均源于既有 Windows 符号链接创建权限限制。日志保存在 `out/batch50-fix-targeted.log` 与 `out/batch50-fix-tests.log`。

## 独立验收交接

主控可安排 `QA-B50` Round-2 独立复验。语义正确性、引文支持度、独立标注集评测和 Batch50 的实际供应商抽取仍待验收。本次开发测试全部为离线执行，`NLP-02` 的主任务状态由主控按后续证据更新。
