import type { ProjectDefinition } from '@/features/work/types/ProjectDefinition';

/** First message of a project-definition session: the agent reads the contract and converses with the user. */
export const defineProjectMessage = (projectName: string, definition: ProjectDefinition | null): string => [
  `Define the project ${projectName} as a whole before any feature is designed,.`,
  '',
  'Work as the definition agent:',
  '1. For every shell tool call, including the first, run exactly one allowed read-only command. Never combine commands with `&&`, `;`, pipes or newlines. Start by reading the proposal contract with one standalone scoped API request; inspect repository files in later, separate tool calls. If a command is denied, retry with one supported command by itself without broadening the command or API scope.',
  '2. Read the proposal contract in the `contract` field of GET /sessions/{sessionId}/work/agent/definition and the repository as it is (README, AGENTS.md, existing code and docs).',
  '3. Converse with me: problem, users, closed scope and what is out of scope, stack, components, data, integrations, global decisions (including the tests policy) and an ordered roadmap of features.',
  '4. Save each revision with PUT /sessions/{sessionId}/work/agent/definition/proposal (vision, architecture, decisions, roadmap and a complete foundations FeatureDraft for Feature 0: Fundaciones). Read the current one first with GET /sessions/{sessionId}/work/agent/definition and send its proposalId as previousProposalId.',
  '5. Do not register features, change the repository or accept the proposal: only I accept it, from Planification. Fundaciones must hold the docs task, the technical base tasks and, for web applications, the infra task that follows the Deploy brief with tests on.',
  ...(definition?.state === 'DEFINED'
    ? ['', 'The project already has an accepted definition: propose changes to it, keeping what was already created.'] : []),
].join('\n');

/** First message of an orchestrator session that designs the next pending roadmap entry as a normal feature. */
export const designNextMessage = (
  projectName: string, entry: { key: string; title: string; goal: string; dependsOn: string[] },
  previous: { title: string; featureId: string | null } | null, foundationsId: string | null,
): string => [
  `Design the next roadmap entry of ${projectName} as a normal factory feature: "${entry.title}" (key: ${entry.key}).`,
  `Goal: ${entry.goal}`,
  '',
  'Work as the orchestrator:',
  '1. Read docs/VISION.md, docs/ARCHITECTURE.md, docs/DECISIONS.md and docs/ROADMAP.md when they exist, and the real code. Respect their decisions or propose changing them explicitly.',
  '2. Read the project definition with GET /sessions/{sessionId}/work/agent/definition.',
  `3. Register the feature with POST /sessions/{sessionId}/work/agent/features (spec and tasks with category, acceptance criteria, auto-merge and tests), depending on ${previous?.featureId
    ? `the feature of the previous entry "${previous.title}" (${previous.featureId})` : `Fundaciones${foundationsId ? ` (${foundationsId})` : ''}`}.`,
  `4. Link it to the roadmap entry with PUT /sessions/{sessionId}/work/agent/definition/roadmap/${entry.key} {"featureId": "<the new feature id>"}.`,
  '5. Do not start it: I review and Start it from Planification.',
].join('\n');
