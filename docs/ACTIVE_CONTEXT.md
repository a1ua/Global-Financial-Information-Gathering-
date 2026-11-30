# 当前活跃上下文（自动生成）

> 本文件由 `scripts/build-active-context.py` 从 `collaboration/task-board.json` 自动裁剪生成，供新会话快速启动。
> 完整历史总账见 `collaboration/task-board.json`（仅在需要追溯历史批次时按需查阅，勿全量读入）。

## 1. 基线快照

- **更新时间**：`2026-11-30`
- **任务统计**：已完成 `10` / 进行中 `3` / 待开发 `12` / 已取消 `1`
- **最新状态**：Batch51 accepted after QA-B51 Round-2 PASS (898 run, 894 passed, 4 Windows symlink skips, 0 failed; NLP-02 independent labeled evaluation & human support-review gate landed; publish sheet collaboration/codex/PUBLISH-B51-task.md). Ready to push Batch51 and advance next batch or real-candidate controlled live extraction & review.
- **最新交接**：`docs/development-status-plan-20261129-batch51.md`
- **闸门状态**：`G0`: passed_local | `G1`: partial | `G2`: partial | `G3`: not_accepted | `G4`: not_started | `G5`: not_started

## 2. 当前进行中任务（优先推进）

### `MKT-01` 验证标的、基准、行情与交易会话来源
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`ENG-03`
- 可写路径：`docs/market/`, `config/instruments.yaml`, `config/calendars.yaml`, `tests/fixtures/market/`
- 当前进展：Batch18 reviewed CSI/SSE source evidence and 2 historical OHLC rows, validated normalized OHLC against explicit sessions. Tushare index_daily documentation candidate; authorized direct sample, actual open/arrival semantics, historical session coverage, revisions and retention pending. Batch19 generated 242 SSE scheduled dates from official notices and linked OHLC audit. Actual session and authorized provider coverage still pending. Batch20 offline documented Tushare sample normalization and session audit accepted. Real sample not accessed. Batch21 offline file-to-coverage audit accepted; Antigravity reviewed synthetic edge cases; authorized real source pending. Batch22 validated SZSE plan and offline .SZ audit with non-interchangeable SSE/SZSE provenance. Authorized samples and actual sessions pending. Batch30 added opt-in offline scope diagnostics for SSE and SZSE sample audits. Authorized samples and actual sessions still pending. Batch33 compares exact OHLC values across two complete same-scope offline samples and binds both response hashes and the schedule snapshot.

### `NLP-01` 实现模型客户端、预算与缓存
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`ENG-03`
- 可写路径：`src/market_intel/llm/`, `tests/llm/`, `config/llm.example.yaml`
- 当前进展：DeepSeek 10 CNY/day per UTC ledger. Offline candidate snapshots, response hash observations, and receipt-claim tools accepted. On 2026-11-29 completed first controlled live DeepSeek smoke (call_5ab2b38972464c39a265cce19dfa8313, deepseek-flash, cache_hit=false, 115+5=120 tokens, 270 micro-CNY estimate, response_id_sha256 recorded) plus live 401 failure reservation check, reconciled against official DeepSeek console (1 request, 120 tokens, <0.01 CNY). Per-call signed invoice settlement, account-wide spend bound, trusted external high-water and production ledger switching remain pending.

### `NLP-02` 实现抽取分类与证据绑定
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`NLP-01`, `SRC-03`
- 可写路径：`src/market_intel/pipeline/process/extract.py`, `src/market_intel/pipeline/process/evidence.py`, `tests/process/`, `tests/evaluation/`
- 当前进展：Batch34-39 accepted synthetic extraction validation and CLI evaluation with provenance/diagnostics. Batch50 accepted after QA-B50 Round-2 PASS (874 run, 870 passed, 4 Windows symlink skips, 0 failed): implemented frozen nlp02-extraction-runner-v0.1 contracts (extraction-proposal/0.1, extraction-run-result/0.1, extraction-run-verification/0.1), deterministic Unicode code-point quote & entity binding with 10 quarantine codes, metadata_only non-fabrication, default offline mock + explicit --live DeepSeek runner reusing the 10 CNY UTC ledger, sanitized Markdown renderer, and read-only verify-extraction-run CLI. Batch51 accepted after QA-B51 Round-2 PASS (898 run, 894 passed, 4 Windows symlink skips, 0 failed): implemented frozen nlp02-eval-support-review-v0.1 contracts, strictly read-only zero-env verify-support-review & evaluate-extraction-run CLIs with full-denominator integer bps scoring, tamper-bound human evidence-support review, and honest G3-NLP02 gate assessment (auto_closes_gate=false). Real-candidate --live extraction, independent human labeling, human support review, and human G3 signoff remain pending.

## 3. 待开发任务队列

**等待前置依赖**：

| 任务 | 标题 | 闸门 | 未满足依赖 |
| :--- | :--- | :--- | :--- |
| `MKT-02` | 实现行情与日历的版本化同步 | `G4` | `MKT-01` |
| `NLP-03` | 实现规则聚类、歧义裁决与冲突保留 | `G4` | `NLP-02` |
| `RPT-01` | 实现报告截点与引用检查 | `G3` | `NLP-02` |
| `RPT-02` | 实现双模板、降级与原子归档 | `G3` | `RPT-01` |
| `REV-01` | 冻结判断与评价协议 | `G4` | `MKT-02`, `NLP-03` |
| `REV-02` | 实现成熟队列与AR/CAR核对 | `G4` | `REV-01` |
| `REV-03` | 实现周度样本与结果报告 | `G4` | `REV-02` |
| `OPS-01` | 实现调度、锁与漏跑恢复 | `G3` | `RPT-02` |
| `QA-01` | 独立集成、故障与时间边界回归 | `G5` | `OPS-01`, `REV-03` |
| `QA-02` | 运行观察、手册与最终交付验收 | `G5` | `QA-01` |
| `WB-02` | WorkBuddy时间与收益黑盒复核 | `G4` | `REV-02` |
| `WB-03` | WorkBuddy报告阅读与证据抽检 | `G3` | `RPT-02` |

## 4. 最近批次收尾（`batch51_work_packages`）

- `B51-DESIGN`（`done` / `antigravity_lead`）：`docs/contracts/nlp02-eval-support-review-v0.1.md`, `collaboration/codex/B51-NLP02-EVAL-AND-SUPPORT-REVIEW-task.md`, `collaboration/task-board.json`, `docs/ACTIVE_CONTEXT.md`
- `B51-NLP02-EVAL-AND-SUPPORT-REVIEW`（`done` / `codex_dev`）：`src/market_intel/contracts/extraction_evaluation.py`, `src/market_intel/pipeline/process/evaluation.py`, `src/market_intel/cli.py`, `tests/evaluation/__init__.py`, `tests/evaluation/test_extraction_evaluation.py`, `docs/development-status-plan-20261129-batch51.md`, `collaboration/task-board.json`, `docs/ACTIVE_CONTEXT.md`
- `QA-B51`（`done` / `independent_qa`）：`tests/test_batch51_extraction_evaluation_qa.py`, `docs/verification/batch-51-review.md`

## 5. 新会话最小启动清单

1. 必读：`AGENTS.md` + 本文件 `docs/ACTIVE_CONTEXT.md` + `docs/development-status-plan-20261129-batch51.md`
2. 按需读：本轮任务对应的 `docs/contracts/*.md` 与允许修改的 2~3 个源码/测试文件
3. 刷新本文件：更新 `collaboration/task-board.json` 后运行 `./.venv/Scripts/python.exe scripts/build-active-context.py`
