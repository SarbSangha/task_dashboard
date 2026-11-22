// Notification sounds: admin-uploaded custom sounds + each user's on/off and volume.
// Backend: backend/routers/notification_sounds_router.py
import api from './api';

export const notificationSoundsAPI = {
  getSettings: async () => {
    const response = await api.get('/api/notification-sounds');
    return response.data;
  },

  savePreferences: async ({ enabled, volume }) => {
    const response = await api.put('/api/notification-sounds/preferences', { enabled, volume });
    return response.data;
  },

  // Raw audio bytes for decodeAudioData. `version` changes on every upload,
  // so a cached copy is never stale.
  fetchSound: async (category, version) => {
    const response = await api.get(`/api/notification-sounds/${category}/file`, {
      params: { v: version },
      responseType: 'arraybuffer',
    });
    return response.data;
  },

  uploadSound: async (category, file) => {
    const form = new FormData();
    form.append('file', file);
    const response = await api.post(`/api/notification-sounds/${category}`, form, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },

  resetSound: async (category) => {
    const response = await api.delete(`/api/notification-sounds/${category}`);
    return response.data;
  },
};
