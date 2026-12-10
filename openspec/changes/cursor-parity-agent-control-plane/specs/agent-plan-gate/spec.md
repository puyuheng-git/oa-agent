## ADDED Requirements

### Requirement: Publish config exposes agent_mode
The workflow publish config SHALL support `agent_mode` with values `auto`, `plan_first`, and `execute`. When unset, the system MUST default to `auto`.

#### Scenario: Default mode is auto
- **WHEN** a release has no `agent_mode` field
- **THEN** the runtime MUST behave as `agent_mode=auto`

### Requirement: Plan is required before non-exempt write execution
When `agent_mode` is `plan_first` or `auto`, and the pending work includes a side-effecting/write tool that is **not** plan-gate-exempt, the system MUST present an employee-confirmable plan and MUST NOT execute those tools until the plan is confirmed.

Plan-gate-exempt tools (reversible / download-class): `builtin.export`, `builtin.export_bundle`, `builtin.sheet_query`. These MUST NOT alone trigger a plan confirmation; format ambiguity SHOULD be clarified in conversation instead.

#### Scenario: Auto mode blocks write until confirm
- **WHEN** `agent_mode` is `auto` and the model proposes a non-exempt write or side-effect tool
- **THEN** the system MUST issue a user confirmation containing a plan summary and MUST NOT run the write tool before confirmation

#### Scenario: Export / sheet_query skip plan gate
- **WHEN** `agent_mode` is `auto` or `plan_first` and the model proposes only exempt tools (export / export_bundle / sheet_query), optionally mixed with read-only tools
- **THEN** the system MUST NOT block on a plan-gate user_confirm for that reason alone

#### Scenario: Single read step in auto may run without plan
- **WHEN** `agent_mode` is `auto` and the model proposes a single non-side-effect tool step
- **THEN** the system MAY execute that step without a plan confirmation

### Requirement: execute mode skips plan gate
When `agent_mode` is `execute`, the system MUST NOT require a plan confirmation solely for multi-step or write tools (existing write confirmation tokens for irreversible business actions MAY still apply).

#### Scenario: execute skips plan card
- **WHEN** `agent_mode` is `execute` and the model proposes multiple read tools
- **THEN** the system MUST NOT block on a plan-gate user_confirm for that reason alone

### Requirement: Plan confirmation reuses user_confirm
Plan approval MUST use the existing `user_confirm` intervention/token flow. Expired or rejected plans MUST NOT execute the planned tools.

#### Scenario: Rejected plan does not run tools
- **WHEN** the employee rejects a plan confirmation
- **THEN** the runtime MUST NOT execute the planned tool steps
