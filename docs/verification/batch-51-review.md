# Batch51 独立验收记录（QA-B51）

- **审查任务**：`QA-B51`（独立对抗审查 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW`：四套纯契约校验器 `extraction-label-set/0.1` / `extraction-support-review-input/0.1` / `extraction-support-review-verification/0.1` / `extraction-evaluation-report/0.1`、人工证据支持度复核器 `verify_support_review_file`、独立标注评测器 `evaluate_extraction_run_files`、脱敏 Markdown 渲染器 `render_extraction_evaluation_markdown` 及 CLI 子命令 `verify-support-review` / `evaluate-extraction-run`）
- **审查日期**：2026-11-29 ～ 2026-11-30（Round-1 独立对抗检出 1 项 High 阻塞缺陷 + 1 项 Low/Medium 加固缺陷并打回修复；Round-2 独立复验全部通过）
- **契约版本**：`nlp02-eval-support-review-v0.1`（冻结权威契约 `docs/contracts/nlp02-eval-support-review-v0.1.md`，含 §2.4 第 4 条明确冻结的 6 项 `rates_bps` 分母公式）与派发任务单 `collaboration/codex/B51-NLP02-EVAL-AND-SUPPORT-REVIEW-task.md`
- **最终验收结论**：**PASS（Round-2 复验通过，零剩余阻塞缺陷；定向 67 项 67 通过 / 0 跳过 / 0 失败 / 0 错误，全量 898 项离线回归 894 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **独立 QA 写入范围（严格守界）**：仅新增并维护 `tests/test_batch51_extraction_evaluation_qa.py`（12 个独立对抗测试方法，覆盖四套契约字段集与双向跨字段绕过、类型/时间戳/哈希/控制字符/孤立代理攻击、全分母与零分母算术及零值篡改拦截、字节篡改与 TOCTOU 防护、1 MiB / 8 MiB 边界与严格 JSON、全 4 路 UNC 与实/悬空 NTFS 目录连接点、4 种闸门状态与 8 项阻塞码、Markdown 零 I/O 与脱敏、严格只读与零 `os.environ`（含纯 Python CLI 解析器全部 18 组边界用例）、以及真实子进程 CLI 实测）与本验收报告 `docs/verification/batch-51-review.md`；未改动 `src/**`、`docs/contracts/**`、`collaboration/**` 或 `tests/evaluation/**`。

---

## 一、两轮验收历史与实测证据

均使用本机经验证的 Python 3.12.14 解释器，执行前显式剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络请求、零真实 DeepSeek API 调用：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

### Round-1（初审：FAIL — 检出 1 项 High 阻塞缺陷 + 1 项 Low/Medium 加固缺陷）

1. **定向回归（67 项：12 项独立 QA + 12 项作者测试 + 43 项关联模块）**：
   - 结果：**67 运行 / 0 跳过 / 14 失败子断言 / 0 错误**，耗时 **57.935s**，退出码 **`1`**。
   - 失败项：`test_06_full_denominator_and_zero_expected_extract_denominator_math`（12 子断言失败，复现 **Defect #1**）与 `test_11_strict_read_only_and_zero_os_environ_across_api_and_cli_paths`（`verify_unknown_flag` 与 `eval_unknown_flag` 2 子断言失败，复现 **Defect #2**）。
2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   - 结果：**898 运行 / 4 既有权限跳过 / 14 失败子断言 / 1 偶发环境错误**，耗时 **229.633s**，退出码 **`1`**。
   - 说明：`errors=1` 为无关既有测试 `test_identity_migration.test_existing_instance_rejects_replaced_valid_database` 偶发 Windows 文件锁 `PermissionError: [WinError 5]`，随即单独复跑 `test_identity_migration` 4/4 通过（`0.103s`，退出码 `0`）。

### Round-2（修复后独立复验：PASS — 全部清零）

核查 Codex 按 `B51-FIX-task.md` 完成的精准修复与主控同步更新的 `docs/contracts/nlp02-eval-support-review-v0.1.md` §2.4 第 4 条，并校验文件修改边界，确认 Batch50 模块（`contracts/extraction_runner.py`、`pipeline/process/evidence.py`、`pipeline/process/extract.py`）、`src/market_intel/llm/**` 与 QA 独占文件均未被 Codex 改动：

1. `src/market_intel/contracts/extraction_evaluation.py:69-97`（`derive_evaluation_fields`）：计算 `extractable = total - abstentions`，将 `category_accuracy_bps`、`markets_exact_accuracy_bps`、`relation_accuracy_bps`、`full_field_accuracy_bps` 的分母改为 `extractable`（保留全部 `expected_abstain == False` 样本无论实际结果为 `accepted`/`abstained`/`quarantined`/`model_failed`/`not_attempted`，`extractable == 0` 时严格返回 `None`），同时保持 `abstain_decision_accuracy_bps` 与 `quarantine_rate_bps` 使用 `total` 分母；与契约 §2.4 第 4 条逐字一致。
2. `src/market_intel/cli.py:372-418`（`_extraction_evaluation_command`）：以确定性纯 Python 标志解析循环替代 `getopt.getopt`（彻底去除 `gettext` 依赖），实现包括未知标志、缺值、空值、`--flag=value`、`--replay --help`、`-h`/`--help` 与多余位置参数在内的全路径 **0 次 `os.environ` 读取**。

独立 QA 在 `tests/test_batch51_extraction_evaluation_qa.py` 中补充了 Round-2 针对性对抗用例（`test_06` 增加 `expected_extract_count == 0` 时将四项比率篡改为 `0` 的契约校验拒绝验证；`test_11` 在 `_StrictNoEnv` 下新增 18 组纯 Python CLI 解析器边界用例：`--flag=value`、重复标志覆盖（合法与非法末值）、末尾缺值、`--replay=`、`--format=`、空字符串值、`--replay --help`、`--replay --result ...`、`--help --unknown`、`--help extra`、`--help=1`、`-h=1`、未知短标志 `-x`、单独 `--`、`--unknown=1`），重跑全部测试：

1. **定向回归（独立 QA `test_batch51_extraction_evaluation_qa` 12 项 + 作者 `tests.evaluation.test_extraction_evaluation` 12 项 + Batch50/Batch34 关联模块 43 项：`test_extraction_runner`、`test_batch50_extraction_runner_qa`、`test_batch34_synthetic_extraction`）**：
   ```powershell
   $py = 'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe'
   $env:PYTHONPATH = 'src;tests'
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   & $py -X utf8 -m unittest test_batch51_extraction_evaluation_qa tests.evaluation.test_extraction_evaluation test_extraction_runner test_batch50_extraction_runner_qa test_batch34_synthetic_extraction -v
   ```
   - **真实结果**：共运行 **67** 项，**67 项通过、0 跳过、0 失败、0 错误**，耗时 **58.610s**，退出码 **`0`**。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   $env:MARKET_INTEL_PYTHON = 'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe'
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：共运行 **898** 项，**894 项通过、4 项跳过**（均为既有 Windows `SeCreateSymbolicLinkPrivilege` 符号链接权限限制跳过）、**0 失败、0 错误**，耗时 **227.432s**，退出码 **`0`**。

---

## 二、首轮检出项与二轮闭环状态

| 编号 | 严重级别 | 定位 | 问题描述 | 闭环状态 |
| :--- | :---: | :--- | :--- | :---: |
| **Defect #1** | **High（阻塞）** | `src/market_intel/contracts/extraction_evaluation.py:85-92` | 原 `derive_evaluation_fields` 对四项字段级匹配率误用 `denominator_total` 作分母，导致 `expected_extract_count == 0` 且 `denominator_total > 0` 时返回 `0` 而非 `None`（违反 §1.2 零分母红线），并在存在 `expected_abstain == True` 样本时将正确弃权误计为字段失配。 | **已修复并复验通过**（改用 `extractable = total - abstentions`；`expected_extract_count == 0` 严格返回 `None` 且校验器拒绝篡改为 `0`；完美混合样本得 `10000` bps；5 样本混合全分母得 `2500` bps） |
| **Defect #2** | **Low / Medium（加固）** | `src/market_intel/cli.py:379` | 原 `_extraction_evaluation_command` 使用标准库 `getopt.getopt`，在传入未识别标志触发 `GetoptError` 时由 `getopt -> gettext` 读取 `os.environ`（`LANGUAGE` 等 locale 变量，不读密钥）。 | **已修复并复验通过**（改用无 `gettext` 纯 Python 选项解析循环；全 30 组正常/帮助/错误/边界 CLI 路径在 `_StrictNoEnv` 下 0 次访问 `os.environ`） |

---

## 三、分域对抗审查最终核查详情

| 审查域 | 结论 | 实测覆盖与核查结果 |
| :--- | :---: | :--- |
| 1. 四套纯契约校验器（`contracts/extraction_evaluation.py`） | **通过** | 冻结常量与精确键数（9+9 / 7+10 / 19+4 / 29+12+19+5）全缺键/多键/键子类/容器子类拒绝；全部整数字段拒 `bool`、全部布尔字段拒 `0`/`1`；非 ASCII 时间戳、非 UTC 偏移、尾部空白/换行、无效日期、7 位小数秒、大写/错长 SHA-256、孤立代理 `\ud800`/`\udfff` 及 `review_note` 全 ASCII 控制字符（`\x00`/`\t`/`\n`/`\r`/`\x1f`/`\x7f`）与 300/301 边界全拦截；全部双向跨字段不变量闭合严密（`expected_abstain`、`locator` 边界、`accepted_count==0` 必 `content_support_reviewed=False`、`real` 禁 `full_text_fixture`、`mixed` 需 `denominator_total>=2`、`reviewed_at < executed_at` 1 微秒即拒、早停序列不变量、`expected_abstain=False` 非 `accepted` 必为 `False`、`rates_bps` 精确 6 项分母公式与零分母 `None` 强制校验、`gate_assessment` 排序/去重/不可自动闭门）；零入参修改且 `ContractError` 零回显金丝雀。 |
| 2. 复核器、评测器与 Markdown 渲染器（`pipeline/process/evaluation.py`） | **通过** | 1 字节篡改（`result`/`replay`/`labels`/`support-review`）、全部绑定字段错配（`run_id`/`input_manifest_sha256`/`replay_sha256`/`result_sha256`/`event_id`/`event_version_id`/`raw_item_id`/`content_sha256`/`locator_start`/`locator_end`/`quote_sha256`）、指向 `abstained`/`quarantined`/`model_failed`/`not_attempted` 与越界索引、`reviewed_at` 早于 `executed_at` 1 微秒拒绝与相等放行、双读 TOCTOU 替换防护均通过；精确 1 MiB 通过 / 1 MiB+1 拒绝、>8 MiB 拒绝、重复键/`NaN`/`-Infinity`/坏 UTF-8/深嵌套/非对象 JSON 全拒；UNC 路径及真实 Windows `mklink /J` 实连接点与悬空连接点在全部 4 路输入（`replay`/`result`/`labels`/`support-review`）均被拒绝；4 种 `gate_status` 与 8 项 `blocking_reasons` 组合（含 `accepted_count==0` 提供空 `reviews:[]` 仍停留在 `pending_support_review`、`partially_supported` 与 `contradicted_or_hallucinated`）均精确；`render_extraction_evaluation_markdown` 首步校验契约、零 I/O、零 `os.environ`、确定性输出且零路径/正文/引文/备注泄漏；输入目录树字节与 `mtime_ns` 100% 不变。 |
| 3. CLI 与边界保护（`cli.py` 及既有模块） | **通过** | 纯 Python 标志解析器全面通过 `--flag=value`、重复标志、末尾缺值、`--flag=`、空值、`--replay --help`、`--replay --result`、`--help --unknown`、`--help extra`、`--help=1`、`-h=1`、`-x`、`--`、`--unknown=1` 全部边界测试且全程 **0 次 `os.environ` 读取**；真实子进程 `python -m market_intel` 实测 `verify-support-review` 与 `evaluate-extraction-run`（JSON、Markdown、无 `--support-review`、`--help`、缺参、未知标志、多余位置参数、非法 `--format`、UNC）退出码 `0`/`1`、空 stdout、固定 JSON stderr（`extraction_support_review_invalid` / `extraction_evaluation_invalid`）及零金丝雀/路径/`DEEPSEEK_API_KEY` 泄漏均通过。Batch50 模块与 `src/market_intel/llm/**` 确认未被修改。 |

---

## 四、诚实边界与未验证项

- 本次独立 QA（Round-1 与 Round-2）全程离线运行，未发起任何真实网络请求或真实 DeepSeek API 调用；真实冻结候选回放上的 `--live` 抽取、独立人工标注集、逐条人工证据支持度复核与 `G3` 人工签署仍待后续真实样本证据。
- `gate_assessment.auto_closes_gate` 恒为 `false`，最高状态仅为 `candidate_ready_for_human_gate_signoff`，不构成 `G3` 或 `NLP-02` 自动闭环。

---

## 五、验收交接结论

- **`B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 独立 QA 验收结论：PASS**。
- 可由主控将 `B51-NLP02-EVAL-AND-SUPPORT-REVIEW` 与 `QA-B51` 更新为 `done`，刷新 `docs/ACTIVE_CONTEXT.md`，并安排 Batch51 归档发布（主任务 `NLP-02` 与闸门 `G3` 继续保持未关闭，待真实样本抽取、独立人工标注与支持度人工签署闭环）。
