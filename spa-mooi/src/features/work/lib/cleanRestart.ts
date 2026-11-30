import type { WorkTask } from '@/features/work/types/WorkTask';

/** Eligibility is computed only by mic-mooi, which also enforces it on the restart-clean route. */
export const canRestartTaskClean = (task: WorkTask): boolean => task.recoveryDisposition?.canRestartClean === true;

export const cleanRestartWarning = 'El estado guardado de esta tarea no puede recuperarse. Reiniciarla desde cero descartará cualquier cambio no integrado de la sesión anterior. Esta acción no puede recuperar ese trabajo.';
