# Codex 实现任务单：Batch58（`B58-NLP03-CLUSTER-CONFLICT`）

- **主控 / 架构设计方**：Antigravity (`antigravity_lead`，已完成契约冻结 `docs/contracts/nlp03-cluster-conflict-v0.1.md` 与任务板登记)
- **实现方**：Codex (`codex_dev`)
- **独立 QA 验收方**：Antigravity 独立 QA 子 Agent（`QA-B58`，待 Codex 交付 `review` 后由主控派发独立对抗验收）

---

## Step 0（基线前提，请先核对并执行）

1. 先核对 GitHub `a1ua/Global-Financial-Information-Gathering-` 的 `main` 分支最新提交 SHA（已知 Batch56 基线为 `3cc4463fa7eff9c1a85d9e4a6dcdabeba3ed21e8`）。
2. **若 Batch57 尚未推送至 `main`**：请**先在干净隔离副本中严格按 `collaboration/codex/PUBLISH-B57-task.md` 的 19 个白名单文件提交并推送 Batch57**（注意：`collaboration/task-board.json` 与 `docs/ACTIVE_CONTEXT.md` 仅纳入截至 Batch57 收尾的发布快照，Batch58 契约、任务单与任务板新增登记保留在本地工作区，不混入 Batch57 提交），并记录推送后的 Batch57 `main` 提交 SHA。
3. **若 Batch57 已推送至 `main`**：记录当前 `main` 提交 SHA，直接开展下方 Batch58 开发。

---

## 1. 必读契约与参考文件

- `AGENTS.md`
- `docs/ACTIVE_CONTEXT.md`
- `docs/contracts/synthetic-event-cluster-v0.1.md`（Batch42–45 既有合成聚类原型契约，必须 100% 保持兼容不变）
- `docs/contracts/nlp03-cluster-conflict-v0.1.md`（**本批冻结权威契约，四套 schema、规则聚类/歧义裁决/冲突保留算法、不可变 `cluster-snapshots.db` 触发器与只读核验、误合并/漏合并精确 bps 评测及四条零 env CLI 严格以此为准**）
- `src/market_intel/pipeline/process/cluster.py`（保留现有 3 个合成函数完全不变，增量实现正式 `NLP-03` 接口）
- `src/market_intel/pipeline/process/evidence.py`、`src/market_intel/report/selection.py`（参考 `verify_extraction_run_file` / `_load_replay` 集成方式，**严禁修改**）
- `src/market_intel/review/predictions.py`（参考 schema 1 `WITHOUT ROWID` 追加式 SQLite 触发器与只读预检，**严禁修改**）
- `src/market_intel/cli.py`

---

## 2. 严格允许写入路径（文件所有权）

Codex 本批仅允许创建或修改以下文件（精准对应 `NLP-03` 计划写入路径）：

1. `src/market_intel/pipeline/process/cluster.py`（修改：保留 Batch42–45 的 `plan_synthetic_event_clusters`、`evaluate_synthetic_event_clusters`、`adjudicate_synthetic_event_clusters` 100% 不变；新增正式 `NLP-03` 四套纯契约校验器、`build_event_cluster_snapshot`、`build_event_cluster_snapshot_from_extraction`、`evaluate_cluster_snapshot`、追加式账本 `cluster-snapshots.db` 的 `commit_cluster_snapshot` / `verify_cluster_snapshot_ledger` / `read_cluster_snapshot` / `list_cluster_snapshot_chain`）
2. `src/market_intel/cli.py`（仅在 `main()` 前置分派中新增 `build-cluster-snapshot`、`commit-cluster-snapshot`、`verify-cluster-ledger`、`evaluate-cluster-snapshot` 四条纯 Python 参数解析子命令，零 `argparse`/零 `getopt`/零 `os.environ` 读取，不得改动任何既有命令行为）
3. `tests/clustering/test_nlp03_cluster.py`（新建：四套契约双向不变量、代码优先精确去重、同标题/同实体歧义候选、显式裁决 `same_event`/`different_event`/`progression_followup`/`needs_more_evidence` 与传递矛盾拦截 `cluster_adjudication_contradiction`、进展新闻不覆盖旧版本、冲突显式保留 `preserved_unresolved`、真实/合成隔离与 `NLP-02` `extraction_overlay` 截点防前视、`evaluate_cluster_snapshot` 分别报告误合并 `false_positive_pairs` 与漏合并 `false_negative_pairs` 及精确整数 bps 零分母 `null`、不可变 `cluster-snapshots.db` 触发器/幂等/冲突/更正链/pre-Tx1 零脏库/只读预检/实与悬空 NTFS 连接点/UNC 及四条零 `os.environ` CLI 实测）
4. `docs/development-status-plan-20261205-batch58.md`（新建：开发交接与真实测试证据，标明待 `QA-B58` 独立验收）
5. `collaboration/task-board.json`（仅在开发者自测全绿后将 `B58-NLP03-CLUSTER-CONFLICT` 更新为 `review` 并补充自测证据；**严禁将 `B58-NLP03-CLUSTER-CONFLICT` 或 `QA-B58` 提前标为 `done`，也严禁提前改动主任务 `NLP-03` 状态**）
6. `docs/ACTIVE_CONTEXT.md`（使用已验证 Python 3.12.14 运行 `scripts/build-active-context.py` 重新生成）

## 3. 严禁修改路径

- `src/market_intel/pipeline/process/{extract,evidence,evaluation}.py`
- `src/market_intel/contracts/**`、`src/market_intel/store/**`、`src/market_intel/llm/**`、`src/market_intel/ops/**`、`src/market_intel/report/**`、`src/market_intel/review/**`
- `docs/contracts/nlp03-cluster-conflict-v0.1.md`、`docs/contracts/synthetic-event-cluster-v0.1.md` 及其他冻结契约
- `tests/clustering/test_batch42_synthetic_cluster.py`、`test_batch43_cluster_evaluation.py`、`test_batch44_title_review_coverage.py`、`test_batch45_title_adjudication.py`
- `tests/test_batch58_nlp03_qa.py`、`docs/verification/batch-58-review.md`（保留给独立 QA `QA-B58` 独占写入）
- `data/live/**`（离线测试严禁读取或污染 `data/live`）

---

## 4. 关键实现要求与防踩坑铁律

1. **完整导出符号（`src/market_intel/pipeline/process/cluster.py`）**：
   - 保留既有：`plan_synthetic_event_clusters`、`evaluate_synthetic_event_clusters`、`adjudicate_synthetic_event_clusters`；
   - 新增常量：`CLUSTER_SNAPSHOT_SCHEMA = "event-cluster-snapshot/0.1"`、`CLUSTER_EVALUATION_SCHEMA = "cluster-evaluation-report/0.1"`、`CLUSTER_RECORD_SCHEMA = "cluster-snapshot-record/0.1"`、`CLUSTER_LEDGER_VERIFICATION_SCHEMA = "cluster-ledger-verification/0.1"`、`CLUSTER_RULES_VERSION = "nlp03-cluster-conflict/0.1"`、`CLUSTER_LEDGER_FILENAME = "cluster-snapshots.db"`、`ADJUDICATION_DECISIONS`、`ADJUDICATOR_KINDS`、`AMBIGUOUS_CANDIDATE_REASONS`；
   - 新增函数：`validate_event_cluster_snapshot`、`validate_cluster_evaluation_report`、`validate_cluster_snapshot_record`、`validate_cluster_ledger_verification`、`build_event_cluster_snapshot`、`build_event_cluster_snapshot_from_extraction`、`evaluate_cluster_snapshot`、`commit_cluster_snapshot`、`verify_cluster_snapshot_ledger`、`read_cluster_snapshot`、`list_cluster_snapshot_chain`。
   - 公开错误码：`cluster_adjudication_contradiction`、`cluster_snapshot_invalid`、`cluster_evaluation_invalid`、`cluster_version_id_conflict`、`cluster_predecessor_invalid`、`cluster_cutoff_regressed`、`cluster_commit_invalid`、`cluster_ledger_invalid`。
2. **规则优先、冲突保留与防前视铁律**：
   - 代码精确去重优先（同 `(is_synthetic, category, sorted(markets), normalization_version, content_sha256)` 零模型调用）；
   - `is_synthetic` 不同的条目严禁混入同一精确组、歧义候选对或同一事件簇；
   - 裁决必须满足 `max(a.available_at, b.available_at) <= decided_at <= cutoff`，`different_event` 与传递合并冲突必须 fail-closed 抛出 `cluster_adjudication_contradiction`；
   - 进展更新（同 `event_id` 多版本或 `progression_followup`）必须保留全部旧版本与旧证据；所有 `contradicts` 证据必须显式保留在 `contradicting_evidence_ids` 与顶层 `conflicts`（`resolution_status = "preserved_unresolved"`）；
   - `build_event_cluster_snapshot_from_extraction` 接入 `NLP-02` 冻结 `replay_dir` + `extraction_result_path`，当 `executed_at > cutoff` 时严格排除防前视。
3. **误合并/漏合并精确评测（严禁 `float`）**：
   - `evaluate_cluster_snapshot` 分别输出 `exact_rules_metrics` 与 `final_clusters_metrics` 的 `false_positive_pairs`（误合并）与 `false_negative_pairs`（漏合并）及 `ambiguous_queue_coverage`；
   - `precision_bps`、`recall_bps`、`f1_bps` 均用 `Fraction` 直接由整数 `tp/fp/fn` 计算并按银行家舍入取整，零分母固定为 `None`。
4. **不可变 `cluster-snapshots.db`、Pre-Tx1 与只读预检**：
   - `WITHOUT ROWID` schema 1，`BEFORE UPDATE`/`BEFORE DELETE` `append_only` 触发器 + `BEFORE INSERT` 守卫触发器（拦截 `recursive_triggers=OFF` 下的 `INSERT OR REPLACE`、重复 ID、分叉前驱与列不一致）；
   - `commit_cluster_snapshot` 在建目录与 Tx1 前完成契约、安全路径与缺失前驱校验（零脏库）；
   - 只读接口预检 `_linked`、100 字节 SQLite 头、`header[18:20] == b"\x01\x01"`、零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空 NTFS 连接点），`?mode=ro` + `PRAGMA query_only=ON`，核验 DDL 一致性、`integrity_check`、`foreign_key_check`、全部行哈希与无环单调截点链。
5. **零环境变量纯 Python CLI**：
   - 四条新命令在 `cli.py` `main()` 前置分派中以纯 Python 参数循环解析，禁用 `argparse`/`getopt`，全路径 `0` 次 `os.environ` 读取，文件上限 2 MiB，拒绝重复键/`NaN`/`Infinity`/UTF-8 BOM/UNC/链接/路径重叠与金丝雀回显。

---

## 5. 自测验收命令与交接要求

> 重要：使用已验证 Python 3.12.14 解释器并剥离 `DEEPSEEK_API_KEY`，全程离线、零真实网络与模型请求、零触碰 `data/live`。

```powershell
$py = "C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe"
Remove-Item Env:DEEPSEEK_API_KEY -ErrorAction SilentlyContinue
$env:MARKET_INTEL_PYTHON = $py
$env:PYTHONPATH = "src;tests"

# 1. 定向回归（含既有 Batch42-45 与 Batch50/54 联接用例）
& $py -X utf8 -m unittest tests.clustering.test_nlp03_cluster tests.clustering.test_batch42_synthetic_cluster tests.clustering.test_batch43_cluster_evaluation tests.clustering.test_batch44_title_review_coverage tests.clustering.test_batch45_title_adjudication test_batch50_extraction_runner_qa test_batch54_rev01_qa -v

# 2. 全量离线回归
./scripts/dev.ps1 test
```

确认全绿无回归后：
1. 将 `collaboration/task-board.json` 中 `B58-NLP03-CLUSTER-CONFLICT` 更新为 `review` 并填入真实测试证据（**勿标 `done`，勿改 `QA-B58` 或主任务 `NLP-03` 状态，勿推送 Batch58**）；
2. 写入 `docs/development-status-plan-20261205-batch58.md`（含 Step 0 Batch57 推送 SHA、修改清单、定向与全量真实测试数据及日志路径）；
3. 用上述 `$py` 运行 `scripts/build-active-context.py` 刷新 `docs/ACTIVE_CONTEXT.md`；
4. 回传 Step 0 提交 SHA、修改文件清单与完整测试证据，供 Antigravity 主控派发独立 QA 子 Agent（`QA-B58`）验收。
