# Session statuses

Interactive session status is shared by the sessions API and SPA. The server folds the agent event
stream into the current status; `turn.result` alone does not mean that the session is ready.

| Status | Meaning |
| --- | --- |
| `provisioning` | Workspace and provider runtime are being prepared. |
| `ready` | No turn is running and the provider can accept a message. |
| `working` | The agent is processing a turn. |
| `waiting` | The agent is waiting for a permission or answer. |
| `compacting` | Conversation context is being compacted. |
| `limited` | The adapter classified the provider response as exhausted quota. `quotaResetsAt` is included when known. New messages are retained in the queue and a new send retries delivery. |
| `failed` | The turn or provider connection failed. Recoverable sessions offer reconnect; this is never shown as Ready. |
| `closed` | The session has been closed. |

The view may derive `deploying`, `deployed` and `blocked` from deployment or work-item state. These
display states do not replace the session's underlying status. A quota refusal is distinguished from
a transient rate limit only by the adapter's structured `quota_exhausted` event. All terminal
provider errors leave the session in `failed`; a successful turn returns it to `ready`.
