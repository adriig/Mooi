import type { IssueDefinition, IssueDefinitionProposal } from '@/features/work/api/workApi';

/** The proposal contract: every field the server needs to apply it, breakdown and feature tasks included. */
export const isProposalComplete = (proposal: IssueDefinitionProposal): boolean => Boolean(proposal.title?.trim()
  && (!proposal.valid || (proposal.description?.trim() && proposal.acceptance?.trim()))
  && (proposal.breakdown ?? []).every((part) => part.title?.trim() && part.description?.trim() && part.acceptance?.trim())
  && (!proposal.feature || (proposal.feature.title?.trim() && proposal.feature.spec?.trim()
    && (proposal.feature.tasks ?? []).every((task) => task.title?.trim() && task.description?.trim() && task.acceptance?.trim()))));

/** Accepting only applies to a NEW issue's current, complete and not yet accepted proposal. */
export const canAcceptProposal = (definition: IssueDefinition | null): boolean => {
  const proposal = definition?.proposal;
  return Boolean(proposal && definition?.state === 'NEW' && definition.accepted?.proposalId !== proposal.proposalId
    && isProposalComplete(proposal));
};
