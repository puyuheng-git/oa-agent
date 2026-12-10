# Senior Code Review: agent-material-orchestrator (P0–P3)

**Reviewer:** Senior Code Reviewer (read-only)  
**Range:** merge-base `b1dbad3` … HEAD `42e97a3`  
**Artifacts:** `design.md`, four OpenSpec capability specs, `final-review-core.diff`, live read of `oa_assistant.py` wiring  
**Tests:** Not re-run (implementers reported ~25–41 related tests green)

---

## Executive summary

The feature delivers the intended **architecture**: Ready Context View before budget fit, page **L0→L1→optional L2** via Material Orchestrator (replacing unconditional `maybe_auto_spawn_page` on the hot path), **material_id**-based page cache, FanoutScheduler with **batch/await**, degrade/cancel at the scheduler layer, and **material_progress** / **scheduler_progress** / **scheduler_degraded** events. Rollback flags (`page_tier_enabled`, `scheduler_enabled`) are present; P2 fan-out defaults **off**.

**Verdict: Needs fixes** before calling P3 fully closed, but **tomorrow acceptance is reasonable** for a **staged rollout** of P0–P1 (page View + tiering) with `scheduler_enabled=false`, provided ops configure L1 model routing and the two Important gaps below are tracked.

| Severity | Count | Theme |
|----------|------:|-------|
| Critical | 1 | Material prep cancel not wired to run cancel |
| Important | 4 | Attachment full-text vs spec; global slot config; timeout threads; prod safety assert |
| Minor | 5 | Release copy, task_max_parallel catalog, 4.3 stats, 5.2 live benchmarks, style |

---

## Spec compliance (by capability)

### Ready Context View (`ready-context-view/spec.md`)

| Requirement | Status | Notes |
|-------------|--------|-------|
| Main human excludes raw `OA_PAGE_SNAPSHOT_V1` | **Pass** | `_main_human` uses `ready_view.employee` + `employee_text_without_snapshot`; page digest in `long_term_memory` / system-side memory blocks, not human |
| Page digest vs raw mutually exclusive on main | **Pass** | `prepare_materials` + `page_digest_block`; tests in `test_understand_page_view.py` |
| Attachments by `material_id`, no duplicate full text each round | **Partial** | Registry + digest path exists; **full-text paths still inject every ReAct round** when `projection.mode == "full"` (see Important #2) |
| `fit_messages` after View assembly | **Pass** | Understand builds memory with page block before `_understand` → `_fit_model_messages` |

### Material Orchestrator (`material-orchestrator/spec.md`)

| Requirement | Status | Notes |
|-------------|--------|-------|
| DAG before main LLM; no final answer / no writes | **Pass** | `prepare_materials` in understand prelude; nodes are read-only |
| Parallel independent nodes | **Pass** | `attach_summarize` ∥ `page_l0` via FanoutScheduler |
| Timeout → degraded view | **Pass** | `_apply_dag_timeouts`, L1 fail → L0; test `test_page_l1_timeout_degrades_to_l0` |
| Cancel propagates to material tasks | **Fail** | Uses `material_should_cancel`; **never set** (see Critical #1) |
| `material_progress` observable | **Pass** | Stable `kind`/`node`/`status` metadata; test coverage |

### Page tier pipeline (`page-tier-pipeline/spec.md`)

| Requirement | Status | Notes |
|-------------|--------|-------|
| L0→L1 default; L2 only on rules | **Pass** | `page_auto_l2` default false; escalate heuristic + threshold |
| Max one automatic L2 per run | **Pass** | `_page_l2_done`; test `test_prepare_escalate_runs_l2_once` |
| L1 short budget + optional model | **Pass** | `page_l1_max_output_tokens`; `service._page_l1_model_pairs` → `ctx.page_l1_model_pairs` |
| No snapshot → skip chain | **Pass** | `test_prepare_no_snapshot` |

### Fan-out scheduler (`subagent-fanout-scheduler/spec.md`)

| Requirement | Status | Notes |
|-------------|--------|-------|
| `spawn_batch` / `await`; no nesting | **Pass** | Allowlist blocks batch tools in subagents; batch rejects `page` |
| depends_on cycle fail-fast | **Pass** | Kahn in `scheduler._detect_cycle` |
| Parallelism, timeout, cancel | **Pass** | Tests in `test_subagent_scheduler.py`; `should_cancel` on **fan-out** path uses `ctx.should_cancel` |
| Shared global concurrency slot | **Partial** | `GlobalSlot` singleton used by scheduler; material DAG uses same class, but **limit hardcoded 4**, not release-driven (Important #3) |
| Degrade serial + `scheduler_degraded` | **Pass** | `builtin_runtime` catch → `_run_batch_serial` + event |

---

## What was done well

1. **Clear layering:** `view.py` / `orchestrator.py` / `page_tiers.py` / `scheduler.py` match the design doc; catalog + runtime wiring for batch tools is complete.
2. **Idempotent page materials:** `snapshot_hash` + `store_page_material` preserve `material_id` across repeats in-run.
3. **Safe defaults:** `scheduler_enabled: False`, `page_auto_l2: False`; page tier on by default with L1 fallback to L0.
4. **Test depth:** DAG timeout, idempotency, batch overlap/cancel/cycle, View/human stripping, scheduler degrade paths.
5. **Write/confirm path isolation:** Changes concentrated in material/subagent/read paths; no edits to confirmation card write tools in this diff package.

---

## Issues

### Critical

#### C1 — Run cancel does not reach Material Orchestrator

**Spec:** material-orchestrator — cancel mid-prep.  
**Code:** `orchestrator._run_material_dag` passes `should_cancel=getattr(ctx, "material_should_cancel", None)`, but **`material_should_cancel` is never assigned**; `engine` only sets `ctx.should_cancel`.

**Impact:** User cancel during `prepare_materials` (L1 LLM or L2 `spawn_and_run`) may block until node timeout (default 60s) or completion.

**Fix (surgical):** Alias at run context build time, e.g. `ctx.material_should_cancel = ctx.should_cancel` (or pass `ctx.should_cancel` directly). Add one integration test mirroring `test_cancel_mid_batch`.

---

### Important

#### I1 — Attachment full-text re-injection vs OpenSpec

**Spec:** Ready Context View — reuse `material_id` digest; do not append full attachment text again each ReAct round.

**Code:** `_full_text_prompt_block` and `_attachment_prompt_only` (when `projection.mode == "full"`) intentionally inject **full** text into `prompt_block` / memory on first and subsequent rounds (`oa_assistant.py` ~1711–1717, ~1853–1864). Comments cite avoiding docx/pdf Skill 空转.

**Impact:** Token regression on multi-round attachment threads; spec acceptance checklist item 2.3 is **not** strictly met.

**Recommendation:** Either (a) align implementation to digest-only after first projection with explicit “deepen by material_id” tool path, or (b) amend the spec/design to document the **budget-full exception** and cap rounds.

#### I2 — Global concurrency slot not operator-configurable

**Design decision 7:** shared slot with configurable ceiling.  
**Code:** `get_global_slot()` defaults `_DEFAULT_GLOBAL_LIMIT = 4` with no `releases.py` / `DEFAULT_CONFIG` key.

**Impact:** Material DAG + fan-out + live subagents may exceed intended quota in busy workers; tuning requires code change.

#### I3 — Task timeout does not stop in-flight work

**Code:** `FanoutScheduler._run_one` marks `timeout` when `join` expires but **daemon worker threads keep running** (`run_task`, including L1 LLM and L2 page subagent).

**Impact:** Orphan model calls after timeout; possible late writes to `state.page_entry` (race with `_apply_dag_timeouts`). Acceptable for MVP if timeouts are rare; risky under load.

**Mitigation direction:** Cooperative cancel inside `run_page_l1` / `spawn_and_run`, or non-daemon workers with documented leak tradeoff.

#### I4 — `assert_main_human_safe` only in tests

Production `_main_human` does not call `assert_main_human_safe`. Regression relies on tests, not a fail-fast invariant.

**Suggestion:** Call under debug flag or `assert` in understand path after assembly.

---

### Minor

1. **M1** — `releases.py` label for `scheduler_enabled`: “材料跨轮调度” mislabels P2 **fan-out batch** (not cross-round material deepen).
2. **M2** — `task_max_parallel` documented in catalog but absent from `DEFAULT_CONFIG` / `releases.py` (falls back to `MAX_PARALLEL=2`).
3. **M3** — OpenSpec task **4.3** latency/stats hooks still open (acknowledged optional).
4. **M4** — Task **5.2** “before/after sample runs” marked done via unit tests only; no scripted duration/L2-rate audit artifact.
5. **M5** — Several new modules missing trailing newline (`view.py`, `attachments.py`, `orchestrator.py`, `scheduler.py`).

---

## Key wiring review (`oa_assistant.py`)

| Location | Behavior | Assessment |
|----------|----------|------------|
| Understand prelude ~2191–2200 | `prepare_materials` once per run (`_page_subagent_done`); `page_digest_block` → `mem_parts` | Correct; decoupled from `skip_attach` |
| `_understand` `_main_human` ~2357–2365 | Strips snapshot for LLM human | Correct |
| `_fit_model_messages` after full message list | Budget after View + memory | Matches spec |
| Attachment helpers ~1683–1727, 1853–1871 | Material registry + mixed full/digest policy | See I1 |

---

## Rollback and operations

| Flag | Effect |
|------|--------|
| `page_tier_enabled: false` | Early return in `prepare_materials`; employee strip only, no page digest |
| `scheduler_enabled: false` | Batch tools reject; serial single spawn unchanged |
| `page_auto_l2: false` (default) | No automatic page subagent; manual `subagent_spawn` still available |

**Pre-production checklist:**

- Set `page_l1_model_id` (or confirm router small pool resolves) so L1 does not silently always fall back to L0.
- Keep `scheduler_enabled` false until fan-out needed.
- Monitor `material_progress` / `scheduler_degraded` rates after enable.

---

## Test coverage assessment

| Area | Tests | Gap |
|------|-------|-----|
| View / human strip | `test_ready_context_view`, `test_understand_page_view` | — |
| Orchestrator / tiers | `test_material_orchestrator`, `test_page_tiers` | No material **cancel** test |
| Scheduler | `test_subagent_scheduler`, `test_builtin_subagent_batch` | — |
| Release fields | `test_release_page_tier_fields` | No `task_max_parallel` field test |

---

## Recommendation

| Question | Answer |
|----------|--------|
| **Overall** | **Needs fixes** (C1 required for P3 sign-off; I1–I3 should be scheduled or spec-updated before broad production) |
| **Tomorrow acceptance** | **Reasonable** for **P0–P1**: page Ready Context View + tiering on staging, with cancel fix as fast-follow if not merged tonight |
| **P2 fan-out** | Accept as **off-by-default** feature; enable per release after soak |
| **Archive OpenSpec** | After C1 fix + product sign-off on attachment policy (I1) |

---

## Suggested fix order (minimal)

1. Wire `material_should_cancel` → `should_cancel` + test (~15 LOC).
2. Product decision on attachment digest vs full-text (implement or amend spec).
3. Expose `global_slot_limit` (or reuse single key) in release config.
4. Optional: `assert_main_human_safe` in debug builds.

*Review complete — no repository mutations performed.*

---

## Fix Follow-up

| ID | Status | Change |
|----|--------|--------|
| **C1** | Fixed | `prepare_materials` aliases `ctx.material_should_cancel` from `ctx.should_cancel`; DAG `await_batch` and `run_task` check run cancel |
| **I1** | Fixed | `_attachment_prompt_only` / `_full_text_prompt_block` use `attachment_mem_prompt_block` (digest registry); tests extended |
| **I2** | Fixed | `task_max_parallel` in `DEFAULT_CONFIG` + `releases.py`; `global_slot_limit_from_config` + `get_global_slot` on scheduler create |
| **I3** | Partial | `TaskSpec.cancel_event` set on timeout/cancel; material `run_task` + fan-out `_run_fanout_task` cooperate; daemon workers may still finish orphaned LLM calls |
| **I4** | Skipped (prod) | `assert_main_human_safe` remains test-only (`test_understand_page_view.py` / `test_ready_context_view.py`) |

**Tests:** `uv run pytest` on material orchestrator, attachments, scheduler, builtin batch, understand page view — green.