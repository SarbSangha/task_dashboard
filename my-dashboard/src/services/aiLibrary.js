// src/services/aiLibrary.js
// AI Library: drag-and-drop uploads straight to the connected Google Drive.
// Gated per user by the "ai_library" Section Access grant; see
// backend/routers/ai_library_router.py. The file bytes go to Drive directly
// (utils/driveResumableUpload.js) - only metadata goes through these calls.

import api from './api';

const TIMEOUT_MS = 30000;

const clean = (params = {}) =>
  Object.fromEntries(Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== ''));

export const aiLibraryAPI = {
  status: async () => (await api.get('/api/ai-library/status', { timeout: TIMEOUT_MS })).data,
  connectUrl: async () => (await api.get('/api/ai-library/google/connect', { timeout: TIMEOUT_MS })).data,
  disconnect: async () => (await api.post('/api/ai-library/google/disconnect', null, { timeout: TIMEOUT_MS })).data,

  // Folder creation on Drive can take a few round trips the first time a
  // day / user / client is used, so this gets a longer timeout.
  createUpload: async (payload) => (await api.post('/api/ai-library/uploads', payload, { timeout: 60000 })).data,
  completeUpload: async (uploadId, driveFileId) =>
    (await api.post(`/api/ai-library/uploads/${uploadId}/complete`, { driveFileId }, { timeout: TIMEOUT_MS })).data,
  failUpload: async (uploadId, error) =>
    (await api.post(`/api/ai-library/uploads/${uploadId}/fail`, { error }, { timeout: TIMEOUT_MS })).data,

  // Short-lived signed link for viewing one upload inside the dashboard
  // (the bytes stream from Drive through the backend; see AiLibraryPreview).
  previewLink: async (uploadId) =>
    (await api.get(`/api/ai-library/uploads/${uploadId}/preview-link`, { timeout: TIMEOUT_MS })).data,

  // File manager: scope 'mine' (your uploads; all, for an admin) or 'shared'
  // (files other people shared with you, one by one).
  files: async (scope = 'mine') =>
    (await api.get('/api/ai-library/files', { params: { scope }, timeout: 60000 })).data,
  // Sharing one file with chosen people (owner or admin only).
  shareTargets: async () => (await api.get('/api/ai-library/share-targets', { timeout: TIMEOUT_MS })).data,
  getShares: async (uploadId) =>
    (await api.get(`/api/ai-library/uploads/${uploadId}/shares`, { timeout: TIMEOUT_MS })).data,
  setShares: async (uploadId, userIds) =>
    (await api.put(`/api/ai-library/uploads/${uploadId}/shares`, { userIds }, { timeout: TIMEOUT_MS })).data,
  // Sharing a whole folder (everything in and below it, incl. files added later).
  getFolderShares: async (path) =>
    (await api.get('/api/ai-library/folder-shares', { params: { path }, timeout: TIMEOUT_MS })).data,
  setFolderShares: async (path, userIds) =>
    (await api.put('/api/ai-library/folder-shares', { path, userIds }, { timeout: TIMEOUT_MS })).data,
  // Signed link that downloads one file through the dashboard (recorded).
  downloadLink: async (uploadId) =>
    (await api.get(`/api/ai-library/uploads/${uploadId}/download-link`, { timeout: TIMEOUT_MS })).data,
  // Admin record: shares, un-shares, downloads, previews.
  activity: async (params = {}) =>
    (await api.get('/api/ai-library/activity', { params: clean(params), timeout: TIMEOUT_MS })).data,

  list: async (params = {}) =>
    (await api.get('/api/ai-library/uploads', { params: clean(params), timeout: TIMEOUT_MS })).data,
  options: async () => (await api.get('/api/ai-library/uploads/options', { timeout: TIMEOUT_MS })).data,
  // Excel workbook of the filtered history (raw axios response, for
  // downloadBlobResponse in services/reports.js).
  exportUploads: async (params = {}) =>
    api.get('/api/ai-library/uploads/export', { params: clean(params), responseType: 'blob', timeout: 120000 }),
};

export default aiLibraryAPI;
