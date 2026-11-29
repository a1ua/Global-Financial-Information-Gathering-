# 双模板简报冲突与修订谱系只读审计契约（v0.1）

本文定义 `session-brief-conflicts/0.1` 契约及只读命令行入口 `inspect-session-brief-conflicts`（对应任务板 `RPT-01` / `NLP-03` 离线衔接原型，隶属 **Batch47 / `B47-SESSION-CONFLICT-VIEW`**）。

本能力在不修改既有 `session-brief-manifest/0.1`、`brief.html`、`brief.md` 及数据库的前提下，对已发布且通过校验的双模板简报执行**严格只读、严格截点内**的冲突证据与修订版本链审计。纯离线运行，不调用模型、不联网、不改写任何历史记录或简报文件。

---

## 1. 核心不变量与防前视规则

1. **前置完整性核验**：分析前必须先调用 `verify_session_brief(db, workspace, report_id, reports_root=reports_root)`；任意清单非法、产物篡改、补版链损坏、证据缺失/哈希不匹配或路径穿越/UNC/符号链接均故障关闭。
2. **全程严格只读**：
   - CLI 必须使用 SQLite 只读 URI 模式（`?mode=ro`）打开 `market.db`；
   - API 要求 `not db.in_transaction`，所有读取在同一只读事务（`BEGIN ... finally: db.rollback()`）或单次快照内完成；
   - 严禁创建或修改工作区、报告目录或数据库中的任何文件。
3. **严格截点与历史不可变（Anti-Lookahead）**：
   - 仅以已发布清单冻结的 `information_cutoff` 与 `input_manifest.event_version_ids` 为基线；
   - 追溯某已纳入逻辑事件（`event_id`）的历史修订链时，仅纳入满足以下全部条件的同 `event_id` 版本：
     1. `version <= published_version`（不偷偷切换为截点后或报告冻结后才出现的高版本）；
     2. `raw.available_at <= cutoff`、`event.available_at <= cutoff`、`evidence.available_at <= cutoff`（晚 1 微秒即排除）；
     3. 非合成记录额外要求 `availability_receipts.committed_at <= cutoff`（缺回执或晚 1 微秒即排除）；
     4. 通过 `validate_bundle({"raw": ..., "event": ..., "evidence": ...})` 且 `raw["content_ref"]` 文件存在、非符号链接且 SHA-256 精确匹配。
   - **冲突不因修订被掩埋**：若某逻辑事件在截点前的早期可见版本（`v1`）带有 `relation == "contradicts"`，即使后续截点前修订版本（`v2`）改为 `supports`/`reports`，`v1` 仍必须在 `direct_contradictions`（`scope="prior_visible_revision"`）与 `revision_chains` 中保留并标注 `superseded_contradiction_preserved`。
4. **跨事件确定性重叠信号（仅限已发布版本集合）**：
   - 沿用 Batch42（`cluster.py`）的确定性分组口径，在已发布 `selected` 事件版本集合内计算：
     - `cross_event_same_title_groups`：不同 `event_id` 且 `(category, tuple(sorted(markets)), title)` 完全相同但 `content_sha256` 不同的组（长度 `>= 2`，含不同逻辑事件）；
     - `cross_event_exact_duplicate_groups`：不同 `event_id` 且 `(category, tuple(sorted(markets)), normalization_version, content_sha256)` 完全相同的组（长度 `>= 2`，含不同逻辑事件）。
   - 不执行自动归并、不改写 `event_id`、不推导传递闭包。
5. **隐私与防原始文本泄漏**：
   - JSON 报告（`session-brief-conflicts/0.1`）仅输出经校验的 ID、版本号、枚举、UTC 时间戳、计数与 SHA-256 哈希；**严禁在 JSON 中输出原始 `title`、`fact_summary`、`quote`、`normalized_text` 或本机文件系统路径**。
   - Markdown 渲染（`render_session_brief_conflicts_markdown(report)`）仅接受已通过 `validate_session_brief_conflicts_report` 校验的 JSON 报告对象，纯内存确定性生成，无任何 I/O。

---

## 2. 数据契约（`session-brief-conflicts/0.1`）

`validate_session_brief_conflicts_report(payload)` 位于 `src/market_intel/contracts/session_brief_conflicts.py`，纯函数、零 I/O、不修改入参。

### 2.1 顶层精确字段

| 字段 | 类型与约束 |
| :--- | :--- |
| `schema_version` | 固定为 `"session-brief-conflicts/0.1"` |
| `report_id` | 1~128 位 `[A-Za-z0-9_-]` |
| `report_type` | `"pre_market"` 或 `"post_market"` |
| `market_session_date` | 严格 ASCII 日历日期 `YYYY-MM-DD` |
| `information_cutoff` | UTC `Z` 时间戳（与已发布清单一致） |
| `input_manifest_sha256` | 64 位小写十六进制 SHA-256（绑定已发布清单） |
| `read_only` | 固定为布尔值 `true` |
| `is_synthetic` | 布尔值（与已发布清单一致） |
| `counts` | 精确 7 键对象（见 §2.2） |
| `relation_breakdown` | 精确 3 键对象 `{"supports": int, "reports": int, "contradicts": int}`，三项之和等于 `counts.published_events` |
| `direct_contradictions` | 数组，按 `(event_id, version, event_version_id)` 升序排序（元素结构见 §2.3） |
| `revision_chains` | 数组，按 `event_id` 升序排序（元素结构见 §2.4） |
| `cross_event_same_title_groups` | 数组，按 `member_event_version_ids` 字典序升序排序（元素结构见 §2.5） |
| `cross_event_exact_duplicate_groups` | 数组，按 `member_event_version_ids` 字典序升序排序（元素结构见 §2.6） |
| `reason_codes` | 去重枚举数组，与统计结果严格一致（见 §2.7） |

### 2.2 `counts` 精确字段与算术不变量

- `published_events`（非负整数，等于 `sum(relation_breakdown.values())`）
- `direct_contradictions`（非负整数，等于 `len(direct_contradictions)`，且等于 `published_contradictions + prior_revision_contradictions`）
- `published_contradictions`（非负整数，等于 `relation_breakdown["contradicts"]`，也等于 `direct_contradictions` 中 `scope == "published_version"` 的条数）
- `prior_revision_contradictions`（非负整数，等于 `direct_contradictions` 中 `scope == "prior_visible_revision"` 的条数）
- `events_with_revision_chains`（非负整数，等于 `len(revision_chains)`，且 `<= published_events`）
- `cross_event_same_title_groups`（非负整数，等于 `len(cross_event_same_title_groups)`）
- `cross_event_exact_duplicate_groups`（非负整数，等于 `len(cross_event_exact_duplicate_groups)`）

### 2.3 `direct_contradictions` 元素精确字段

- `scope`: `"published_version"` 或 `"prior_visible_revision"`
- `event_id`: 合法逻辑事件 ID
- `event_version_id`: 合法事件版本 ID（整个数组内唯一）
- `version`: 正整数（`>= 1`）
- `raw_item_id`: 合法原始条目 ID
- `evidence_id`: 合法证据 ID
- `relation`: 固定为 `"contradicts"`
- `storage_policy`: `"full_text"` | `"excerpt_metadata"` | `"metadata_only"` | `"full_text_fixture"`
- `supersedes_event_version_id`: 可空合法事件版本 ID（不得等于 `event_version_id`）
- `available_at`: UTC `Z` 时间戳（`<= information_cutoff`）
- `bundle_sha256`: 64 位小写 hex（`payload_sha256({"raw": ..., "event": ..., "evidence": ...})`）
- `is_synthetic`: 布尔值

### 2.4 `revision_chains` 元素精确字段

仅收录截点内可见版本数 `>= 2` 的已纳入逻辑事件：
- `event_id`: 合法逻辑事件 ID（数组内唯一）
- `published_event_version_id`: 合法事件版本 ID（必须等于 `versions[-1]["event_version_id"]`）
- `visible_version_count`: 整数（`>= 2`，等于 `len(versions)`）
- `has_contradiction_in_chain`: 布尔值（等于 `any(v["relation"] == "contradicts" for v in versions)`）
- `versions`: 按 `version` 严格递增排序的数组，元素精确字段：
  - `event_version_id`, `version` (`int >= 1`), `raw_item_id`, `evidence_id`, `relation` (`supports|reports|contradicts`), `supersedes_event_version_id` (nullable, `!= event_version_id`), `available_at` (UTC `Z`, `<= information_cutoff`), `bundle_sha256` (64-hex)

### 2.5 `cross_event_same_title_groups` 元素精确字段

- `category`: 合法事件类别枚举（`EVENT_CATEGORIES`）
- `markets`: 非空去重已排序市场列表（`["A"|"US"|"GLOBAL"]`）
- `member_event_version_ids`: 长度 `>= 2`、去重且按字典序排序的事件版本 ID 列表
- `has_contradiction`: 布尔值（等于 `relation_summary["contradicts"] > 0`）
- `relation_summary`: `{"supports": int, "reports": int, "contradicts": int}`（三项之和等于 `len(member_event_version_ids)`）

### 2.6 `cross_event_exact_duplicate_groups` 元素精确字段

- `category`: 合法事件类别枚举
- `markets`: 非空去重已排序市场列表
- `normalization_version`: 非空文本
- `content_sha256`: 64 位小写 hex
- `member_event_version_ids`: 长度 `>= 2`、去重且按字典序排序的事件版本 ID 列表
- `has_contradiction`: 布尔值

### 2.7 `reason_codes` 精确派生规则

允许集合与派生规则（必须去重且与统计值严格一致）：
- 必含：`"read_only_audit"`
- 当 `counts.published_events == 0`：必含 `"no_published_events"`（且不含 `"contradictions_present"`）
- 当 `counts.direct_contradictions > 0`：必含 `"contradictions_present"`；否则必含 `"no_direct_contradictions"`
- 当 `counts.prior_revision_contradictions > 0`：必含 `"superseded_contradiction_preserved"`
- 当 `counts.events_with_revision_chains > 0`：必含 `"revision_history_present"`
- 当 `counts.cross_event_same_title_groups > 0`：必含 `"ambiguous_title_overlap_present"`
- 当 `counts.cross_event_exact_duplicate_groups > 0`：必含 `"exact_duplicate_overlap_present"`
- 当 `is_synthetic == True`：必含 `"synthetic_fixture"`

---

## 3. 本地命令（CLI）

```powershell
# 只读检查已发布双模板简报的冲突证据与修订谱系（JSON 输出）
python -m market_intel inspect-session-brief-conflicts --workspace out/demo --report-id pre_20261106_v1

# 只读输出结构化 Markdown 审计视图（纯内存确定性渲染，不写盘）
python -m market_intel inspect-session-brief-conflicts --workspace out/demo --report-id pre_20261106_v1 --format markdown
```

- 成功退出码 `0`（标准输出为 JSON 或 Markdown）；
- 校验失败、路径非法、报告/证据损坏或数据库缺失统一向标准错误输出固定 JSON 错误并退出 `1`，标准输出为空。

---

## 4. 未验证与边界说明

- 本契约覆盖离线合成及既有受限来源元数据的只读冲突与修订谱系审计。
- 真实模型冲突判定、跨事件语义裁决与人工支持度复核仍待 `NLP-02` / `NLP-03` 真实数据前置解锁。
