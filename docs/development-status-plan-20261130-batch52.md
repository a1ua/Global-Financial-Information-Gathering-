# Batch52 开发交接（2026-11-30）

`B52-RPT01-SELECTION-VALIDATION` 已通过 Round-1 缺陷修复后的开发复测，状态恢复为 `review`。`QA-B52` 当前为 `in_progress`，待 Antigravity 安排 Round-2 独立复验。Batch52 保留在本地。Batch51 发布提交为 `14532073b3cf788b3cc4ef0d671fb92ff4cd65c5`。[Batch51 发布提交](https://github.com/a1ua/Global-Financial-Information-Gathering-/commit/14532073b3cf788b3cc4ef0d671fb92ff4cd65c5)

## 开发范围

冻结输入为 `rpt01-selection-validation-v0.1`，输出为 `report-selection-draft/0.1` 和 `report-citation-gate/0.1`。

| 路径 | 变更 |
| --- | --- |
| `src/market_intel/contracts/report_selection.py` | 两套纯契约校验器，校验截点、来源闭包、派生状态、10 个观察码和 11 个引用违规码。 |
| `src/market_intel/report/selection.py` | 证据库和抽取叠加两种只读选择方式。证据库选取截点可见的最高版本，抽取叠加验证回放、抽取结果和可选支持度复核。Markdown 分开呈现事实、解释与观察事项。 |
| `src/market_intel/report/validation.py` | 逐条对照底层证据或抽取提案，依据结构化违规结果阻断发布。以文件原始字节或内存规范 JSON 计算草稿哈希。 |
| `src/market_intel/cli.py` | 接入 `select-report-inputs` 和 `validate-report-citations`。新命令使用纯 Python 参数循环，引用门禁分别用退出码 `0`、`2` 和 `1` 表示通过、阻断和调用错误。 |
| `tests/report/__init__.py` | 报告测试包入口。 |
| `tests/report/test_selection.py` | 9 项，覆盖 R01/R02/R03、时间穿越、复核裁决、10 个观察码、Markdown 消毒、文件保全及 WAL 和 NTFS 连接点预检。 |
| `tests/report/test_validation.py` | 5 项，覆盖 11 个阻断码、契约派生态、三类退出码及对验证后二次读取的篡改防护。 |
| `docs/development-status-plan-20261130-batch52.md` | 开发交接与验证证据。 |
| `collaboration/task-board.json` | 更新 Batch52 实现任务状态和证据。 |
| `docs/ACTIVE_CONTEXT.md` | 由 `scripts/build-active-context.py` 生成。 |

与 Batch51 发布快照比对了 171 个 Python 路径，共 7 处差异，均在上表。冻结契约和任务单的 SHA256 与开发前一致。仓库中的历史改动由原工作区保留。

## 初次开发自测

测试进程移除了 `DEEPSEEK_API_KEY`。抽取测试使用本地 fake opener，真实网络和模型请求均为 0 次。定向测试使用 `PYTHONPATH=src;tests`。

```powershell
& $py -X utf8 -m unittest tests.report.test_selection tests.report.test_validation tests.evaluation.test_extraction_evaluation test_batch51_extraction_evaluation_qa test_session_brief test_batch40_session_brief_qa -v
./scripts/dev.ps1 test
```

| 检查 | 执行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 定向回归 | 68 | 67 | 1 | 0 | 0 | 66.627 秒 | `0` |
| 全量离线回归 | 912 | 908 | 4 | 0 | 0 | 250.185 秒 | `0` |

跳过项来自既有 Windows 符号链接权限限制。Batch52 的 14 项均执行并通过，含真实及悬空 NTFS 目录连接点。日志位于 `out/batch52-targeted.log`、`out/batch52-tests.log`。

证据库选择用各可用性时刻与提交回执中的最大值作为有效可用时间。历史 metadata-only 记录中的标题别名在草稿中统一为 `claim_key="title"`，引用文本保持精确绑定。抽取叠加遇到已验证结果或回放晚于截点时将整批计入截点后排除，晚于截点的支持度复核直接拒绝。

## Round-1 修复与离线复测

修复 `DEFECT-B52-01` 前，独立 QA 的两项多行引文用例均复现 `fact.quote: invalid_text`。修复后，证据库与抽取叠加用例均通过。

- `src/market_intel/contracts/report_selection.py` 为 `_text` 增加默认开启的 `no_controls` 参数。仅 `fact.quote` 关闭控制字符检查，仍校验非空、合法 UTF-8、1000 字符上限、切片长度和引用哈希。标题、摘要、解释、观察说明和规范化版本继续拒绝控制字符。
- `tests/report/test_selection.py` 验证多行引文在草稿中原样保留，输出 Markdown 时换行转为空格并转义标记。`tests/report/test_validation.py` 验证原始多行引文的 SHA-256 绑定和门禁放行。

移除 `DEEPSEEK_API_KEY` 后运行以下命令。模型调用由本地测试替身处理，真实网络请求为 0 次。

```powershell
& $py -X utf8 -m unittest test_batch52_rpt01_qa tests.report.test_selection tests.report.test_validation tests.evaluation.test_extraction_evaluation test_batch51_extraction_evaluation_qa test_session_brief test_batch40_session_brief_qa -v
./scripts/dev.ps1 test
```

| 检查 | 执行 | 通过 | 跳过 | 失败 | 错误 | 耗时 | 退出码 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 定向回归（含独立 QA 用例） | 83 | 82 | 1 | 0 | 0 | 82.750 秒 | `0` |
| 全量离线回归 | 927 | 923 | 4 | 0 | 0 | 266.807 秒 | `0` |

独立 QA 的 15 项用例全部通过。跳过项均来自既有 Windows 符号链接创建权限限制。日志位于 `out/batch52-fix-repro.log`、`out/batch52-fix-targeted.log` 和 `out/batch52-fix-tests.log`。

## 独立验收交接

`QA-B52` 的专属测试和报告分别为 `tests/test_batch52_rpt01_qa.py` 与 `docs/verification/batch-52-review.md`。主任务 `RPT-01` 为 `planned`，`NLP-02` 为 `in_progress`。
