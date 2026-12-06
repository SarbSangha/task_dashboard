import { taskAPI } from '../services/api';

// "withdraw_improvement" comes from the backend's availableActions only for
// the reviewer who asked for the improvement, and only while the employee
// hasn't started the rework or changed the result (tasks_router.py
// _improvement_withdrawal_block_reason). Every task surface uses this one
// dialog so the wording and behaviour stay identical.
export const WITHDRAW_IMPROVEMENT_ACTION = 'withdraw_improvement';
export const WITHDRAW_IMPROVEMENT_LABEL = 'Withdraw Improvement Request';

// Returns true when the request was withdrawn, false when the user cancelled.
// API errors are thrown to the caller, which already shows them.
export async function confirmAndWithdrawImprovement(task, showPrompt) {
  const isWorkflowTask = Boolean(task?.workflowEnabled);
  const note = await showPrompt(
    [
      isWorkflowTask
        ? 'The stage goes back to waiting for approval with the work already submitted.'
        : 'The task goes back to waiting for approval with the work already submitted.',
      'The employee does not need to change or resubmit anything.',
      '',
      'Optional note for the employee:',
    ].join('\n'),
    {
      title: WITHDRAW_IMPROVEMENT_LABEL,
      defaultValue: '',
      multiline: true,
      rows: 3,
      placeholder: 'e.g. Looks good after all',
      confirmText: 'Withdraw request',
    }
  );
  if (note === null || note === undefined) return false;
  await taskAPI.withdrawImprovement(task.id, `${note}`.trim());
  return true;
}
