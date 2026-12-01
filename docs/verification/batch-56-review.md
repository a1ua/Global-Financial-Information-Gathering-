# Batch56 独立对抗验收报告（`QA-B56` / `B56-REV03-WEEKLY-SUMMARY`）

- **最终验收结论**：**`PASS`（Round-1 独立对抗验收一次通过，零阻塞/高危/中危缺陷；定向 109 项 109 通过 / 0 跳过 / 0 失败 / 0 错误，退出码 `0`；全量 1053 项离线回归 1049 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **验收轮次**：
  - **Round-1（2026-12-01）**：`PASS` — 逐行静态审计全部 Batch56 交付源码、测试及合成周报样例，独立编写 11 项高强度对抗测试（`tests/test_batch56_rev03_qa.py`），定向与全量离线回归均以退出码 `0` 全绿通过。
- **被测任务**：`B56-REV03-WEEKLY-SUMMARY`（推进 `REV-03`：周度样本汇总、R07 独立事件家族去重、精确 `Fraction` R-7 分位数 CAR 分布与整数 bps 比率、纯内存安全 HTML/Markdown 双渲染、原子非覆盖归档、只读重渲染/账本复核与三条纯 Python 零 env CLI，闭环 `G4` 评价层代码）
- **权威规范与契约**：
  - `docs/contracts/rev03-weekly-summary-v0.1.md`（冻结权威契约 `rev03-weekly-summary-v0.1`，SHA-256 `ec1b6e615986bd4822b85bff993b0af55fd10b10face29f14332226da1604383`）
  - `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md`、`docs/contracts/rev02-maturity-ar-car-v0.1.md`（上游冻结 REV-01 / REV-02 契约）
  - `collaboration/codex/B56-REV03-WEEKLY-SUMMARY-task.md`（派发任务单与文件所有权边界）
  - `docs/development-status-plan-20261201-batch56.md`（Codex 开发交接）
- **验收执行方**：独立 QA 子 Agent（`QA-B56`）
- **QA 专属产物（严格守界）**：
  - `tests/test_batch56_rev03_qa.py`（11 个独立对抗测试方法，全面覆盖 8 项冻结常量 + 8 项公开函数与 3 套冻结契约精确字段数、严格类型与子类/非 ASCII/保留设备名/孤立代理码点/控制字符/零回显、全量双向跨字段不变量、R07 5 标的 × 2 窗口并集去重与多协议严格隔离、精确 `Fraction` R-7 分位数 `n=0..6` 与整数 bps 银行家舍入及零分母 `None`、防前视 3 跳家族更正链/跨周更正/R06 重算截断与 `America/New_York` DST 切换、双账本只读安全与 WAL/旁路/悬空 NTFS 连接点预检拦截、HTML/Markdown 注入与凭证脱敏及置信度非胜率计数渲染、原子非覆盖发布 pre-write/动态 `clock`/staging 清理、只读归档核验重渲染一致性/篡改/JSON 炸弹/NTFS 连接点/账本漂移、独立审计 `docs/review-samples/synthetic-weekly-review-demo/` 及三条零 env 纯 Python CLI 与真实子进程退出码 `0`/`1`）
  - `docs/verification/batch-56-review.md`（本验收报告）
- **验证隔离条件**：全程 100% 离线执行，剥离 `DEEPSEEK_API_KEY`，零真实网络请求、零真实模型 API 调用、零触碰 `data/live`；全部纯契约校验器、双渲染器、只读汇总/归档核验接口及三条 CLI 子命令均在 `_StrictNoEnv`（0 次 `os.environ` 读取）及阻断 `argparse.ArgumentParser`/`getopt.getopt` 下实测；使用已验证解释器 Python 3.12.14。

---

## 1. 审计范围与受保护路径核验

已逐行审计全部 Batch56 核心交付文件：
1. `src/market_intel/review/summary.py`（982 行）
2. `src/market_intel/cli.py`（lines 712–804 `_WEEKLY_REVIEW_COMMANDS` / `_weekly_review_command`、lines 824–825 `main()` 前置分派；既有命令零改动）
3. `tests/review/test_summary.py`（656 行，20 项开发测试）
4. `docs/review-samples/synthetic-weekly-review-demo/`（精确 4 文件：`manifest.json` 1050B、`summary.json` 6934B、`report.md` 5563B、`report.html` 8285B）

**受保护路径核验（全部干净未触碰）**：
- `src/market_intel/review/__init__.py`、`src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py`、`src/market_intel/review/maturity.py`、`src/market_intel/review/calculate.py` 保持 Batch54/Batch55 验收基线完全不变。
- `docs/contracts/rev03-weekly-summary-v0.1.md` SHA-256 精确匹配冻结值 `ec1b6e615986bd4822b85bff993b0af55fd10b10face29f14332226da1604383`。
- `src/market_intel/contracts/**`、`src/market_intel/store/**`、`src/market_intel/report/**`、`tests/review/test_{protocol,maturity,calculate}.py`、`tests/test_batch54_rev01_qa.py`、`tests/test_batch55_rev02_qa.py` 未被 Batch56 改动。
- 任务板状态符合边界：`B56-REV03-WEEKLY-SUMMARY` 为 `review`，`QA-B56` 为 `in_progress`，主任务 `REV-03` 保持 `planned`。
- 独立 QA 仅创建 `tests/test_batch56_rev03_qa.py` 与 `docs/verification/batch-56-review.md`，未修改任何其他文件。

---

## 2. 分域对抗审查结论

| 审查域 | 结论 | 实测详情 |
| :--- | :---: | :--- |
| 1. 导出符号与三套纯契约校验器（`summary.py`） | **PASS** | 8 项冻结常量与 8 项公开函数全部精确导出；精确字段数（`weekly-review-summary/0.1` 35 顶层 + 5 `disclosures` + 36 `buckets[i]` + 3 `confidence_counts` + 7 `car_distribution` + 25 `trace_records[j]`；`weekly-review-manifest/0.1` 17 顶层 + 3×3 `artifacts`；`weekly-review-verification/0.1` 12 顶层）逐键缺省/多余均拒；严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`_DictSub`/`_ListSub`/`_StrSub`/`_IntSub`（含字典键子类）、非 ASCII 日期/时间戳/ID/收益/哈希、非星期一 `week_monday`、`9999-12-27` 溢出、错配 `week_sunday`、带空白/遍历/非法 `display_timezone`、`"-0.00000000"`、孤立代理码点 `\ud800`、控制字符 `\x07`/`\x7f`、超长/空白 `non_claims` 及全部 22 类 Windows 保留设备名（`CON`/`PRN`/`AUX`/`NUL`/`COM1..9`/`LPT1..9` 及带扩展名变体）；零入参修改、零 `os.environ` 读取、零金丝雀回显；全部双向跨字段不变量（顶层与分桶全量重算、事件家族并集、替代互斥、`results_ledger_present=False`、`revision_policy="first_evaluation_only"`、空周双向标志、`disclosures` 固定与条件声明、自校验摘要）全部通过（`test_01`–`test_02`）。 |
| 2. R07 并集去重、多协议严格隔离与精确 `Fraction` 算术 | **PASS** | R07 同一事件 5 标的 × 2 窗口 = 10 条预测跨多协议分桶实测：`total_predictions=10`、`complete_predictions=10`、各桶 `independent_event_families=1`，而顶层并集去重 `independent_event_families=1`（绝不误加为 10）、顶层不输出跨桶 CAR 或命中率且含 R07 重叠披露；跨 `CNY`/`USD`、`price_return`/`total_return`、`open-close`/`close-close`、`benchmark_relative`/`absolute_return`、`is_synthetic=True`/`False` 严格按 `evaluation_protocol_sha256` 分桶零混算；精确 `Fraction` R-7 线性插值分位数在 `n=0,1,2,3,4,5,6` 全部与手算一致（含负半偶舍入 `[-1e-8, 0]` 中位数/均值收敛为 `"0.00000000"` 绝不输出 `"-0.00000000"`）；精确整数 bps 银行家舍入（`1/8=1250`、`1/3=3333`、`2/3=6667`、`1/20000 -> 0`、`3/20000 -> 2`、`5/20000 -> 2`）与零分母严格返回 `None` 全部通过（`test_03`–`test_04`）。 |
| 3. 防前视、家族更正链、R06 修订策略、DST 时区与双账本只读安全 | **PASS** | 3 跳家族更正链 `v1 -> v2 -> v3` 在三个截点实测均无未来更正泄露且无重复计数，跨周更正（上周日 -> 本周一）及未封存/未来提交排除准确；R06 评价链（`first_evaluation` 于 `T1`、`revision_recalculation` 于 `T2`）在 `T1..T2` 间绝不泄露 `T2`，在 `>= T2` 下 `latest_as_of` 与 `first_evaluation_only` 行为完全符合契约；`America/New_York` 2026-11-01 秋季夏令时回退（EDT `-04` -> EST `-05`）周一/周日精确微秒边界通过；无 `review-results.db` 时 `results_ledger_present=False` 且准确区分 `window_not_closed` 与 `awaiting_evaluation`；双库读写前后字节与 `mtime_ns` 零变化、`_StrictNoEnv` 零读取；`-wal`/`-shm`/`-journal` 旁路、损坏 SQLite 与悬空 NTFS 连接点（`mklink /J`）均在 `sqlite3.connect` 前 fail-closed 拒收（`test_05`–`test_06`）。 |
| 4. 安全双渲染、原子非覆盖发布、只读归档核验与合成样例审计 | **PASS** | HTML/Markdown 渲染纯内存、零 `os.environ`、确定性 LF（无 `\r`），完整渲染全部非因果/非有效性/未校准置信度披露，置信度仅以 `confidence_{low,medium,high}_count` 展示且绝无 `%` 胜率误导；注入 `<script>`/`<img>`/`javascript:`/Markdown 表格与标题破坏/bidi `\u202e`/NEL `\u0085` 与 `sk-...`/`Bearer ...`/`api_key=...`/URL 凭据/Windows & POSIX 路径均被严格转义或脱敏且零金丝雀残留（`test_07`）；`publish_weekly_review` 全部 pre-write 校验（11 项非法/回退显式 `generated_at` 与动态 `clock`、保留设备名、Windows 尾随点、路径重叠、UNC）在零创建 `archive_dir` 前拦截，目标已存在（目录/文件/实与悬空 NTFS 连接点）报 `weekly_review_report_exists` 且零改动既有文件，重命名异常时彻底清理 `.staging-*`（`test_08`）；`verify_weekly_review_archive` 严格只读零 env，检出修改 `report.html`/`report.md` 后连带重算 `manifest.json` 哈希的篡改（重渲染逐字节核验拦截）、非规范 JSON、BOM/重复键/`NaN`/`-Infinity`/2500 层递归炸弹/非法 UTF-8/0 字节/`8 MiB + 1`、实与悬空 NTFS 连接点（目录/替换文件/账本目录）及账本漂移（追加未来 `calculated_at > as_of` 重算不影响历史复核，补录 `<= as_of` 评价立即检出漂移）（`test_09`）；独立核验仓库内 `docs/review-samples/synthetic-weekly-review-demo/` 4 文件只读通过，确认全合成标注（`has_synthetic=true`、`has_real=false`、`total_predictions=3`、`independent_event_families=1`）、LF-only 与完整非宣称披露（`test_10`）。 |
| 5. 纯 Python 零 Env CLI（`cli.py`） | **PASS** | `summarize-weekly-review`、`publish-weekly-review`、`verify-weekly-review` 在 `_StrictNoEnv` + 阻断 `argparse.ArgumentParser`/`getopt.getopt` 下全路径（成功/`--help`/`-h`/失败）0 次 `os.environ` 读取；`summarize-weekly-review --format json|markdown|html` 与已发布归档文件逐字节一致；支持 `--display-timezone`、`--revision-policy`、`--generated-at`、`--review-dir` 可选与 `--flag=value` 语法；17 类畸形/重复/未知/缺值/多余位置参数/非 `str` 参数/重名发布/时钟回退均返回退出码 `1`、空 stdout 及安全固定 `reason` JSON stderr（零金丝雀与路径回显）；真实 `python -X utf8 -m market_intel` 子进程实测全部三条命令退出码 `0` 与 `1` 全通过（`test_11`）。 |

---

## 3. 缺陷与非阻塞观察

- **阻塞 / 高危 / 中危缺陷**：**0 项**。
- **非阻塞轻微观察（符合冻结契约，不构成缺陷）**：
  1. **顶层 `--help` 子命令列表**：与 Batch55 一致，`src/market_intel/cli.py:712-825` 将 Batch56 新增的 3 条子命令置于 `main()` 前置纯 Python 分派，未在下方 `argparse` 顶层 `--help` 列表中重复声明。各子命令 `<cmd> --help` / `-h` 均正常工作且 0 次 `os.environ` 读取，完全满足冻结契约 §5；是否补齐顶层 `--help` 列表属后续可选展示优化。
  2. **纯校验器 `adjustment_method` 与 `*_unadjusted_corporate_action` 组合**：独立调用 `validate_weekly_review_summary` 时未额外禁止 `bucket["adjustment_method"] != "unadjusted"` 下存在 `*_unadjusted_corporate_action` 原因码；当通过 `verify_weekly_review_archive(..., review_dir=...)` 关联账本复核时，上游 `maturity.py` 会在全量重算阶段强制阻断。该细项不在冻结契约 §3.1 强制约束范围内。

---

## 4. 实际执行命令与真实测试结果

全部命令均使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，100% 离线执行、零真实网络与模型请求、零触碰 `data/live`：

1. **定向回归（独立 QA `test_batch56_rev03_qa` 11 项 + 作者 `tests.review.test_summary` 20 项 + 上游 `tests.review.test_calculate` 18 项、`tests.review.test_maturity` 13 项、`tests.review.test_protocol` 17 项 + `test_batch55_rev02_qa` 12 项 + `test_batch54_rev01_qa` 13 项 + 既有 `test_weekly_review` 5 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest test_batch56_rev03_qa tests.review.test_summary tests.review.test_calculate tests.review.test_maturity tests.review.test_protocol test_batch55_rev02_qa test_batch54_rev01_qa test_weekly_review -v
   ```
   - **真实结果**：`Ran 109 tests in 39.205s — OK`（**109 通过，0 跳过，0 失败，0 错误**，退出码 **`0`**）。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：`Ran 1053 tests in 293.657s — OK (skipped=4)`（**1049 通过，4 既有 Windows `os.symlink` 权限跳过，0 失败，0 错误**，退出码 **`0`**）。

---

## 5. 诚实未验证项（显式声明）

1. **授权真实行情数据源与研究有效性**：本批全部验证及仓库内 `docs/review-samples/synthetic-weekly-review-demo/` 均基于离线合成双账本与确定性契约测试，不代表授权真实行情已接入或模型预测研究有效性已验证。
2. **Windows 原生符号链接权限**：当前非提权 Windows 会话无 `SeCreateSymbolicLinkPrivilege`，既有 4 项 `os.symlink` 测试跳过；本批已通过 `mklink /J` 对 Windows 实/悬空 NTFS 目录连接点在 `review_dir`、`archive_dir`、报告目录、账本旁路文件及归档文件位置完成等价实测。
3. **跨平台（Linux/macOS）原子非覆盖重命名路径**：`_weekly_rename_noreplace` 在 Linux（`renameat2(..., RENAME_NOREPLACE)`）与 macOS（`renamex_np(..., RENAME_EXCL)`）的 `ctypes` 分支已完成静态审计，本次运行环境为 Windows NTFS，未在 Linux/macOS 实机执行。

---

## 6. 最终判定

- **`B56-REV03-WEEKLY-SUMMARY` 独立 QA Round-1 最终验收结论：`PASS`**。
- 完全满足 `docs/contracts/rev03-weekly-summary-v0.1.md`、`docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md` 与 `docs/contracts/rev02-maturity-ar-car-v0.1.md` 的全部功能、三套冻结契约双向不变量、R07 并集去重与协议隔离、精确 `Fraction` R-7 分位数与整数 bps 算术、防前视与 R06 修订策略、安全双渲染与原子非覆盖归档、只读重渲染/账本核验及纯 Python 零 env CLI 安全边界要求，零阻塞缺陷；可由主控推进 `B56-REV03-WEEKLY-SUMMARY`、`QA-B56` 及 `REV-03` 状态结算。
