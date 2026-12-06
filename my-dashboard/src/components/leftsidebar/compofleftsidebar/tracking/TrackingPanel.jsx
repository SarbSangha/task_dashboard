import React, { useMemo, useState } from 'react';
import { flushSync } from 'react-dom';
import { useQueryClient } from '@tanstack/react-query';
import { useSearchParams } from 'react-router-dom';
import TaskWorkflow from '../../../taskWorkflow/TaskWorkflow';
import { taskAPI } from '../../../../services/api';
import TaskChatPanel from '../messagesystem/TaskChatPanel';
import SubmitTaskModal from '../inbox/SubmitTaskModal';
import { useCustomDialogs } from '../../../common/CustomDialogs';
import { useMinimizedWindowStack } from '../../../../hooks/useMinimizedWindowStack';
import { isMobileViewport } from '../../../../utils/isMobileViewport';
import WindowControls from '../../../common/WindowControls';
import { useTracking } from '../../../../hooks/useTracking';
import { useDebouncedValue } from '../../../../hooks/useDebouncedValue';
import { useUpdateTaskStatus } from '../../../../hooks/useTaskActions';
import { formatDateIndia, localDateToUtcRange } from '../../../../utils/dateTime';
import { doesTaskMatchDate, getTaskSearchText } from '../../../../utils/taskListFilters';
import { TrackingPanelSkeleton } from '../../../ui/TrackingPanelSkeleton';
import {
  WITHDRAW_IMPROVEMENT_ACTION,
  WITHDRAW_IMPROVEMENT_LABEL,
  confirmAndWithdrawImprovement,
} from '../../../../utils/withdrawImprovement';
import {
  hasMultipleTaskWorkers,
  hasViewerSubmittedTaskPart,
} from '../../../../utils/taskSubmissionState';
import './TrackingPanel.css';

const isWorkflowTask = (task) => Boolean(task?.workflowEnabled);
const getActiveStageLabel = (task) => {
  if (!isWorkflowTask(task)) return '';
  const order = Number(task?.currentStageOrder || 0);
  const title = `${task?.currentStageTitle || ''}`.trim();
  if (order && title) return `Stage ${order}: ${title}`;
  if (order) return `Stage ${order}`;
  return title;
};

const getActionLabel = (task, action) => {
  if (action === 'approve') return isWorkflowTask(task) ? 'approve stage' : 'approve';
  if (action === 'need_improvement') return isWorkflowTask(task) ? 'request revision' : 'need improvement';
  if (action === WITHDRAW_IMPROVEMENT_ACTION) return WITHDRAW_IMPROVEMENT_LABEL.toLowerCase();
  if (action === 'submit') return isWorkflowTask(task) ? 'submit stage' : 'submit';
  if (action === 'edit_submit') return isWorkflowTask(task) ? 'edit stage submit' : 'edit submit';
  if (action === 'start') return isWorkflowTask(task) ? 'start stage' : 'start task';
  if (action === 'hold_task') return 'hold task';
  if (action === 'unhold_task') return 'unhold task';
  if (action === 'edit_task') return 'edit task';
  if (action === 'revoke_task') return 'revoke task';
  return action.replace(/_/g, ' ');
};

const getTaskWorkerNames = (task) => {
  const names = Array.isArray(task?.assignedTo)
    ? task.assignedTo
        .map((person) => `${person?.name || person?.email || ''}`.trim())
        .filter(Boolean)
    : [];

  return names.join(', ') || 'Unassigned';
};

const getSelectionTargetName = (target) => {
  const displayName = `${target?.name || target?.fullName || target?.username || target?.email || ''}`.trim();
  return displayName || (target?.id != null ? `User #${target.id}` : 'Unknown user');
};

const getSelectionTargetMeta = (target) => (
  [
    target?.position,
    target?.email && target.email !== target?.name ? target.email : '',
  ].filter(Boolean).join(' | ') || 'User'
);

const formatTaskStatus = (status = '') => {
  const normalized = `${status || ''}`.trim();
  if (!normalized) return 'Unknown';
  return normalized
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
};

const getPriorityClassName = (priority = '') => {
  const normalized = `${priority || 'medium'}`.trim().toLowerCase();
  if (normalized === 'high') return 'high';
  if (normalized === 'low') return 'low';
  return 'medium';
};

const canStartTaskStatus = (status = '', task = null) => {
  const normalizedStatus = `${status || ''}`.toLowerCase();
  if (normalizedStatus === 'need_improvement' && hasViewerSubmittedTaskPart(task)) return false;
  if (['pending', 'forwarded', 'assigned', 'need_improvement'].includes(normalizedStatus)) return true;
  if (normalizedStatus !== 'in_progress') return false;

  if (!hasMultipleTaskWorkers(task)) return false;

  const workerRows = Array.isArray(task?.workerSubmissions?.workers)
    ? task.workerSubmissions.workers
    : [];
  if (workerRows.length === 0) return true;
  return !task?.workerSubmissions?.viewerStarted && !hasViewerSubmittedTaskPart(task);
};

const canSubmitTaskStatus = (status = '', task = null) => (
  ['in_progress', 'need_improvement'].includes(`${status || ''}`.toLowerCase())
  && (
    !Array.isArray(task?.workerSubmissions?.workers)
    || task.workerSubmissions.workers.length <= 1
    || task.workerSubmissions.viewerStarted
    || task.workerSubmissions.viewerSubmitted
  )
);

const canReviewTaskStatus = (status = '') => (
  ['submitted', 'under_review', 'approved'].includes(`${status || ''}`.toLowerCase())
);

const buildHoldUntil = (dateTimeText) => {
  const value = `${dateTimeText || ''}`.trim();
  if (!value) return null;
  const selectedDate = new Date(value);
  if (Number.isNaN(selectedDate.getTime())) {
    throw new Error('Select a valid date and time, or leave it blank for a manual hold.');
  }
  if (selectedDate.getTime() <= Date.now()) {
    throw new Error('Select a future date and time, or leave it blank for a manual hold.');
  }
  return selectedDate.toISOString();
};

const canReviewTask = (task) => {
  const normalizedStatus = `${task?.status || ''}`.toLowerCase();
  if (!isWorkflowTask(task)) return canReviewTaskStatus(normalizedStatus);
  if (!canReviewTaskStatus(normalizedStatus)) return false;
  return (
    `${task?.workflowStatus || ''}`.toLowerCase() === 'waiting_approval'
    || (normalizedStatus === 'submitted' && Boolean(task?.currentStageApprovalRequired))
    || (normalizedStatus === 'approved' && Boolean(task?.finalApprovalRequired))
  );
};

const TRACKING_PAGE_STEP = 50;

const normalizeTaskStatus = (task) => String(task?.status || '').trim().toLowerCase().replace(/\s+/g, '_');

const TRACKING_FILTERS = [
  {
    key: 'all',
    label: 'All Tasks',
    matches: () => true,
  },
  {
    key: 'pending',
    label: 'Pending',
    matches: (task) => normalizeTaskStatus(task) === 'pending',
  },
  {
    key: 'assigned',
    label: 'Assigned',
    matches: (task) => normalizeTaskStatus(task) === 'assigned',
  },
  {
    key: 'forwarded',
    label: 'Forwarded',
    matches: (task) => normalizeTaskStatus(task) === 'forwarded',
  },
  {
    key: 'in_progress',
    label: 'In Progress',
    matches: (task) => normalizeTaskStatus(task) === 'in_progress',
  },
  {
    key: 'submitted',
    label: 'Submitted',
    matches: (task) => ['submitted', 'under_review'].includes(normalizeTaskStatus(task)),
  },
  {
    key: 'revision',
    label: 'Need Improvement',
    matches: (task) => normalizeTaskStatus(task) === 'need_improvement',
  },
  {
    key: 'completed',
    label: 'Completed',
    matches: (task) => ['approved', 'completed', 'cancelled', 'rejected'].includes(normalizeTaskStatus(task)),
  },
];

const TrackingPanel = ({ isOpen, onClose, onMinimizedChange, onActivate, onEditTask }) => {
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const { showAlert, showConfirm, showPrompt } = useCustomDialogs();
  const [selectedTask, setSelectedTask] = useState(null);
  const [workflowOpen, setWorkflowOpen] = useState(false);
  const [filter, setFilter] = useState('all');
  const [taskSearch, setTaskSearch] = useState('');
  const [taskDateFilter, setTaskDateFilter] = useState('');
  const [isMinimized, setIsMinimized] = useState(false);
  const [isMaximized, setIsMaximized] = useState(isMobileViewport);
  const [openActionMenuId, setOpenActionMenuId] = useState(null);
  const [chatTask, setChatTask] = useState(null);
  const [submitTask, setSubmitTask] = useState(null);
  const minimizedWindowStyle = useMinimizedWindowStack('tracking-panel', isOpen && isMinimized);
  const [selectionModal, setSelectionModal] = useState({
    open: false,
    mode: 'forward',
    task: null,
    targets: [],
    departments: [],
    selectedDepartment: '',
    selectedUserIds: [],
    comments: '',
    loading: false,
    submitting: false,
    error: '',
  });
  const handledRouteTaskIdRef = React.useRef(null);

  const [pageLimit, setPageLimit] = useState(TRACKING_PAGE_STEP);
  const debouncedSearch = useDebouncedValue(taskSearch.trim(), 300);
  const dateRange = useMemo(() => localDateToUtcRange(taskDateFilter), [taskDateFilter]);

  React.useEffect(() => {
    setPageLimit(TRACKING_PAGE_STEP);
  }, [debouncedSearch, taskDateFilter]);

  const trackingParams = useMemo(() => {
    const params = {};
    if (pageLimit !== TRACKING_PAGE_STEP) params.limit = pageLimit;
    if (debouncedSearch) params.q = debouncedSearch;
    if (dateRange) {
      params.date_from = dateRange.from;
      params.date_to = dateRange.to;
    }
    return params;
  }, [pageLimit, debouncedSearch, dateRange]);

  const {
    data: trackingData,
    isLoading: loading,
    isFetching,
    error,
    refetch,
  } = useTracking(trackingParams, { enabled: isOpen });

  React.useEffect(() => {
    onMinimizedChange?.(isOpen && isMinimized);
  }, [isMinimized, isOpen, onMinimizedChange]);

  const tasks = useMemo(() => trackingData?.tasks || [], [trackingData?.tasks]);
  const routeTaskId = Number(searchParams.get('taskId') || 0);
  const isRefreshing = isFetching && !loading;
  const trackingError = error?.response?.data?.detail || error?.message || '';

  // Round 11 (PERF-R11-F4-07): ONE refresh per action. invalidateQueries already refetches the
  // lists on screen, so callers await this instead of invalidating AND calling refetch(); and
  // actions that go through useUpdateTaskStatus (start / submit / approve / revise) skip it -
  // that hook already invalidated and waited for inbox / outbox / tracking.
  const invalidateTrackingCaches = () => Promise.all([
    queryClient.invalidateQueries({ queryKey: ['tracking'] }),
    queryClient.invalidateQueries({ queryKey: ['inbox'] }),
    queryClient.invalidateQueries({ queryKey: ['outbox'] }),
  ]);

  const { mutateAsync: updateTaskStatus } = useUpdateTaskStatus({
    onOptimisticUpdate: ({ taskId, status }) => {
      const optimisticPatch = {
        status,
        updatedAt: new Date().toISOString(),
      };
      const snapshot = {
        selectedTask,
        chatTask,
      };

      setSelectedTask((prev) => (prev?.id === taskId ? { ...prev, ...optimisticPatch } : prev));
      setChatTask((prev) => (prev?.id === taskId ? { ...prev, ...optimisticPatch } : prev));

      return snapshot;
    },
    onRollback: (snapshot) => {
      if (!snapshot) return;
      setSelectedTask(snapshot.selectedTask || null);
      setChatTask(snapshot.chatTask || null);
    },
    // No onSettled here: useUpdateTaskStatus already invalidates (and waits for) this
    // user's tracking / inbox / outbox lists - the extra invalidate + refetch loaded
    // every list twice per status change (verifier, 2026-11-30, PERF-F4-02).
  });

  const getTaskStatusClassName = (status = '') => (
    `status-${`${status || 'unknown'}`.trim().toLowerCase().replace(/\s+/g, '_').replace(/_/g, '-')}`
  );

  // `q` and the date range are applied server-side via trackingParams so they
  // reach every matching task, not just the page in memory. The status tab and
  // the still-settling search term are the only local refinements.
  const hasMoreTasks = Boolean(trackingData?.hasMore);
  const pendingSearch = taskSearch.trim().toLowerCase();
  const serverSearchSettled = pendingSearch === `${debouncedSearch || ''}`.toLowerCase();
  const filteredTasks = tasks.filter((task) => {
    const activeFilter = TRACKING_FILTERS.find((entry) => entry.key === filter) || TRACKING_FILTERS[0];
    if (!activeFilter.matches(task)) return false;
    if (!doesTaskMatchDate(task, taskDateFilter)) return false;
    if (pendingSearch && !serverSearchSettled) {
      return getTaskSearchText(task).includes(pendingSearch);
    }
    return true;
  });

  React.useEffect(() => {
    if (!tasks.length) return;

    setSelectedTask((prev) => {
      if (!prev?.id) return prev;
      return tasks.find((task) => task.id === prev.id) || prev;
    });

    setChatTask((prev) => {
      if (!prev?.id) return prev;
      return tasks.find((task) => task.id === prev.id) || prev;
    });

    setSubmitTask((prev) => {
      if (!prev?.id) return prev;
      return tasks.find((task) => task.id === prev.id) || prev;
    });
  }, [tasks]);

  React.useEffect(() => {
    if (!routeTaskId) {
      handledRouteTaskIdRef.current = null;
      return;
    }
    if (!isOpen || handledRouteTaskIdRef.current === routeTaskId || !tasks.length) return;

    const matchingTask = tasks.find((task) => Number(task?.id) === routeTaskId);
    if (!matchingTask) return;

    handledRouteTaskIdRef.current = routeTaskId;
    setSelectedTask(matchingTask);
    setWorkflowOpen(true);
  }, [isOpen, routeTaskId, tasks]);

  const submitTaskFromModal = async (task, payload) => {
    const isEditingSubmission = Boolean(
      task?.workerSubmissions?.viewerSubmitted || task?.workerSubmissions?.viewerSubmission
    );
    await updateTaskStatus({
      taskId: task.id,
      status: isEditingSubmission
        ? task.status
        : task.submissionMode === 'all' && Number(task.workerSubmissions?.pending || 0) > 1
          ? 'in_progress'
          : 'submitted',
      execute: () =>
        (isWorkflowTask(task) && task.currentStageId
          ? taskAPI.submitStage(task.id, task.currentStageId, payload)
          : isEditingSubmission
            ? taskAPI.editResult(task.id, payload)
            : taskAPI.submitTask(task.id, payload)),
    });
    setSubmitTask(null);
  };

  const handleTrackClick = (task) => {
    setSelectedTask(task);
    setWorkflowOpen(true);
  };

  const getVisibleTaskActions = (task) => {
    const visibleActions = (task.availableActions || []).filter((action) => {
      if (action === 'start') return canStartTaskStatus(task.status, task);
      if (action === 'submit') return canSubmitTaskStatus(task.status, task);
      if (action === 'approve' || action === 'need_improvement') return canReviewTask(task);
      return true;
    });

    if (
      !isWorkflowTask(task)
      && task.myRole === 'assignee'
      && hasViewerSubmittedTaskPart(task)
      && ['in_progress', 'submitted', 'under_review', 'need_improvement'].includes(`${task.status || ''}`.toLowerCase())
      && !visibleActions.includes('edit_submit')
    ) {
      return [...visibleActions, 'edit_submit'];
    }

    return visibleActions;
  };

  const openSelectionModal = async (task, mode) => {
    setSelectionModal({
      open: true,
      mode,
      task,
      targets: [],
      departments: [],
      selectedDepartment: '',
      selectedUserIds: [],
      comments: '',
      loading: true,
      submitting: false,
      error: '',
    });
    try {
      const response = await taskAPI.getForwardTargets(task.id);
      const targets = response?.users || [];
      const departments = Array.from(
        new Set(targets.map((user) => (user.department || '').trim()).filter(Boolean))
      ).sort((a, b) => a.localeCompare(b));
      // Round 9 (BUG-F4-09): only for the modal still open on THIS task and mode -
      // a slow answer for task A no longer fills (or reopens) task B's modal.
      setSelectionModal((prev) => (prev.open && prev.task?.id === task.id && prev.mode === mode ? {
        ...prev,
        targets,
        departments,
        selectedDepartment: departments[0] || '',
        loading: false,
      } : prev));
    } catch (error) {
      setSelectionModal((prev) => (prev.open && prev.task?.id === task.id && prev.mode === mode ? {
        ...prev,
        loading: false,
        error: error?.response?.data?.detail || 'Failed to load departments/users',
      } : prev));
    }
  };

  const closeSelectionModal = () => {
    setSelectionModal({
      open: false,
      mode: 'forward',
      task: null,
      targets: [],
      departments: [],
      selectedDepartment: '',
      selectedUserIds: [],
      comments: '',
      loading: false,
      submitting: false,
      error: '',
    });
  };

  const toggleSelectionUser = (userId) => {
    setSelectionModal((prev) => ({
      ...prev,
      selectedUserIds: prev.selectedUserIds.includes(userId)
        ? prev.selectedUserIds.filter((id) => id !== userId)
        : [...prev.selectedUserIds, userId],
    }));
  };

  const submitSelectionModal = async () => {
    if (!selectionModal.task) return;
    if (selectionModal.selectedUserIds.length === 0) {
      setSelectionModal((prev) => ({ ...prev, error: 'Select at least one member.' }));
      return;
    }

    setSelectionModal((prev) => ({ ...prev, submitting: true, error: '' }));
    try {
      const comments = (selectionModal.comments || '').trim();
      if (selectionModal.mode === 'forward') {
        await taskAPI.forwardTask(selectionModal.task.id, {
          to_department: selectionModal.selectedDepartment || undefined,
          to_user_ids: selectionModal.selectedUserIds,
          comments,
        });
      } else {
        await taskAPI.assignTaskMembers(
          selectionModal.task.id,
          selectionModal.selectedUserIds,
          comments || 'Assigned from tracking panel'
        );
      }

      closeSelectionModal();
      await invalidateTrackingCaches();
    } catch (error) {
      setSelectionModal((prev) => ({
        ...prev,
        submitting: false,
        error: error?.response?.data?.detail || 'Action failed',
      }));
    }
  };

  const runTaskAction = async (task, action) => {
    try {
      if (action === 'chat') {
        setChatTask(task);
        setOpenActionMenuId(null);
        return;
      }
      if (action === 'approve') {
        if (!canReviewTask(task)) {
          await showAlert('This task is not ready for approval yet.', { title: 'Approval Not Available' });
          return;
        }

        const stageLabel = getActiveStageLabel(task);
        const comments = await showPrompt('Approval comment (optional):', {
          title: stageLabel ? `Approve ${stageLabel}` : 'Approve Task',
          defaultValue: '',
        });
        if (comments === null) return; // Cancel / Esc / overlay click resolves null: do nothing (round 9 ROOT-6)
        await updateTaskStatus({
          taskId: task.id,
          status: 'approved',
          execute: () =>
            (isWorkflowTask(task) && task.currentStageId
              ? taskAPI.approveStage(task.id, task.currentStageId, comments)
              : taskAPI.approveTask(task.id, comments)),
        });
      } else if (action === 'start') {
        if (!canStartTaskStatus(task.status, task)) {
          await showAlert('This task is already in progress or cannot be started from its current status.', {
            title: 'Start Not Available',
          });
          return;
        }

        const confirmed = await showConfirm(
          isWorkflowTask(task) ? 'Start this workflow stage?' : 'Start working on this task?',
          { title: isWorkflowTask(task) ? 'Start Stage' : 'Start Task' }
        );
        if (!confirmed) return;
        await updateTaskStatus({
          taskId: task.id,
          status: 'in_progress',
          execute: () => taskAPI.startTask(task.id),
        });
      } else if (action === 'need_improvement') {
        if (!canReviewTask(task)) {
          await showAlert('This task is not ready for review yet.', { title: 'Review Not Available' });
          return;
        }

        const stageLabel = getActiveStageLabel(task);
        const comments = await showPrompt('Need Improvement note:', {
          title: stageLabel ? `Request Revision For ${stageLabel}` : 'Need Improvement',
          defaultValue: '',
          multiline: true,
          rows: 6,
          placeholder: 'Describe what needs to be improved...',
        });
        if (comments === null) return; // Cancel / Esc / overlay click resolves null: do nothing (round 9 ROOT-6)
        if (!comments) return;
        await updateTaskStatus({
          taskId: task.id,
          status: 'need_improvement',
          execute: () =>
            (isWorkflowTask(task) && task.currentStageId
              ? taskAPI.requestStageImprovement(task.id, task.currentStageId, comments)
              : taskAPI.needImprovement(task.id, comments)),
        });
      } else if (action === WITHDRAW_IMPROVEMENT_ACTION) {
        const withdrawn = await confirmAndWithdrawImprovement(task, showPrompt);
        if (!withdrawn) return;
      } else if (action === 'submit' || action === 'edit_submit') {
        setSubmitTask(task);
        return;
      } else if (action === 'assign') {
        await openSelectionModal(task, 'assign');
        return;
      } else if (action === 'forward') {
        await openSelectionModal(task, 'forward');
        return;
      } else if (action === 'edit_task') {
        onEditTask?.(task);
        return;
      } else if (action === 'edit_result') {
        const result = await showPrompt('Update result text:', {
          title: 'Edit Result',
          defaultValue: task.resultText || '',
        });
        if (result === null) return;
        await taskAPI.editResult(task.id, result);
      } else if (action === 'hold_task') {
        // Round 11 (BUG-R11-F4-06): the auto-unhold time is checked as soon as it is entered and
        // asked again with the reason (a past time - easy, the picker starts at now - used to
        // end in a bare "Action failed" after the hold reason had been typed, and lost it).
        let holdUntilText = '';
        let holdUntil = null;
        let holdPrompt = 'Optional auto-unhold date and time. Leave blank if you want to unhold manually:';
        for (;;) {
          const entered = await showPrompt(holdPrompt, {
            title: 'Hold Until', defaultValue: holdUntilText, inputType: 'datetime-local',
          });
          if (entered === null) return;
          holdUntilText = entered;
          try {
            holdUntil = buildHoldUntil(entered);
            break;
          } catch (validationError) {
            holdPrompt = `${validationError.message}

Optional auto-unhold date and time:`;
          }
        }
        const comments = await showPrompt('Optional reason for holding this task:', {
          title: 'Hold Reason',
          defaultValue: '',
        });
        if (comments === null) return; // Cancel / Esc / overlay click resolves null: do nothing (round 9 ROOT-6)
        await taskAPI.holdTask(task.id, {
          comments: comments.trim(),
          hold_until: holdUntil,
        });
      } else if (action === 'unhold_task') {
        const comments = await showPrompt('Optional note for resuming this task:', {
          title: 'Unhold Task',
          defaultValue: '',
        });
        if (comments === null) return; // Cancel / Esc / overlay click resolves null: do nothing (round 9 ROOT-6)
        await taskAPI.unholdTask(task.id, comments.trim());
      } else if (action === 'revoke_task') {
        const confirmed = await showConfirm(
          'Revoke this task? This will mark it as revoked for receivers.',
          { title: 'Revoke Task' }
        );
        if (!confirmed) return;
        const comments = await showPrompt('Optional reason for revoking this task:', {
          title: 'Revoke Reason',
          defaultValue: '',
        });
        if (comments === null) return; // Cancel / Esc / overlay click resolves null: do nothing (round 9 ROOT-6)
        await taskAPI.revokeTask(task.id, comments.trim());
      }
      if (!['approve', 'need_improvement', 'start'].includes(action)) {
        await invalidateTrackingCaches();
      }
    } catch (error) {
      console.error('Action failed', error);
      // Round 11 (BUG-R11-F4-06): a client-side error (no server response) shows its own message.
      const detail = error?.response?.data?.detail
        || (!error?.response && error?.message && error?.name !== 'AxiosError' ? error.message : '')
        || 'Action failed';
      await showAlert(typeof detail === 'string' ? detail : 'Action failed', { title: 'Action Failed' });
    } finally {
      setOpenActionMenuId(null);
    }
  };

  const runPanelViewTransition = (updateState) => {
    if (document.startViewTransition) {
      document.startViewTransition(() => {
        flushSync(updateState);
      });
      return;
    }

    updateState();
  };

  const restoreFromMinimized = () => {
    runPanelViewTransition(() => {
      onActivate?.();
      setIsMinimized(false);
    });
  };

  const handleToggleMinimize = () => {
    if (isMinimized) {
      restoreFromMinimized();
      return;
    }

    runPanelViewTransition(() => {
      setIsMinimized(true);
    });
  };

  const handleToggleMaximize = () => {
    if (isMinimized) {
      restoreFromMinimized();
      return;
    }

    setIsMaximized((prev) => !prev);
  };

  if (!isOpen) return null;

  return (
    <>
      {/* Overlay - Disabled when minimized */}
      <div 
        className={`tracking-overlay ${isMinimized ? 'disabled' : ''}`} 
        onClick={!isMinimized ? onClose : null} 
      />

      {/* Main Panel */}
      <div
        className={`tracking-panel ${isMinimized ? 'minimized' : ''} ${isMaximized ? 'maximized' : ''}`}
        style={minimizedWindowStyle || undefined}
      >
        {/* Header */}
        <div className="tracking-header" onClick={isMinimized ? restoreFromMinimized : undefined}>
          <h2>Tracking</h2>
          {!isMinimized && (
            <div className="tracking-header-tools" onClick={(event) => event.stopPropagation()}>
              <div className="tracking-header-search">
                <svg className="tracking-header-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <circle cx="11" cy="11" r="8" />
                  <line x1="21" y1="21" x2="16.65" y2="16.65" />
                </svg>
                <input
                  type="search"
                  value={taskSearch}
                  onChange={(event) => setTaskSearch(event.target.value)}
                  placeholder="Search tasks, projects..."
                  aria-label="Search tracking tasks"
                />
              </div>
              <label className="tracking-header-date-filter">
                <span>Date</span>
                <input
                  type="date"
                  value={taskDateFilter}
                  onChange={(event) => setTaskDateFilter(event.target.value)}
                  aria-label="Filter tracking tasks by date"
                />
                {taskDateFilter && (
                  <button type="button" onClick={() => setTaskDateFilter('')} aria-label="Clear tracking date filter">
                    ×
                  </button>
                )}
              </label>
            </div>
          )}
          
          {/* Control Buttons */}
          <WindowControls
            isMinimized={isMinimized}
            isMaximized={isMaximized}
            onMinimize={handleToggleMinimize}
            onMaximize={handleToggleMaximize}
            onClose={onClose}
          />
        </div>

        {/* Filter Tabs - Only show when not minimized */}
        {!isMinimized && (
          <div className="tracking-filters">
            {TRACKING_FILTERS.map((filterOption) => (
              <button
                key={filterOption.key}
                className={`filter-btn ${filter === filterOption.key ? 'active' : ''}`}
                onClick={() => setFilter(filterOption.key)}
              >
                {filterOption.label}
              </button>
            ))}
          </div>
        )}

        {/* Tasks List - Only show when not minimized */}
        {!isMinimized && (
          <div className="tracking-content" aria-busy={isRefreshing}>
            {loading ? (
              <TrackingPanelSkeleton />
            ) : trackingError ? (
              <div className="empty-state">
                <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
                  <circle cx="12" cy="12" r="10" />
                  <line x1="12" y1="8" x2="12" y2="12" />
                  <circle cx="12" cy="16" r="0.8" fill="currentColor" stroke="none" />
                </svg>
                <p>{trackingError || 'Unable to load tracking right now.'}</p>
                <button
                  type="button"
                  className="track-workflow-btn"
                  onClick={() => void refetch()}
                >
                  Retry
                </button>
              </div>
            ) : filteredTasks.length === 0 ? (
              <div className="empty-state">
                <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5">
                  <path d="M9 12l2 2 4-4" />
                  <circle cx="12" cy="12" r="10" />
                </svg>
                <p>
                  {taskSearch.trim() || taskDateFilter
                    ? 'No tasks match your search or date filter.'
                    : 'No tasks found'}
                </p>
                {hasMoreTasks && (
                  <button
                    type="button"
                    className="tracking-load-more-btn"
                    onClick={() => setPageLimit((current) => current + TRACKING_PAGE_STEP)}
                    disabled={isFetching}
                  >
                    {isFetching ? 'Loading…' : 'Load older tasks'}
                  </button>
                )}
              </div>
            ) : (
              <div className="tasks-grid">
                {filteredTasks.map((task) => {
                  const taskStatusClassName = getTaskStatusClassName(task.status);

                  return (
                    <div key={task.id} className="tracking-task-card">
                      {/* Status Indicator */}
                      <div
                        className={`status-indicator ${taskStatusClassName}`}
                        title={formatTaskStatus(task.status).toUpperCase()}
                      />

                      {/* Task Info */}
                      <div className="task-info">
                        <div className="task-title-row">
                          <h4 className="task-title">{task.title}</h4>
                        </div>
                        <p className="task-number">{task.taskNumber}</p>
                        {isWorkflowTask(task) && (
                          <p className="task-number">{getActiveStageLabel(task) || 'Workflow task'}</p>
                        )}
                        <div className="task-meta">
                          <span className="meta-item task-project-meta">
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                              <path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />
                            </svg>
                            {task.projectName || 'N/A'}
                          </span>
                          <span className={`meta-item task-status-badge ${taskStatusClassName}`}>
                            <span className="task-status-dot" aria-hidden="true" />
                            {formatTaskStatus(task.status)}
                          </span>
                          <span className={`meta-item task-priority-badge priority-${getPriorityClassName(task.priority)}`}>
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                              <circle cx="12" cy="12" r="10" />
                            </svg>
                            <span>Priority</span>
                            <strong>{task.priority?.toUpperCase() || 'MEDIUM'}</strong>
                          </span>
                          {task.deadline && (
                            <span className="meta-item task-deadline-badge" title={`Deadline: ${formatDateIndia(task.deadline)}`}>
                              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                                <rect x="3" y="4" width="18" height="18" rx="2" />
                                <path d="M16 2v4" />
                                <path d="M8 2v4" />
                                <path d="M3 10h18" />
                              </svg>
                              <span>Deadline</span>
                              <strong>{formatDateIndia(task.deadline)}</strong>
                            </span>
                          )}
                          <span className="meta-item worker-meta" title={`Assigned To: ${getTaskWorkerNames(task)}`}>
                            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                              <path d="M20 21a8 8 0 0 0-16 0" />
                              <circle cx="12" cy="7" r="4" />
                            </svg>
                            <span>Assigned To</span>
                            {getTaskWorkerNames(task)}
                          </span>
                        </div>
                      </div>

                      {/* Track Button */}
                      <button
                        className="track-workflow-btn"
                        onClick={() => handleTrackClick(task)}
                        title="View workflow path"
                      >
                        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                          <polyline points="22 12 18 12 15 21 9 3 6 12 2 12" />
                        </svg>
                      </button>
                      <div className="task-action-menu-wrap">
                        <button
                          className="task-action-trigger"
                          onClick={() => setOpenActionMenuId(openActionMenuId === task.id ? null : task.id)}
                          title="Task actions"
                        >
                          ⋮
                        </button>
                        {openActionMenuId === task.id && (
                          <div className="task-action-menu">
                            {getVisibleTaskActions(task).map((action) => (
                              <button key={action} onClick={() => runTaskAction(task, action)}>
                                {getActionLabel(task, action)}
                              </button>
                            ))}
                            {getVisibleTaskActions(task).length === 0 && (
                              <span className="task-action-empty">No actions</span>
                            )}
                          </div>
                        )}
                      </div>
                    </div>
                  );
                })}
                {hasMoreTasks && (
                  <button
                    type="button"
                    className="tracking-load-more-btn"
                    onClick={() => setPageLimit((current) => current + TRACKING_PAGE_STEP)}
                    disabled={isFetching}
                  >
                    {isFetching ? 'Loading…' : 'Load more tasks'}
                  </button>
                )}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Workflow Modal */}
      <TaskWorkflow
        task={selectedTask}
        isOpen={workflowOpen}
        onClose={() => {
          setWorkflowOpen(false);
          setSelectedTask(null);
        }}
      />
      <TaskChatPanel
        task={chatTask}
        isOpen={!!chatTask}
        onClose={() => setChatTask(null)}
      />
      <SubmitTaskModal
        isOpen={!!submitTask}
        task={submitTask}
        onClose={() => setSubmitTask(null)}
        onSubmit={submitTaskFromModal}
      />

      {selectionModal.open && (
        <div className="tracking-selection-overlay" onClick={closeSelectionModal}>
          <div className="tracking-selection-modal" onClick={(event) => event.stopPropagation()}>
            <h3>{selectionModal.mode === 'forward' ? 'Forward Task' : 'Assign Members'}</h3>
            <p className="tracking-selection-subtitle">
              {selectionModal.task?.title || 'Select recipients'}
            </p>

            {selectionModal.loading ? (
              <p className="tracking-selection-loading">Loading departments and members...</p>
            ) : (
              <>
                <label htmlFor="tracking-selection-department">Department</label>
                <select
                  id="tracking-selection-department"
                  value={selectionModal.selectedDepartment}
                  onChange={(event) =>
                    setSelectionModal((prev) => ({
                      ...prev,
                      selectedDepartment: event.target.value,
                      selectedUserIds: [],
                    }))
                  }
                >
                  <option value="">Choose department...</option>
                  {selectionModal.departments.map((dept) => (
                    <option key={dept} value={dept}>{dept}</option>
                  ))}
                </select>

                <label>Members (single or multiple)</label>
                <div className="tracking-selection-user-list">
                  {selectionModal.targets
                    .filter((target) => {
                      if (!selectionModal.selectedDepartment) return false;
                      return (target.department || '') === selectionModal.selectedDepartment;
                    })
                    .map((target) => {
                      const checkboxId = `tracking-selection-user-${target.id}`;
                      return (
                      <label key={target.id} htmlFor={checkboxId} className="tracking-selection-user-item">
                        <input
                          id={checkboxId}
                          type="checkbox"
                          checked={selectionModal.selectedUserIds.includes(target.id)}
                          onChange={() => toggleSelectionUser(target.id)}
                        />
                        <span className="tracking-selection-user-copy">
                          <strong>{getSelectionTargetName(target)}</strong>
                          <small>{getSelectionTargetMeta(target)}</small>
                        </span>
                      </label>
                    )})}
                  {selectionModal.selectedDepartment &&
                    selectionModal.targets.filter((target) => (target.department || '') === selectionModal.selectedDepartment).length === 0 && (
                      <p className="tracking-selection-loading">No members found in selected department.</p>
                    )}
                </div>

                <label htmlFor="tracking-selection-comments">Note (optional)</label>
                <textarea
                  id="tracking-selection-comments"
                  rows={3}
                  value={selectionModal.comments}
                  onChange={(event) =>
                    setSelectionModal((prev) => ({ ...prev, comments: event.target.value }))
                  }
                  placeholder="Add note..."
                />

                {selectionModal.error && (
                  <p className="tracking-selection-error">{selectionModal.error}</p>
                )}

                <div className="tracking-selection-actions">
                  <button type="button" onClick={closeSelectionModal}>Cancel</button>
                  <button
                    type="button"
                    className="primary"
                    disabled={selectionModal.submitting}
                    onClick={submitSelectionModal}
                  >
                    {selectionModal.submitting
                      ? (selectionModal.mode === 'forward' ? 'Forwarding...' : 'Assigning...')
                      : (selectionModal.mode === 'forward' ? 'Forward' : 'Assign')}
                  </button>
                </div>
              </>
            )}
          </div>
        </div>
      )}

    </>
  );
};

export default TrackingPanel;
