# Factory mutation request models

Every factory HTTP mutation body is declared as a Pydantic input model in
`mic-sessions/src/mic_sessions/features/factory.py`. `InputModel` rejects unknown
properties, and constrained fields/enums produce FastAPI `422` responses before
the request reaches mic-mooi. User routes and `/sessions/{session_id}/work/agent`
mirror routes share the same model for each operation.

| Request family | Models | User and agent route coverage |
| --- | --- | --- |
| Settings | `WorkSettingsInput` | `PUT .../work/settings` |
| Project definition and roadmap | `ProjectProposalInput`, `DefinitionRevisionInput`, `RoadmapLinkInput` | proposal, accept, reopen and roadmap link routes |
| Issue definition | `DefinitionProposalInput`, `DefinitionRevisionInput` | issue proposal, accept and reopen routes |
| Feature and items | `FeatureInput`, `ItemUpdateInput` | feature create and item patch routes |
| Tasks | `TaskInput`, `TaskUpdateInput`, `TaskSettingsInput`, `AssignmentInput`, `QaInput` | task create, task patch and issue creation settings |
| Change requests | `ChangeRequestInput`, `ChangeDecisionInput` | request and decision routes |
| Issues | `IssueInput`, `IssueUpdateInput` | issue create and patch routes |
| Definition session | `DefinitionSessionOptions` | issue define route |
| Follow-up issues | `FollowUpDraft` | user and agent follow-up routes |
| Task result reports | `TaskReport`, `ChangeReport` and `TaskFinding` | task and analyst report routes |

Routes without request bodies (start, pause, retry, delete, reassign and issue-item
creation) intentionally remain bodyless. When adding a factory mutation, add or
reuse a constrained model here and on both user and agent routes where applicable;
do not annotate an HTTP body as `Json` or `dict`.
