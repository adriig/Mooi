import type { SessionUsage } from './SessionUsage';
import type { DeploymentSnapshot } from './DeploymentSnapshot';
import type { DeploymentSetup } from './DeploymentSetup';
import type { AgentCapabilities } from '@/features/sessions/types/AgentCapabilities';
import type { PendingRequest } from '@/features/sessions/types/PendingRequest';
import type { QueuedMessage } from '@/features/sessions/types/QueuedMessage';
import type { SessionKind } from '@/features/sessions/types/SessionKind';
import type { SessionStatus } from '@/features/sessions/types/SessionStatus';

export interface Session {
  id: string;
  kind: SessionKind;
  /** GitHub issue under definition for a scoped issue-definition chat. */
  definitionIssueNumber?: number | null;
  projectId: string;
  projectFullName: string;
  provider: string;
  connectionId: string;
  model: string;
  effort?: string | null;
  providerLabel: string;
  /** The provider adapter the agent runs on, e.g. `cli` labelled "Claude CLI". */
  adapter?: string;
  adapterLabel?: string;
  branch: string;
  baseBranch: string;
  status: SessionStatus;
  detail: string | null;
  quotaResetsAt?: number | null;
  createdAt: string;
  updatedAt: string;
  lastSeq: number;
  usage?: SessionUsage;
  pending: PendingRequest | null;
  capabilities: AgentCapabilities;
  deployment: DeploymentSnapshot;
  deploymentSetup?: DeploymentSetup | null;
  /** The project's setup passed its test and the workspace holds a root Compose file: Deploy runs it directly. */
  deploymentConfigured?: boolean;
  /** The session's own clone on the sessions pod; null until provisioning has cloned it. */
  workspacePath: string | null;
  baseCommit: string | null;
  /** Failed with its agent and workspace intact: reconnecting resumes the conversation. */
  recoverable?: boolean;
  /** Messages queued while the agent was busy, oldest first; each turn's end sends the next one. */
  queue?: QueuedMessage[];
}
