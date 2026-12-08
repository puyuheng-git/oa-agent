## ADDED Requirements

### Requirement: Run state maintains a todo list
The assistant run state SHALL maintain a `todos` list. Each item MUST include `id`, `title`, and `status` where `status` is one of `pending`, `in_progress`, `done`, or `cancelled`. Optional `evidence` MAY be stored as a short string.

#### Scenario: Empty todos at turn start
- **WHEN** a fresh employee turn begins with no prior todos in the checkpoint
- **THEN** `todos` MUST be an empty list (or equivalent absent treated as empty)

### Requirement: Model can update todos through validated ops
The system SHALL accept validated todo operations from the model decision payload (create/update status/cancel) and apply them to run state. Invalid ops MUST be rejected without corrupting the list.

#### Scenario: Mark todo done
- **WHEN** the model submits a valid op marking an existing todo `done`
- **THEN** that todo's status in run state MUST become `done`

#### Scenario: Unknown todo id rejected
- **WHEN** the model updates a todo id that does not exist
- **THEN** the system MUST reject that op and leave other todos unchanged

### Requirement: Progress channel exposes todos
Employee-visible progress updates SHALL include the current `todos` snapshot (id, title, status at minimum) whenever todos are non-empty or changed in the turn.

#### Scenario: Progress includes todos after update
- **WHEN** todos change during a run
- **THEN** a subsequent progress payload MUST include the updated todos

### Requirement: Strict mode blocks finish with open todos
When publish config `todo_strict` is true, the system MUST NOT complete a successful final respond while any todo remains `pending` or `in_progress`.

#### Scenario: Open todos block strict finish
- **WHEN** `todo_strict` is true and at least one todo is `pending` or `in_progress`
- **THEN** the system MUST NOT emit a successful final employee answer as if the task were complete; it MUST replan, ask, or require todo resolution first
