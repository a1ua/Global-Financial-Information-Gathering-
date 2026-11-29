# Batch50 独立验收记录（QA-B50）

- **审查任务**：`QA-B50`（独立对抗审查 `B50-NLP02-EXTRACTION-RUNNER`：三套纯契约校验器 `extraction-proposal/0.1` / `extraction-run-result/0.1` / `extraction-run-verification/0.1`、确定性前缀截断与 Unicode 码点证据绑定、`render_extraction_run_markdown`、`verify_extraction_run_file`、`run_extraction_candidates` 与 CLI 子命令 `run-extraction-candidates` / `verify-extraction-run`）
- **审查日期**：2026-11-29（首轮对抗发现 1 项 High 阻塞缺陷并打回修复；二轮独立复验全部通过）
- **契约版本**：`nlp02-extraction-runner-v0.1`（冻结权威契约 `docs/contracts/nlp02-extraction-runner-v0.1.md`）与派发任务单 `collaboration/codex/B50-NLP02-EXTRACTION-RUNNER-task.md`
- **最终验收结论**：**PASS（二轮复验通过，零剩余阻塞缺陷；定向 135 项 134 通过 / 1 既有权限跳过 / 0 失败 / 0 错误，全量 874 项离线回归 870 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **独立 QA 写入范围（严格守界）**：仅新增并维护 `tests/test_batch50_extraction_runner_qa.py`（19 个独立对抗测试方法，覆盖数百组跨字段绕过、堆叠隔离优先级、边界截断、金丝雀脱敏、实/悬空 NTFS 连接点、严格 ASCII `--max-items` 与真实子进程 CLI 实测）与本验收报告 `docs/verification/batch-50-review.md`；未改动 `src/market_intel/**`、`tests/test_extraction_runner.py`、`docs/contracts/**`、`collaboration/**` 或 `docs/ACTIVE_CONTEXT.md`。

---

## 一、两轮验收历史与实测证据

均使用本机经验证的 Python 3.12.14 解释器，执行前显式剥离 `DEEPSEEK_API_KEY`，零外网请求：
`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

### Round-1（初审：FAIL — 检出 1 项 High 阻塞缺陷 + 1 项 Low 加固观察）

1. **定向回归（18 项独立 QA + 19 项作者测试 + 97 项关联模块）**：
   - 结果：**134 运行 / 132 通过 / 1 跳过 / 1 失败 / 0 错误**，耗时 **25.994s**，退出码 **`1`**。
   - 失败项：`test_live_mode_rejects_dangling_ntfs_junction_isolated_ledger_marker`（复现 Defect #1）。
2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   - 结果：**873 运行 / 868 通过 / 4 跳过 / 1 失败 / 0 错误**，耗时 **188.508s**，退出码 **`1`**。

### Round-2（修复后独立复验：PASS — 全部清零）

核查 Codex 按 `B50-FIX-task.md` 完成的精准修复，确认仅改动两处、无任何副作用，且 `src/market_intel/llm/**`、`docs/contracts/nlp02-extraction-runner-v0.1.md` 与 QA 独占文件均未被修改：
1. `src/market_intel/pipeline/process/extract.py:27, 258`：引入 `from ...ops.backup import _linked`，将 `marker.exists() or marker.is_symlink()` 修复为 `marker.exists() or _linked(marker)`，关闭 Windows 悬空 NTFS 目录连接点绕过。
2. `src/market_intel/cli.py:8, 342-343`：增加 `if re.fullmatch(r"[0-9]+", options["max-items"]) is None: raise ValueError`，收紧 `--max-items` 为严格 ASCII 十进制数字。

独立 QA 同步在 `tests/test_batch50_extraction_runner_qa.py` 中补充了 CLI 悬空连接点验证与 `test_cli_max_items_strict_ascii_digits_and_bounds`（覆盖 `"٥"`、`"1_0"`、`" 5 "`、`"5\n"`、`"+5"`、`"-1"`、`""`、`"0"`、`"11"`、`"1.0"`、`"True"`、5000 位超长数字串及合法边界 `"1"` / `"10"`），重跑全部测试：

1. **定向对抗回归（独立 QA `test_batch50_extraction_runner_qa` 19 项 + 作者 `test_extraction_runner` 19 项 + 相关模块 97 项：`test_batch34_synthetic_extraction`、`test_candidate_snapshot`、`test_candidate_snapshot_artifacts`、`test_deepseek`、`test_llm`）**：
   ```powershell
   $py = 'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe'
   $env:PYTHONPATH = 'src;tests'
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   & $py -X utf8 -m unittest test_batch50_extraction_runner_qa test_extraction_runner test_batch34_synthetic_extraction test_candidate_snapshot test_candidate_snapshot_artifacts test_deepseek test_llm -v
   ```
   - **真实结果**：共运行 **135** 项，**134 项通过、1 项跳过**（既有 Windows `SeCreateSymbolicLinkPrivilege` 权限跳过）、**0 失败、0 错误**，耗时 **26.423s**，退出码 **`0`**。

2. **全量离线回归**：
   ```powershell
   $env:MARKET_INTEL_PYTHON = 'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe'
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   powershell -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：共运行 **874** 项，**870 项通过、4 项跳过**（均为既有 Windows 符号链接权限跳过）、**0 失败、0 错误**，耗时 **182.744s**，退出码 **`0`**。

---

## 二、首轮检出项与二轮闭环状态

| 编号 | 级别 | 定位 | 问题描述 | 闭环状态 |
| :--- | :---: | :--- | :--- | :---: |
| **Defect #1** | **High**（阻塞） | `src/market_intel/pipeline/process/extract.py:258` | 原实现使用 `marker.exists() or marker.is_symlink()` 检查 `workspace/ledger-backup-manifest.json`。在 Windows Python 3.12 上，悬空 NTFS 目录连接点（`mklink /J`）的 `exists()` 与 `is_symlink()` 均为 `False`，导致 `--mode live --live` 绕过 `isolated_ledger_not_live` 守卫并发起实时调用。 | **已修复并复验通过**（改用 `_linked(marker)`；Python API 与 CLI 均返回 `isolated_ledger_not_live`，0 次网络/环境变量读取、0 账本创建） |
| **Obs #1** | **Low**（加固） | `src/market_intel/cli.py:342` | 原实现仅用 `int(options["max-items"])`，会接受非 ASCII 数字（`"٥"`）、下划线（`"1_0"`）及首尾空白（`" 5 "`）。 | **已加固并复验通过**（改用 `re.fullmatch(r"[0-9]+", ...)`；12 组非法输入全拒且不触碰 `os.environ`） |

---

## 三、三大对抗审查域最终核查详情

| 审查域 | 结论 | 实测覆盖与核查结果 |
| :--- | :---: | :--- |
| 1. 三套纯契约校验器（`contracts/extraction_runner.py`） | **通过** | 精确验证 21 字段（`proposal`）、27+15 字段（`run_result` + `results[i]`）、20 字段（`verification`）的逐键缺失/多余键、`dict`/`list`/`str` 子类、所有整数字段拒绝 `bool`、所有布尔字段拒绝 `0`/`1`、非 ASCII 时间戳（`٢٠٢٦-...`）、尾部换行、大写 SHA-256/ID、孤立代理码点 `\ud800` 及所有控制字符；全部双向跨字段不变量闭合严密（含 `end-start==len(quote)`、非合成禁 `full_text_fixture`、`metadata_only` 全部 7 项双向绑定、`mode="live"` 全缓存命中 `live_called==False` vs 缓存未命中/`model_failed` 时 `live_called==True`、早停序列、`counts` 精确对齐、`proposal` 与父条目 5 项元数据绑定、`locator.end <= input_char_count`、`mixed` 需 `selected_count >= 2`、`reason_codes` 精确派生排序去重）；零入参修改且 `ContractError` 零回显金丝雀值。 |
| 2. 证据绑定、前缀截断、Markdown 渲染与只读复核（`pipeline/process/evidence.py`） | **通过** | `truncate_source_text` 精确通过 1500/1501 ASCII、1000/1001 3 字节 CJK（3000/3003 字节）、750/751 4 字节 emoji（3000/3004 字节）及混合 3000/3001 字节边界、孤立代理拒绝与零偏移漂移验证；在多违规并存堆叠场景下验证全部 10 项 `QUARANTINE_REASON_CODES` 严格按契约第 4 节固定顺序触发；覆盖重叠子串歧义（`"aa"`/`"aba"`/`"😀😀"`）、`metadata_only` 正文编造隔离、`abstain` 一致性、`""`/`"   "` 实体代码归 `None` 后重复实体检出、大小写不敏感实体落地与全控制字符拦截；`render_extraction_run_markdown` 首步校验契约、零 I/O/零 `os.environ`、完全中和 `<script>`、`[x](javascript:...)`、`|`/`#`/`*`/`_`/`~`/`` ` ``/`\r\n`；`verify_extraction_run_file` 严格只读（全目录树字节与 `mtime_ns` 零变化、零 `os.environ`）、拒绝 >8 MiB、重复 JSON 键、`NaN`/`Infinity`/`-Infinity`、UNC 与实/悬空 NTFS 连接点，准确检出全部 11 类篡改向量（含 `metadata_only` 标题前缀子串冒充完整标题、非唯一引文与条目重排）并接受合法早停结果。 |
| 3. 运行器、实时安全守卫与 CLI（`pipeline/process/extract.py`、`cli.py`） | **通过** | `mock` 模式与 `verify-extraction-run`（含 `--help`、成功与失败路径）全程 0 次访问 `os.environ`；`mock` 模式拒绝 `allow_live`/`allow_synthetic_live`/非 `bool`/越界 `max_items`/`DeepSeekTransport` 注入；`live` 模式在空回放与非空回放上强制检查 `allow_live`、密钥缺失/非法、非 `DeepSeekTransport` 与常规/实连接点/悬空 NTFS 连接点隔离标记（`isolated_ledger_not_live`）；混合回放按选定前缀在首次 API 调用前阻断未授权合成样本；金丝雀 `DEEPSEEK_API_KEY`（合法、非法格式、恶意 fake transport 字面回显、JSON `\uXXXX` 转义回显及弃权原因回显）在 stdout/stderr/JSON/Markdown/`--output`/`llm-state.db` 中均零泄漏；`replay_dir` 与工作区既有 `market.db` 100% 字节与 `mtime_ns` 未变更；`--output` 独占原子发布拒绝已存在文件/重叠路径/缺父目录并在 `os.link` 竞态失败时不留残留 `.tmp`；`--max-items` 严格仅接受 ASCII 十进制整数 `1..10`；真实子进程 CLI 退出码 `0`/`2`/`1` 准确。 |

---

## 四、诚实边界与未验证项

- 本次独立 QA（Round-1 与 Round-2）全程离线执行，真实网络套接字与 `DeepSeekTransport` 默认 opener 均被严格打桩阻断，未发起任何真实 DeepSeek 外部 API 调用。
- `exact_quote_match` 与 `structurally_valid` 仅证明结构合规、`storage_policy` 约束与 Unicode 码点字面匹配，**不证明语义准确性或引文对结论的充分支持**（`content_support_reviewed` 恒为 `false`）。
- 面向 `NLP-02` / `G3` 完整闭环仍待后续完成：
  1. 独立标注开发集/验证集上的抽取语义准确率评测；
  2. 人工引文支持度抽检；
  3. 在冻结真实候选回放上的受控 `--live` 实网抽取复核。

---

## 五、验收交接结论

- **`B50-NLP02-EXTRACTION-RUNNER` 独立 QA 验收结论：PASS**。
- 可由主控将 `B50-NLP02-EXTRACTION-RUNNER` 与 `QA-B50` 更新为 `done`，刷新 `docs/ACTIVE_CONTEXT.md`，并安排 Batch50 归档发布（主任务 `NLP-02` 与闸门 `G3` 继续保持未关闭，待后续独立标注评测与人工支持度抽检完成）。
