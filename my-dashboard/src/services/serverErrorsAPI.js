// Server error log (Admin Queue -> Server Errors): crashes, other 5xx answers
// and slow requests. Backend: backend/routers/server_errors_router.py,
// backend/utils/server_errors.py
import api from './api';

export const serverErrorsAPI = {
  list: async ({ state = 'open', kind = 'all', q = '' } = {}, requestConfig = {}) => {
    const params = { state, kind };
    if (q) params.q = q;
    const response = await api.get('/api/admin/server-errors', { params, ...requestConfig });
    return response.data;
  },

  resolve: async (id, note = '') => {
    const response = await api.post(`/api/admin/server-errors/${id}/resolve`, { note: note || null });
    return response.data;
  },

  reopen: async (id) => {
    const response = await api.post(`/api/admin/server-errors/${id}/reopen`);
    return response.data;
  },
};
