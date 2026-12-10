## ADDED Requirements

### Requirement: Main Agent can submit a batch of read-only subagent tasks
When `scheduler_enabled` is true, the system SHALL expose batch submission (e.g. `builtin.subagent_spawn_batch`) that accepts multiple tasks with `type`, `goal`, optional `input`/`label`/`depends_on`/`timeout_ms`, and returns a `batch_id` plus per-task ids. Nested `subagent_*` calls from inside a subagent MUST remain forbidden. Write-effect tools MUST remain unavailable to subagents.

#### Scenario: Batch create returns ids
- **WHEN** the main Agent submits a valid batch of two independent explore/general tasks
- **THEN** the system MUST return a `batch_id` and two alive subagent task ids without nesting

#### Scenario: Cycle in depends_on fails fast
- **WHEN** batch `depends_on` edges form a cycle
- **THEN** the system MUST fail the batch (or the cyclic tasks) immediately without running them

### Requirement: Await aggregates batch results
The system SHALL expose await (e.g. `builtin.subagent_await`) that waits for a `batch_id` or task id list and returns a summary suitable as observation (status, digest/result, facts, optional verdict) without dumping full transcripts into the main system prompt.

#### Scenario: Await completed batch
- **WHEN** all tasks in a batch have finished
- **THEN** await MUST return per-task outcomes and the main Agent MUST be able to continue from that observation

### Requirement: Parallelism, timeout, and cancel are enforced
The Scheduler MUST run ready tasks concurrently up to `task_max_parallel` while sharing the global concurrency slot with Material Orchestrator. Each task MUST honor timeout. Run cancel MUST cooperatively cancel unfinished scheduled tasks. Existing single-task `subagent_spawn` / `subagent_message` / `subagent_destroy` MUST remain available.

#### Scenario: Independent tasks overlap in time
- **WHEN** a batch has two tasks with no mutual dependency and parallel limit ≥ 2
- **THEN** both MUST be observed in running state overlapping in time (or equivalent proof in tests)

#### Scenario: Task timeout
- **WHEN** a scheduled task exceeds its timeout
- **THEN** that task MUST end as timeout/failed and dependents MUST follow the configured skip/cancel policy

#### Scenario: Run cancel
- **WHEN** the run is cancelled while scheduled tasks are running
- **THEN** unfinished tasks MUST be cancelled and MUST NOT continue calling the model after cancellation is observed

### Requirement: Scheduler failure degrades to serial execution
If the Scheduler cannot run in parallel mode, the system MAY fall back to serial `spawn_and_run` semantics and MUST emit a `scheduler_degraded` (or equivalent) signal for observability.

#### Scenario: Degraded serial path
- **WHEN** parallel execution is unavailable
- **THEN** tasks MUST still complete serially when possible and a degraded signal MUST be recorded
