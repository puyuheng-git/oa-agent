## ADDED Requirements

### Requirement: Specialized subagent types are available
In addition to `page` and `general`, the system SHALL support specialized subagent types at least including `explore`, `sheet`, and `verify`. Creating a subagent with an unsupported type MUST fail with a clear error.

#### Scenario: Spawn explore succeeds
- **WHEN** the parent agent spawns a subagent with `type=explore` and a non-empty goal
- **THEN** the registry MUST create an alive subagent record of that type

#### Scenario: Unknown type rejected
- **WHEN** the parent agent spawns a subagent with an unknown type
- **THEN** the system MUST reject the spawn and MUST NOT create a record

### Requirement: Each type has distinct prompt and tool policy
Each specialized type MUST have its own system prompt and tool allowlist. All subagent types MUST remain read-only for side-effect tools and MUST NOT be allowed to spawn nested subagents.

#### Scenario: Verify type cannot write
- **WHEN** a `verify` subagent attempts a side-effecting tool
- **THEN** the runtime MUST deny the tool call

#### Scenario: Nested spawn denied
- **WHEN** any subagent attempts `builtin.subagent_spawn` or equivalent
- **THEN** the runtime MUST deny the call

### Requirement: Type-specific budgets
Each type MAY define a default `max_rounds` and optional `llm_model_id`. Publish or runtime config MAY override these defaults. When a type-specific model is configured, that subagent run MUST use it.

#### Scenario: Override max rounds
- **WHEN** config sets a higher `max_rounds` for `sheet`
- **THEN** a `sheet` subagent run MUST be allowed up to that round limit

### Requirement: Verify subagent reports pass or fail to parent
A `verify` subagent result returned to the parent MUST include a clear pass/fail outcome (or equivalent status) plus a short rationale, so the parent can decide whether to respond or replan.

#### Scenario: Fail outcome is visible to parent
- **WHEN** a `verify` subagent finishes with a failing assessment
- **THEN** the parent observation MUST include a fail outcome and rationale text
