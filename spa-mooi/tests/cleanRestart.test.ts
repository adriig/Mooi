import { describe, expect, test } from 'bun:test';
import type { WorkTask } from '../src/features/work/types/WorkTask';
import { canRestartTaskClean, cleanRestartCopy, cleanRestartWarning } from '../src/features/work/lib/cleanRestart';

const task = (overrides: Partial<WorkTask> = {}) => ({
  status: 'attention', sessionId: null, report: 'Recovery unavailable',
  recoveryDisposition: { state: 'missing', canRestartClean: true },
  ...overrides,
} as WorkTask);

describe('clean restart eligibility', () => {
  test.each(['missing', 'invalid', 'incomplete', 'unrestorable'])('follows the server decision for %s', (state: string) => {
    expect(canRestartTaskClean(task({ recoveryDisposition: { state, canRestartClean: true } }))).toBe(true);
    expect(canRestartTaskClean(task({ recoveryDisposition: { state, canRestartClean: false } }))).toBe(false);
  });

  test.each([
    task({ recoveryDisposition: { state: 'missing' } }),
    task({ recoveryDisposition: { state: 'recoverable', canRestartClean: false } }),
    task({ recoveryDisposition: { state: 'normal' } }),
    task({ recoveryDisposition: null }),
    task({ report: 'Recovery unavailable', recoveryDisposition: undefined }),
  ])('does not infer eligibility from report text or other task state: %o', (candidate: WorkTask) => {
    expect(canRestartTaskClean(candidate)).toBe(false);
  });

  test('a stale session reference does not hide an irrecoverable recovery action', () => {
    expect(canRestartTaskClean(task({ sessionId: 'deleted-session' }))).toBe(true);
  });
});

test('confirmation warning is the required exact text', () => {
  expect(cleanRestartWarning).toBe('El estado guardado de esta tarea no puede recuperarse. Reiniciarla desde cero descartará cualquier cambio no integrado de la sesión anterior. Esta acción no puede recuperar ese trabajo.');
});

test('every clean-restart string follows the UI language', () => {
  expect(cleanRestartCopy(true).warning).toBe(cleanRestartWarning);
  expect(cleanRestartCopy(true).success).toBe('Tarea reiniciada desde cero.');
  expect(cleanRestartCopy(false).success).toBe('Task restarted from a clean workspace.');
  expect(cleanRestartCopy(false).warning).not.toBe(cleanRestartWarning);
});
