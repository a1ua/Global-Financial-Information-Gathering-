# 当前活跃上下文（自动生成）

> 本文件由 `scripts/build-active-context.py` 从 `collaboration/task-board.json` 自动裁剪生成，供新会话快速启动。
> 完整历史总账见 `collaboration/task-board.json`（仅在需要追溯历史批次时按需查阅，勿全量读入）。

## 1. 基线快照

- **更新时间**：`2026-12-05`
- **任务统计**：已完成 `10` / 进行中 `11` / 待开发 `4` / 已取消 `1`
- **最新状态**：Batch59 accepted after QA-B59 Round-1 PASS with 0 defects (60 targeted pass; 1093 full run, 1089 passed, 4 existing Windows symlink skips, 0 failed; MKT-02 versioned trading calendar with holiday/DST/early-close support, exact Fraction OHLC quality gate, Tushare offline bridge, append-only market-sync.db ledger with 4-table triggers/revision chains/anti-retroactive snapshot freezing/read-only preflight, direct REV-01/02/03 export & 7 zero-env CLIs landed and advanced to in_progress; publish sheet collaboration/codex/PUBLISH-B59-task.md). All offline business modules across G0-G4 are now code-complete and QA-verified; ready to push Batch59 over Batch58 f607c868d46d5b0c9b8d153638ab5fb312afca79 and advance controlled data/live end-to-end drill, authorized market data intake, and QA-01/QA-02.
- **最新交接**：`docs/development-status-plan-20261205-batch59.md`
- **闸门状态**：`G0`: passed_local | `G1`: partial | `G2`: partial | `G3`: not_accepted | `G4`: not_started | `G5`: not_started

## 2. 当前进行中任务（优先推进）

### `MKT-01` 验证标的、基准、行情与交易会话来源
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`ENG-03`
- 可写路径：`docs/market/`, `config/instruments.yaml`, `config/calendars.yaml`, `tests/fixtures/market/`
- 当前进展：Batch18 reviewed CSI/SSE source evidence and 2 historical OHLC rows, validated normalized OHLC against explicit sessions. Tushare index_daily documentation candidate; authorized direct sample, actual open/arrival semantics, historical session coverage, revisions and retention pending. Batch19 generated 242 SSE scheduled dates from official notices and linked OHLC audit. Actual session and authorized provider coverage still pending. Batch20 offline documented Tushare sample normalization and session audit accepted. Real sample not accessed. Batch21 offline file-to-coverage audit accepted; Antigravity reviewed synthetic edge cases; authorized real source pending. Batch22 validated SZSE plan and offline .SZ audit with non-interchangeable SSE/SZSE provenance. Authorized samples and actual sessions pending. Batch30 added opt-in offline scope diagnostics for SSE and SZSE sample audits. Authorized samples and actual sessions still pending. Batch33 compares exact OHLC values across two complete same-scope offline samples and binds both response hashes and the schedule snapshot.

### `MKT-02` 实现行情与日历的版本化同步
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`MKT-01`, `ENG-04`
- 可写路径：`src/market_intel/market/`, `tests/market/`, `tests/fixtures/market/`
- 当前进展：Batch23-24 synthetic in-memory replay accepted. Batch59 accepted after QA-B59 Round-1 PASS with 0 defects (60 targeted pass; 1093 full run, 1089 passed, 4 existing Windows symlink skips, 0 failed): froze docs/contracts/mkt02-market-sync-v0.1.md, implemented src/market_intel/market/{__init__,calendar,quality,ledger}.py (holiday/DST spring-forward & fall-back gap/fold rejection & early-close versioned calendar exporting evaluation-session-calendar/0.1, exact Fraction 7-code hard quarantine & 5-code quality issue gate + unrounded price_jump_warning + Tushare offline sample bridge, append-only market-sync.db schema 1 with 4-table UPDATE/DELETE/INSERT triggers, Pre-Tx1 zero-dirty guards, linear calendar & observation revision chains, anti-retroactive snapshot contamination guard, immutable frozen review-market-snapshot/0.1 archive & strict read-only preflight, direct REV-01/02/03 integration) and 7 pure-Python zero-env CLIs (build-market-calendar / commit-market-calendar / audit-market-sync-batch / commit-market-sync-batch / export-market-snapshot / freeze-market-sync-snapshot / verify-market-ledger). Authorized real market data and calendar provider activation remain pending MKT-01 for G4.

### `NLP-01` 实现模型客户端、预算与缓存
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`ENG-03`
- 可写路径：`src/market_intel/llm/`, `tests/llm/`, `config/llm.example.yaml`
- 当前进展：DeepSeek 10 CNY/day per UTC ledger. Offline candidate snapshots, response hash observations, and receipt-claim tools accepted. On 2026-11-29 completed first controlled live DeepSeek smoke (call_5ab2b38972464c39a265cce19dfa8313, deepseek-flash, cache_hit=false, 115+5=120 tokens, 270 micro-CNY estimate, response_id_sha256 recorded) plus live 401 failure reservation check, reconciled against official DeepSeek console (1 request, 120 tokens, <0.01 CNY). Per-call signed invoice settlement, account-wide spend bound, trusted external high-water and production ledger switching remain pending.

### `NLP-02` 实现抽取分类与证据绑定
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`NLP-01`, `SRC-03`
- 可写路径：`src/market_intel/pipeline/process/extract.py`, `src/market_intel/pipeline/process/evidence.py`, `tests/process/`, `tests/evaluation/`
- 当前进展：Batch34-39 accepted synthetic extraction validation and CLI evaluation with provenance/diagnostics. Batch50 accepted after QA-B50 Round-2 PASS (874 run, 870 passed, 4 Windows symlink skips, 0 failed): implemented frozen nlp02-extraction-runner-v0.1 contracts (extraction-proposal/0.1, extraction-run-result/0.1, extraction-run-verification/0.1), deterministic Unicode code-point quote & entity binding with 10 quarantine codes, metadata_only non-fabrication, default offline mock + explicit --live DeepSeek runner reusing the 10 CNY UTC ledger, sanitized Markdown renderer, and read-only verify-extraction-run CLI. Batch51 accepted after QA-B51 Round-2 PASS (898 run, 894 passed, 4 Windows symlink skips, 0 failed): implemented frozen nlp02-eval-support-review-v0.1 contracts, strictly read-only zero-env verify-support-review & evaluate-extraction-run CLIs with full-denominator integer bps scoring, tamper-bound human evidence-support review, and honest G3-NLP02 gate assessment (auto_closes_gate=false). Real-candidate --live extraction, independent human labeling, human support review, and human G3 signoff remain pending.

### `NLP-03` 实现规则聚类、歧义裁决与冲突保留
- 负责人：`model-report-agent` | 闸门：`G4` | 依赖：`NLP-02`
- 可写路径：`src/market_intel/pipeline/process/cluster.py`, `tests/clustering/`
- 当前进展：Batch42-45 synthetic cluster planner, pair evaluator, title-review coverage & adjudication accepted. Batch58 accepted after QA-B58 Round-1 PASS with 0 defects (69 targeted pass; 1082 full run, 1078 passed, 4 existing Windows symlink skips, 0 failed): froze docs/contracts/nlp03-cluster-conflict-v0.1.md, preserved Batch42-45 synthetic cluster functions byte-for-byte in pipeline/process/cluster.py and added formal NLP-03 contracts (event-cluster-snapshot/0.1, cluster-evaluation-report/0.1, cluster-snapshot-record/0.1, cluster-ledger-verification/0.1), code-first exact dedup with strict synthetic/real isolation, title/entity ambiguous candidate queue, anti-lookahead adjudication with fail-closed transitive contradiction check, progression history & unresolved conflict preservation, verified NLP-02 extraction_overlay ingestion & REV-01 handoff, exact Fraction integer bps separate FP/FN evaluation (null zero-denominators), append-only cluster-snapshots.db schema 1 with UPDATE/DELETE/INSERT triggers & read-only verifier, and 4 pure-Python zero-env CLIs (build-cluster-snapshot / commit-cluster-snapshot / verify-cluster-ledger / evaluate-cluster-snapshot). Real-source labeled FP/FN validation remains pending for G4.

### `RPT-01` 实现报告截点与引用检查
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`NLP-02`, `ENG-05`
- 可写路径：`src/market_intel/report/selection.py`, `src/market_intel/report/validation.py`, `tests/report/test_selection.py`, `tests/report/test_validation.py`
- 当前进展：Batch52 accepted after QA-B52 Round-2 PASS (927 run, 923 passed, 4 Windows symlink skips, 0 failed): implemented frozen rpt01-selection-validation-v0.1 contracts (report-selection-draft/0.1, report-citation-gate/0.1), dual-source strict cutoff selection (store R01/R02/R03 + verified NLP-02 extraction overlay with late execution/review blocking), facts/interpretations/watch_items separation with empty_topics_omitted=true, fail-closed 11-code citation gate, sanitized Markdown renderer, and strictly read-only zero-env CLIs select-report-inputs & validate-report-citations. End-to-end live G3 publication and RPT-02 template integration remain pending.

### `RPT-02` 实现双模板、降级与原子归档
- 负责人：`model-report-agent` | 闸门：`G3` | 依赖：`RPT-01`
- 可写路径：`src/market_intel/report/templates/`, `src/market_intel/report/render.py`, `tests/report/test_render.py`, `docs/report-samples/`
- 当前进展：Batch53 accepted after QA-B53 Round-1 PASS with 0 blocking defects (949 run, 945 passed, 4 Windows symlink skips, 0 failed): implemented frozen rpt02-dual-render-archive-v0.1 contracts (dual-report-manifest/0.1, dual-report-verification/0.1), pure sanitized HTML & Markdown template renderers (report/templates/), RPT-01 citation-gate-guarded atomic publisher (zero archive writes on citation failure, honest 10-code degradation vs published derivation, non-overwriting atomic staging & independent supplement revisions), read-only deterministic re-render parity verifier, and zero-env CLIs publish-dual-report & verify-dual-report. Live-source end-to-end G3 release and human review remain pending.

### `REV-01` 冻结判断与评价协议
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`MKT-02`, `NLP-03`
- 可写路径：`src/market_intel/review/protocol.py`, `src/market_intel/review/predictions.py`, `tests/review/test_protocol.py`, `docs/review-protocol.md`
- 当前进展：Batch25 synthetic receipt-based session planning accepted. Batch54 accepted after QA-B54 Round-2 PASS (979 run, 975 passed, 4 Windows symlink skips, 0 failed): froze formal docs/review-protocol.md & docs/contracts/rev01-protocol-predictions-v0.1.md, implemented review/protocol.py (5 strict bidirectional contracts + R04 strict opens_at > committed_at window planner) & review/predictions.py (append-only review-predictions.db schema 1 with UPDATE/DELETE/INSERT triggers, two-phase commit sealing, context-locked non-forking correction chains, and strictly read-only verifier), plus zero-env CLIs freeze-evaluation-protocol / commit-prediction / verify-prediction-ledger. Authorized real market calendar, price feeds, and downstream REV-02 AR/CAR evaluation remain pending for G4.

### `REV-02` 实现成熟队列与AR/CAR核对
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`REV-01`
- 可写路径：`src/market_intel/review/calculate.py`, `src/market_intel/review/maturity.py`, `tests/review/test_calculate.py`, `tests/review/test_maturity.py`
- 当前进展：Batch26 synthetic close-gated two-leg AR/CAR calculation accepted. Batch55 accepted after QA-B55 Round-1 PASS with 0 blocking defects (85 targeted pass; 1022 full run, 1018 passed, 4 Windows symlink skips, 0 failed): froze docs/contracts/rev02-maturity-ar-car-v0.1.md, implemented review/maturity.py (review-market-snapshot/0.1, maturity-queue-entry/0.1, maturity-queue/0.1, R05 strict excluded > unavailable > pending > eligible precedence without zero-fill, single-tx read-only anti-lookahead queue) & review/calculate.py (exact Fraction 8-decimal AR/CAR for open-close & close-close, benchmark_relative & absolute_return, unrounded integer bps hit rules, append-only review-results.db schema 1 with UPDATE/DELETE/INSERT triggers, R06 first_evaluation & revision_recalculation chain, pre-Tx1 zero-write guards, and strictly read-only independent recomputation verifier), plus pure-Python zero-env CLIs freeze-market-snapshot / build-maturity-queue / evaluate-prediction / verify-review-results-ledger. Authorized real market feeds and real-data G4 evaluation remain pending.

### `REV-03` 实现周度样本与结果报告
- 负责人：`data-review-agent` | 闸门：`G4` | 依赖：`REV-02`
- 可写路径：`src/market_intel/review/summary.py`, `tests/review/test_summary.py`, `docs/review-samples/`
- 当前进展：Batch27-29 synthetic weekly summary/replay/markdown accepted. Batch56 accepted after QA-B56 Round-1 PASS with 0 blocking defects (109 targeted pass; 1053 full run, 1049 passed, 4 existing Windows symlink skips, 0 failed): froze docs/contracts/rev03-weekly-summary-v0.1.md, implemented review/summary.py (weekly-review-summary/0.1, weekly-review-manifest/0.1, weekly-review-verification/0.1, strict R07 union-deduplicated independent_event_families, zero cross-protocol mixing by evaluation_protocol_sha256, exact Fraction R-7 linear-interpolated CAR quantiles & integer bps rates with null zero-denominators, anti-lookahead R06 latest_as_of/first_evaluation_only selection & superseded-family handling, mandatory non-causality/non-validity/uncalibrated-confidence disclosures, sanitized deterministic HTML & Markdown renderers, atomic non-overwriting publisher, and strictly read-only rerender & dual-ledger verifier), generated & verified clearly-synthetic sample archive docs/review-samples/synthetic-weekly-review-demo/, and added pure-Python zero-env CLIs summarize-weekly-review / publish-weekly-review / verify-weekly-review. Authorized real market feeds and real-data G4 weekly evaluation remain pending.

### `OPS-01` 实现调度、锁与漏跑恢复
- 负责人：`coordinator` | 闸门：`G3` | 依赖：`RPT-02`, `SRC-03`
- 可写路径：`src/market_intel/ops/jobs.py`, `src/market_intel/ops/status.py`, `scripts/windows/`, `tests/ops/test_jobs.py`, `docs/operations.md`
- 当前进展：Batch41/46/48 offline lock/journal/recovery planner, guarded session runner & workspace health audit accepted. Batch57 accepted after QA-B57 Round-2 PASS with 0 remaining defects (B57-QA-01 fixed; 106 targeted pass; 1062 full run, 1058 passed, 4 existing Windows symlink skips, 0 failed): froze docs/contracts/ops01-jobs-status-v0.1.md, implemented ops/jobs.py (lock-guarded RPT-01/RPT-02 dual-brief job orchestrator with pre-lock zero-dirty guards, duplicate trigger/corrupt lock/stale-lock archival/citation-blocked/network-failure/runtime-failure/retrospective-catchup honesty & deterministic Windows template bundle export/verify), ops/status.py (strictly read-only ops-status-report/0.1 & sanitized Markdown renderer), verified disabled dry-run scripts/windows/ templates (compatible with Windows PowerShell 5.1 -File), docs/operations.md runbook, and 3 pure-Python zero-env CLIs (ops-run-dual-brief / ops-status-report / ops-windows-templates). Real Windows Task Scheduler registration and 7-trading-day observation remain pending for G3/QA-02.

## 3. 待开发任务队列

**等待前置依赖**：

| 任务 | 标题 | 闸门 | 未满足依赖 |
| :--- | :--- | :--- | :--- |
| `QA-01` | 独立集成、故障与时间边界回归 | `G5` | `OPS-01`, `REV-03` |
| `QA-02` | 运行观察、手册与最终交付验收 | `G5` | `QA-01` |
| `WB-02` | WorkBuddy时间与收益黑盒复核 | `G4` | `REV-02` |
| `WB-03` | WorkBuddy报告阅读与证据抽检 | `G3` | `RPT-02` |

## 4. 最近批次收尾（`batch59_work_packages`）

- `B59-DESIGN`（`done` / `antigravity_lead`）：`docs/contracts/mkt02-market-sync-v0.1.md`, `collaboration/codex/B59-MKT02-MARKET-SYNC-task.md`, `collaboration/task-board.json`, `docs/ACTIVE_CONTEXT.md`
- `B59-MKT02-MARKET-SYNC`（`done` / `codex_dev`）：`src/market_intel/market/__init__.py`, `src/market_intel/market/calendar.py`, `src/market_intel/market/quality.py`, `src/market_intel/market/ledger.py`, `src/market_intel/cli.py`, `tests/fixtures/market/`, `tests/market/test_mkt02_market_sync.py`, `docs/development-status-plan-20261205-batch59.md`, `collaboration/task-board.json`, `docs/ACTIVE_CONTEXT.md`
- `QA-B59`（`done` / `independent_qa`）：`tests/test_batch59_mkt02_qa.py`, `docs/verification/batch-59-review.md`

## 5. 新会话最小启动清单

1. 必读：`AGENTS.md` + 本文件 `docs/ACTIVE_CONTEXT.md` + `docs/development-status-plan-20261205-batch59.md`
2. 按需读：本轮任务对应的 `docs/contracts/*.md` 与允许修改的 2~3 个源码/测试文件
3. 刷新本文件：更新 `collaboration/task-board.json` 后运行 `./.venv/Scripts/python.exe scripts/build-active-context.py`
