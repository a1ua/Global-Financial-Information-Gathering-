# Batch51 开发交接（2026-11-29）

`B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 通过 Round-1 修复后的开发回归，状态恢复为 `review`。`QA-B51` 保持 `in_progress`，由 Antigravity 主控安排 Round-2 独立复验。Batch51 改动保留在本地。GitHub `main` 的开发基线为 Batch50 提交 `4cf54d397dc5b3a5a660ca5656c61969e0ebf4fd`。[Batch50 基线提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/4cf54d397dc5b3a5a660ca5656c61969e0ebf4fd)

## 修改路径与行为

- `src/market_intel/contracts/extraction_evaluation.py` 实现 `extraction-label-set/0.1`、`extraction-support-review-input/0.1`、`extraction-support-review-verification/0.1` 和 `extraction-evaluation-report/0.1` 的纯校验器，校验器从逐条诊断重算汇总、整数基点和闸门状态。
- `src/market_intel/pipeline/process/evaluation.py` 实现评测、支持度复核、脱敏中文 Markdown。先使用 Batch50 只读复核器核验回放，再核对二次读取的结果字节哈希。标注集绑定同一回放和候选顺序，人工裁决绑定结果哈希、提案坐标和引文哈希。输出保留枚举、计数和标识符，源正文、引文与人工备注原文保留在输入中。
- `src/market_intel/cli.py` 仅新增 `verify-support-review` 与 `evaluate-extraction-run`。两条命令使用纯 Python 参数解析，参数或数据错误返回固定 JSON，评测支持 JSON 与 Markdown。
- `tests/evaluation/__init__.py`、`tests/evaluation/test_extraction_evaluation.py` 新增 12 项测试，覆盖四套契约、全分母和零分母、四种闸门状态和八类阻塞、支持度绑定及篡改、UNC 和 NTFS 连接点、字节及 `mtime_ns` 不变、脱敏和零环境变量访问。
- `collaboration/task-board.json`、`docs/ACTIVE_CONTEXT.md` 与本交接记录承载 Batch51 状态和测试证据。

弃权决策准确率和隔离率以全部选定候选为分母。类别、市场、关系和全字段准确率以标注为应抽取的候选数为分母，该组中实际失败、弃权、隔离或未尝试的条目也纳入分母。全字段命中要求三项字段均匹配。支持率以实际复核提案数为分母。对应分母为零时返回 `null`。最高闸门状态为待人工签署，`auto_closes_gate` 固定为 `false`。

与 Batch50 发布快照比对，159 个既有 Python 文件内容一致。唯一变更的既有 Python 文件为 `cli.py`，差异限于两条新增命令的接入和解析。冻结契约在本次修复期间保持原样。`QA-B51` 专属测试和报告路径留给独立验收。

## 开发实测

使用本机 Codex 捆绑的 Python，定向测试设置 `PYTHONPATH=src;tests`。测试进程剥离 `DEEPSEEK_API_KEY`，所有测试使用本地工件与 fake opener，真实网络请求为 0 次。

```powershell
& $py -X utf8 -m unittest tests.evaluation.test_extraction_evaluation test_extraction_runner test_batch50_extraction_runner_qa test_batch34_synthetic_extraction -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归 | 55 | 55 | 0 | 0 | 37.279 秒 | `0` |
| 全量离线回归 | 886 | 882 | 4 | 0 | 204.746 秒 | `0` |

4 项跳过源于既有 Windows 符号链接创建权限限制。Batch51 新增 12 项全部执行并通过，含真实 NTFS 目录连接点拒绝用例。日志保存在 `out/batch51-targeted.log` 与 `out/batch51-tests.log`。

## Round-1 修复与开发复测（2026-11-30）

- `contracts/extraction_evaluation.py` 修正四项字段准确率分母。`tests/evaluation/test_extraction_evaluation.py` 更新混合样本的预期基点，补充零应抽取样本的 `null` 校验。
- `cli.py` 仅调整 `_extraction_evaluation_command` 的参数解析。支持空格和等号赋值及两种帮助标志，未知选项、缺值和多余位置参数均返回固定错误 JSON。已有开发测试补充两种赋值形式等价和非法参数零环境变量读取的断言。
- 修复前实跑两项独立复现用例，复现 14 个失败子断言。修复后相同用例通过。独立 QA 测试、Round-1 报告和现行冻结契约均通过修复前后哈希核对。六个 `llm/**` 源文件与三个 Batch50 模块匹配发布基线。

```powershell
& $py -X utf8 -m unittest test_batch51_extraction_evaluation_qa tests.evaluation.test_extraction_evaluation test_extraction_runner test_batch50_extraction_runner_qa test_batch34_synthetic_extraction -v
./scripts/dev.ps1 test
```

| 检查 | 运行 | 通过 | 跳过 | 失败或错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 定向回归（含独立 QA 用例） | 67 | 67 | 0 | 0 | 65.080 秒 | `0` |
| 全量离线回归 | 898 | 894 | 4 | 0 | 232.219 秒 | `0` |

测试进程剥离 `DEEPSEEK_API_KEY`，真实网络请求为 0 次。4 项跳过来自既有 Windows 符号链接创建权限限制。Round-1 报告记录的间歇性 Windows 数据库替换测试在本轮全量回归中通过。日志保存在 `out/batch51-fix-targeted.log` 和 `out/batch51-fix-tests.log`。

## 独立验收交接

主控可安排 `QA-B51` Round-2 独立复验，独占写入路径为 `tests/test_batch51_extraction_evaluation_qa.py` 与 `docs/verification/batch-51-review.md`。真实候选抽取后的独立标注、人工逐项支持度复核和 G3 签署仍待实际证据。主任务 `NLP-02` 保持原有状态。
