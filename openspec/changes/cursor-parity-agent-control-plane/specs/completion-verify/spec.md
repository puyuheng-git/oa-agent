## ADDED Requirements

### Requirement: Verify runs before successful respond when enabled
When publish config `verify_before_respond` is true (default), the system MUST run a completion verification step after tool observations (if any) and before accepting a final employee-facing success reply.

#### Scenario: Default enables verify
- **WHEN** a release omits `verify_before_respond`
- **THEN** verification MUST be treated as enabled

### Requirement: Hard claims require observation evidence
Verification MUST fail when the draft reply asserts that an export/file was produced, a write/submit completed, or cites specific business numeric IDs/amounts that do not appear in the current-turn tool observations (or observation ledger for that turn).

#### Scenario: Fake export claim fails
- **WHEN** the draft reply claims an export or downloadable file was created but no successful export observation exists this turn
- **THEN** verification MUST fail and the system MUST NOT present that claim as a successful final answer

#### Scenario: Number grounded in observation passes
- **WHEN** the draft reply cites a business id or amount that appears in this turn's observations
- **THEN** verification MUST allow that claim for evidence purposes

### Requirement: Failed verify triggers replan or ask
On verification failure, the system MUST either replan (continue the ReAct loop with a corrective instruction) or ask the employee for clarification; it MUST NOT silently drop the failure.

#### Scenario: Failure surfaces to control loop
- **WHEN** verification fails
- **THEN** the run MUST record a verify-failed signal and continue via replan or ask without accepting the invalid final reply

### Requirement: Non-claim chat may skip hard evidence rules
Pure conversational replies that do not assert completed side effects or specific business figures MUST pass verification without requiring tool observations.

#### Scenario: Chitchat without tools passes
- **WHEN** the draft reply is general assistance with no export/submit/numeric business claims and no tools were required
- **THEN** verification MUST pass
