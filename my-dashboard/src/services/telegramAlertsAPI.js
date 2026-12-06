// Tool renewal / credit alerts on Telegram (Admin Queue -> Tool Renewals ->
// Telegram alerts). Backend: backend/routers/telegram_alerts_router.py
import api from './api';

const BASE = '/api/telegram-alerts';

export const telegramAlertsAPI = {
  get: async () => (await api.get(BASE)).data.data,

  // The server gives Telegram 10 s; leave room so the page shows its answer.
  // Returns { data: snapshot, pendingSeconds }: pendingSeconds is set when Telegram
  // was rate-limiting, the token was saved and the bot's name is fetched later.
  connectBot: async (token) => (await api.put(`${BASE}/token`, { token }, { timeout: 30000 })).data,

  verifyBot: async () => (await api.post(`${BASE}/verify`, null, { timeout: 50000 })).data.data,  // server waits up to 40 s

  disconnectBot: async () => (await api.delete(`${BASE}/token`)).data.data,

  saveSettings: async (settings) => (await api.put(`${BASE}/settings`, settings)).data.data,

  refreshChats: async () => (await api.post(`${BASE}/refresh-chats`, null, { timeout: 30000 })).data,

  unlinkPerson: async (userId) => (await api.delete(`${BASE}/people/${encodeURIComponent(userId)}/link`)).data.data,

  sendTest: async (chatId) => (await api.post(`${BASE}/test`, { chatId }, { timeout: 30000 })).data,

  preview: async () => (await api.get(`${BASE}/preview`)).data.data,

  sendDigestNow: async () => (await api.post(`${BASE}/send-digest`, null, { timeout: 60000 })).data,

  // AI Library uploads report (AI Library -> Telegram report).
  uploadsReport: async () => (await api.get(`${BASE}/uploads-report`)).data.data,
  saveUploadsReport: async (config) => (await api.put(`${BASE}/uploads-report`, config)).data.data,
  previewUploadsReport: async (config) => (await api.post(`${BASE}/uploads-report/preview`, config)).data.data,
  sendUploadsReport: async (chatId = null) =>
    (await api.post(`${BASE}/uploads-report/send`, { chatId }, { timeout: 60000 })).data,

  // Step-by-step server -> Telegram check; saves nothing.
  diagnose: async (token) => (await api.post(`${BASE}/diagnose`, { token: token || null }, { timeout: 60000 })).data,

  muteAccount: async (accountId, muted) =>
    (await api.put(`${BASE}/accounts/${encodeURIComponent(accountId)}/mute`, { muted })).data,

  notifyAccount: async (accountId) =>
    (await api.post(`${BASE}/accounts/${encodeURIComponent(accountId)}/notify`, null, { timeout: 60000 })).data,
};
