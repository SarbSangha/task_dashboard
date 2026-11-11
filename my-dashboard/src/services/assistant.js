// RMW AI assistant API (backend/routers/assistant_router.py).
// Reuses the shared axios instance (cookie auth + baseURL) from api.js.
import api from './api';

// A question can take several data lookups plus the model's answer.
const ASSISTANT_TIMEOUT_MS = 120000;

export const assistantAPI = {
  // messages: [{ role: 'user' | 'assistant', content: string }], oldest first,
  // ending with the new question. Returns { reply, toolsUsed }.
  chat: async (messages) =>
    (await api.post('/api/assistant/chat', { messages }, { timeout: ASSISTANT_TIMEOUT_MS })).data,
  // Which AI answers (Claude or Gemini). Admins also get { canManage, providers,
  // claudeModel, geminiModel } to switch it for everyone.
  getSettings: async () => (await api.get('/api/assistant/settings')).data,
  saveSettings: async ({ provider, claudeModel, geminiModel }) =>
    (await api.put('/api/assistant/settings', { provider, claudeModel, geminiModel })).data,
};
