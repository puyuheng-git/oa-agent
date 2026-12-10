## ADDED Requirements

### Requirement: Material preparation runs as a DAG before main understand LLM
The system SHALL run Material Orchestrator preparation tasks as a dependency graph before the main Agent decision LLM consumes the turn's materials. Orchestrator MUST NOT emit the employee-facing final answer and MUST NOT execute write-effect tools.

#### Scenario: Assemble view depends on ready nodes
- **WHEN** page and/or attachment preparation nodes complete (or degrade)
- **THEN** an `assemble_view` step MUST produce Ready Context View for the main Agent

#### Scenario: Independent prep nodes may run in parallel
- **WHEN** two material nodes have no dependency edge between them
- **THEN** the Orchestrator MAY execute them concurrently up to `material_max_parallel` and the shared global concurrency slot

### Requirement: Timeout yields degraded view instead of hanging the run
Each material node MUST honor a timeout. On timeout the node SHALL be marked degraded and the Orchestrator MUST assemble View from lower-tier or partial results rather than blocking the run indefinitely.

#### Scenario: Page L1 timeout uses L0
- **WHEN** `page_l1` exceeds its timeout and `page_l0` succeeded
- **THEN** View.`page` MUST use L0 digest (or explicit degraded marker) and the main Agent turn MUST proceed

### Requirement: Cancel propagates to unfinished material tasks
When the run is cancelled, the Orchestrator MUST signal cancellation to unfinished material tasks and MUST NOT start new ones.

#### Scenario: Cancel mid-prep
- **WHEN** cancel is requested while material tasks are running
- **THEN** unfinished tasks MUST stop or become cancelled and no new material nodes MUST start

### Requirement: Material progress is observable
The system SHALL emit progress events (e.g. `material_progress`) for material node state transitions with enough metadata to identify node kind and status.

#### Scenario: Progress on page tier
- **WHEN** a page tier node starts or completes
- **THEN** a material progress event MUST be recorded for that run
