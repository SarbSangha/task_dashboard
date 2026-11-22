// Which extension version each user runs, force updates, minimum version
// (Admin Queue -> Extension Versions). Backend: backend/routers/extension_release_router.py
import api from './api';

export const extensionReleaseAPI = {
  listInstalls: async () => {
    const response = await api.get('/api/extension-release/installs');
    return response.data;
  },

  forceUpdate: async (installId) => {
    const response = await api.post(`/api/extension-release/installs/${encodeURIComponent(installId)}/force-update`);
    return response.data;
  },

  cancelForceUpdate: async (installId) => {
    const response = await api.delete(`/api/extension-release/installs/${encodeURIComponent(installId)}/force-update`);
    return response.data;
  },

  forceUpdateAllOutdated: async () => {
    const response = await api.post('/api/extension-release/installs/force-update-outdated');
    return response.data;
  },

  publishRelease: async (versionFile, zipFile, { notify = true } = {}) => {
    const form = new FormData();
    form.append('version_file', versionFile);
    form.append('zip_file', zipFile);
    form.append('notify', notify ? 'true' : 'false');
    const response = await api.post('/api/extension-release/releases', form, {
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: 120000,
    });
    return response.data;
  },

  listReleases: async () => {
    const response = await api.get('/api/extension-release/releases');
    return response.data;
  },

  downloadRelease: async (version) => {
    const response = await api.get(`/api/extension-release/releases/${encodeURIComponent(version)}/extension.zip`, {
      responseType: 'blob',
      timeout: 120000,
    });
    return response.data;
  },

  makeReleaseCurrent: async (version) => {
    const response = await api.post(`/api/extension-release/releases/${encodeURIComponent(version)}/make-current`);
    return response.data;
  },

  saveMinVersion: async (minVersion) => {
    const response = await api.put('/api/extension-release/settings', { min_version: minVersion || null });
    return response.data;
  },
};
