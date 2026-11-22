// Saved lifecycle-issue log (Admin Queue -> Lifecycle Issues).
// Backend: backend/routers/state_machines_router.py, backend/state_machines/persist.py
import api from './api';

export const stateMachinesAPI = {
  listIssues: async ({ state = 'open', machine = '' } = {}) => {
    const params = { state };
    if (machine) params.machine = machine;
    const response = await api.get('/api/state-machines/issues', { params });
    return response.data;
  },

  resolveIssue: async (issueId, note = '') => {
    const response = await api.post(`/api/state-machines/issues/${issueId}/resolve`, { note: note || null });
    return response.data;
  },

  reopenIssue: async (issueId) => {
    const response = await api.post(`/api/state-machines/issues/${issueId}/reopen`);
    return response.data;
  },
};
