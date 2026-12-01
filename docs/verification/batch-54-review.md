# Batch54 独立对抗验收报告（`QA-B54` / `B54-REV01-PROTOCOL-PREDICTIONS`）

- **最终验收结论**：**`PASS`（Round-2 独立复验通过，零剩余阻塞/高危/中危缺陷；定向 57 项 57 通过 / 0 跳过 / 0 失败 / 0 错误，退出码 `0`；全量 979 项离线回归 975 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **验收轮次**：
  - **Round-1（2026-11-30）**：`FAIL` — 独立对抗检出 1 项 Medium-High 阻塞缺陷 `DEFECT-B54-01`（显式 `committed_at` 未在 Phase-1 前校验）并打回最小修复（`B54-FIX`）。
  - **Round-2（2026-11-30）**：`PASS` — 逐行复核 `src/market_intel/review/predictions.py:258-348` 修复并加固动态 `clock` 回归用例，定向与全量离线回归全部通过。
- **被测任务**：`B54-REV01-PROTOCOL-PREDICTIONS`（推进 `REV-01`：冻结判断与评价协议，面向 `G4`）
- **权威规范与契约**：
  - `docs/review-protocol.md`（冻结规范）
  - `docs/contracts/rev01-protocol-predictions-v0.1.md`（冻结权威契约 `rev01-protocol-predictions-v0.1`）
  - `collaboration/codex/B54-REV01-PROTOCOL-PREDICTIONS-task.md`（派发任务单）
- **验收执行方**：独立 QA 子 Agent（`QA-B54`）
- **QA 专属产物（严格守界）**：
  - `tests/test_batch54_rev01_qa.py`（13 个独立对抗测试方法，覆盖五套纯契约校验器、R04 窗口规划、全 10 项锁定上下文触发器、两阶段提交/崩溃恢复/追加更正链、`DEFECT-B54-01` 三类失败模式与动态 `clock` 异常/回退、只读防篡改预检、路径安全与三条纯 Python CLI）
  - `docs/verification/batch-54-review.md`（本验收报告）
- **验证隔离条件**：全程离线执行，剥离 `DEEPSEEK_API_KEY`，零真实网络请求、零真实模型 API 调用；全部只读接口与三条 CLI 子命令在 `_StrictNoEnv`（0 次 `os.environ` 读取）及阻断 `argparse.ArgumentParser`/`getopt.getopt` 下实测；使用已验证解释器 Python 3.12.14。

---

## 1. 审计范围与文件所有权边界核验

已逐行审计全部 Batch54（含 `B54-FIX`）交付文件：
1. `src/market_intel/review/__init__.py`（1 行）
2. `src/market_intel/review/protocol.py`（416 行）
3. `src/market_intel/review/predictions.py`（452 行；Round-2 逐行核查 lines 258–348 最小修复）
4. `src/market_intel/cli.py`（`_read_review_input`、`_review_protocol_command` 及 `main()` 前置分派，lines 555–642 与 859–861）
5. `tests/review/test_protocol.py`（618 行，17 项开发测试，含 `B54-FIX` 新增的 2 项显式 `committed_at` 回归测试）

**受保护路径核验（Round-1 & Round-2 均核验通过）**：
- `B54-FIX` 仅改动 `src/market_intel/review/predictions.py` 与 `tests/review/test_protocol.py`。
- `src/market_intel/review/protocol.py`、`src/market_intel/cli.py`、`src/market_intel/review/__init__.py`、`src/market_intel/store/**`、`src/market_intel/contracts/**`、`src/market_intel/llm/**`、`src/market_intel/pipeline/**`、`src/market_intel/ops/**`、`src/market_intel/report/**` 以及冻结文档 `docs/review-protocol.md`、`docs/contracts/rev01-protocol-predictions-v0.1.md` 均未被 `B54-FIX` 触碰（且受保护路径在整个 Batch54 期间均零修改）。
- 独立 QA 仅写入 `tests/test_batch54_rev01_qa.py` 与 `docs/verification/batch-54-review.md`，未触碰 `src/**`、`docs/review-protocol.md`、`docs/contracts/**`、`collaboration/**` 或 `tests/review/**`。

---

## 2. 缺陷跟踪与 Round-2 闭环核查

| 编号 | 严重级别 | 定位 | Round-1 问题摘要 | Round-2 复核与闭环状态 |
| :--- | :---: | :--- | :--- | :---: |
| **`DEFECT-B54-01`** | **Medium-High（阻塞）** | `src/market_intel/review/predictions.py:258-348` | Round-1 中显式 `committed_at` 未在建目录与 Phase-1（`Tx1`）前校验，且 `_seal_time` 将非法语法/类型显式 `committed_at` 错报为 `prediction_clock_regressed`，导致：(1) 新建账本传入 `"GARBAGE"`/`+08:00`/`12345`/`_StrSub` 或 `< created_at` 时先行创建 `review-predictions.db` 并落盘未封存行（`all_sealed=False`）；(2) 已封存预测传入 `--committed-at GARBAGE` 在 `Tx1` 提前返回，静默退出 `0`；(3) 更正预测传入非法/回退 `--committed-at` 在 `Tx1` 永久占用 `UNIQUE(predecessor_id)`，锁死同族后续合法更正。 | **已修复并复验闭环**：新增 `_parse_commit_time` 统一将语法/类型错误映射为 `prediction_clock_invalid`；显式 `committed_at` 在 `root.mkdir` 与 `Tx1` 前完成语法与 `>= created_at` 校验（杜绝建脏库、杜绝已封存静默成功）；在 `Tx1` `_insert_prediction` 前校验 `explicit_moment >= parent.committed_at`（杜绝锁死 `predecessor_id` 槽位）；动态 `clock` 回调仍严格留在 `Tx2`（`Tx1` 落盘后采样）且对非 UTC `datetime`/畸形串/`str` 子类/异常抛 `prediction_clock_invalid`、对回退 UTC `datetime` 抛 `prediction_clock_regressed`。`test_07`、`test_08a`/`test_08b`/`test_08c` 及作者测试全部通过。 |

---

## 3. 分域对抗审查最终结论

| 审查域 | 最终结论 | 实测详情 |
| :--- | :---: | :--- |
| 1. 五套纯契约校验器（`src/market_intel/review/protocol.py`） | **PASS** | 全部 14 项冻结常量精确一致；7 套结构字段数（20 / 7+4 / 26 / 4 / 17 / 14 / 5）缺键/多键均拒；严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`_IntSub`/`_DictSub`/`_ListSub`/`_StrSub`（含字典键子类）、非 ASCII 数字/ID/时间戳、首尾空白与路径穿越时区、非公历日期（`2026-02-29`/`2026-02-30`，闰日 `2024-02-29` 通过）、大写 SHA-256、孤立代理码点 `\ud800`/`\udfff`、ASCII 控制字符及超长文本；全部双向跨字段不变量、`Asia/Shanghai` 跨 UTC 午夜边界、`America/New_York` 夏令时切换、9999 年时区溢出防护、`500`/`501` 会话上限、零入参修改及 `ContractError` 零金丝雀回显全部通过（`test_01`–`test_04`）。 |
| 2. R04 窗口规划器（`plan_evaluation_window`） | **PASS** | 严格复现 R04（`09:29+08` 生成、`09:31+08` 提交跳过 `09:30+08` 当日开盘、`excluded_pre_commit_sessions_count == 1`）；微秒边界（`opens_at - 1us` 纳入，`== opens_at` 及 `.000000Z` 排除）、`committed_at < created_at` 拒绝、开盘/收盘双协议、`benchmark_relative`/`absolute_return`、全部跨对象绑定（含 `protocol.created_at > prediction.created_at` 与 `is_synthetic` 混用）、日历不足返回 `pending_insufficient_calendar`、全 5 种方向 `scoring_bucket` 映射及零入参修改均通过（`test_05`）。 |
| 3. 追加式 SQLite 账本、触发器与只读核验（`src/market_intel/review/predictions.py`） | **PASS** | 外部直连且关闭 `recursive_triggers` 下四表 `UPDATE`/`DELETE`/`INSERT OR REPLACE`、重复根、分叉、未封存前驱、R05 同 `protocol_id` 混用开收盘规则、以及全 10 项 `LOCKED_CORRECTION_CONTEXT_FIELDS` 逐项绕过在 Python 与 SQLite 触发器双层均被阻断（`test_06`）；Tx1/Tx2 崩溃恢复、动态 `clock` 异常/非 UTC/畸形串/回退防护、幂等重试、多跳更正链 `v1->v2->v3`、R07 同事件家族去重计数通过（`test_07`）；显式 `committed_at` 全部三类边界（新建/已封存/更正）在 Round-2 全部通过（`test_08a`/`test_08b`/`test_08c`）；只读核验器检出删/改触发器、多余表/索引、篡改载荷/回执哈希、非规范 JSON、`committed_at < created_at`、子晚于父回退、WAL 头 `\x02\x02`、`-wal`/`-shm`/`-journal` 旁路文件及悬空 NTFS 连接点（在 `sqlite3.connect` 前拦截）、空 schema 1 通过而 0 字节与 schema 0 拒绝，字节与 `mtime_ns` 零变化且 `_StrictNoEnv` 0 次读取（`test_09`）；UNC、实/悬空 NTFS 连接点、`..` 穿透、URI 特殊字符 `#`/`%` 路径与输入目录重叠拦截均通过（`test_10`）。 |
| 4. 纯 Python CLI（`src/market_intel/cli.py`） | **PASS** | 三条子命令均在 `main()` 前置分派，零 `argparse`/零 `getopt`，`_StrictNoEnv` 下全路径（成功/失败/`--help`/`-h`）0 次 `os.environ` 读取；`--flag=value`、缺值、空值、`--flag --help`、`--help --unknown`、未知短/长参数、额外位置参数、已封存 `--committed-at GARBAGE` 均返回安全 JSON 与退出码 `1` 且零金丝雀回显；1 MiB 上限精确边界（+1 字节拒）、UTF-8 BOM、重复 JSON 键、`NaN`/`Infinity` 与真实子进程退出码均通过（`test_08b`, `test_11`）。 |

**非阻塞轻微观察（符合冻结契约，不构成缺陷）**：
- `validate_prediction_ledger_verification` 按冻结契约 §1.5 校验 `1 <= event_families_count <= predictions_count`。由于 `event_family_id` 属于 10 项锁定上下文字段，实际合法账本还满足更强关系 `event_families_count <= prediction_families_count`；当前实现严格遵循冻结契约，无违反。

---

## 4. 两轮实际执行命令与真实测试结果

全部命令均使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY` 执行，全程离线、零真实网络请求、零真实模型 API 调用：

### 4.1 Round-1（初审：FAIL — 检出 `DEFECT-B54-01`）
1. **定向回归**：`Ran 55 tests in 7.616s — FAILED (failures=8)`，退出码 **`1`**（52 通过，3 项 QA 方法 `test_08a`/`test_08b`/`test_08c` 共 8 处断言复现 `DEFECT-B54-01`）。
2. **全量离线回归（`./scripts/dev.ps1 test`）**：`Ran 977 tests in 316.673s — FAILED (failures=8, skipped=4)`，退出码 **`1`**（既有 964 项 0 回归，仅 8 处 `DEFECT-B54-01` 断言失败）。

### 4.2 Round-2（`B54-FIX` 修复后独立复验：PASS — 全部清零）
1. **定向回归（独立 QA `test_batch54_rev01_qa` 13 项 + 作者 `tests.review.test_protocol` 17 项 + 既有 `test_prediction_input`/`test_prediction_store`/`test_evaluation_window`/`test_abnormal_return` 27 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest test_batch54_rev01_qa tests.review.test_protocol test_prediction_input test_prediction_store test_evaluation_window test_abnormal_return -v
   ```
   - **真实结果**：`Ran 57 tests in 7.854s — OK`（**57 通过，0 跳过，0 失败，0 错误**，退出码 **`0`**）。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：`Ran 979 tests in 322.499s — OK (skipped=4)`（**975 通过，4 既有 Windows 符号链接权限跳过，0 失败，0 错误**，退出码 **`0`**）。

---

## 5. 诚实未验证项（显式声明）

1. **真实行情接入与真实收益计算**：本批仅冻结评价协议、判断提交账本与 R04 窗口规划，未接入授权行情数据源，也不代表真实收益计算或模型研究有效性已验证（留待 `REV-02` 及后续行情接入任务）。
2. **Windows 原生符号链接权限**：当前非提权 Windows 会话无 `SeCreateSymbolicLinkPrivilege`，既有 4 项 `os.symlink` 测试跳过；本批已通过 `mklink /J` 对 Windows 实/悬空 NTFS 目录连接点在 `review_dir`、`review-predictions.db`、`-wal`/`-shm`/`-journal` 旁路文件、路径穿越及 CLI JSON 输入上完成等价实测。
3. **跨平台（Linux/macOS）文件系统与并发多进程写锁**：本次在单机 Windows NTFS 环境完成，未在 POSIX 文件系统或高并发多进程竞争场景实测。

---

## 6. 最终判定

- **`B54-REV01-PROTOCOL-PREDICTIONS`（含 `B54-FIX`）独立 QA Round-2 最终验收结论：`PASS`**。
- 满足 `docs/review-protocol.md` 与 `docs/contracts/rev01-protocol-predictions-v0.1.md` 全部功能、双向契约不变量、R04 防前视起点、追加不可变账本与安全边界要求，零剩余阻塞缺陷；可由主控推进 `B54-REV01-PROTOCOL-PREDICTIONS` / `QA-B54` 状态结算与 Batch54 发布准备。
