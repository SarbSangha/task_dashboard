// Direct sign-in exceptions: per user + per tool, lets the extension fill
// credentials when the tool is opened directly instead of from the dashboard.
// Backend: backend/routers/direct_signin_router.py
import api from './api';

export const directSigninAPI = {
  list: async () => {
    const response = await api.get('/api/it-tools/direct-signin/grants');
    return response.data;
  },

  save: async ({ toolId, userId, enabled = true, expiresOn = null, note = '' }) => {
    const response = await api.put('/api/it-tools/direct-signin/grants', {
      tool_id: Number(toolId),
      user_id: Number(userId),
      enabled,
      expires_on: expiresOn || null,
      note: note || null,
    });
    return response.data;
  },

  revoke: async (grantId) => {
    const response = await api.delete(`/api/it-tools/direct-signin/grants/${grantId}`);
    return response.data;
  },
};
