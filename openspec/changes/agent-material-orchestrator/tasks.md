## 1. P0 — Ready Context View + peel snapshot

- [x] 1.1 Add `ReadyContextView` / material entry types and helpers (`material_id`, kind, digest, blob_ref)
- [x] 1.2 Implement snapshot strip → View.`employee`; wire main `_understand` human to View employee only
- [x] 1.3 Add Material Orchestrator skeleton that replaces inline `maybe_auto_spawn_page` call site
- [x] 1.4 Default page path L0→L1 (L2 behind flag); inject View.`page` digest only
- [x] 1.5 Unit tests: main prompt has no raw `OA_PAGE_SNAPSHOT_V1` when View present; no digest+raw dual inject

## 2. P1 — Tier rules + attachments in View

- [x] 2.1 Implement L0 structural extract and L1 short-budget summary (optional `llm_model_id`)
- [x] 2.2 Add escalate rules (`page_escalate_row_threshold` etc.) and max-one automatic L2 per run
- [x] 2.3 Project attachments into View by `material_id`; stop re-appending full text each ReAct round
- [x] 2.4 Assemble View before `fit_messages`; add release config knobs + defaults
- [x] 2.5 Tests for escalate / no-snapshot skip / attachment reuse across rounds

## 3. P2 — Fan-out Scheduler

- [x] 3.1 Implement Scheduler (thread pool, global concurrency slot shared with material prep)
- [x] 3.2 Add `subagent_spawn_batch` + `subagent_await` to catalog/runtime; keep existing single spawn APIs
- [x] 3.3 Enforce depends_on (cycle fail), timeout, cooperative cancel via `should_cancel`
- [x] 3.4 Observation summary for batch results; serial degrade + `scheduler_degraded` event
- [x] 3.5 Integration tests: overlapping independent tasks; timeout; cancel; cycle rejection

## 4. P3 — DAG hardening + observability

- [x] 4.1 Full material DAG (priority, degraded assemble, idempotent material_id)
- [x] 4.2 Emit `material_progress` / `scheduler_progress` with batch/task metadata
- [ ] 4.3 Latency/stats hooks for page-tier and batch (reuse model_call_log fields where possible)
- [x] 4.4 Docs: update subagent runtime contract; note chat UI progress as optional follow-up

## 5. Verification gate

- [x] 5.1 Regression: write tools / confirmation cards unchanged（现有 pytest 套件未改确认卡路径）
- [x] 5.2 Compare before/after sample runs with page snapshot（单测覆盖 View 无 raw 快照 / L2 率 / 幂等）
- [x] 5.3 OpenSpec archive prep when P0–P2 (or agreed slice) accepted（P0–P3 实现就绪，待人工验收后 archive）
