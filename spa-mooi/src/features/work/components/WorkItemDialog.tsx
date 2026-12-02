import { lazy, Suspense, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { CheckCircle2, ChevronRight, CircleDot, ExternalLink, KeyRound, Network, RefreshCw, RotateCcw, Settings2, Trash2 } from 'lucide-react';
import { projectPath } from '@/app/paths';
import type { AgentConnection } from '@/features/agents/types/AgentConnection';
import {
  createFollowUpIssue, deleteWorkItem, deleteWorkTask, ensureIssueItem, pauseWorkItem, reassignWorkTasks, restartWorkTaskClean, retryWorkTask, startWorkItem,
  updateWorkIssue, updateWorkItem,
  updateWorkTask,
} from '@/features/work/api/workApi';
import { cleanRestartCopy } from '@/features/work/lib/cleanRestart';
import { canAcceptProposal, isProposalComplete } from '@/features/work/lib/proposalValidity';
import { TaskEditor } from '@/features/work/components/TaskEditor';
import { TaskQuickControls } from '@/features/work/components/TaskQuickControls';
import { CommitLink } from '@/features/work/components/CommitLink';
import { WorkChangeRequests } from '@/features/work/components/WorkChangeRequests';
import { useIssueDefinition } from '@/features/work/hooks/useIssueDefinition';
import { WorkRunButton } from '@/features/work/components/WorkRunButton';
import type { UseProjectWork } from '@/features/work/hooks/useProjectWork';
import { taskStyle } from '@/features/work/lib/taskCategories';
import { DEV_BLOCKER_LABEL, devBlocker } from '@/features/work/lib/devBlocker';
import { QA_BLOCKER_LABEL, qaBlocker, qaFindings } from '@/features/work/lib/qaTaskState';
import { entryDeployment } from '@/features/work/lib/workEntries';
import { WORK_KINDS } from '@/features/work/lib/workKinds';
import { WorkChangeBadges } from '@/features/work/components/WorkChangeBadges';
import { ITEM_STATUS, TASK_STATUS, itemStatus, taskEditable, taskState } from '@/features/work/lib/workStatus';
import type { WorkEntry } from '@/features/work/types/WorkEntry';
import type { WorkItem } from '@/features/work/types/WorkItem';
import { Badge } from '@/shared/components/Badge';
import { Button } from '@/shared/components/Button';
import { Modal } from '@/shared/components/Modal';
import { useLiveStore } from '@/stores/liveStore';
import { cn } from '@/shared/utils/cn';
import { formatRelativeTime } from '@/shared/utils/formatRelativeTime';

const MarkdownContent = lazy(() => import('@/features/sessions/components/chat/MarkdownContent'));

interface WorkItemDialogProps {
  projectId: string;
  /** `owner/name` on GitHub, for the commit links. */
  repository?: string | null;
  entry: WorkEntry;
  /** Every feature of the project, to pick the one this feature waits for. */
  features: WorkItem[];
  connections: AgentConnection[];
  work: UseProjectWork;
  onClose: () => void;
}

/**
 * A feature, defect or debt item opened from Work: what it is about, its task breakdown with every
 * task's settings, and the control that starts it. Defects and debt show their GitHub issue; the
 * item that runs one is created the first time its settings are opened.
 */
export const WorkItemDialog = ({ projectId, repository, entry, features, connections, work, onClose }: WorkItemDialogProps) => {
  const { run, busy, actionError } = work;
  const issueDefinition = useIssueDefinition(projectId, entry.issue?.number ?? 0, !!entry.issue);
  const item = entry.item;
  const [openTask, setOpenTask] = useState<string | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [confirmReassign, setConfirmReassign] = useState(false);
  const [reassignMessage, setReassignMessage] = useState<string | null>(null);
  const [restartMessage, setRestartMessage] = useState<string | null>(null);
  const kind = WORK_KINDS[entry.kind];
  const text = item?.spec || entry.issue?.body || '';
  const tasks = item?.tasks ?? [];
  const done = tasks.filter((task) => task.status === 'done').length;
  const status = item ? itemStatus(item) : entry.issue?.state === 'closed' ? ITEM_STATUS.done : ITEM_STATUS.planned;
  const deployment = entryDeployment(entry);
  const hasReassignableTasks = tasks.some((task) =>
    task.status === 'planned' || task.status === 'queued'
    || (task.status === 'attention' && task.sessionId === null));
  const canRequestChange = entry.kind === 'feature' && !!item && (item.status === 'running' || item.status === 'paused');
  const showChangeRequests = canRequestChange || (entry.kind === 'feature' && (item?.changeRequests?.length ?? 0) > 0);

  // Each message belongs to the action that produced it: another task or action drops it.
  useEffect(() => { setRestartMessage(null); setReassignMessage(null); }, [openTask, item?.id]);

  const recalculateAssignments = async () => {
    if (!item) return;
    setRestartMessage(null);
    setReassignMessage(null);
    const result = await run(() => reassignWorkTasks(projectId, item.id));
    setConfirmReassign(false);
    if (result) {
      const unchanged = result.eligibleCount - result.changedCount;
      setReassignMessage(
        `${result.changedCount} assignment${result.changedCount === 1 ? '' : 's'} updated from current quota; `
        + `${unchanged} unchanged.`,
      );
    }
  };

  const start = async () => {
    const target = item ?? (entry.issue ? await run(() => ensureIssueItem(projectId, entry.issue!.number)) : null);
    if (target) await run(() => startWorkItem(projectId, target.id));
  };

  return (
    <Modal open onClose={onClose} size="xl" title={entry.title}
      description={`${kind.label}${entry.issue ? ` #${entry.issue.number}` : ''}${item && tasks.length > 0 ? ` · ${done} of ${tasks.length} tasks done` : ''}`}>
      <div className="flex flex-col gap-5">
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone={kind.tone} icon={kind.icon}>{kind.label}</Badge>
          {entry.column === 'closed' ? <Badge tone="neutral">Closed</Badge> : <Badge tone={status.tone}>{status.label}</Badge>}
          <WorkChangeBadges item={item} />
          {item?.status === 'paused' && item.pauseReason ? (
            <span className="inline-flex min-w-0 items-start gap-1 text-xs font-medium text-warning">
              <KeyRound className="mt-px size-3.5 shrink-0" /> <span className="break-words">{item.pauseReason}</span>
            </span>
          ) : null}
          {deployment ? (
            <Badge tone={deployment.state === 'deployed' ? 'success' : 'neutral'}>
              {deployment.state === 'deployed' && deployment.version ? `Deployed ${deployment.version}`
                : deployment.state === 'unknown' ? 'Unknown version' : 'Pending to deploy'}
            </Badge>
          ) : null}
          {deployment?.state === 'deployed' && deployment.deployedAt ? (
            <span className="text-xs text-ink-subtle">{formatRelativeTime(deployment.deployedAt)}</span>
          ) : null}
          {deployment?.state === 'deployed' && deployment.inCurrentRelease === false ? (
            <Badge tone="warning">Not in current release</Badge>
          ) : null}
          {entry.issue?.htmlUrl ? (
            <a href={entry.issue.htmlUrl} target="_blank" rel="noreferrer"
              className="inline-flex items-center gap-1 text-xs font-semibold text-ink-muted hover:text-ink">
              GitHub #{entry.issue.number} <ExternalLink className="size-3" />
            </a>
          ) : null}
          {entry.issue && item && entry.kind !== 'feature' && hasReassignableTasks ? (
            <Button size="sm" variant="ghost" ariaLabel="Refresh model assignment" disabled={busy}
              onClick={() => { setReassignMessage(null); setRestartMessage(null); setConfirmReassign(true); }}>
              <RefreshCw className="size-4" /> <span className="hidden sm:inline">Refresh assignment</span>
            </Button>
          ) : null}
          {item && entry.kind === 'feature' ? (
            <Link to={`${projectPath(projectId)}?tab=board&feature=${item.id}${item.status === 'done' ? '&completed=1' : ''}`}
              className="inline-flex items-center gap-1 text-xs font-semibold text-brand underline-offset-4 hover:underline">
              <Network className="size-3.5" /> Open in Board
            </Link>
          ) : null}
          <span className="ml-auto flex gap-2">
            {entry.issue ? (
              <Button size="sm" variant="ghost" disabled={busy} onClick={() => {
                // Closing from Mooi delivers nothing, so GitHub records it as not planned.
                void run(() => updateWorkIssue(projectId, entry.issue!.number, entry.issue!.state === 'open'
                  ? { state: 'closed', stateReason: 'not_planned' } : { state: 'open' }));
              }}>
                {entry.issue.state === 'open' ? <CheckCircle2 className="size-4" /> : <CircleDot className="size-4" />}
                {entry.issue.state === 'open' ? 'Close issue' : 'Reopen issue'}
              </Button>
            ) : null}
            {entry.column !== 'new' && (entry.issue?.state !== 'closed' || item?.status === 'running') ? (
              <WorkRunButton item={item} busy={busy} onStart={() => { void start(); }}
                onPause={() => { if (item) void run(() => pauseWorkItem(projectId, item.id)); }} />
            ) : null}
          </span>
        </div>

        {actionError ? <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">{actionError}</p> : null}
        {restartMessage ? <p role="status" className="rounded-control bg-success-soft px-3 py-2 text-sm text-success">{restartMessage}</p> : null}
        {entry.issue && (entry.column === 'new' || issueDefinition.definition?.state === 'DEFINED') ? (
          <section className="flex flex-col gap-3 rounded-card border border-line p-4">
            <div className="flex items-center justify-between gap-3">
              <h3 className="text-sm font-semibold text-ink">Issue definition</h3>
              {issueDefinition.definition?.state === 'DEFINED' ? <Badge tone="success">Defined</Badge> : null}
            </div>
            {issueDefinition.loadError ? <p role="alert" className="text-sm text-danger">{issueDefinition.loadError}</p> : null}
            {issueDefinition.actionError ? <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">{issueDefinition.actionError}</p> : null}
            {issueDefinition.definition?.proposal ? (
              <>
                <div className="flex flex-col gap-1 text-sm">
                  <p className="font-semibold text-ink">{issueDefinition.definition.proposal.title}</p>
                  <p className="whitespace-pre-wrap text-ink-muted">{issueDefinition.definition.proposal.description}</p>
                  <p className="text-xs text-ink-subtle">{issueDefinition.definition.proposal.kind} · {issueDefinition.definition.proposal.category}</p>
                  {issueDefinition.definition.proposal.valid ? <p><strong>Acceptance:</strong> {issueDefinition.definition.proposal.acceptance}</p>
                    : <p className="text-warning">Marked invalid: accepting closes the issue without creating work.</p>}
                  {issueDefinition.definition.proposal.breakdown?.length ? <ul className="list-disc pl-5 text-ink-muted">
                    {issueDefinition.definition.proposal.breakdown.map((part, index) => <li key={`${part.title}-${index}`}>{part.title} — {part.acceptance}</li>)}
                  </ul> : null}
                  {issueDefinition.definition.proposal.feature ? <p>Promotes to feature: {issueDefinition.definition.proposal.feature.title}</p> : null}
                </div>
                <div className="flex flex-wrap gap-2">
                  {issueDefinition.definition.state !== 'DEFINED' ? <Button size="sm" variant="brand" disabled={issueDefinition.busy || !canAcceptProposal(issueDefinition.definition)}
                    onClick={() => {
                      const current = issueDefinition.definition;
                      if (canAcceptProposal(current)) void issueDefinition.accept(current!.proposal!.proposalId);
                    }}>Accept proposal</Button> : null}
                  {issueDefinition.definition.state !== 'DEFINED' && !isProposalComplete(issueDefinition.definition.proposal)
                    ? <p role="status" className="text-xs text-warning">The proposal is incomplete: it cannot be accepted until the agent fills in every field.</p> : null}
                  {issueDefinition.definition.state === 'DEFINED' ? <Button size="sm" variant="secondary" disabled={issueDefinition.busy}
                    onClick={() => { void issueDefinition.reopen(issueDefinition.definition!.proposal!.proposalId); }}>Reopen definition</Button> : null}
                </div>
              </>
            ) : <p className="text-sm text-ink-muted">No proposal yet. Use Define to work with the agent; its proposal will appear here live.</p>}
          </section>
        ) : null}
        {reassignMessage ? <p role="status" className="rounded-control bg-success-soft px-3 py-2 text-sm text-success">{reassignMessage}</p> : null}

        {text ? (
          <section className="relative rounded-card border border-line bg-surface-2/40 px-4 py-3 text-sm leading-relaxed text-ink">
            <div className={cn(!expanded && 'max-h-48 overflow-hidden')}>
              <Suspense fallback={<p className="whitespace-pre-line">{text}</p>}><MarkdownContent text={text} /></Suspense>
            </div>
            {text.length > 600 ? (
              <button type="button" onClick={() => setExpanded((value) => !value)}
                className="mt-2 text-xs font-semibold text-brand underline-offset-4 hover:underline">
                {expanded ? 'Show less' : 'Show all'}
              </button>
            ) : null}
          </section>
        ) : null}

        {item && entry.kind === 'feature' && features.length > 1 ? (
          <label className="flex flex-col gap-1.5 sm:max-w-sm">
            <span className="text-xs font-medium text-ink-muted">Waits for feature</span>
            <select value={item.dependsOn ?? ''} disabled={busy || item.status === 'done'}
              onChange={(event) => { void run(() => updateWorkItem(projectId, item.id, { dependsOn: event.target.value })); }}
              className="h-10 rounded-control border border-line bg-surface-2 px-3 text-sm text-ink outline-none focus:border-brand">
              <option value="">None: it can start right away</option>
              {features.filter((feature) => feature.id !== item.id).map((feature) => (
                <option key={feature.id} value={feature.id}>{feature.title}</option>
              ))}
            </select>
          </label>
        ) : null}

        {!item && entry.issue ? (
          <div className="flex flex-col items-start gap-2 rounded-card border border-dashed border-line px-4 py-4">
            <p className="text-sm text-ink-muted">Mooi runs it as one development task, with a QA task when it needs tests.</p>
            <Button size="sm" variant="secondary" disabled={busy}
              onClick={() => { void run(() => ensureIssueItem(projectId, entry.issue!.number)); }}>
              <Settings2 className="size-4" /> Configure how it runs
            </Button>
          </div>
        ) : null}

        {item ? (
          <section className="flex flex-col gap-2">
            <h3 className="text-xs font-semibold tracking-[0.08em] text-ink-subtle uppercase">Tasks</h3>
            <ul className="flex flex-col gap-2">
              {tasks.map((task) => {
                const category = taskStyle(task);
                const state = TASK_STATUS[taskState(task, tasks)];
                const open = openTask === task.id;
                const Icon = category.icon;
                const blocker = qaBlocker(task);
                const devBlocked = devBlocker(task);
                const findings = qaFindings(task);
                const qaOrigin = task.fixOf ? tasks.find((candidate) => candidate.id === task.fixOf) : null;
                const findingTitle = qaOrigin
                  ? qaFindings(qaOrigin).find((finding) => finding.id === task.findingId)?.title
                  : null;
                return (
                  <li key={task.id} className={cn('overflow-hidden rounded-card border bg-surface', open ? 'border-line-strong shadow-raised' : 'border-line')}>
                    <div className="flex flex-wrap items-center gap-2 px-3 py-2.5 sm:flex-nowrap">
                      <button type="button" onClick={() => setOpenTask(open ? null : task.id)} aria-expanded={open}
                        className="flex min-w-0 flex-1 items-center gap-2.5 text-left">
                        <ChevronRight className={cn('size-4 shrink-0 text-ink-subtle transition-transform', open && 'rotate-90')} />
                        <span className={cn('inline-flex size-7 shrink-0 items-center justify-center rounded-chip border', category.chip)}
                          title={category.label}><Icon className="size-3.5" /></span>
                        <span className="flex min-w-0 flex-1 flex-col gap-1">
                          <span className={cn('truncate text-sm font-semibold text-ink', task.status === 'done' && 'text-ink-muted line-through decoration-ink-subtle')}>
                            {task.title}
                          </span>
                          {blocker ? (
                            <span title={blocker.cause} className="line-clamp-2 text-[11px] leading-relaxed text-warning">
                              {blocker.category ? `${QA_BLOCKER_LABEL[blocker.category]} blocker: ` : 'QA blocker: '}{blocker.cause}
                            </span>
                          ) : findings.length > 0 ? (
                            <span className="line-clamp-2 text-[11px] leading-relaxed text-danger">
                              {findings.map((finding) => `${finding.priority}: ${finding.title}`).join(' · ')}
                            </span>
                          ) : devBlocked ? (
                            <span title={devBlocked.cause || devBlocked.summary} className="line-clamp-2 text-[11px] leading-relaxed text-warning">
                              {devBlocked.kind ? `${DEV_BLOCKER_LABEL[devBlocked.kind]}: ` : 'Blocked: '}{devBlocked.cause || devBlocked.summary}
                            </span>
                          ) : task.fixOf ? (
                            <span className="line-clamp-1 text-[11px] text-danger">
                              {findingTitle ? `Fixes: ${findingTitle}` : 'QA fix'}
                            </span>
                          ) : null}
                        </span>
                      </button>
                      {blocker ? (
                        <Badge tone="warning">
                          Blocked{blocker.category ? ` · ${QA_BLOCKER_LABEL[blocker.category]}` : ''}
                        </Badge>
                      ) : devBlocked ? (
                        <Badge tone="warning">Blocked{devBlocked.kind ? ` · ${DEV_BLOCKER_LABEL[devBlocked.kind]}` : ''}</Badge>
                      ) : <Badge tone={state.tone}>{state.label}</Badge>}
                      {task.mergeSha ? (
                        <span className="inline-flex items-center gap-1.5">
                          <CommitLink repository={repository} sha={task.mergeSha} />
                          {task.deployedVersion ? <Badge tone="success">{task.deployedVersion}</Badge>
                            : deployment?.state === 'unknown' ? <Badge tone="neutral">Unknown</Badge>
                              : <Badge tone="neutral">Pending</Badge>}
                        </span>
                      ) : null}
                      {findings.length > 0 ? (
                        <Badge tone="danger">{findings.length} finding{findings.length === 1 ? '' : 's'}</Badge>
                      ) : null}
                      {task.status === 'attention' && task.sessionId === null ? (
                        <Button size="sm" variant="secondary" disabled={busy} ariaLabel="Restart this task"
                          onClick={() => { void run(() => retryWorkTask(projectId, item.id, task.id)); }}>
                          <RotateCcw className="size-3.5" /> Retry
                        </Button>
                      ) : null}
                      <TaskQuickControls task={task} connections={connections} editable={taskEditable(task)} busy={busy}
                        onUpdate={(update) => { void run(() => updateWorkTask(projectId, item.id, task.id, update)); }} />
                    </div>
                    {open ? (
                      <div className="animate-fade-in border-t border-line px-4 py-4">
                        <TaskEditor projectId={projectId} task={task} tasks={tasks} connections={connections} busy={busy}
                          onSave={(update) => run(() => updateWorkTask(projectId, item.id, task.id, update))}
                          onDelete={() => { void run(() => deleteWorkTask(projectId, item.id, task.id)); }}
                          onRestartClean={async () => {
                            setReassignMessage(null);
                            setRestartMessage(null);
                            const success = Boolean(await run(() => restartWorkTaskClean(projectId, item.id, task.id)));
                            if (success) setRestartMessage(cleanRestartCopy().success);
                            return success;
                          }}
                          onCreateFollowUp={async (kind) =>
                            Boolean(await run(() => createFollowUpIssue(projectId, item.id, task.id, kind)))}
                          onOpenTask={(target) => setOpenTask(target.id)} />
                      </div>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </section>
        ) : null}

        {item && showChangeRequests ? (
          <WorkChangeRequests projectId={projectId} item={item} canRequest={canRequestChange} busy={busy} run={run} />
        ) : null}

        <Modal open={confirmReassign} title="Refresh model assignment"
          description="Check the latest provider quota and try this item's saved model assignment and alternatives again."
          onClose={() => setConfirmReassign(false)}
          footer={<>
            <Button variant="secondary" disabled={busy} onClick={() => setConfirmReassign(false)}>Cancel</Button>
            <Button variant="primary" disabled={busy} onClick={() => { void recalculateAssignments(); }}>
              <RefreshCw className="size-4" /> Refresh
            </Button>
          </>}>
          <p className="text-sm leading-relaxed text-ink-muted">
            Only tasks that have not started are considered. Running or finished tasks keep their assignment.
            This refreshes quota and uses the assignment expert's saved choices; it does not start work.
          </p>
        </Modal>

        {item && entry.kind === 'feature' && item.status !== 'running' ? (
          <div className="flex justify-end border-t border-line pt-3">
            {confirmDelete ? (
              <span className="flex items-center gap-2">
                <span className="text-sm text-ink-muted">Remove this feature and its tasks?</span>
                <Button size="sm" variant="ghost" onClick={() => setConfirmDelete(false)}>Keep</Button>
                <Button size="sm" variant="danger" disabled={busy} onClick={() => {
                  void run(async () => { await deleteWorkItem(projectId, item.id); useLiveStore.getState().removeWorkItem(projectId, item.id); onClose(); });
                }}>Remove</Button>
              </span>
            ) : (
              <Button size="sm" variant="ghost" className="text-danger hover:text-danger" onClick={() => setConfirmDelete(true)}>
                <Trash2 className="size-4" /> Remove feature
              </Button>
            )}
          </div>
        ) : null}
      </div>
    </Modal>
  );
};
