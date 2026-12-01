# Batch55 独立对抗验收报告（`QA-B55` / `B55-REV02-MATURITY-CALCULATE`）

- **最终验收结论**：**`PASS`（Round-1 独立对抗验收一次通过，零阻塞/高危/中危缺陷；定向 85 项 85 通过 / 0 跳过 / 0 失败 / 0 错误，退出码 `0`；全量 1022 项离线回归 1018 通过 / 4 既有权限跳过 / 0 失败 / 0 错误，退出码 `0`）**
- **验收轮次**：
  - **Round-1（2026-12-01）**：`PASS` — 逐行静态审计全部 Batch55 交付源码与测试，独立编写 12 项高强度对抗测试（`tests/test_batch55_rev02_qa.py`），定向与全量离线回归均以退出码 `0` 全绿通过。
- **被测任务**：`B55-REV02-MATURITY-CALCULATE`（推进 `REV-02`：成熟队列、精确 `Fraction` AR/CAR 与追加式重算账本，面向 `G4`）
- **权威规范与契约**：
  - `docs/contracts/rev02-maturity-ar-car-v0.1.md`（冻结权威契约 `rev02-maturity-ar-car-v0.1`，SHA-256 `f6d47732b6b2d33e1c2aee0500746728cc11ebac1d31537eb1594964968cd82e`）
  - `docs/review-protocol.md` 与 `docs/contracts/rev01-protocol-predictions-v0.1.md`（上游冻结 REV-01 契约）
  - `collaboration/codex/B55-REV02-MATURITY-CALCULATE-task.md`（派发任务单与文件所有权边界）
  - `docs/development-status-plan-20261201-batch55.md`（Codex 开发交接）
- **验收执行方**：独立 QA 子 Agent（`QA-B55`）
- **QA 专属产物（严格守界）**：
  - `tests/test_batch55_rev02_qa.py`（12 个独立对抗测试方法，全面覆盖 33 项导出符号与 6 套契约/子结构精确字段数、严格类型与子类/非 ASCII/价格/收益/零回显、全量双向跨字段不变量、R05 优先级矩阵与防前视、多会话 `H=1/3/5` 手算精确 `Fraction` 与 IEEE 754 `float64` 精度杀手用例及整数 bps 边界、pre-Tx1 零脏库与动态 `clock` 攻击、R06 追加重算链/冲突/分叉/R07 去重计数、SQLite `recursive_triggers=OFF` 下全 12 项 `LOCKED_REVISION_CONTEXT_FIELDS` 触发器阻断、只读独立重算防篡改、Windows 实/悬空 NTFS 连接点 `mklink /J` 与 UNC/URI 特殊字符、四条纯 Python 零 env CLI 及其 1 MiB/2 MiB 精确上限与真实子进程退出码 `0`/`2`/`1`）
  - `docs/verification/batch-55-review.md`（本验收报告）
- **验证隔离条件**：全程 100% 离线执行，剥离 `DEEPSEEK_API_KEY`，零真实网络请求、零真实模型 API 调用、零触碰 `data/live`；全部纯校验器、只读账本接口与四条 CLI 子命令在 `_StrictNoEnv`（0 次 `os.environ` 读取）及阻断 `argparse.ArgumentParser`/`getopt.getopt` 下实测；使用已验证解释器 Python 3.12.14。

---

## 1. 审计范围与受保护路径核验

已逐行审计全部 Batch55 核心交付文件：
1. `src/market_intel/review/maturity.py`（480 行）
2. `src/market_intel/review/calculate.py`（761 行）
3. `src/market_intel/cli.py`（lines 75–76 导入、lines 628–710 `_REVIEW_EVALUATION_COMMANDS` / `_review_evaluation_command`、lines 727–728 `main()` 前置分派；既有命令零改动）
4. `tests/review/test_maturity.py`（400 行，13 项开发测试）
5. `tests/review/test_calculate.py`（590 行，18 项开发测试）

**受保护路径核验（全部干净未触碰）**：
- `src/market_intel/review/__init__.py`、`src/market_intel/review/protocol.py`、`src/market_intel/review/predictions.py` 时间戳与内容保持 Batch54 验收基线不变。
- `docs/contracts/rev02-maturity-ar-car-v0.1.md` SHA-256 精确匹配冻结值 `f6d47732b6b2d33e...`。
- `tests/review/test_protocol.py`、`tests/test_batch54_rev01_qa.py`、`src/market_intel/contracts/**`、`src/market_intel/store/**` 未被 Batch55 改动。
- 独立 QA 仅创建 `tests/test_batch55_rev02_qa.py` 与 `docs/verification/batch-55-review.md`，未修改任何其他文件。

---

## 2. 分域对抗审查结论

| 审查域 | 结论 | 实测详情 |
| :--- | :---: | :--- |
| 1. 导出符号与五套纯契约校验器（`maturity.py` & `calculate.py`） | **PASS** | `maturity.py` 16 项导出符号与 `calculate.py` 17 项导出符号（含 12 项 `LOCKED_REVISION_CONTEXT_FIELDS`）全部精确匹配；精确字段数（`review-market-snapshot/0.1` 16+10+2、`maturity-queue-entry/0.1` 22、`maturity-queue/0.1` 14、`review-result/0.1` 37+8、`review-evaluation-outcome/0.1` 6、`review-results-ledger-verification/0.1` 17）逐键缺省/多余均拒；严格拒绝 `bool` 冒充 `int`、`0/1` 冒充 `bool`、`_DictSub`/`_ListSub`/`_StrSub`/`_IntSub`（含字典键子类与 `manifest_sha256` 子类键）、非 ASCII 数字/ID/日期/时间戳/价格/收益/哈希、前导冗余零价格 `"0010"`、`"0"`/`"0.00"`、`"-0.00000000"`、孤立代理码点 `\ud800`/`\udfff`、控制字符、非公历日期（`2026-02-29`/`2026-02-30`，闰日 `2024-02-29` 通过）；零入参修改、零 `os.environ` 读取、零金丝雀回显；全部双向跨字段不变量通过（`test_01`–`test_04`）。 |
| 2. R05 成熟队列与防前视（`maturity.py`） | **PASS** | 单次只读事务核验 `review-predictions.db`（字节与 `mtime_ns` 零变化，`_StrictNoEnv` 0 次读取）；正确排除未封存记录（`unsealed_predictions_excluded_count`）与晚于 `as_of` 的未来提交（`post_as_of_predictions_excluded_count`）；3 跳更正链 `p_v1 -> p_v2 -> p_v3` 在 3 个 `as_of` 截点实测确认 `superseded_by_prediction_id` 绝不泄露晚于 `as_of` 的未来更正；拒绝未来快照、早于收盘 1us 的 `bar.available_at`、重复快照 ID/六元组作用域、币种/收益类型/复权/合成标志/日历不匹配及 `absolute_return` 附加基准快照；R05 全优先级矩阵（`excluded` > `unavailable` > `pending` > `eligible`，含平盘停牌 K 线排除、`S_2` 开盘缺失放行、`close-close` 首会话开盘缺失放行、`forward_adjusted`/`backward_adjusted` 拆股分红放行、非窗口会话异常不污染、微秒收盘边界 `closes_at - 1us` vs `== closes_at`）全部通过（`test_05`）。 |
| 3. 精确 `Fraction` AR/CAR 与整数 bps 方向命中（`calculate.py`） | **PASS** | 全程零 `float`；`H=1`/`H=3`/`H=5` 下 `ar-car-open-close/0.1` 与 `ar-car-close-close/0.1`（`benchmark_relative` 与 `absolute_return`）手算完全一致；3 段先精确求和再舍入（每段均舍入为 `"0.00000000"` 而 CAR 为 `"0.00000001"`）与正负半偶银行家舍入（杜绝 `"-0.00000000"`）通过；IEEE 754 `float64` 精度杀手用例（`"100000000"` -> `"100000000.00000001"`，$+10^{-16}$ 在 `float` 中塌缩为 `0.0`，在 `Fraction` 下精确判定 `direction_hit=True`）通过；`0 bps` 严格正负（`exact_car == 0` 为 `False`、`±1e-16` 虽显示 `"0.00000000"` 仍为 `True`）及 `±50 bps` 精确边界与死区（`±0.004999999999` 虽显示 `"±0.00500000"` 仍判 `False`）通过；`neutral`/`mixed`/`uncertain` 保留收益且 `direction_hit=None`；`unavailable`/`excluded`（含平盘停牌）均 `segments=[]`、全部收益与命中为 `None`（绝不补 `0`、绝不误判未命中）（`test_06`）。 |
| 4. R06 追加账本、Pre-Tx1 零脏库、触发器与只读重算核验（`calculate.py`） | **PASS** | Pre-Tx1 校验在 19 类非法参数/时钟/缺失与未封存预测/空库重算/动态 `clock` 异常/非 UTC/回退/恶意中置 `-wal` 及 `pending`（`window_not_closed`/`provider_delayed`）场景下均实现零创建 `review-results.db`（`test_07`）；`first_evaluation` -> 幂等重放（保留原 `as_of`/`calculated_at`、零文件改动、拒绝畸形/回退显式时钟）-> `review_result_id_conflict` -> `review_input_already_evaluated` -> `review_first_evaluation_exists` -> `revision_recalculation`（`unavailable -> evaluated -> excluded` 三跳链）-> 禁分叉/跨预测/时钟回退，以及合成+真实混存与 R07 同事件家族去重计数全部通过（`test_08`）；外部直连且关闭 `PRAGMA recursive_triggers=OFF` 下双表 `UPDATE`/`DELETE`/`INSERT OR REPLACE`、非法 JSON、列值不一致、双根、分叉、自引用、类型混淆及全部 12 项 `LOCKED_REVISION_CONTEXT_FIELDS` 逐项绕过均被 SQLite 触发器阻断（`test_09`）；只读核验器零改动双库字节/`mtime_ns` 且零 env，在重算 `result_sha256` 后仍通过独立重算检出 `car`/`direction_hit`/`target_return`/`segments`/`overlap_event_family_ids`/`as_of` 篡改，检出孤立损坏快照、非规范 JSON、重算时钟回退、删触发器、多余表/索引、schema 0、WAL 头 `\x02\x02`、0 字节库及 `-wal`/`-shm`/`-journal` 旁路文件（`sqlite3.connect` 前拦截），并验证空 schema 1 通过及预测账本追加更正不破坏历史结果核验（`test_10`）。 |
| 5. Windows 路径安全与纯 Python 零 Env CLI（`cli.py`） | **PASS** | UNC（`\\server\share`、`//server/share`）、实/悬空 NTFS 目录连接点（`mklink /J` 覆盖 `review_dir`、`-wal`/`-shm`/`-journal` 旁路文件及 CLI JSON 输入）、`--review-dir` 与输入路径重叠均拦截；含 `#`/`%20`/空格/中文的 URI 特殊字符目录全链路通过（`test_11`）；四条新命令在 `_StrictNoEnv` + 阻断 `argparse.ArgumentParser`/`getopt.getopt` 下全路径（成功/失败/`--help`/`-h`/退出码 `2`）0 次 `os.environ` 读取；精确验证 1 MiB（`1048576` 过 / `+1` 拒）与 2 MiB（`2097152` 过 / `+1` 拒）、UTF-8 BOM、非法 UTF-8、重复键、`NaN`/`±Infinity`、2500 层嵌套 JSON 递归炸弹、顶层类型错误、`--flag=value`、`--flag=`、重复 flag、`--flag --help`、`--help --unknown`、多余位置参数及零金丝雀 stderr；真实 `python -X utf8 -m market_intel` 子进程实测全部 4 命令退出码 `0` / `2`（零写库）/ `1` 及 `revision_recalculation` 全通过（`test_12`）。 |

---

## 3. 缺陷与非阻塞观察

- **阻塞 / 高危 / 中危缺陷**：**0 项**。
- **非阻塞轻微观察（符合冻结契约，不构成缺陷）**：
  1. **顶层 `--help` 子命令列表**：`src/market_intel/cli.py:936-949` 为 Batch49–Batch54 前置分派命令添加了 `argparse` 子命令帮助条目，而 Batch55 新增的 4 条命令仅位于 `_REVIEW_EVALUATION_COMMANDS` 与 `main()` 前置分派（`cli.py:628-728`）。单命令 `<cmd> --help` / `-h` 均工作正常且 0 次 `os.environ` 读取，完全满足冻结契约 §6；是否补齐顶层 `--help` 列表条目属后续可选展示优化。
  2. **单腿快照缺失与 `unavailable`/`excluded` 互斥的收敛处理**：当某条预测两条必需腿中一腿缺快照/覆盖不足（`*_snapshot_missing`）而另一腿含结构性异常时，`maturity.py:384-386` 收敛返回 `pending`（仅保留待定原因码）以严格遵守契约 §2.2（`unavailable`/`excluded` 禁止携带 `*_snapshot_missing`），且写库入口 `evaluate_and_record_prediction` 对已收盘窗口缺少/覆盖不足快照直接报 `review_evaluation_invalid`。该处理逻辑自洽、与契约一致。

---

## 4. 实际执行命令与真实测试结果

全部命令均使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，100% 离线执行、零真实网络与模型请求、零触碰 `data/live`：

1. **定向回归（独立 QA `test_batch55_rev02_qa` 12 项 + 作者 `tests.review.test_maturity` 13 项 & `tests.review.test_calculate` 18 项 + Batch54 `tests.review.test_protocol` 17 项 & `test_batch54_rev01_qa` 13 项 + 既有 `test_abnormal_return` 6 项 & `test_market_snapshot` 6 项）**：
   ```powershell
   $py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:PYTHONPATH = "src;tests"
   & $py -X utf8 -m unittest test_batch55_rev02_qa tests.review.test_maturity tests.review.test_calculate tests.review.test_protocol test_batch54_rev01_qa test_abnormal_return test_market_snapshot -v
   ```
   - **真实结果**：`Ran 85 tests in 18.474s — OK`（**85 通过，0 跳过，0 失败，0 错误**，退出码 **`0`**）。

2. **全量离线回归（`./scripts/dev.ps1 test`）**：
   ```powershell
   Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
   $env:MARKET_INTEL_PYTHON = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **真实结果**：`Ran 1022 tests in 301.090s — OK (skipped=4)`（**1018 通过，4 既有 Windows `os.symlink` 权限跳过，0 失败，0 错误**，退出码 **`0`**）。

---

## 5. 诚实未验证项（显式声明）

1. **授权真实行情数据源与研究有效性**：本批全部验证基于离线合成行情快照与确定性契约测试，不代表授权真实行情已接入或模型预测研究有效性已验证（留待后续行情接入与统计评估批次）。
2. **Windows 原生符号链接权限**：当前非提权 Windows 会话无 `SeCreateSymbolicLinkPrivilege`，既有 4 项 `os.symlink` 测试跳过；本批已通过 `mklink /J` 对 Windows 实/悬空 NTFS 目录连接点在 `review_dir`、`-wal`/`-shm`/`-journal` 旁路文件与 CLI 输入文件上完成等价实测。
3. **跨平台（Linux/macOS）文件系统与多进程高并发写锁**：本次在单机 Windows NTFS 环境完成，未在 POSIX 文件系统或多进程高并发竞争场景实测。

---

## 6. 最终判定

- **`B55-REV02-MATURITY-CALCULATE` 独立 QA Round-1 最终验收结论：`PASS`**。
- 完全满足 `docs/contracts/rev02-maturity-ar-car-v0.1.md`、`docs/review-protocol.md` 与 `docs/contracts/rev01-protocol-predictions-v0.1.md` 的全部功能、双向契约不变量、R05 成熟队列优先级与防前视、精确 `Fraction` AR/CAR 与整数 bps 判定、R06 追加重算账本与触发器、只读独立重算核验及纯 Python 零 env CLI 安全边界要求，零阻塞缺陷；可由主控推进 `B55-REV02-MATURITY-CALCULATE`、`QA-B55` 及 `REV-02` 状态结算。
