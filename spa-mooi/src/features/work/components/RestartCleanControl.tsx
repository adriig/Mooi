import { useState } from 'react';
import type { WorkTask } from '@/features/work/types/WorkTask';
import { canRestartTaskClean, cleanRestartCopy } from '@/features/work/lib/cleanRestart';
import { Button } from '@/shared/components/Button';
import { Modal } from '@/shared/components/Modal';

interface RestartCleanControlProps {
  task: WorkTask;
  busy: boolean;
  onRestart: () => Promise<boolean>;
}

/**
 * Confirmed clean restart for tasks whose structured recovery evidence is unusable. The success message is
 * the caller's: once restarted the task stops being eligible and this control disappears.
 */
export const RestartCleanControl = ({ task, busy, onRestart }: RestartCleanControlProps) => {
  const [confirm, setConfirm] = useState(false);
  if (!canRestartTaskClean(task)) return null;
  const copy = cleanRestartCopy();
  const restart = async () => {
    await onRestart();
    setConfirm(false);
  };

  return (
    <>
      <Button size="sm" variant="danger" disabled={busy} onClick={() => setConfirm(true)}>{copy.action}</Button>
      <Modal open={confirm} title={copy.title}
        onClose={() => { if (!busy) setConfirm(false); }}
        footer={<>
          <Button variant="secondary" disabled={busy} onClick={() => setConfirm(false)}>{copy.cancel}</Button>
          <Button variant="danger" disabled={busy} onClick={() => { void restart(); }}>{copy.action}</Button>
        </>}>
        <p className="text-sm leading-relaxed text-ink">{copy.warning}</p>
      </Modal>
    </>
  );
};
