# NLP-03 规则聚类、歧义裁决、冲突保留与不可变快照契约 v0.1（`nlp03-cluster-conflict-v0.1`）

- **状态**：冻结（Batch58 `B58-DESIGN` 权威契约）
- **所属任务**：推进 `NLP-03`（实现规则聚类、歧义裁决与冲突保留，补齐 `G4` 前置，接通 `NLP-02` 与 `REV-01`）
- **上游依赖与基线**：
  - 严格保留 `src/market_intel/pipeline/process/cluster.py` 中 Batch42–45 的 3 个既有合成函数（`plan_synthetic_event_clusters`、`evaluate_synthetic_event_clusters`、`adjudicate_synthetic_event_clusters`）及既有 CLI/测试 **100% 兼容不变**。
  - 直接兼容 `NLP-02`（`verify_extraction_run_file` + `_load_replay` 校验过的冻结抽取结果）与标准证据 bundle（支持真实与合成、支持 `full_text`/`excerpt_metadata`/`metadata_only`/`full_text_fixture`，严禁混簇或伪造正文）。
  - 输出不可变 `cluster_version_id` 与确定性 `event_family_id` 供下游 `REV-01`（`frozen-prediction/0.1`）绑定，且后续新增来源、修正或重组事件簇绝不改写历史快照。
  - 全程**离线确定性、零网络、零模型调用**。

---

## 1. 通用校验与精确算术铁律

1. **纯内存、零 I/O、零 `os.environ` 读取、不修改入参**：全部纯契约校验器与纯内存构建/评测函数绝不触碰文件系统或环境变量，错误消息绝不回显不可信值、路径或密钥。
2. **严格类型检查**：
   - 对象 `type(v) is dict` 且全部键 `type(k) is str`（拒绝子类、缺键、多键）；
   - 列表 `type(v) is list`；布尔 `type(v) is bool`；整数 `type(v) is int`（拒 `bool` 与 `int` 子类）；字符串 `type(v) is str` 且 UTF-8 可编码（拒孤立代理码点 `\ud800..\udfff`）；
   - ID、UTC `Z` 时间戳、SHA-256 必须为纯 ASCII；非 ID 文本字段禁止 ASCII 控制字符 `[\x00-\x1f\x7f]`。
3. **精确整数 bps 与零分母 `null`（严禁 `float`）**：
   - 全部评测指标（`precision_bps`、`recall_bps`、`f1_bps`）均采用 `fractions.Fraction` 精确计算并按 Python 银行家舍入（round-half-to-even）取整到整数 bps `0..10000`：
     - `precision_bps`: `round(Fraction(tp, tp + fp) * 10000)`，当 `tp + fp == 0` 时必须为 `null`；
     - `recall_bps`: `round(Fraction(tp, tp + fn) * 10000)`，当 `tp + fn == 0` 时必须为 `null`；
     - `f1_bps`: `round(Fraction(2 * tp, 2 * tp + fp + fn) * 10000)`，当 `2 * tp + fp + fn == 0` 时必须为 `null`（注意：使用精确 `2*tp / (2*tp + fp + fn)`，绝不用舍入后的 `precision_bps`/`recall_bps` 二次计算！）。
4. **路径与只读 SQLite 防护**：
   - 所有文件路径均经 `_safe_path` 与 `_linked(path)` 校验（拒 UNC、符号链接、Windows 实/悬空 NTFS 连接点，拒 `--cluster-dir` 与输入文件路径重叠）；
   - 打开 `cluster-snapshots.db` 只读前严格预检非链接、100 字节 SQLite 头、`header[18:20] == b"\x01\x01"`、零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空连接点），再以 `?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY` 打开。

---

## 2. 规则聚类、歧义裁决与冲突保留算法（确定性、防前视）

### 2.1 双入口输入（`build_event_cluster_snapshot` & `build_event_cluster_snapshot_from_extraction`）
- **模式 A（`source_mode = "bundles"`）**：接收 `bundles` 列表（`0..1000` 条经 `validate_bundle` 校验的标准 bundle）、`cutoff`（UTC `Z`）、`cluster_version_id`（纯 ASCII ID）、可选 `supersedes_cluster_version_id`（纯 ASCII ID，不得等于自身）、可选 `adjudications`（`0..1000` 条）、`include_synthetic`（`bool`，默认 `False`；当 `False` 时跳过 `is_synthetic=True` 的 bundle 并计入 `excluded_synthetic_count`）。
  - 整批校验（含截点后条目）：拒绝重复 `event_version_id`、重复 `(event_id, version)`、重复 `evidence_id`、同 `raw_item_id` 对应不同 `raw` 对象。
  - 防前视过滤：若 `raw`/`event`/`evidence` 任一 `available_at > cutoff`，不纳入成员，计入 `excluded_after_cutoff_count`。
- **模式 B（`source_mode = "extraction_overlay"`）**：接收冻结 `replay_dir` 与 `extraction_result_path`（经 `verify_extraction_run_file` 与 `_load_replay` 严格只读验证）：
  - 若抽取运行 `executed_at > cutoff` -> 整批全部成员视为截点后未可用（防前视：不泄露截点后才完成的抽取，计入 `excluded_after_cutoff_count`！）；
  - 仅采纳 `status == "accepted"` 的抽取项（非 `accepted` 项计入 `excluded_not_accepted_count`），将其绑定至对应冻结 `raw` 构造确定性成员视图（沿用 `proposal` 的 `category`/`markets`/`entities`/`title`/`relation`/`normalization_version` 与冻结 `raw` 的 `content_sha256`/`storage_policy`/`is_synthetic`/`available_at`；有效 `available_at = max(raw.available_at, event.available_at, evidence.available_at, extraction.executed_at)`）。
  - `include_synthetic=False` 时跳过 `is_synthetic=True` 项并计入 `excluded_synthetic_count`。

### 2.2 四阶段确定性规则与冲突保留
1. **阶段 1 — 代码精确去重（零模型调用）**：
   - 同逻辑事件的多版本（相同 `event_id`）天然同簇，但**保留全部历史版本与证据，绝不覆盖或删除旧版**；
   - 跨不同 `event_id` 的可见成员，若共享 5 元组 `(is_synthetic, category, tuple(sorted(markets)), normalization_version, content_sha256)`，建立**精确去重边**（`exact_rule_links`，无序对按 `[left_vid, right_vid]` 字典序排序）。
2. **阶段 2 — 歧义候选识别（`ambiguous_pairs`）**：
   - 对未落入同一精确去重连通组、且分属不同 `event_id`、且共享 `(is_synthetic, category, tuple(sorted(markets)))` 的可见成员对 `(a, b)`：
     - 若规范化标题完全相等（`a.title == b.title`）-> 命中 `"identical_title_different_content"`；
     - 若二者的结构化 `entities` 集合存在至少一个共同实体键 `(entity["type"], entity["code"] or entity["name"])` -> 命中 `"shared_entity_same_scope"`；
     - 至少命中其一者进入 `ambiguous_pairs`（按 `[left_vid, right_vid]` 排序，附 `candidate_reasons` 升序去重列表）。
   - 注意：`is_synthetic` 不同的成员**绝不**进入同一精确组、歧义候选对或同一事件簇！
3. **阶段 3 — 显式歧义裁决与矛盾拦截（`adjudications`）**：
   - 每条输入裁决精确 **4 字段**：`event_version_ids`（2 个纯 ASCII ID 列表）、`decision`（`"same_event" | "different_event" | "progression_followup" | "needs_more_evidence"`）、`adjudicator`（`"human" | "rule_override" | "adjudicator_offline"`）、`decided_at`（纯 ASCII UTC `Z`）。
   - 强制约束：
     - 两版本必须均在截点可见、属于不同 `event_id`、位于 `ambiguous_pairs` 中（即尚未被精确去重规则直接合并）、且无序对在输入中唯一；
     - 防前视时间约束：`max(a.available_at, b.available_at) <= instant(decided_at) <= instant(cutoff)`（拒绝截点后的未来裁决或早于证据可用时刻的倒流裁决！）；
     - 连通分量（Union-Find）仅由三类边构建：**同 `event_id` 版本链** + **精确去重边** + 裁决为 `"same_event"` 或 `"progression_followup"` 的边；
     - **矛盾裁决强拒（Fail-Closed）**：若任一裁决为 `"different_event"` 的版本对落入同一连通分量（例如传递合并冲突），立即失败抛出 `ValueError("cluster_adjudication_contradiction")`；
     - `"needs_more_evidence"` 绝不合并，并保留在 `unresolved_ambiguous_pairs`；`"progression_followup"` 明确记录于 `progression_links`，**保留双方全部版本与证据，绝不覆盖历史**。
4. **阶段 4 — 冲突显式保留与确定性标识**：
   - 对每个连通分量（事件簇），保留全部 `member_event_version_ids`（升序）、`member_event_ids`（升序去重）、`member_evidence_ids`（升序去重），并按 `relation` 显式拆分 `supporting_evidence_ids`、`reporting_evidence_ids`、`contradicting_evidence_ids`；
   - 确定性标识：
     - `cluster_id = f"clu_{payload_sha256(member_event_version_ids)[:16]}"`；
     - `event_family_id = f"efam_{payload_sha256(member_event_ids)[:16]}"`（直接兼容 `REV-01` `frozen-prediction/0.1` 的 `event_family_id` 字段！）；
   - `has_conflict = bool(contradicting_evidence_ids)`；每个 `has_conflict == True` 的簇必须同时在顶层 `conflicts` 数组中显式列出（`resolution_status = "preserved_unresolved"`，**绝不静默丢弃或自动消解矛盾证据**）。

---

## 3. 四套冻结 Schema 与双向跨字段不变量

### 3.1 `event-cluster-snapshot/0.1`（`validate_event_cluster_snapshot`，精确 **25 个顶层字段**）

1. `schema_version`：固定 `"event-cluster-snapshot/0.1"`
2. `rules_version`：固定 `"nlp03-cluster-conflict/0.1"`
3. `cluster_version_id`：纯 ASCII 合法 ID
4. `supersedes_cluster_version_id`：纯 ASCII 合法 ID 或 `null`（不得等于 `cluster_version_id`）
5. `source_mode`：`"bundles" | "extraction_overlay"`
6. `cutoff`：纯 ASCII UTC `Z`
7. `data_status`：`"empty" | "real" | "synthetic" | "mixed"`
8. `is_synthetic`：`bool`（`True` <=> `data_status == "synthetic"`）
9. `mixed_test_data`：`bool`（`True` <=> `data_status == "mixed"`）
10. `source_provenance`（精确 **4 键**：`input_manifest_sha256`（64 位 hex）、`replay_sha256`（hex 或 `null`）、`extraction_run_id`（ID 或 `null`）、`extraction_result_sha256`（hex 或 `null`）；后三项均为 `null` <=> `source_mode == "bundles"`，全非 `null` <=> `source_mode == "extraction_overlay"`）
11. `excluded_after_cutoff_count`（非负 `int`）
12. `excluded_synthetic_count`（非负 `int`）
13. `excluded_not_accepted_count`（非负 `int`；`source_mode == "bundles"` 时固定为 `0`）
14. `members_count`（非负 `int`，`== len(members)`）
15. `clusters_count`（非负 `int`，`== len(clusters)`）
16. `exact_duplicate_links_count`（非负 `int`）
17. `ambiguous_pairs_count`（非负 `int`，`== len(ambiguous_pairs)`）
18. `adjudications_count`（非负 `int`，`== len(adjudications)`）
19. `conflicts_count`（非负 `int`，`== len(conflicts)`）
20. `members`（列表，按 `event_version_id` 严格升序；每项精确 **14 字段**：`event_id`、`event_version_id`、`version`（正整数）、`raw_item_id`、`evidence_id`、`relation`（`"supports" | "reports" | "contradicts"`）、`storage_policy`、`category`、`markets`（升序去重）、`content_sha256`、`bundle_sha256`、`available_at`（`<= cutoff`）、`supersedes_event_version_id`（ID 或 `null`）、`is_synthetic`）
21. `clusters`（列表，按 `cluster_id` 严格升序；每项精确 **14 字段**：`cluster_id`、`event_family_id`、`is_synthetic`、`member_event_version_ids`、`member_event_ids`、`member_evidence_ids`、`supporting_evidence_ids`、`reporting_evidence_ids`、`contradicting_evidence_ids`、`has_conflict`、`exact_rule_links`、`adjudicated_same_event_links`、`progression_links`、`unresolved_ambiguous_links`）
22. `ambiguous_pairs`（列表，按 `event_version_ids` 严格升序；每项精确 **3 字段**：`event_version_ids`（2 元素严格升序列表）、`candidate_reasons`（升序去重，取自 `{"identical_title_different_content", "shared_entity_same_scope"}`）、`status`（`"unadjudicated" | "same_event" | "different_event" | "progression_followup" | "needs_more_evidence"`））
23. `adjudications`（列表，按 `event_version_ids` 严格升序；每项精确 **5 字段**：`event_version_ids`、`decision`、`adjudicator`、`decided_at`（`<= cutoff`）、`member_bundle_sha256s`（精确 2 元素列表，对应两成员 `bundle_sha256`））
24. `conflicts`（列表，按 `cluster_id` 严格升序；每项精确 **7 字段**：`cluster_id`、`event_family_id`、`member_event_version_ids`、`supporting_evidence_ids`、`reporting_evidence_ids`、`contradicting_evidence_ids`、`resolution_status`（固定 `"preserved_unresolved"`））
25. `snapshot_sha256`（64 位小写 hex，等于去掉 `snapshot_sha256` 后的 `payload_sha256(snapshot)`）

*(计数字段检查：顶层共 **25 个精确字段**；`members[i]` 共 **14 个精确字段**；`clusters[i]` 共 **14 个精确字段**；`ambiguous_pairs[i]` 共 **3 个精确字段**；`adjudications[i]` 共 **5 个精确字段**；`conflicts[i]` 共 **7 个精确字段**。)*

**强制双向跨字段不变量**：
1. `members` 形成 `clusters` 的精确不交划分（每个 `member.event_version_id` 恰好属于 1 个簇），且每个簇的 `is_synthetic` 与簇内全部成员一致，`cluster_id` 与 `event_family_id` 精确匹配哈希公式；
2. 每个簇内 `supporting_evidence_ids`、`reporting_evidence_ids`、`contradicting_evidence_ids` 三者两两不交且并集精确等于 `member_evidence_ids`，并与 `members` 中各成员的 `relation` 一致；
3. `has_conflict == bool(contradicting_evidence_ids)`，且 `conflicts` 精确一一对应所有 `has_conflict == True` 的簇；
4. `exact_duplicate_links_count == sum(len(c["exact_rule_links"]) for c in clusters)`；每条 `exact_rule_links`、`adjudicated_same_event_links`、`progression_links` 均属于该簇内部不同 `event_id` 的成员对；
5. `adjudications` 中每对必须出现在 `ambiguous_pairs` 中且 `ambiguous_pairs[k]["status"] == decision`；未在 `adjudications` 中的 `ambiguous_pairs` 其 `status == "unadjudicated"`；
6. 任一 `decision == "different_event"` 的版本对**严禁**属于同一个簇；任一 `decision in {"same_event", "progression_followup"}` 的版本对**必须**属于同一个簇；
7. `data_status` 由 `members` 的 `is_synthetic` 双向推导（空 -> `"empty"`、全真 -> `"synthetic"`、全假 -> `"real"`、混合 -> `"mixed"`）；
8. `snapshot_sha256` 自校验精确一致。

---

### 3.2 `cluster-evaluation-report/0.1`（`validate_cluster_evaluation_report`，精确 **13 个顶层字段**）

1. `schema_version`：固定 `"cluster-evaluation-report/0.1"`
2. `rules_version`：固定 `"nlp03-cluster-conflict/0.1"`
3. `cluster_version_id`：纯 ASCII ID
4. `snapshot_sha256`：64 位小写 hex
5. `cutoff`：纯 ASCII UTC `Z`
6. `read_only`：固定 `true`
7. `network_called`：固定 `false`
8. `model_called`：固定 `false`
9. `labeled_pairs_count`：非负 `int`
10. `exact_rules_metrics`（精确 **10 键**：`labeled_pairs`、`true_positive`、`false_positive`、`false_negative`、`true_negative`、`precision_bps`、`recall_bps`、`f1_bps`、`false_positive_pairs`、`false_negative_pairs`）
11. `final_clusters_metrics`（精确 **10 键**：同上 10 键，分别报告最终聚类划分的误合并 `false_positive_pairs` 与漏合并 `false_negative_pairs`！）
12. `ambiguous_queue_coverage`（精确 **5 键**：`exact_fn_total`、`covered_by_ambiguous_queue_count`、`uncovered_exact_fn_count`、`covered_exact_fn_pairs`、`different_event_ambiguous_pairs_count`；满足 `covered + uncovered == exact_fn_total == exact_rules_metrics["false_negative"]`）
13. `report_sha256`（64 位小写 hex，等于去掉 `report_sha256` 后的 `payload_sha256(report)`）

**双向跨字段不变量**：
- 两套 metrics 均满足 `tp + fp + fn + tn == labeled_pairs == labeled_pairs_count`、`len(false_positive_pairs) == fp`、`len(false_negative_pairs) == fn`、`precision_bps`/`recall_bps`/`f1_bps` 按精确 `Fraction` 银行家舍入且零分母为 `null`；
- `false_positive_pairs` 与 `false_negative_pairs` 中每对均为 2 元素严格升序 ID 列表，且外层列表严格升序无重复；
- `report_sha256` 自校验精确一致。

---

### 3.3 `cluster-snapshot-record/0.1`（`validate_cluster_snapshot_record`，精确 **5 个顶层字段**）

1. `schema_version`：固定 `"cluster-snapshot-record/0.1"`
2. `cluster_version_id`：纯 ASCII ID（`== snapshot["cluster_version_id"]`）
3. `snapshot_sha256`：64 位小写 hex（`== snapshot["snapshot_sha256"]`）
4. `idempotent_replay`：`bool`
5. `snapshot`：完整已校验 `event-cluster-snapshot/0.1`

---

### 3.4 `cluster-ledger-verification/0.1`（`validate_cluster_ledger_verification`，精确 **13 个顶层字段**）

1. `schema_version`：固定 `"cluster-ledger-verification/0.1"`
2. `status`：固定 `"verified"`
3. `read_only`：固定 `true`
4. `network_called`：固定 `false`
5. `model_called`：固定 `false`
6. `db_schema_version`：固定 `1`
7. `snapshots_count`（非负 `int`）
8. `roots_count`（非负 `int`）
9. `revisions_count`（非负 `int`，`roots_count + revisions_count == snapshots_count`）
10. `total_clusters_count`（非负 `int`）
11. `total_conflicts_count`（非负 `int`，`<= total_clusters_count`）
12. `synthetic_snapshots_count`（非负 `int`）
13. `non_synthetic_snapshots_count`（非负 `int`，`synthetic_snapshots_count + non_synthetic_snapshots_count == snapshots_count`）

---

## 4. 追加式不可变快照账本（`cluster-snapshots.db`，schema 1）

位于 `--cluster-dir/cluster-snapshots.db`（独立于 `market.db`、`review-predictions.db`、`review-results.db`）：

1. **表结构（`PRAGMA user_version = 1`、`foreign_keys = ON`、`recursive_triggers = ON`、`journal_mode = DELETE`）**：
   ```sql
   CREATE TABLE cluster_snapshots(
       cluster_version_id TEXT PRIMARY KEY,
       predecessor_id TEXT UNIQUE REFERENCES cluster_snapshots(cluster_version_id),
       cutoff TEXT NOT NULL,
       data_status TEXT NOT NULL,
       snapshot_sha256 TEXT NOT NULL,
       payload TEXT NOT NULL
   ) WITHOUT ROWID
   ```
2. **触发器保护**：
   - `BEFORE UPDATE` 与 `BEFORE DELETE` -> `RAISE(ABORT,'append_only')`；
   - `BEFORE INSERT` 守卫触发器：拦截 `INSERT OR REPLACE`（即使外部连接关闭 `recursive_triggers`）、非法 JSON、列与 JSON 字段不一致、重复 `cluster_version_id`、自引用、重复 `predecessor_id`（禁分叉）及前驱不存在。
3. **Pre-Tx1 校验与幂等/更正链（`commit_cluster_snapshot(cluster_dir, snapshot)`）**：
   - 在建目录/打开写事务前校验 `snapshot` 完整契约、`cluster_dir` 安全路径（`_safe_path`）及（若 `supersedes_cluster_version_id is not None` 且 DB 尚不存在）直接抛 `ValueError("cluster_predecessor_invalid")` 零建脏库；
   - 单事务 `BEGIN IMMEDIATE` 内：
     - 若同 `cluster_version_id` 已存在且规范 JSON 全等 -> 幂等返回 `idempotent_replay=True`；若有任何差异 -> 抛 `ValueError("cluster_version_id_conflict")`；
     - 若存在 `supersedes_cluster_version_id` -> 前驱必须存在、尚无后继（禁分叉）、且 `instant(snapshot["cutoff"]) >= instant(predecessor["cutoff"])`（截点回退抛 `ValueError("cluster_cutoff_regressed")`），否则抛 `ValueError("cluster_predecessor_invalid")`；
     - 插入并返回 `cluster-snapshot-record/0.1`（`idempotent_replay=False`）。
4. **严格只读核验与读取（`verify_cluster_snapshot_ledger(cluster_dir)`、`read_cluster_snapshot(cluster_dir, cluster_version_id)`、`list_cluster_snapshot_chain(cluster_dir, root_cluster_version_id)`）**：
   - 打开前严格预检 `_linked` + 100 字节 SQLite 头 + `header[18:20] == b"\x01\x01"` + 零 `-wal`/`-shm`/`-journal` 旁路文件（含悬空 NTFS 连接点），`?mode=ro` + `PRAGMA query_only=ON` + `PRAGMA temp_store=MEMORY`；
   - 核对 `sqlite_schema` DDL 与参考内存库完全一致、`integrity_check`、`foreign_key_check`、全部行规范 JSON 与 `validate_event_cluster_snapshot` 及 `snapshot_sha256`、无环不分叉链条与单调 `cutoff`，返回 `cluster-ledger-verification/0.1`。

---

## 5. CLI 子命令（纯 Python 参数循环，零 `argparse` / 零 `getopt` / 零 `os.environ` 读取）

在 `src/market_intel/cli.py` `main()` 前置分派中新增 4 条子命令（文件上限 2 MiB，拒绝重复键/`NaN`/`Infinity`/UTF-8 BOM/UNC/链接/路径重叠，退出码 `0` / `1`，stderr 安全 JSON 零金丝雀回显）：

1. **`build-cluster-snapshot`**（严格只读）：
   ```powershell
   python -m market_intel build-cluster-snapshot (--input <bundles_json> | --replay-dir <dir> --extraction-result <file>) --cutoff <UTC_Z> --cluster-version-id <id> [--supersedes <id>] [--adjudications <file>] [--include-synthetic]
   ```
   - 输出规范 `event-cluster-snapshot/0.1` JSON。错误 `reason = "cluster_snapshot_invalid"`。
2. **`commit-cluster-snapshot`**：
   ```powershell
   python -m market_intel commit-cluster-snapshot --cluster-dir <dir> --snapshot <file>
   ```
   - 输出规范 `cluster-snapshot-record/0.1` JSON。错误 `reason = "cluster_commit_invalid"`。
3. **`verify-cluster-ledger`**（严格只读）：
   ```powershell
   python -m market_intel verify-cluster-ledger --cluster-dir <dir>
   ```
   - 输出规范 `cluster-ledger-verification/0.1` JSON。错误 `reason = "cluster_ledger_invalid"`。
4. **`evaluate-cluster-snapshot`**（严格只读）：
   ```powershell
   python -m market_intel evaluate-cluster-snapshot --snapshot <file> --labels <file>
   ```
   - 输出规范 `cluster-evaluation-report/0.1` JSON。错误 `reason = "cluster_evaluation_invalid"`。
