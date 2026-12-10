## ADDED Requirements

### Requirement: Ready Context View is the sole main-model material surface
The system SHALL assemble a Ready Context View before the main Agent LLM call, with partitions `employee`, `page`, `attachments`, `observations`, and `memory`. Each material entry MUST include `material_id`, `kind`, and `digest`, and MAY include `blob_ref` for full text stored outside the main prompt.

#### Scenario: Main human excludes raw page snapshot
- **WHEN** the employee message contains `OA_PAGE_SNAPSHOT_V1` and Material Orchestrator has produced a View
- **THEN** the main Agent human message MUST equal View.`employee` (snapshot body removed) and MUST NOT contain the raw snapshot markers or snapshot body

#### Scenario: Page and raw snapshot are mutually exclusive on main side
- **WHEN** View.`page` digest is injected into the main prompt
- **THEN** the same run's main prompt MUST NOT also include the raw page snapshot text

#### Scenario: Attachments referenced by material_id across ReAct rounds
- **WHEN** attachment full text was projected into a material entry in an earlier ReAct round of the same run
- **THEN** later rounds MUST reuse that `material_id` digest and MUST NOT append a second full-text copy of the same attachment into the main prompt

### Requirement: Budget fitting applies after View assembly
The system SHALL run existing context budget fitting (`fit_messages` or equivalent) on messages built from the Ready Context View, not on a prompt that still embeds raw snapshot alongside page digest.

#### Scenario: Fit after assemble
- **WHEN** main Agent messages are prepared for an LLM call
- **THEN** View assembly MUST complete before budget fitting truncates or drops history
