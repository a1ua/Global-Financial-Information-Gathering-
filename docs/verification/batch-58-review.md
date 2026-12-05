# Batch58 独立对抗验收报告（`QA-B58` — `NLP-03`）

- **任务 ID**：`QA-B58`（验收 `B58-NLP03-CLUSTER-CONFLICT`，推进 `NLP-03`）
- **审查结论**：**PASS（Round-1 一次通过，0 阻塞缺陷）**
- **审查时间**：2026-12-05
- **输入契约与哈希复核（字节未变更）**：
  - `docs/contracts/nlp03-cluster-conflict-v0.1.md`：`94d830037485e324ae0622c60af4499dedeb4c686a4e08cc47dad0129d285ecc`
  - `docs/contracts/synthetic-event-cluster-v0.1.md`：`4ab2e9d00e116d93bba0b667595730b2e2ca4cdcbe09ddfb16527b99d6b7e6ee`
- **审阅实现范围**：
  - `src/market_intel/pipeline/process/cluster.py`
  - `src/market_intel/cli.py`（Batch58 前置分派与 `_cluster_command`）
- **QA 产出文件（严格遵守双文件边界）**：
  - `tests/test_batch58_nlp03_qa.py`（新增 8 项高密度对抗测试）
  - `docs/verification/batch-58-review.md`（本报告）

---

## 1. 对抗验收覆盖矩阵（8/8 PASS）

| 用例 | 验收维度与对抗探针 | 结果 |
| --- | --- | --- |
| `test_01_exports_field_counts_and_strict_typing` | 3 个 Batch42–45 旧导出 + 9 常量 + 11 新函数；4 套冻结 Schema 精确字段数（25/4/14/14/3/5/7、13/10/10/5、5、13）；多键/缺键/子类（`dict`/`list`/`int`/`str`）/`bool`/非 ASCII/孤立代理码点/ASCII 控制字符全拒；零入参修改、零金丝雀回显、零 `os.environ` 读取 | PASS |
| `test_02_bidirectional_contract_invariants` | 4 套校验器重算哈希篡改矩阵：成员/簇不交划分、`cluster_id`/`event_family_id` 哈希公式、三类证据并集、`has_conflict <=> conflicts`、`exact_duplicate_links_count`、`adjudications <=> ambiguous_pairs.status`、`different_event` 禁同簇、`same_event` 必同簇、`data_status <=> is_synthetic/mixed_test_data`、`source_provenance <=> source_mode`、`snapshot_sha256`/`report_sha256` 篡改 | PASS |
| `test_03_exact_dedup_synthetic_isolation_and_ambiguous_candidates` | 跨 `event_id` 5 元组代码精确去重；同内容真实/合成严格隔离（`data_status="mixed"` 绝不混组/混对/混簇）；`identical_title_different_content` 与 `shared_entity_same_scope`（`code` 及回退 `name`）及双原因排序；精确组对排除出 `ambiguous_pairs`；`include_synthetic=False` 过滤与 `excluded_after_cutoff_count`、输入乱序确定性 | PASS |
| `test_04_adjudication_anti_lookahead_progression_and_conflicts` | 显式裁决四态；防前视与倒流拦截（`decided_at > cutoff`、`decided_at < max(available_at)`）；传递矛盾（`A==B, B==C, A!=C`）稳定抛 `cluster_adjudication_contradiction`；拒绝对同事件/非歧义/精确组/重复对裁决；多版本与 `progression_followup` 完整保留历史与证据；`needs_more_evidence` 不合并保留于 `unresolved_ambiguous_links`；`contradicts` 证据显式保留于 `conflicts`（`preserved_unresolved`） | PASS |
| `test_05_extraction_overlay_and_rev01_handoff` | 离线构造并验证 `NLP-02` 冻结回放 + `extraction-run-result/0.1`：`executed_at > cutoff` 整批排除防前视、非 `accepted`（`abstained`）计入 `excluded_not_accepted_count`、`include_synthetic=False` 计入 `excluded_synthetic_count`；产出的 `cluster_version_id` 与 `event_family_id` 直接通过 `REV-01` `validate_frozen_prediction` 校验 | PASS |
| `test_06_exact_fraction_fp_fn_evaluation` | 分别输出 `exact_rules_metrics` 与 `final_clusters_metrics` 的 `false_positive_pairs`（误合并）与 `false_negative_pairs`（漏合并）及 `ambiguous_queue_coverage`；精确验证 `tp=1, fp=5, fn=6` 直接 `Fraction` F1（`1538`）区别于舍入后 P/R 调和均值（`1539`）；验证 `.5` 银行家舍入（`312`/`938`）、零分母 `None`、全程无 `float`、非法标签全拒 | PASS |
| `test_07_append_only_ledger_triggers_pre_tx1_and_read_only_preflight` | Pre-Tx1 零建脏库（非法快照、UNC、实/悬空 NTFS `mklink /J`、无库缺前驱）；提交 `v1`、幂等回放、冲突（`cluster_version_id_conflict`）、`v2`、截点回退（`cluster_cutoff_regressed`）、分叉（`cluster_predecessor_invalid`）、3 跳链 `v1->v2->v3`；`PRAGMA recursive_triggers=OFF` 下直连 SQL 拦截 `UPDATE`/`DELETE`/`INSERT OR REPLACE`/重复 ID/分叉/非法 JSON/列失配/自引用；只读核验零字节与 `mtime_ns` 变更、零 `os.environ`，拦截 WAL `\x02\x02`、悬空 junction `-wal`、0 字节、schema-0、DDL 篡改、载荷哈希篡改、截点回退篡改，接受空 schema-1 库 | PASS |
| `test_08_zero_env_cli_and_subprocesses` | 4 条新 CLI 子命令在 `_StrictNoEnv` + 阻断 `argparse.ArgumentParser`/`getopt.getopt` 下全通过；`--help`/`-h`；`--input` 与 `--replay-dir`/`--extraction-result` 互斥；精确 2 MiB 通过、2 MiB + 1 B 拒绝；BOM/重复键/`NaN`/`Infinity` 拒绝；`--cluster-dir` 重叠/非法/重复/未知参数拒绝且 stderr 零金丝雀与路径回显；真实 `python -X utf8 -m market_intel` 子进程退出码 `0`/`1` 实测 | PASS |

---

## 2. 实际执行命令与结果（100% 离线，Python 3.12.14，已移除 `DEEPSEEK_API_KEY`）

解释器：`C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1123-915-0_26.1123.915.0_x64__3k8sg7r9htsxt\dependencies\python\python.exe`

1. **定向对抗 + 回归套件**：
   ```powershell
   & $py -X utf8 -m unittest test_batch58_nlp03_qa tests.clustering.test_nlp03_cluster tests.clustering.test_batch42_synthetic_cluster tests.clustering.test_batch43_cluster_evaluation tests.clustering.test_batch44_title_review_coverage tests.clustering.test_batch45_title_adjudication test_batch50_extraction_runner_qa test_batch54_rev01_qa -v
   ```
   - **实测结果**：`Ran 69 tests in 34.992s` — **OK**（69 通过，0 跳过，0 失败，0 错误，退出码 `0`）。
2. **全量离线测试套件**：
   ```powershell
   $env:MARKET_INTEL_PYTHON = $py
   powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/dev.ps1 test
   ```
   - **实测结果**：`Ran 1082 tests in 350.691s` — **OK (skipped=4)**（1078 通过，4 既有 Windows symlink 权限跳过，0 失败，0 错误，退出码 `0`）。

---

## 3. 未发现缺陷与边界声明

- 本轮未发现契约违背、Batch42–45 回归、防前视泄露、传递裁决绕过、触发器绕过、只读预检缺口或 CLI 安全缺陷。
- 全部测试在 100% 离线环境下执行，零网络请求、零真实模型调用、零触碰 `data/live/`；除 `tests/test_batch58_nlp03_qa.py` 与本报告外未修改任何仓库文件。
- 结论：**QA-B58 PASS**，可推进后续批次集成与收口。
