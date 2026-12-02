import { afterEach, describe, expect, mock, test } from 'bun:test';
import { Window } from 'happy-dom';

const browser = new Window({ url: 'http://localhost' });
Object.assign(globalThis, {
  window: browser, document: browser.document, navigator: browser.navigator,
  HTMLElement: browser.HTMLElement, HTMLDialogElement: browser.HTMLDialogElement, IS_REACT_ACT_ENVIRONMENT: true,
});

const React = await import('react');
const { act, cleanup, fireEvent, render, screen } = await import('@testing-library/react');
const enabledFlags: boolean[] = [];
mock.module('@/features/work/hooks/useIssueDefinition', () => ({
  useIssueDefinition: (_project: string, _number: number, enabled: boolean) => {
    enabledFlags.push(enabled);
    return { definition: null, busy: false, loading: enabled, error: null, clearError: () => undefined,
      accept: async () => true, reopen: async () => true };
  },
}));
mock.module('@/features/work/hooks/useProjectWork', () => ({
  useProjectWork: () => ({ run: async () => null, busy: false, actionError: null }),
}));
mock.module('@/stores/sessionsStore', () => ({
  useSessionsStore: (select: (state: { sessions: never[] }) => unknown) => select({ sessions: [] }),
}));
mock.module('@/features/work/components/WorkCard', () => ({
  WorkCard: ({ onReviewProposal }: { onReviewProposal: () => void }) =>
    React.createElement('button', { type: 'button', onClick: onReviewProposal }, 'Validate'),
}));
mock.module('@/features/work/components/IssueDefinitionProposalDialog', () => ({
  IssueDefinitionProposalDialog: () => React.createElement('section', { role: 'dialog' }, 'review'),
}));
mock.module('@/features/work/components/RestartCleanControl', () => ({ RestartCleanControl: () => null }));
mock.module('@/app/paths', () => ({ sessionPath: () => '/s' }));
mock.module('@/shared/utils/backLinkState', () => ({ backLinkState: () => ({}) }));
mock.module('@/features/work/api/workApi', () => ({
  defineWorkIssue: async () => null, ensureIssueItem: async () => null, pauseWorkItem: async () => null,
  restartWorkTaskClean: async () => null, startWorkItem: async () => null,
}));
const cleanRestart = await import('../src/features/work/lib/cleanRestart');
mock.module('@/features/work/lib/cleanRestart', () => cleanRestart);
const { MemoryRouter } = await import('react-router-dom');
const { WorkBoardCard } = await import('../src/features/work/components/WorkBoardCard');

afterEach(() => { cleanup(); enabledFlags.length = 0; });

describe('WorkBoardCard', () => {
  const entry = { column: 'new', issue: { number: 7, hasProposal: true }, item: null } as never;
  const view = () => React.createElement(MemoryRouter, null,
    React.createElement(WorkBoardCard, { project: { id: 'p', name: 'P', fullName: 'o/p' } as never, entry, onOpen: () => undefined }));

  test('does not load the full definition until the review opens, and shows the lightweight state', async () => {
    render(view());
    expect(enabledFlags.every((flag) => !flag)).toBe(true);
    expect(screen.getByText('Proposal ready to review.')).toBeTruthy();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Validate' })); });
    expect(enabledFlags.at(-1)).toBe(true);
    expect(screen.getByRole('dialog')).toBeTruthy();
  });
});
