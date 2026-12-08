## ADDED Requirements

### Requirement: Skill match produces a gate decision
The system SHALL evaluate available skill packs against the employee message (and attachment markers when present) and produce a gate decision that includes matched pack names and whether skill body content is considered loaded for this turn.

#### Scenario: Matching pack is selected
- **WHEN** an employee message matches a skill pack description or configured keywords above the configured threshold
- **THEN** the gate decision MUST list that pack as matched for the turn

#### Scenario: Slash-name force inject wins
- **WHEN** the employee forces a skill via `/name` (or equivalent `forced_skill_content`)
- **THEN** that skill content MUST be treated as loaded regardless of threshold matching

### Requirement: Unloaded skill blocks dependent tools
The system MUST reject invocations of skill-dependent tools (including `builtin.skill_exec` and tools declared as requiring a skill pack) when the required skill body is neither injected nor successfully loaded in the current turn.

#### Scenario: skill_exec without load is rejected
- **WHEN** the model attempts `builtin.skill_exec` for a pack that is not loaded this turn
- **THEN** the runtime MUST NOT execute the script and MUST return an observation instructing the model to load the skill first

### Requirement: Matched skill content is available to the model
When a pack is matched and gating requires it, the system SHALL inject skill content into the model context or require a successful `builtin.skill` load before continuing tool use that depends on that pack, subject to the existing context budget.

#### Scenario: Injected content appears before dependent tool use
- **WHEN** a matched skill is required for the turn
- **THEN** the model context for that turn MUST include the skill body or an explicit load step must succeed before dependent tools run

### Requirement: Skill gate is auditable
The system SHALL emit a run event (or equivalent recorder metadata) for skill gate decisions including matched packs and block actions.

#### Scenario: Block is recorded
- **WHEN** a tool call is blocked by the skill hard gate
- **THEN** a run event MUST record the blocked tool name and required skill pack
