import type { WorkTask } from '@/features/work/types/WorkTask';

/** Eligibility is computed only by mic-mooi, which also enforces it on the restart-clean route. */
export const canRestartTaskClean = (task: WorkTask): boolean => task.recoveryDisposition?.canRestartClean === true;

export const cleanRestartWarning = 'El estado guardado de esta tarea no puede recuperarse. Reiniciarla desde cero descartará cualquier cambio no integrado de la sesión anterior. Esta acción no puede recuperar ese trabajo.';

const isSpanishUi = () => typeof navigator !== 'undefined' && navigator.language.toLowerCase().startsWith('es');

/** Every clean-restart string in the UI language, so the control and its callers never mix languages. */
export const cleanRestartCopy = (spanish = isSpanishUi()) => spanish ? {
  action: 'Reiniciar desde cero',
  cancel: 'Cancelar',
  title: 'Reiniciar tarea desde cero',
  warning: cleanRestartWarning,
  success: 'Tarea reiniciada desde cero.',
} : {
  action: 'Restart clean',
  cancel: 'Cancel',
  title: 'Restart task clean',
  warning: 'This task\u2019s saved state cannot be recovered. Restarting it clean discards any unmerged changes from the previous session. This action cannot recover that work.',
  success: 'Task restarted from a clean workspace.',
};
