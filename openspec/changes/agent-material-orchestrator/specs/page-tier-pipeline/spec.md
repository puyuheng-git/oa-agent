## ADDED Requirements

### Requirement: Page snapshots use tiered processing
When `page_tier_enabled` is true and the message contains `OA_PAGE_SNAPSHOT_V1`, the system SHALL process the snapshot through tiers L0 (structural extract), L1 (cheap summary), and optionally L2 (full page subagent), instead of unconditionally running a full page subagent on every such message.

#### Scenario: Default stops at L1 for typical pages
- **WHEN** a page snapshot is present and escalate rules do not require L2
- **THEN** the system MUST produce at least L0 or L1 page material for the View and MUST NOT automatically run L2

#### Scenario: No snapshot skips page chain
- **WHEN** the employee message has no `OA_PAGE_SNAPSHOT_V1`
- **THEN** the page tier pipeline MUST be skipped

### Requirement: Automatic L2 is bounded and escalates on rules
The system SHALL escalate to L2 only when configured thresholds or explicit need are met, and MUST run at most one automatic L2 page subagent per run.

#### Scenario: Large table escalates
- **WHEN** page row count or size exceeds `page_escalate_row_threshold` (or equivalent configured threshold)
- **THEN** the pipeline MAY run L2 after lower tiers and MUST record that escalation

#### Scenario: Second automatic L2 blocked
- **WHEN** automatic L2 has already completed once in the same run
- **THEN** further automatic L2 MUST NOT start; deeper work requires an explicit main-Agent spawn

### Requirement: L1 uses short budget
L1 summary generation MUST use a short output budget and SHOULD prefer a configured fast/small `llm_model_id` when set.

#### Scenario: L1 output capped
- **WHEN** L1 runs
- **THEN** its model output MUST respect `page_l1_max_output_tokens` (or equivalent) and the resulting digest MUST be what enters View.`page` unless L2 replaces it
