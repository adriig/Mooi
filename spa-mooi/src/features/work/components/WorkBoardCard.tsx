import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { sessionPath } from '@/app/paths';
import { useSessionsStore } from '@/stores/sessionsStore';
import { backLinkState } from '@/shared/utils/backLinkState';
import { defineWorkIssue, ensureIssueItem, pauseWorkItem, restartWorkTaskClean, startWorkItem } from '@/features/work/api/workApi';
import { WorkCard } from '@/features/work/components/WorkCard';
import { RestartCleanControl } from '@/features/work/components/RestartCleanControl';
import { IssueDefinitionProposalDialog } from '@/features/work/components/IssueDefinitionProposalDialog';
import { useIssueDefinition } from '@/features/work/hooks/useIssueDefinition';
import { useProjectWork } from '@/features/work/hooks/useProjectWork';
import { canRestartTaskClean, cleanRestartCopy } from '@/features/work/lib/cleanRestart';
import type { WorkEntry } from '@/features/work/types/WorkEntry';
import type { Project } from '@/features/projects/types/Project';

interface WorkBoardCardProps {
  project: Project;
  entry: WorkEntry;
  onOpen: () => void;
  onViewBoard?: () => void;
}

/** A card wired to its own project's start and pause actions. */
export const WorkBoardCard = ({ project, entry, onOpen, onViewBoard }: WorkBoardCardProps) => {
  const { run, busy, actionError } = useProjectWork(project.id, false);
  const navigate = useNavigate();
  const [defining, setDefining] = useState(false);
  const [defineError, setDefineError] = useState<string | null>(null);
  const [restartMessage, setRestartMessage] = useState<{ taskId: string; text: string } | null>(null);
  const [reviewing, setReviewing] = useState(false);
  const definitionSession = useSessionsStore((state) => state.sessions.find((session) => session.projectId === project.id
    && session.kind === 'definition' && session.definitionIssueNumber === entry.issue?.number && session.status !== 'closed'));
  const activeDefinitionSession = definitionSession && definitionSession.status !== 'failed' ? definitionSession : null;
  // Cards only need to know whether a proposal exists (`hasProposal`); the full definition is read on review.
  const definition = useIssueDefinition(project.id, entry.issue?.number ?? 0, reviewing && Boolean(entry.issue));
  const start = async () => {
    setRestartMessage(null);
    const item = entry.item ?? (entry.issue ? await run(() => ensureIssueItem(project.id, entry.issue!.number)) : null);
    if (item) await run(() => startWorkItem(project.id, item.id));
  };
  const define = async (interactive = false) => {
    if (!entry.issue || defining) return;
    setDefining(true);
    setDefineError(null);
    try {
      const session = await defineWorkIssue(project.id, entry.issue.number, interactive);
      useSessionsStore.getState().upsertSession(session);
      if (interactive) navigate(sessionPath(session.projectId, session.id), { state: backLinkState({ to: '/todos', label: 'Planification' }) });
    } catch (error) {
      setDefineError((error as Error).message || 'Could not create the definition session.');
    } finally {
      setDefining(false);
    }
  };
  const reopen = async (proposalId: string | null) => {
    if (!await definition.reopen(proposalId)) return;
    setReviewing(false);
    await define(true);
  };
  return (
    <div>
    <WorkCard entry={entry} projectName={project.name} repository={project.fullName} busy={busy || defining} onOpen={onOpen} onViewBoard={onViewBoard}
      onStart={() => { void start(); }}
      onDefine={() => { void define(definitionSession?.status === 'failed'); }}
      onOpenDefinition={() => {
        if (activeDefinitionSession) navigate(sessionPath(activeDefinitionSession.projectId, activeDefinitionSession.id), { state: backLinkState({ to: '/todos', label: 'Planification' }) });
      }}
      definitionStatus={entry.issue?.hasProposal ? null : activeDefinitionSession ? 'defining' : definitionSession?.status === 'failed' ? 'failed' : null}
      onReviewProposal={() => setReviewing(true)}
      onPause={() => { setRestartMessage(null); if (entry.item) void run(() => pauseWorkItem(project.id, entry.item!.id)); }} />
    {entry.item?.tasks.filter(canRestartTaskClean).map((task) => (
      <div key={task.id} className="flex flex-wrap items-center gap-2 px-1.5">
        <span className="min-w-0 flex-1 truncate text-xs text-ink-muted">{task.title}</span>
        <RestartCleanControl task={task} busy={busy || defining}
          onRestart={async () => {
            setRestartMessage(null);
            const success = Boolean(await run(() => restartWorkTaskClean(project.id, entry.item!.id, task.id)));
            if (success) setRestartMessage({ taskId: task.id, text: cleanRestartCopy().success });
            return success;
          }} />
      </div>
    ))}
    {restartMessage ? <p role="status" className="mx-1.5 text-xs text-success">{restartMessage.text}</p> : null}
    {actionError ? <p role="alert" className="mx-1.5 rounded-control bg-danger-soft px-2 py-1.5 text-xs text-danger">{actionError}</p> : null}
    {reviewing && entry.issue ? <IssueDefinitionProposalDialog issueNumber={entry.issue.number} definition={definition.definition}
      busy={definition.busy || defining} loading={definition.loading} error={definition.error} onAccept={(proposalId) => { void definition.accept(proposalId); }}
      onReopen={(proposalId) => { void reopen(proposalId); }} onDefine={() => { setReviewing(false); void define(true); }}
      onClose={() => { setReviewing(false); definition.clearError(); }} /> : null}
    {entry.column === 'new' && entry.issue?.hasProposal ? <p role="status" className="mx-1.5 text-xs text-success">Proposal ready to review.</p>
      : definitionSession?.status === 'failed' ? <p role="status" className="mx-1.5 text-xs text-danger">Definition failed; retry to reopen the session.</p>
        : null}
    {defineError ? <div role="alert" className="mt-1 flex items-center justify-between gap-2 rounded-control bg-danger-soft px-2 py-1.5 text-xs text-danger">
      <span>{defineError}</span><button type="button" className="font-semibold underline" onClick={() => { void define(); }}>Retry</button>
    </div> : null}
    </div>
  );
};
