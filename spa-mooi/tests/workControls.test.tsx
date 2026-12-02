import { afterEach, describe, expect, mock, test } from 'bun:test';
import { Window } from 'happy-dom';

const browser = new Window({ url: 'http://localhost' });
Object.assign(globalThis, {
  window: browser, document: browser.document, navigator: browser.navigator,
  HTMLElement: browser.HTMLElement, HTMLDialogElement: browser.HTMLDialogElement, IS_REACT_ACT_ENVIRONMENT: true,
});

const React = await import('react');
const { act, cleanup, fireEvent, render, screen } = await import('@testing-library/react');
mock.module('@/shared/components/Button', () => ({
  Button: ({ children, onClick, disabled }: { children: unknown; onClick: () => void; disabled: boolean }) =>
    React.createElement('button', { type: 'button', onClick, disabled }, children),
}));
mock.module('@/features/work/components/TaskAssignmentFields', () => ({
  TaskAssignmentFields: () => React.createElement('div', null, 'assignment fields'),
}));
mock.module('@/shared/hooks/useOnClickOutside', () => ({ useOnClickOutside: () => undefined }));
mock.module('@/shared/hooks/useOnEscape', () => ({ useOnEscape: () => undefined }));
mock.module('@/shared/utils/cn', () => ({ cn: (...parts: unknown[]) => parts.filter(Boolean).join(' ') }));
mock.module('@/shared/hooks/useAnchoredPlacement', () => ({ useAnchoredPlacement: () => ({ top: 0, left: 0 }) }));
const assignmentAccount = await import('../src/features/work/lib/assignmentAccount');
mock.module('@/features/work/lib/assignmentAccount', () => assignmentAccount);
const { WorkRunButton } = await import('../src/features/work/components/WorkRunButton');
const { TaskQuickControls } = await import('../src/features/work/components/TaskQuickControls');

afterEach(() => cleanup());

const task = (status: string) => ({
  id: 't', status, sessionId: null, autoMerge: false, tests: false, qaOf: null,
  assignment: { provider: 'claude', model: 'm', effort: null },
}) as never;

describe('WorkRunButton', () => {
  test('a running item keeps Pause even with a task in attention without a session', () => {
    const item = { status: 'running', tasks: [{ status: 'attention', sessionId: null }] } as never;
    render(React.createElement(WorkRunButton, { item, busy: false, onStart: mock(), onPause: mock() }));
    expect(screen.getByRole('button', { name: 'Pause' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });
});

describe('TaskQuickControls', () => {
  const view = (status: string, editable: boolean) => React.createElement(TaskQuickControls,
    { task: task(status), connections: [], editable, onUpdate: mock() });

  test('closes the popover and locks every control when the task stops being editable', async () => {
    const { rerender } = render(view('queued', true));
    await act(async () => { fireEvent.click(screen.getAllByRole('button').at(-1)!); });
    expect(screen.getByRole('dialog')).toBeTruthy();
    await act(async () => { rerender(view('running', false)); });
    expect(screen.queryByRole('dialog')).toBeNull();
    for (const button of screen.getAllByRole('button')) expect((button as HTMLButtonElement).disabled).toBe(true);
  });
});
