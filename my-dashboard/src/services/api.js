// src/services/api.js - UNIFIED API SERVICE
import axios from 'axios';
import { buildUploadFormData, getFileRelativePath } from '../utils/fileUploads';

export const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000';
const SESSION_TOKEN_STORAGE_KEY = 'rmw_session_token_v1';
const SESSION_TOKEN_REMEMBER_KEY = 'rmw_session_token_remember_v1';
const REQUEST_TIMEOUT_MS = 15000;
const AUTH_REQUEST_TIMEOUT_MS = 15000;
const AUTH_BOOTSTRAP_TIMEOUT_MS = 5000;
const BACKGROUND_REQUEST_TIMEOUT_MS = 8000;
const PRESIGN_TIMEOUT_MS = 30000;
const DIRECT_UPLOAD_CONCURRENCY = 2;
const DIRECT_UPLOAD_PART_CONCURRENCY = 3;
const LEGACY_UPLOAD_FALLBACK_MAX_BYTES = 90 * 1024 * 1024;
const DIRECT_UPLOAD_RETRY_COUNT = 2;
const DIRECT_UPLOAD_RETRY_BASE_DELAY_MS = 1200;
const AUTH_LOGIN_RETRY_COUNT = 2;
const AUTH_LOGIN_RETRY_BASE_DELAY_MS = 900;

const canUseBrowserStorage = () => typeof window !== 'undefined';

// Round 9 (BUG-F1-10): a browser that blocks site data throws on localStorage
// access - inside the request interceptor that failed EVERY request (login too).
const getStoredSessionToken = () => {
  if (!canUseBrowserStorage()) return '';
  try {
    return (
      window.localStorage.getItem(SESSION_TOKEN_STORAGE_KEY)
      || window.sessionStorage.getItem(SESSION_TOKEN_STORAGE_KEY)
      || ''
    );
  } catch {
    return '';
  }
};

const storeSessionToken = (token, rememberMe = false) => {
  if (!canUseBrowserStorage()) return;
  const normalized = `${token || ''}`.trim();
  try {
    window.localStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
    window.sessionStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
    window.localStorage.removeItem(SESSION_TOKEN_REMEMBER_KEY);

    if (!normalized) return;

    const targetStorage = rememberMe ? window.localStorage : window.sessionStorage;
    targetStorage.setItem(SESSION_TOKEN_STORAGE_KEY, normalized);
    window.localStorage.setItem(SESSION_TOKEN_REMEMBER_KEY, rememberMe ? '1' : '0');
  } catch {
    // storage blocked: the HttpOnly session cookie still carries the session
  }
};

// LEAK-011: the unsent task draft sits in localStorage; it must not survive a
// logout (or a lost session) and show up for the next person on this browser.
export const clearLocalTaskDraft = () => {
  try {
    localStorage.removeItem('taskDraft');
  } catch {
    // storage unavailable
  }
};

const clearStoredSessionToken = () => {
  if (!canUseBrowserStorage()) return;
  try {
    window.localStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
    window.sessionStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
    window.localStorage.removeItem(SESSION_TOKEN_REMEMBER_KEY);
  } catch {
    // storage blocked - nothing stored to clear
  }
};

// ==================== SINGLE AXIOS INSTANCE ====================
const api = axios.create({
  baseURL: API_URL,
  withCredentials: true,  // ✅ Use cookies for auth
  timeout: REQUEST_TIMEOUT_MS,
  headers: {
    'Content-Type': 'application/json'
  }
});

const mergeRequestConfig = (baseConfig = {}, requestConfig = {}) => ({
  ...baseConfig,
  ...requestConfig,
  headers: {
    ...(baseConfig.headers || {}),
    ...(requestConfig.headers || {}),
  },
  params: {
    ...(baseConfig.params || {}),
    ...(requestConfig.params || {}),
  },
});

const REQUEST_CONFIG_KEYS = new Set([
  'adapter',
  'auth',
  'baseURL',
  'headers',
  'onDownloadProgress',
  'onUploadProgress',
  'params',
  'responseType',
  'signal',
  'timeout',
  'transformRequest',
  'transformResponse',
  'withCredentials',
]);

const isRequestConfigLike = (value) =>
  value &&
  typeof value === 'object' &&
  !Array.isArray(value) &&
  Object.keys(value).some((key) => REQUEST_CONFIG_KEYS.has(key));

const buildParamRequestConfig = (paramsOrConfig = {}, requestConfig = {}) => {
  if (isRequestConfigLike(paramsOrConfig)) {
    return paramsOrConfig;
  }

  return mergeRequestConfig({ params: paramsOrConfig }, requestConfig);
};

const isBrowserFile = (value) => typeof File !== 'undefined' && value instanceof File;

const toUploadFiles = (files = []) => files.filter((file) => isBrowserFile(file));

const buildPresignPayload = (files = []) => ({
  files: files.map((file) => ({
    name: file.name,
    size: Number.isFinite(file.size) ? file.size : 0,
    contentType: file.type || 'application/octet-stream',
    relativePath: getFileRelativePath(file) || null,
  })),
});

const emitLegacyUploadProgress = (progressEvent, onProgress) => {
  if (typeof onProgress !== 'function') return;
  const total = Math.max(progressEvent?.total || 0, 1);
  const loaded = Math.min(progressEvent?.loaded || 0, total);
  const percent = Math.min(100, Math.round((loaded * 100) / total));
  onProgress(percent, { loaded, total });
};

const sleep = (ms) => new Promise((resolve) => window.setTimeout(resolve, ms));

const createProgressTracker = (files, { onProgress, onFileProgress } = {}) => {
  const fileTotals = files.map((file) => Math.max(file?.size || 0, 1));
  const loadedByFile = new Array(files.length).fill(0);
  const aggregateTotal = Math.max(
    fileTotals.reduce((sum, value) => sum + value, 0),
    1
  );

  const emitAggregate = (fileIndex) => {
    if (typeof onProgress !== 'function') return;
    const loaded = loadedByFile.reduce((sum, value) => sum + value, 0);
    const percent = Math.min(100, Math.round((loaded * 100) / aggregateTotal));
    onProgress(percent, { loaded, total: aggregateTotal, fileIndex });
  };

  return {
    update(fileIndex, loaded) {
      const total = fileTotals[fileIndex] || 1;
      const safeLoaded = Math.min(Math.max(loaded || 0, 0), total);
      loadedByFile[fileIndex] = safeLoaded;
      if (typeof onFileProgress === 'function') {
        onFileProgress({
          fileIndex,
          file: files[fileIndex],
          loaded: safeLoaded,
          total,
          percent: Math.min(100, Math.round((safeLoaded * 100) / total)),
        });
      }
      emitAggregate(fileIndex);
    },
    complete(fileIndex) {
      this.update(fileIndex, fileTotals[fileIndex] || 1);
    },
  };
};

const runWithConcurrency = async (tasks, concurrency = DIRECT_UPLOAD_CONCURRENCY) => {
  const results = new Array(tasks.length);
  let nextIndex = 0;

  const worker = async () => {
    while (true) {
      const currentIndex = nextIndex;
      nextIndex += 1;
      if (currentIndex >= tasks.length) {
        return;
      }
      results[currentIndex] = await tasks[currentIndex]();
    }
  };

  const workerCount = Math.min(Math.max(concurrency, 1), tasks.length);
  await Promise.all(Array.from({ length: workerCount }, () => worker()));
  return results;
};

const withUploadRetry = async (fn, retryCount = DIRECT_UPLOAD_RETRY_COUNT) => {
  let attempt = 0;
  let lastError = null;

  while (attempt <= retryCount) {
    try {
      return await fn(attempt);
    } catch (error) {
      lastError = error;
      const status = error?.response?.status;
      const isRetryableStatus = !status || status >= 500 || status === 408 || status === 429;
      if (attempt >= retryCount || !isRetryableStatus || isRequestCanceled(error)) {
        break;
      }
      const delayMs = DIRECT_UPLOAD_RETRY_BASE_DELAY_MS * (attempt + 1);
      await sleep(delayMs);
      attempt += 1;
    }
  }

  throw lastError;
};

const withAuthLoginRetry = async (fn) => {
  let attempt = 0;
  let lastError = null;

  while (attempt <= AUTH_LOGIN_RETRY_COUNT) {
    try {
      return await fn(attempt);
    } catch (error) {
      lastError = error;
      const status = error?.response?.status;
      // BUG-021: never retry a login on 429 (it only burns more of the rate
      // limit) or on a timeout (the first attempt may still succeed). Retry
      // only when the request never reached the server, or on 503 "busy".
      const neverSent = !status && error?.code === 'ERR_NETWORK';
      const isRetryableStatus = neverSent || status === 503;
      if (attempt >= AUTH_LOGIN_RETRY_COUNT || !isRetryableStatus || isRequestCanceled(error)) {
        break;
      }
      await sleep(AUTH_LOGIN_RETRY_BASE_DELAY_MS * (attempt + 1));
      attempt += 1;
    }
  }

  throw lastError;
};

const shouldUseLegacyUploadFallback = (files, error, options = {}) => {
  const isLocalApi = /localhost|127\.0\.0\.1/i.test(API_URL);
  if (options.allowLegacyFallback !== true && !isLocalApi) return false;
  if (options.allowLegacyFallback === false) return false;
  if (isRequestCanceled(error)) return false;
  const status = error?.response?.status;
  if ([401, 403, 422].includes(status)) return false;
  return files.every((file) => (file?.size || 0) <= LEGACY_UPLOAD_FALLBACK_MAX_BYTES);
};

const uploadFilesLegacy = async (files, options = {}) => {
  const formData = buildUploadFormData(files);
  const response = await api.post('/upload', formData, {
    headers: {
      'Content-Type': 'multipart/form-data',
    },
    signal: options.signal,
    timeout: 0,
    onUploadProgress: (progressEvent) => emitLegacyUploadProgress(progressEvent, options.onProgress),
  });

  return response.data;
};

const uploadFileDirectToR2 = async (file, target, tracker, fileIndex) => {
  // Use the type the server signed: it stores HTML/SVG as a plain download
  // (FIX2-04), and the presigned URL only accepts the signed Content-Type.
  const contentType = target?.headers?.['Content-Type'] || file.type || 'application/octet-stream';

  await withUploadRetry(async () => {
    await axios.put(target.uploadUrl, file, {
      headers: {
        'Content-Type': contentType,
      },
      signal: target?.signal,
      timeout: 0,
      maxBodyLength: Infinity,
      maxContentLength: Infinity,
      onUploadProgress: (progressEvent) => {
        const loaded = progressEvent?.loaded ?? file.size ?? 0;
        tracker.update(fileIndex, loaded);
      },
    });
  });

  tracker.complete(fileIndex);
  return target.attachment;
};

const abortMultipartUpload = async (target) => {
  if (!target?.key || !target?.uploadId) return;
  try {
    await api.post(
      '/api/uploads/multipart/abort',
      {
        key: target.key,
        uploadId: target.uploadId,
      },
      { timeout: PRESIGN_TIMEOUT_MS }
    );
  } catch (error) {
    console.warn('Multipart upload abort failed:', error);
  }
};

const uploadFileMultipartToR2 = async (file, target, tracker, fileIndex, options = {}) => {
  const parts = Array.isArray(target?.parts) ? target.parts : [];
  const partSize = Math.max(Number(target?.partSize) || 0, 5 * 1024 * 1024);
  if (!target?.uploadId || !target?.key || parts.length === 0) {
    throw new Error(`Multipart upload target is incomplete for "${file.name}".`);
  }

  const partLoaded = new Array(parts.length).fill(0);
  const emitLoaded = () => {
    const loaded = partLoaded.reduce((sum, value) => sum + value, 0);
    tracker.update(fileIndex, loaded);
  };

  const tasks = parts.map((part, index) => async () => {
    const partNumber = Number(part?.partNumber) || (index + 1);
    const start = (partNumber - 1) * partSize;
    const end = Math.min(file.size, start + partSize);
    const blob = file.slice(start, end);
    const uploadedPart = await withUploadRetry(async () => {
      const response = await axios.put(part.uploadUrl, blob, {
        headers: {
          'Content-Type': 'application/octet-stream',
        },
        signal: options.signal,
        timeout: 0,
        maxBodyLength: Infinity,
        maxContentLength: Infinity,
        onUploadProgress: (progressEvent) => {
          partLoaded[index] = Math.min(blob.size, progressEvent?.loaded ?? blob.size);
          emitLoaded();
        },
      });
      const etag = response?.headers?.etag || response?.headers?.ETag;
      if (!etag) {
        throw new Error(`Missing ETag for uploaded part ${partNumber} of "${file.name}".`);
      }
      partLoaded[index] = blob.size;
      emitLoaded();
      return {
        partNumber,
        etag,
      };
    });

    return uploadedPart;
  });

  try {
    const uploadedParts = await runWithConcurrency(
      tasks,
      options.partConcurrency || DIRECT_UPLOAD_PART_CONCURRENCY
    );
    await api.post(
      '/api/uploads/multipart/complete',
      {
        key: target.key,
        uploadId: target.uploadId,
        parts: uploadedParts,
      },
      {
        signal: options.signal,
        timeout: PRESIGN_TIMEOUT_MS,
      }
    );
    tracker.complete(fileIndex);
    return target.attachment;
  } catch (error) {
    await abortMultipartUpload(target);
    throw error;
  }
};

const buildUploadError = (error) => {
  if (isRequestCanceled(error)) {
    error.message = error?.message || 'Upload canceled.';
    return error;
  }
  if (error?.response?.data?.detail) {
    return error;
  }

  const status = error?.response?.status;
  if (status === 401) {
    error.message = 'Your session expired. Please sign in again and retry the upload.';
    return error;
  }
  if (status === 413) {
    error.message = 'Upload rejected by a proxy size limit before it reached storage.';
    return error;
  }
  if (status === 400 && !error?.response?.data?.detail && error?.message) {
    return error;
  }
  if (!status) {
    error.message = 'Direct upload to storage failed. Check the R2 bucket CORS rules for PUT requests from this dashboard origin.';
  }
  return error;
};

export const isRequestCanceled = (error) =>
  axios.isCancel(error) || error?.code === 'ERR_CANCELED' || error?.name === 'CanceledError';

api.interceptors.request.use((config) => {
  const sessionToken = getStoredSessionToken();
  if (sessionToken) {
    config.headers = config.headers || {};
    if (!config.headers['X-Session-Id']) {
      config.headers['X-Session-Id'] = sessionToken;
    }
  }
  return config;
});

// ==================== RESPONSE INTERCEPTOR ====================
// Round 9 (BUG-F1-04): a FastAPI validation error (422) sends `detail` as a LIST of
// {loc, msg} objects; ~176 places render `data.detail` straight into JSX, and a list
// of objects throws during render. Turn it into one readable string here (the
// original stays in `detailRaw`). Object details (login codes) are left as they are.
export function formatValidationDetail(detail) {
  return detail
    .map((item) => {
      if (typeof item === 'string') return item;
      const msg = `${item?.msg || item?.message || ''}`.trim();
      const loc = Array.isArray(item?.loc) ? item.loc.filter((part) => part !== 'body') : [];
      const field = loc.length ? loc[loc.length - 1] : '';
      return field && msg ? `${field}: ${msg}` : msg;
    })
    .filter(Boolean)
    .join('; ') || 'The request was not valid.';
}

api.interceptors.response.use(
  response => response,
  error => {
    const data = error.response?.data;
    if (data && typeof data === 'object' && Array.isArray(data.detail)) {
      data.detailRaw = data.detail;
      data.detail = formatValidationDetail(data.detail);
    }
    if (error.response?.status === 401) {
      const requestUrl = `${error.config?.url || ''}`;
      const isActivityCall = requestUrl.includes('/api/activity/');
      if (isActivityCall) {
        console.warn(`⚠️ 401 on activity endpoint (${requestUrl}) - skipping global auth redirect`);
        return Promise.reject(error);
      }

      const legacyHashPath = window.location.hash?.startsWith('#/')
        ? window.location.hash.slice(1).split('?')[0]
        : '';
      const routePath = legacyHashPath || (window.location.pathname || '').split('?')[0];
      // Round 11 (BUG-R11-F1-04): /open-output handles signed-out visitors itself (it saves the
      // output link, then goes to login). Treating its bootstrap 401 as a "lost session" fired a
      // hard redirect that raced the page saving the link - when it won, the link was dropped.
      const publicPaths = ['/login', '/register', '/forgot-password', '/reset-password', '/open-output'];
      if (!publicPaths.includes(routePath)) {
        // CHK-001: confirm the session is really gone before logging out. One
        // shared /api/auth/me check per burst of 401s; a 5xx / network error
        // (server busy) never logs anyone out.
        return confirmSessionLost().then(async (lost) => {
          if (lost) await endLostSession(`401 Unauthorized (${requestUrl})`);
          return Promise.reject(error);
        });
      }
    }
    return Promise.reject(error);
  }
);

// The session is really gone: drop the token, remove this browser's push
// subscription (LEAK-010 - on a shared PC the previous user kept getting
// notifications), then go to the login page.
const endLostSession = async (reason) => {
  clearStoredSessionToken();
  clearLocalTaskDraft();
  try {
    const { cleanupWebPushSubscription } = await import('../utils/webPush');
    await Promise.race([
      cleanupWebPushSubscription({ removeServerSubscription: false, removeBrowserSubscription: true }),
      new Promise((resolve) => setTimeout(resolve, 1500)),
    ]);
  } catch {
    // best effort
  }
  console.log(`❌ ${reason} - session confirmed gone, redirecting to login`);
  window.location.href = '/login';
};

let sessionCheckInFlight = null;
const confirmSessionLost = () => {
  if (!sessionCheckInFlight) {
    sessionCheckInFlight = axios.get(`${API_URL}/api/auth/me`, {
      withCredentials: true,
      headers: getStoredSessionToken() ? { 'X-Session-Id': getStoredSessionToken() } : {},
      timeout: 15000,
    })
      .then(() => false)
      .catch((err) => err?.response?.status === 401)
      .finally(() => { setTimeout(() => { sessionCheckInFlight = null; }, 2000); });
  }
  return sessionCheckInFlight;
};

// Round 11 (BUG-R11-F1-01): for callers outside the axios interceptor (the activity
// heartbeat skips the global 401 handling): confirm the session is really gone, then end it
// the full way - token, task draft and this browser's push subscription removed (LEAK-010 /
// LEAK-011), then the login page. Resolves true when the session was gone.
export const endSessionIfLost = async (reason) => {
  const lost = await confirmSessionLost();
  if (lost) await endLostSession(reason);
  return lost;
};

// ==================== AUTH API ====================
export const authAPI = {
  register: async (email, password, name, position, department) => {
    const response = await api.post('/api/auth/register', { 
      email, 
      password, 
      name,
      position,
      department
    });
    return response.data;
  },

  login: async (email, password, rememberMe = false) => {
    const response = await withAuthLoginRetry(() =>
      api.post('/api/auth/login', {
        email,
        password,
        remember_me: rememberMe
      }, {
        timeout: AUTH_REQUEST_TIMEOUT_MS,
      })
    );
    // Any socket still open belongs to the previous session - drop it so the
    // new user gets a fresh one instead of inheriting the old user's events.
    closeRealtimeSocket();
    if (response.data?.sessionToken) {
      storeSessionToken(response.data.sessionToken, rememberMe);
    }
    return response.data;
  },

  logout: async () => {
    try {
      const response = await api.post('/api/auth/logout');
      return response.data;
    } finally {
      clearStoredSessionToken();
      closeRealtimeSocket();
    }
  },

  // `fresh` skips the server's short-lived /me response cache — used when
  // the client has been told its permissions changed and must not be
  // handed a copy of the answer from before that change.
  getCurrentUser: async ({ fresh = false } = {}) => {
    const response = await api.get('/api/auth/me', {
      timeout: AUTH_BOOTSTRAP_TIMEOUT_MS,
      ...(fresh ? { params: { fresh: 1 } } : {}),
    });
    return response.data;
  },

  getAvatar: async () => {
    const response = await api.get('/api/auth/avatar');
    return response.data;
  },

  uploadAvatar: async (base64Image) => {
    const response = await api.post('/api/auth/avatar', { avatar: base64Image });
    return response.data;
  },

  updateProfile: async (name, avatar) => {
    const response = await api.put('/api/auth/profile', { name, avatar });
    return response.data;
  },

  deleteAvatar: async () => {
    const response = await api.delete('/api/auth/avatar');
    return response.data;
  },

  getProfile: async () => {
    const response = await api.get('/api/auth/profile');
    return response.data;
  },

  getDepartments: async (requestConfig = {}) => {
    const response = await api.get('/api/auth/departments', requestConfig);
    return response.data;
  },

  getAdminDepartments: async () => {
    const response = await api.get('/api/admin/departments');
    return response.data;
  },

  createDepartment: async (name) => {
    const response = await api.post('/api/admin/departments', { name });
    return response.data;
  },

  getEmployeeIdOptions: async () => {
    const response = await api.get('/api/auth/employee-id/options');
    return response.data;
  },

  requestProfileChange: async (payload) => {
    const response = await api.post('/api/auth/profile-change/request', payload);
    return response.data;
  },

  requestPasswordChange: async (payload) => {
    const response = await api.post('/api/auth/password-change/request', payload);
    return response.data;
  },

  getLatestPasswordChange: async () => {
    const response = await api.get('/api/auth/password-change/latest');
    return response.data;
  },

  getPendingSignups: async () => {
    const response = await api.get('/api/auth/admin/pending-signups');
    return response.data;
  },

  getPendingProfileChanges: async () => {
    const response = await api.get('/api/auth/admin/pending-profile-changes');
    return response.data;
  },

  getPendingPasswordChanges: async () => {
    const response = await api.get('/api/auth/admin/pending-password-changes');
    return response.data;
  },

  reviewApprovalRequest: async (requestId, approve = true, notes = '') => {
    const response = await api.post(`/api/auth/admin/requests/${requestId}/review`, {
      approve,
      notes
    });
    return response.data;
  },

  getUsersByDepartment: async (departmentName, role = '', requestConfig = {}) => {
    const response = await api.get(
      `/api/auth/department/${departmentName}/users`,
      mergeRequestConfig(
        { params: role ? { role } : {} },
        requestConfig
      )
    );
    return response.data;
  },

  getLatestProfileChange: async () => {
    const response = await api.get('/api/auth/profile-change/latest');
    return response.data;
  },

  getAdminPendingRequests: async () => {
    const response = await api.get('/api/admin/requests/pending');
    return response.data;
  },

  reviewAdminRequest: async (requestId, approve = true, notes = '') => {
    const response = await api.post(`/api/admin/requests/${requestId}/review`, { approve, notes });
    return response.data;
  },

  getAdminAllUsers: async (requestConfig = {}) => {
    const response = await api.get('/api/admin/all-users', requestConfig);
    return response.data;
  },

  deactivateUserAccess: async (userId, reason = '') => {
    const response = await api.post(`/api/admin/deactivate-user/${userId}`, { reason });
    return response.data;
  },

  activateUserAccess: async (userId) => {
    const response = await api.post(`/api/admin/activate-user/${userId}`);
    return response.data;
  },

  deleteUserAccount: async (userId, reason = '') => {
    const response = await api.post(`/api/admin/delete-user/${userId}`, { reason });
    return response.data;
  },

  adminChangeUserPassword: async (userId, newPassword) => {
    const response = await api.post(`/api/admin/users/${userId}/password`, {
      new_password: newPassword,
    });
    return response.data;
  },

  // Grant/revoke admin power. The backend refuses to revoke it from the
  // super admin account.
  setUserAdminAccess: async (userId, enabled) => {
    const response = await api.post(`/api/admin/users/${userId}/admin-access`, { enabled });
    return response.data;
  },

  // Admin edits a user's profile directly. Send only the fields that changed:
  // { name, email, employee_id, department, position }.
  adminUpdateUserProfile: async (userId, changes) => {
    const response = await api.patch(`/api/admin/users/${userId}/profile`, changes);
    return response.data;
  },

  getDeletedUsers: async () => {
    const response = await api.get('/api/admin/deleted-users');
    return response.data;
  },

  setUserWorkplacePolicy: async (userId, enforceActiveTaskPolicy) => {
    const response = await api.patch(`/api/admin/users/${userId}/workplace-policy`, {
      enforce_active_task_policy: enforceActiveTaskPolicy,
    });
    return response.data;
  },

  bulkSetWorkplacePolicy: async (userIds, enforceActiveTaskPolicy) => {
    const response = await api.patch('/api/admin/users/workplace-policy/bulk', {
      user_ids: userIds,
      enforce_active_task_policy: enforceActiveTaskPolicy,
    });
    return response.data;
  },

  // Per-user access to the deny-by-default sidebar sections (RMW Data,
  // Buffer) - the "Section Access" tab in the Admin Queue panel.
  getFeatureAccessCatalog: async () => {
    const response = await api.get('/api/admin/feature-access/catalog');
    return response.data;
  },

  setUserSectionVisibility: async (userId, section, visible) => {
    const response = await api.patch(`/api/admin/users/${userId}/section-visibility`, {
      section,
      visible,
    });
    return response.data;
  },
  setUserFeatureAccess: async (userId, feature, enabled) => {
    const response = await api.patch(`/api/admin/users/${userId}/feature-access`, {
      feature,
      enabled,
    });
    return response.data;
  },

  bulkSetFeatureAccess: async (userIds, feature, enabled) => {
    const response = await api.post('/api/admin/users/feature-access/bulk', {
      user_ids: userIds,
      feature,
      enabled,
    });
    return response.data;
  },
};

// Admin-managed Client list (separate from Tasks) used by the Freepik
// pre-generation gate's Client picker - managed from the "Manage Clients"
// tab in the Admin Queue panel, see AdminClientsTab.jsx.
export const clientsAPI = {
  getClients: async () => {
    const response = await api.get('/api/clients');
    return response.data;
  },

  getClientsForTasks: async () => {
    const response = await api.get('/api/clients/for-tasks');
    return response.data;
  },

  createClient: async (name) => {
    const response = await api.post('/api/clients', { name });
    return response.data;
  },

  updateClient: async (clientId, updates) => {
    const response = await api.patch(`/api/clients/${clientId}`, updates);
    return response.data;
  },

  // Kling tab's "Clients" browse view (replaces the old "Projects" sub-tab) -
  // session-gated directory of clients that have Kling generations, with
  // counts. See routers/clients_router.list_kling_client_directory.
  getKlingDirectory: async (params = {}) => {
    const response = await api.get('/api/clients/kling-directory', { params });
    return response.data;
  },
};

export const activityAPI = {
  startSession: async () => {
    const response = await api.post('/api/activity/start-session', undefined, {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  heartbeat: async (payload) => {
    const response = await api.post('/api/activity/heartbeat', payload, {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  updateStatus: async (payload) => {
    const response = await api.post('/api/activity/update-status', payload, {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  endSession: async (payload = {}) => {
    const response = await api.post('/api/activity/end-session', payload);
    return response.data;
  },

  myActivity: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get('/api/activity/my-activity', buildParamRequestConfig(paramsOrConfig, requestConfig));
    return response.data;
  },

  userActivity: async (userId, params = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/activity/users/${userId}`,
      mergeRequestConfig({ params }, requestConfig)
    );
    return response.data;
  },

  department: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get('/api/activity/department', buildParamRequestConfig(paramsOrConfig, requestConfig));
    return response.data;
  },

  allUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get('/api/activity/all-users', buildParamRequestConfig(paramsOrConfig, requestConfig));
    return response.data;
  },

  liveStats: async () => {
    const response = await api.get('/api/activity/live-stats');
    return response.data;
  },
};

// ==================== TASK API ====================
export const taskAPI = {
  createTask: async (taskData) => {
    console.log('📤 Sending task data:', taskData);
    const normalizedLinks = Array.isArray(taskData.links)
      ? taskData.links.map((x) => `${x || ''}`.trim()).filter(Boolean)
      : [];
    const normalizedAttachments = Array.isArray(taskData.attachments)
      ? taskData.attachments
          .filter((item) => item && typeof item === 'object')
          .map((item) => ({
            filename: item.filename || item.name || null,
            originalName: item.originalName || item.name || null,
            relativePath: item.relativePath || item.webkitRelativePath || null,
            path: item.path || null,
            url: item.url || null,
            mimetype: item.mimetype || item.type || null,
            size: item.size || null,
            storage: item.storage || null,
            // Round 9 (SEC-B1-04): proves this user uploaded a just-uploaded file.
            uploaderSig: item.uploaderSig || undefined,
          }))
          .filter((item) => item.url || item.filename || item.originalName)
      : [];
    const normalizedWorkflow = taskData.workflow?.enabled
      ? {
          enabled: true,
          finalApprovalRequired: Boolean(taskData.workflow?.finalApprovalRequired),
          stages: Array.isArray(taskData.workflow?.stages)
            ? taskData.workflow.stages
                .filter((stage) => stage && typeof stage === 'object')
                .map((stage, index) => ({
                  order: Number(stage.order || index + 1),
                  title: `${stage.title || ''}`.trim(),
                  description: `${stage.description || ''}`.trim() || null,
                  approvalRequired: Boolean(stage.approvalRequired),
                  assigneeIds: Array.isArray(stage.assigneeIds)
                    ? Array.from(new Set(stage.assigneeIds.map((id) => Number(id)).filter(Boolean)))
                    : [],
                  // Each stage's designated approvers. Rebuilding the stage
                  // without these dropped them on the way to the server, so
                  // a workflow's chosen approvers never reached the task.
                  approverIds: Array.isArray(stage.approverIds)
                    ? Array.from(new Set(stage.approverIds.map((id) => Number(id)).filter(Boolean)))
                    : [],
                  approvalMode: stage.approvalMode === 'all' ? 'all' : 'any',
                }))
                .filter((stage) => stage.title && stage.assigneeIds.length > 0)
            : [],
        }
      : null;
    
    // ✅ Ensure all required fields are present
    const payload = {
      title: taskData.title || taskData.taskName || '',
      description: taskData.description || taskData.taskDetails || '',
      projectName: taskData.projectName || '',
      taskId: taskData.taskId || null,
      projectId: taskData.projectId || null,
      projectIdRaw: taskData.projectIdRaw || null,
      projectIdHex: taskData.projectIdHex || null,
      customerName: taskData.customerName || '',
      taskType: taskData.taskType || 'task',
      taskTag: taskData.taskTag || 'Audio',
      priority: taskData.priority || 'medium',
      toDepartment: taskData.toDepartment || '',
      deadline: taskData.deadline || null,
      assigneeIds: taskData.assigneeIds || [],
      reference: taskData.reference || '',
      links: normalizedLinks,
      attachments: normalizedAttachments,
      submissionMode: taskData.submissionMode === 'any' ? 'any' : 'all',
      // Task-level designated approvers ("Task Approvers" on a single-step
      // task). This payload is an explicit whitelist, so a field missing
      // here is silently dropped no matter what the form collected — which
      // is how a chosen approver reached the server as an empty list and
      // the task ended up with approver_ids_json = [].
      approverIds: Array.isArray(taskData.approverIds)
        ? Array.from(new Set(taskData.approverIds.map((id) => Number(id)).filter(Boolean)))
        : [],
      approvalMode: taskData.approvalMode === 'all' ? 'all' : 'any',
      workflow: normalizedWorkflow,
    };
    
    console.log('📦 Formatted payload:', payload);
    
    try {
      const response = await api.post('/api/tasks/create', payload);
      console.log('✅ Task created:', response.data);
      return response.data;
    } catch (error) {
      console.error('❌ Task creation failed:', error.response?.data);
      throw error;
    }
  },


  getTasks: async (filters = {}) => {
    const response = await api.get('/api/tasks', { params: filters });
    return response.data;
  },

  getTaskById: async (taskId) => {
    const response = await api.get(`/api/tasks/${taskId}`);
    return response.data;
  },

  getWorkflow: async (taskId) => {
    const response = await api.get(`/api/tasks/${taskId}/workflow`);
    return response.data;
  },

  updateTask: async (taskId, formData) => {
    const response = await api.put(`/api/tasks/${taskId}`, formData);
    return response.data;
  },

  deleteTask: async (taskId) => {
    const response = await api.delete(`/api/tasks/${taskId}`);
    return response.data;
  },
  
  getInbox: async (params = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/inbox', mergeRequestConfig({ params }, requestConfig));
    return response.data;
  },

  getInboxUnreadCount: async (requestConfig = {}) => {
    const response = await api.get(
      '/api/tasks/inbox/unread-count',
      mergeRequestConfig({ timeout: BACKGROUND_REQUEST_TIMEOUT_MS }, requestConfig)
    );
    return response.data;
  },
  
  getOutbox: async (params = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/outbox', mergeRequestConfig({ params }, requestConfig));
    return response.data;
  },

  getAllTasks: async (filters = {}) => {
    const response = await api.get('/api/tasks/all', { params: filters });
    return response.data;
  },

  getTaskReferenceSuggestions: async (filters = {}) => {
    const response = await api.get('/api/tasks/reference-suggestions', { params: filters });
    return response.data;
  },

  getTracking: async (filters = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/all', {
      ...requestConfig,
      params: filters,
    });
    return response.data;
  },

  getTaskAssets: async (filters = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/assets', mergeRequestConfig({ params: filters }, requestConfig));
    return response.data;
  },

  getTaskAssetDirectoryGroups: async (filters = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/assets/directory/groups', mergeRequestConfig({ params: filters }, requestConfig));
    return response.data;
  },

  getTaskAssetDirectoryFiles: async (filters = {}, requestConfig = {}) => {
    const response = await api.get('/api/tasks/assets/directory/files', mergeRequestConfig({ params: filters }, requestConfig));
    return response.data;
  },

  validateProjectId: async (projectId) => {
    const response = await api.get('/api/tasks/project-id/validate', {
      params: { project_id: projectId }
    });
    return response.data;
  },

  generateProjectId: async (projectName, customerName, date = null) => {
    const response = await api.post('/api/tasks/project-id/generate', {
      project_name: projectName,
      customer_name: customerName,
      date
    });
    return response.data;
  },

  validateTaskId: async (taskId) => {
    const response = await api.get('/api/tasks/task-id/validate', {
      params: { task_id: taskId }
    });
    return response.data;
  },

  generateTaskId: async (projectName, customerName, date = null) => {
    const response = await api.post('/api/tasks/task-id/generate', {
      project_name: projectName,
      customer_name: customerName,
      date
    });
    return response.data;
  },

  getForwardTargets: async (taskId = null) => {
    const response = await api.get('/api/tasks/users/forward-targets', {
      params: taskId ? { task_id: taskId } : {}
    });
    return response.data;
  },

  assignTaskMembers: async (taskId, assigneeIds = [], comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/assign`, {
      assignee_ids: assigneeIds,
      comments
    });
    return response.data;
  },

  submitTask: async (taskId, resultTextOrPayload = '', comments = '') => {
    const payload = typeof resultTextOrPayload === 'object' && resultTextOrPayload !== null
      ? resultTextOrPayload
      : {
          result_text: resultTextOrPayload,
          comments
        };
    const response = await api.post(`/api/tasks/${taskId}/actions/submit`, payload);
    return response.data;
  },

  submitStage: async (taskId, stageId, payload = {}) => {
    const response = await api.post(`/api/tasks/${taskId}/stages/${stageId}/submit`, payload);
    return response.data;
  },

  startTask: async (taskId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/start`, { comments });
    return response.data;
  },

  markSeen: async (taskId) => {
    const response = await api.post(`/api/tasks/${taskId}/actions/mark-seen`);
    return response.data;
  },

  approveTask: async (taskId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/approve`, { comments });
    return response.data;
  },

  approveStage: async (taskId, stageId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/stages/${stageId}/approve`, { comments });
    return response.data;
  },

  needImprovement: async (taskId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/need-improvement`, { comments });
    return response.data;
  },

  // Undo your own Need Improvement / Request Revision while the employee
  // hasn't started on it. Works for plain and workflow tasks alike.
  withdrawImprovement: async (taskId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/withdraw-improvement`, { comments });
    return response.data;
  },

  requestStageImprovement: async (taskId, stageId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/stages/${stageId}/request-improvement`, { comments });
    return response.data;
  },

  revokeTask: async (taskId, comments = '') => {
    const response = await api.post(`/api/tasks/${taskId}/actions/revoke`, { comments });
    return response.data;
  },

  holdTask: async (taskId, payload = {}) => {
    try {
      const response = await api.post(`/api/tasks/${taskId}/actions/hold`, payload);
      return response.data;
    } catch (error) {
      if (error?.response?.status !== 404) throw error;
      const fallbackResponse = await api.post(`/api/tasks/${taskId}/hold`, payload);
      return fallbackResponse.data;
    }
  },

  unholdTask: async (taskId, comments = '') => {
    try {
      const response = await api.post(`/api/tasks/${taskId}/actions/unhold`, { comments });
      return response.data;
    } catch (error) {
      if (error?.response?.status !== 404) throw error;
      const fallbackResponse = await api.post(`/api/tasks/${taskId}/unhold`, { comments });
      return fallbackResponse.data;
    }
  },

  editTask: async (taskId, payload = {}) => {
    const response = await api.put(`/api/tasks/${taskId}/edit-task`, payload);
    return response.data;
  },

  updateStage: async (taskId, stageId, payload = {}) => {
    const response = await api.patch(`/api/tasks/${taskId}/stages/${stageId}`, payload);
    return response.data;
  },

  editResult: async (taskId, resultTextOrPayload = '') => {
    const payload = typeof resultTextOrPayload === 'object' && resultTextOrPayload !== null
      ? resultTextOrPayload
      : { result_text: resultTextOrPayload };
    const response = await api.put(`/api/tasks/${taskId}/edit-result`, payload);
    return response.data;
  },

  forwardTask: async (taskId, payload = {}) => {
    const response = await api.post(`/api/tasks/${taskId}/actions/forward`, payload);
    return response.data;
  },

  addComment: async (taskId, comment, isInternal = false, commentType = 'general', options = {}) => {
    const response = await api.post(`/api/tasks/${taskId}/comments`, {
      comment: typeof comment === 'string' ? comment : '',
      comment_type: commentType,
      is_internal: isInternal,
      stage_id: options.stageId || null,
      attachments: Array.isArray(options.attachments) ? options.attachments : [],
    });
    return response.data;
  },

  getComments: async (taskId, params = {}) => {
    const response = await api.get(`/api/tasks/${taskId}/comments`, { params });
    return response.data;
  },

  getNotifications: async (unreadOnly = false, requestConfig = {}) => {
    const response = await api.get(
      '/api/tasks/notifications/me',
      mergeRequestConfig({ params: { unread_only: unreadOnly } }, requestConfig)
    );
    return response.data;
  },

  getOutboxUnreadCount: async (requestConfig = {}) => {
    const response = await api.get(
      '/api/tasks/notifications/outbox-unread',
      mergeRequestConfig({ timeout: BACKGROUND_REQUEST_TIMEOUT_MS }, requestConfig)
    );
    return response.data;
  },

  getWebPushConfig: async (requestConfig = {}) => {
    const response = await api.get(
      '/api/tasks/notifications/push/config',
      mergeRequestConfig({ timeout: BACKGROUND_REQUEST_TIMEOUT_MS }, requestConfig)
    );
    return response.data;
  },

  subscribeWebPush: async (subscription, requestConfig = {}) => {
    const response = await api.post(
      '/api/tasks/notifications/push/subscribe',
      { subscription },
      mergeRequestConfig({ timeout: BACKGROUND_REQUEST_TIMEOUT_MS }, requestConfig)
    );
    return response.data;
  },

  unsubscribeWebPush: async (endpoint, requestConfig = {}) => {
    const response = await api.post(
      '/api/tasks/notifications/push/unsubscribe',
      { endpoint },
      mergeRequestConfig({ timeout: BACKGROUND_REQUEST_TIMEOUT_MS }, requestConfig)
    );
    return response.data;
  },

  sendTestNotification: async () => {
    const response = await api.post('/api/tasks/notifications/push/test');
    return response.data;
  },

  // Round 9 (PERF-F4-01): one request for "Mark all read".
  markNotificationsRead: async (ids) => {
    const response = await api.post('/api/tasks/notifications/read-all', { ids });
    return response.data;
  },
  markNotificationRead: async (notificationId) => {
    const response = await api.post(`/api/tasks/notifications/${notificationId}/read`);
    return response.data;
  },

  deleteNotification: async (notificationId) => {
    const response = await api.delete(`/api/tasks/notifications/${notificationId}`);
    return response.data;
  },
};

export const groupAPI = {
  listUsers: async () => {
    const response = await api.get('/api/groups/users');
    return response.data;
  },

  listGroups: async () => {
    const response = await api.get('/api/groups', {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  listUnreadCounts: async () => {
    const response = await api.get('/api/groups/unread-counts', {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  createGroup: async (name, memberIds = []) => {
    const response = await api.post('/api/groups', {
      name,
      member_ids: memberIds,
    });
    return response.data;
  },

  addMembers: async (groupId, memberIds = []) => {
    const response = await api.post(`/api/groups/${groupId}/members`, {
      member_ids: memberIds,
    });
    return response.data;
  },

  removeMember: async (groupId, userId) => {
    const response = await api.delete(`/api/groups/${groupId}/members/${userId}`);
    return response.data;
  },

  updateMemberRole: async (groupId, userId, role) => {
    const response = await api.patch(`/api/groups/${groupId}/members/${userId}/role`, { role });
    return response.data;
  },

  // Round 9 (BUG-F3-04): params.before_message_id pages back through older history.
  listMessages: async (groupId, params = {}) => {
    const response = await api.get(`/api/groups/${groupId}/messages`, { params });
    return response.data;
  },

  sendMessage: async (groupId, messageOrPayload) => {
    const payload = typeof messageOrPayload === 'object' && messageOrPayload !== null
      ? messageOrPayload
      : { message: messageOrPayload };
    const response = await api.post(`/api/groups/${groupId}/messages`, payload);
    return response.data;
  },

  editMessage: async (groupId, messageId, message) => {
    const response = await api.patch(`/api/groups/${groupId}/messages/${messageId}`, { message });
    return response.data;
  },

  deleteMessage: async (groupId, messageId) => {
    const response = await api.delete(`/api/groups/${groupId}/messages/${messageId}`);
    return response.data;
  },

  markMessagesDelivered: async (groupId) => {
    const response = await api.post(`/api/groups/${groupId}/messages/mark-delivered`);
    return response.data;
  },

  markMessagesRead: async (groupId) => {
    const response = await api.post(`/api/groups/${groupId}/messages/mark-read`);
    return response.data;
  },

  sendTyping: async (groupId, active = true) => {
    const response = await api.post(`/api/groups/${groupId}/typing`, { active }, {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  setReaction: async (groupId, messageId, emoji) => {
    const response = await api.post(`/api/groups/${groupId}/messages/${messageId}/reaction`, { emoji });
    return response.data;
  },

  removeReaction: async (groupId, messageId) => {
    const response = await api.delete(`/api/groups/${groupId}/messages/${messageId}/reaction`);
    return response.data;
  },

  pinMessage: async (groupId, messageId) => {
    const response = await api.post(`/api/groups/${groupId}/messages/${messageId}/pin`);
    return response.data;
  },

  unpinMessage: async (groupId, messageId) => {
    const response = await api.delete(`/api/groups/${groupId}/messages/${messageId}/pin`);
    return response.data;
  },

  setMuted: async (groupId, muted) => {
    const response = await api.put(`/api/groups/${groupId}/mute`, { muted });
    return response.data;
  },
};

export const directMessageAPI = {
  listUsers: async () => {
    const response = await api.get('/api/direct-messages/users');
    return response.data;
  },

  listConversations: async () => {
    const response = await api.get('/api/direct-messages/conversations');
    return response.data;
  },

  listUnreadCounts: async () => {
    const response = await api.get('/api/direct-messages/unread-counts', {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  listMessages: async (userId, params = {}) => {
    const response = await api.get(`/api/direct-messages/conversations/${userId}/messages`, { params });
    return response.data;
  },

  sendMessage: async (userId, messageOrPayload) => {
    const payload = typeof messageOrPayload === 'object' && messageOrPayload !== null
      ? messageOrPayload
      : { message: messageOrPayload };
    const response = await api.post(`/api/direct-messages/conversations/${userId}/messages`, payload);
    return response.data;
  },

  editMessage: async (userId, messageId, message) => {
    const response = await api.patch(`/api/direct-messages/conversations/${userId}/messages/${messageId}`, { message });
    return response.data;
  },

  deleteMessage: async (userId, messageId) => {
    const response = await api.delete(`/api/direct-messages/conversations/${userId}/messages/${messageId}`);
    return response.data;
  },

  markMessagesDelivered: async (userId) => {
    const response = await api.post(`/api/direct-messages/conversations/${userId}/messages/mark-delivered`);
    return response.data;
  },

  markMessagesRead: async (userId) => {
    const response = await api.post(`/api/direct-messages/conversations/${userId}/messages/mark-read`);
    return response.data;
  },

  sendTyping: async (userId, active = true) => {
    const response = await api.post(`/api/direct-messages/conversations/${userId}/typing`, { active }, {
      timeout: BACKGROUND_REQUEST_TIMEOUT_MS,
    });
    return response.data;
  },

  setReaction: async (userId, messageId, emoji) => {
    const response = await api.post(`/api/direct-messages/conversations/${userId}/messages/${messageId}/reaction`, { emoji });
    return response.data;
  },

  removeReaction: async (userId, messageId) => {
    const response = await api.delete(`/api/direct-messages/conversations/${userId}/messages/${messageId}/reaction`);
    return response.data;
  },

  pinMessage: async (userId, messageId) => {
    const response = await api.post(`/api/direct-messages/conversations/${userId}/messages/${messageId}/pin`);
    return response.data;
  },

  unpinMessage: async (userId, messageId) => {
    const response = await api.delete(`/api/direct-messages/conversations/${userId}/messages/${messageId}/pin`);
    return response.data;
  },

  setMuted: async (userId, muted) => {
    const response = await api.put(`/api/direct-messages/conversations/${userId}/mute`, { muted });
    return response.data;
  },
};

const realtimeSubscribers = new Map();
let realtimeSubscriberSeq = 0;
let realtimeSocket = null;
// BUG-024: closes in a row that never reached onopen (see socket.onclose).
let realtimeVisibleWaiter = null;          // round 11 (BUG-R11-F1-02)
let realtimeLastReplacedReconnectAt = 0;
let realtimeFailedOpens = 0;
const REALTIME_MAX_FAILED_OPENS = 3;
let realtimeReconnectTimer = null;
let realtimeIdleCloseTimer = null;
let realtimeHeartbeatTimer = null;
let realtimeBackoffMs = 1000;
let realtimeLastActivityAt = 0;
let realtimeLastPingAt = 0;
let realtimeHasConnectedBefore = false;
let realtimeLifecycleListenersAttached = false;
const REALTIME_MIN_BACKOFF_MS = 1000;
const REALTIME_MAX_BACKOFF_MS = 10000;
// A socket counts as "connected" (resets the backoff) only after staying up this long.
const REALTIME_STABLE_MS = 10000;
const REALTIME_HEARTBEAT_MS = 20000;
// A ping left unanswered this long means the connection died silently (laptop
// sleep, Wi-Fi switch, proxy idle timeout) - the browser may not fire onclose
// for minutes, and every notification in between would be lost.
// Measured from the PING, not from the last message: Chrome runs a background
// tab's timers only about once a minute, so "nothing heard for 50 s" used to be
// true on every tick of a hidden dashboard tab and reconnected it every minute
// (seen in the live logs: ~9 reconnects a minute from one office). The server
// also sends a keepalive every 25 s (tasks_router.notifications_ws).
const REALTIME_PONG_TIMEOUT_MS = 15000;
const REALTIME_RESUME_CHECK_MS = 5000;

const buildRealtimeWsUrl = () => {
  return `${API_URL.replace(/^http/i, 'ws')}/api/tasks/ws/notifications`;
};

const buildRealtimeWsProtocols = () => {
  const sessionToken = getStoredSessionToken();
  return sessionToken ? ['rmw-session', `rmw-token.${sessionToken}`] : undefined;
};

const broadcastRealtime = (kind, payload) => {
  realtimeSubscribers.forEach((handlers) => {
    try {
      if (kind === 'message' && typeof handlers.onMessage === 'function') handlers.onMessage(payload);
      if (kind === 'open' && typeof handlers.onOpen === 'function') handlers.onOpen(payload);
      if (kind === 'close' && typeof handlers.onClose === 'function') handlers.onClose(payload);
      if (kind === 'error' && typeof handlers.onError === 'function') handlers.onError(payload);
    } catch (err) {
      console.warn('Realtime subscriber callback failed:', err);
    }
  });
};

const clearRealtimeTimers = () => {
  if (realtimeReconnectTimer) {
    window.clearTimeout(realtimeReconnectTimer);
    realtimeReconnectTimer = null;
  }
  if (realtimeIdleCloseTimer) {
    window.clearTimeout(realtimeIdleCloseTimer);
    realtimeIdleCloseTimer = null;
  }
  if (realtimeHeartbeatTimer) {
    window.clearInterval(realtimeHeartbeatTimer);
    realtimeHeartbeatTimer = null;
  }
};

const scheduleRealtimeReconnect = () => {
  if (realtimeReconnectTimer || realtimeSubscribers.size === 0) return;
  // Jitter spreads reconnects out after a deploy restarts the backend.
  const delay = Math.round(realtimeBackoffMs * (0.7 + Math.random() * 0.6));
  realtimeReconnectTimer = window.setTimeout(() => {
    realtimeReconnectTimer = null;
    ensureRealtimeSocket();
  }, delay);
  realtimeBackoffMs = Math.min(realtimeBackoffMs * 2, REALTIME_MAX_BACKOFF_MS);
};

const isRealtimeSocketLive = () =>
  !!realtimeSocket
  && (realtimeSocket.readyState === WebSocket.OPEN || realtimeSocket.readyState === WebSocket.CONNECTING);

// Drops the current socket without waiting for a close handshake that a dead
// connection may never complete, and connects again right away.
const restartRealtimeSocket = () => {
  const staleSocket = realtimeSocket;
  realtimeSocket = null;
  if (staleSocket) {
    staleSocket.onopen = null;
    staleSocket.onmessage = null;
    staleSocket.onerror = null;
    staleSocket.onclose = null;
    try {
      staleSocket.close();
    } catch {
      // no-op
    }
    broadcastRealtime('close', { code: 4000, reason: 'stale' });
  }
  if (realtimeReconnectTimer) {
    window.clearTimeout(realtimeReconnectTimer);
    realtimeReconnectTimer = null;
  }
  realtimeBackoffMs = REALTIME_MIN_BACKOFF_MS;
  ensureRealtimeSocket();
};

// Logout must not leave the previous user's authenticated socket behind: the
// last-unsubscriber path above only closes it after a 3 s idle timer, so a new
// login inside that window would inherit the old user's socket (and their
// events). Called from authAPI.logout and before a new login stores its token;
// the next subscriber then opens a fresh socket with the new credentials.
export const closeRealtimeSocket = () => {
  clearRealtimeTimers();
  realtimeSocketEpoch += 1;
  realtimeTicketPending = false;
  const socket = realtimeSocket;
  realtimeSocket = null;
  if (socket) {
    // Detach first (as restartRealtimeSocket does) so a late onclose cannot
    // touch the next socket's state.
    socket.onopen = null;
    socket.onmessage = null;
    socket.onerror = null;
    socket.onclose = null;
    try {
      socket.close();
    } catch {
      // no-op
    }
    broadcastRealtime('close', { code: 4000, reason: 'logout' });
  }
  realtimeHasConnectedBefore = false;
  realtimeFailedOpens = 0;
  realtimeBackoffMs = REALTIME_MIN_BACKOFF_MS;
};

const sendRealtimePing = () => {
  if (!realtimeSocket || realtimeSocket.readyState !== WebSocket.OPEN) return;
  try {
    realtimeSocket.send('ping');
    realtimeLastPingAt = Date.now();
  } catch {
    // no-op
  }
};

const ensureRealtimeHeartbeat = () => {
  if (realtimeHeartbeatTimer) return;
  realtimeHeartbeatTimer = window.setInterval(() => {
    if (!realtimeSocket || realtimeSocket.readyState !== WebSocket.OPEN) return;
    const waitingForPong = realtimeLastPingAt > realtimeLastActivityAt;
    if (waitingForPong) {
      // Only a ping that really went unanswered means the socket is dead.
      if (Date.now() - realtimeLastPingAt > REALTIME_PONG_TIMEOUT_MS) restartRealtimeSocket();
      return;
    }
    sendRealtimePing();
  }, REALTIME_HEARTBEAT_MS);
};

// After sleep, a network change or a long time in a background tab, check
// the connection immediately instead of waiting for the next heartbeat.
const handleRealtimeResume = () => {
  if (realtimeSubscribers.size === 0) return;
  if (typeof navigator !== 'undefined' && navigator.onLine === false) return;
  if (!isRealtimeSocketLive()) {
    realtimeBackoffMs = REALTIME_MIN_BACKOFF_MS;
    if (realtimeReconnectTimer) {
      window.clearTimeout(realtimeReconnectTimer);
      realtimeReconnectTimer = null;
    }
    ensureRealtimeSocket();
    return;
  }
  if (realtimeSocket.readyState !== WebSocket.OPEN) return;
  const pingSentAt = Date.now();
  sendRealtimePing();
  window.setTimeout(() => {
    if (realtimeSocket?.readyState === WebSocket.OPEN && realtimeLastActivityAt < pingSentAt) {
      restartRealtimeSocket();
    }
  }, REALTIME_RESUME_CHECK_MS);
};

const attachRealtimeLifecycleListeners = () => {
  if (realtimeLifecycleListenersAttached || typeof window === 'undefined') return;
  realtimeLifecycleListenersAttached = true;
  window.addEventListener('online', handleRealtimeResume);
  window.addEventListener('focus', handleRealtimeResume);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') handleRealtimeResume();
  });
};

// Round 10: a tab signed in WITHOUT "remember me" has its token only in the tab that
// logged in (sessionStorage); every other tab is signed in by the HttpOnly cookie, which
// the socket ignores on purpose (SEC-013). Those tabs were refused (4401) on every
// reconnect - "Syncing…" loops and no live messages. They now fetch a 60 s socket ticket
// with the cookie and connect with it.
let realtimeTicketPending = false;
// Bumped by closeRealtimeSocket (logout): a ticket fetch still in flight from
// the previous session must neither keep `pending` stuck nor open a socket
// with the old user's ticket for the next sign-in.
let realtimeSocketEpoch = 0;

const ensureRealtimeSocket = () => {
  if (typeof window === 'undefined') return;
  if (realtimeSubscribers.size === 0) return;
  if (isRealtimeSocketLive() || realtimeTicketPending) return;

  attachRealtimeLifecycleListeners();
  clearRealtimeTimers();
  const protocols = buildRealtimeWsProtocols();
  if (protocols) {
    openRealtimeSocket(protocols);
    return;
  }
  realtimeTicketPending = true;
  const epoch = realtimeSocketEpoch;
  api.get('/api/tasks/ws/ticket', { timeout: BACKGROUND_REQUEST_TIMEOUT_MS })
    .then((response) => {
      if (epoch !== realtimeSocketEpoch) return; // logged out meanwhile - stale ticket
      realtimeTicketPending = false;
      const ticket = `${response?.data?.ticket || ''}`.trim();
      if (!ticket || realtimeSubscribers.size === 0 || isRealtimeSocketLive()) {
        if (!ticket) scheduleRealtimeReconnect();
        return;
      }
      openRealtimeSocket(['rmw-session', `rmw-ticket.${ticket}`]);
    })
    .catch(() => {
      if (epoch !== realtimeSocketEpoch) return;
      realtimeTicketPending = false;
      scheduleRealtimeReconnect();
    });
};

const openRealtimeSocket = (protocols) => {
  const socket = new WebSocket(buildRealtimeWsUrl(), protocols);
  realtimeSocket = socket;

  socket.onopen = () => {
    socket.rmwOpened = true;
    socket.rmwOpenedAt = Date.now();
    // Backoff and the failed-open count are reset in onclose, only once a socket has
    // really stayed up (REALTIME_STABLE_MS). Resetting them here let a socket the
    // server accepts and closes at once (1013 "try again later", a refused session)
    // reconnect every second - and every open made the panels refetch ("Syncing…").
    realtimeLastActivityAt = Date.now();
    realtimeLastPingAt = 0;
    ensureRealtimeHeartbeat();
    // Subscribers use `reconnected` to catch up on events sent while offline.
    broadcastRealtime('open', { reconnected: realtimeHasConnectedBefore });
    realtimeHasConnectedBefore = true;
  };

  socket.onmessage = (event) => {
    realtimeLastActivityAt = Date.now();
    if (event.data === 'pong') return;
    try {
      const payload = JSON.parse(event.data);
      broadcastRealtime('message', payload);
    } catch (error) {
      console.warn('Invalid websocket payload:', error);
    }
  };

  socket.onerror = (event) => {
    broadcastRealtime('error', event);
  };

  socket.onclose = (event) => {
    if (realtimeSocket !== socket) return; // round 9 (LEAK-F1-08): an old socket's late close must not touch the current one
    realtimeSocket = null;
    if (realtimeHeartbeatTimer) {
      window.clearInterval(realtimeHeartbeatTimer);
      realtimeHeartbeatTimer = null;
    }
    broadcastRealtime('close', event);
    const livedMs = socket.rmwOpened ? Date.now() - (socket.rmwOpenedAt || 0) : 0;
    if (livedMs >= REALTIME_STABLE_MS) {
      realtimeFailedOpens = 0;
      realtimeBackoffMs = REALTIME_MIN_BACKOFF_MS;
    }
    // BUG-024: 4401 (1008 from older servers) = the server refused this
    // session. Reconnecting forever just hammered the server; confirm the
    // session and log out if it's gone. Safety net: several attempts in a row
    // that never opened - or opened and were closed straight away - (a proxy may
    // hide the close code) trigger the same check.
    if (livedMs < REALTIME_STABLE_MS) realtimeFailedOpens += 1;
    const refused = event?.code === 4401 || event?.code === 1008;
    if (refused || realtimeFailedOpens >= REALTIME_MAX_FAILED_OPENS) {
      realtimeFailedOpens = 0;
      confirmSessionLost().then((lost) => {
        if (lost) endLostSession('Realtime socket rejected the session');
        else scheduleRealtimeReconnect();
      });
      return;
    }
    // Round 9 (SEC-B2-08): 4409 = this socket was replaced because the user has
    // too many tabs open. Reconnecting at once would knock out another tab, and
    // so on forever - reconnect only when the user comes back to THIS tab.
    if (event?.code === 4409) {
      // Round 11 (BUG-R11-F1-02): the replaced socket is very often the tab the user is LOOKING
      // at (the oldest one). That tab only waited for a visibilitychange it never got - it
      // silently stopped receiving live events. A visible tab now reconnects after a short
      // pause (at most once a minute, so two visible windows can't knock each other out in a
      // loop); a background tab still waits until it is shown. One listener only - each 4409
      // used to add another.
      if (realtimeVisibleWaiter) {
        document.removeEventListener('visibilitychange', realtimeVisibleWaiter);
        realtimeVisibleWaiter = null;
      }
      const now = Date.now();
      if (document.visibilityState === 'visible' && now - realtimeLastReplacedReconnectAt > 60000) {
        realtimeLastReplacedReconnectAt = now;
        window.setTimeout(() => {
          if (realtimeSubscribers.size > 0) scheduleRealtimeReconnect();
        }, 2000);
        return;
      }
      realtimeVisibleWaiter = () => {
        if (document.visibilityState !== 'visible') return;
        document.removeEventListener('visibilitychange', realtimeVisibleWaiter);
        realtimeVisibleWaiter = null;
        realtimeLastReplacedReconnectAt = Date.now();
        scheduleRealtimeReconnect();
      };
      document.addEventListener('visibilitychange', realtimeVisibleWaiter);
      return;
    }
    scheduleRealtimeReconnect();
  };
};

export const subscribeRealtimeNotifications = ({ onMessage, onOpen, onClose, onError } = {}) => {
  const subscriberId = ++realtimeSubscriberSeq;
  realtimeSubscribers.set(subscriberId, { onMessage, onOpen, onClose, onError });
  if (realtimeIdleCloseTimer) {
    window.clearTimeout(realtimeIdleCloseTimer);
    realtimeIdleCloseTimer = null;
  }
  ensureRealtimeSocket();

  return () => {
    realtimeSubscribers.delete(subscriberId);
    if (realtimeSubscribers.size > 0) return;

    clearRealtimeTimers();
    realtimeIdleCloseTimer = window.setTimeout(() => {
      if (realtimeSubscribers.size > 0) return;
      const idleSocket = realtimeSocket;
      if (idleSocket) {
        // Round 9 (LEAK-F1-08): detach first (as restartRealtimeSocket does) - its
        // late onclose used to clear the NEXT socket's heartbeat and reconnect state.
        idleSocket.onopen = null;
        idleSocket.onmessage = null;
        idleSocket.onerror = null;
        idleSocket.onclose = null;
        if (idleSocket.readyState <= WebSocket.OPEN) idleSocket.close();
      }
      if (realtimeHeartbeatTimer) {
        window.clearInterval(realtimeHeartbeatTimer);
        realtimeHeartbeatTimer = null;
      }
      realtimeSocket = null;
    }, 3000);
  };
};

export const createNotificationsSocket = ({ onMessage, onOpen, onClose, onError } = {}) => {
  const unsubscribe = subscribeRealtimeNotifications({ onMessage, onOpen, onClose, onError });
  return {
    close: () => unsubscribe(),
    get readyState() {
      return realtimeSocket ? realtimeSocket.readyState : WebSocket.CLOSED;
    },
  };
};

// ==================== DRAFT API ====================
export const draftAPI = {
  saveDraft: async (draftData) => {
    const response = await api.post('/api/drafts/save', draftData);
    return response.data;
  },

  updateDraft: async (draftId, draftData, options = {}) => {
    try {
      const response = await api.put(`/api/drafts/${draftId}`, draftData);
      return response.data;
    } catch (error) {
      if (error.response?.status === 404 && options.createIfMissing) {
        console.log('Draft not found, creating new one');
        return await draftAPI.saveDraft(draftData);
      }
      throw error;
    }
  },

  getDrafts: async () => {
    const response = await api.get('/api/drafts/');
    return response.data;
  },

  getDraftById: async (draftId) => {
    const response = await api.get(`/api/drafts/${draftId}`);
    return response.data;
  },

  deleteDraft: async (draftId) => {
    const response = await api.delete(`/api/drafts/${draftId}`);
    return response.data;
  },

  loadLatestDraft: async () => {
    const localDraft = localStorage.getItem('taskDraft');
    if (localDraft) {
      return { data: JSON.parse(localDraft), source: 'local' };
    }

    try {
      const response = await api.get('/api/drafts/latest');
      return { data: response.data, source: 'api' };
    } catch (error) {
      return { data: null, source: null };
    }
  },
};

// ==================== FILE API ====================
export const fileAPI = {
  uploadFiles: async (files, options = {}) => {
    const filesToUpload = toUploadFiles(files);
    if (filesToUpload.length === 0) {
      return {
        success: true,
        message: 'No valid files to upload',
        data: [],
        storage: 'r2',
      };
    }

    try {
      const prepareResponse = await api.post(
        '/api/uploads/presign',
        buildPresignPayload(filesToUpload),
        {
          signal: options.signal,
          timeout: PRESIGN_TIMEOUT_MS,
        }
      );

      const uploadTargets = Array.isArray(prepareResponse?.data?.data)
        ? prepareResponse.data.data
        : [];

      if (uploadTargets.length !== filesToUpload.length) {
        throw new Error('Upload preparation returned an unexpected number of targets.');
      }

      const tracker = createProgressTracker(filesToUpload, options);
      const tasks = filesToUpload.map((file, index) => async () => {
        const target = uploadTargets[index];
        if (!target?.attachment) {
          throw new Error(`Upload target is missing for "${file.name}".`);
        }
        if (target?.strategy === 'multipart') {
          return uploadFileMultipartToR2(file, target, tracker, index, options);
        }
        if (!target?.uploadUrl) {
          throw new Error(`Upload URL is missing for "${file.name}".`);
        }
        return uploadFileDirectToR2(file, { ...target, signal: options.signal }, tracker, index);
      });

      const data = await runWithConcurrency(
        tasks,
        options.concurrency || DIRECT_UPLOAD_CONCURRENCY
      );

      return {
        success: true,
        message: `${data.length} file(s) uploaded successfully`,
        data,
        storage: 'r2',
      };
    } catch (error) {
      if (shouldUseLegacyUploadFallback(filesToUpload, error, options)) {
        try {
          return await uploadFilesLegacy(filesToUpload, options);
        } catch (legacyError) {
          throw buildUploadError(legacyError);
        }
      }
      throw buildUploadError(error);
    }
  },
};

export const generationProjectsAPI = {
  listProjects: async (requestConfig = {}) => {
    const response = await api.get('/api/generation-projects', requestConfig);
    return response.data;
  },

  createProject: async (payload, requestConfig = {}) => {
    const response = await api.post('/api/generation-projects', payload, requestConfig);
    return response.data;
  },

  getProject: async (projectId, requestConfig = {}) => {
    const response = await api.get(`/api/generation-projects/${projectId}`, requestConfig);
    return response.data;
  },

  getProjectGenerations: async (projectId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/generation-projects/${projectId}/generations`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  assignGeneration: async (projectId, generationId, requestConfig = {}) => {
    const response = await api.post(
      `/api/generation-projects/${projectId}/generations/${generationId}`,
      {},
      requestConfig
    );
    return response.data;
  },

  removeGeneration: async (projectId, generationId, requestConfig = {}) => {
    const response = await api.delete(
      `/api/generation-projects/${projectId}/generations/${generationId}`,
      requestConfig
    );
    return response.data;
  },

  listDirectory: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/generation-projects/directory',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getProjectGenerationsDirectory: async (projectId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/generation-projects/${projectId}/generations/directory`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getTimeline: async (projectId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/generation-projects/${projectId}/timeline`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },
};

export const generationCollectionsAPI = {
  listCollections: async (requestConfig = {}) => {
    const response = await api.get('/api/generation-collections', requestConfig);
    return response.data;
  },

  createCollection: async (payload, requestConfig = {}) => {
    const response = await api.post('/api/generation-collections', payload, requestConfig);
    return response.data;
  },

  getCollection: async (collectionId, requestConfig = {}) => {
    const response = await api.get(`/api/generation-collections/${collectionId}`, requestConfig);
    return response.data;
  },

  getCollectionGenerations: async (collectionId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/generation-collections/${collectionId}/generations`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  addGeneration: async (collectionId, generationId, requestConfig = {}) => {
    const response = await api.post(
      `/api/generation-collections/${collectionId}/generations/${generationId}`,
      {},
      requestConfig
    );
    return response.data;
  },

  removeGeneration: async (collectionId, generationId, requestConfig = {}) => {
    const response = await api.delete(
      `/api/generation-collections/${collectionId}/generations/${generationId}`,
      requestConfig
    );
    return response.data;
  },

  listDirectory: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/generation-collections/directory',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getCollectionGenerationsDirectory: async (collectionId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/generation-collections/${collectionId}/generations/directory`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },
};

export const generationRecordsAPI = {
  getUngrouped: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/generations/ungrouped',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  search: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/generations/search',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getById: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/generations/${generationId}`, requestConfig);
    return response.data;
  },

  getFilters: async (requestConfig = {}) => {
    const response = await api.get('/api/generations/filters', requestConfig);
    return response.data;
  },

  addFavorite: async (generationId, requestConfig = {}) => {
    const response = await api.post(`/api/generations/${generationId}/favorite`, {}, requestConfig);
    return response.data;
  },

  removeFavorite: async (generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}/favorite`, requestConfig);
    return response.data;
  },

  getTags: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/generations/${generationId}/tags`, requestConfig);
    return response.data;
  },

  addTag: async (generationId, tag, requestConfig = {}) => {
    const response = await api.post(`/api/generations/${generationId}/tags`, { tag }, requestConfig);
    return response.data;
  },

  removeTag: async (generationId, tag, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}/tags/${encodeURIComponent(tag)}`, requestConfig);
    return response.data;
  },

  getUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/generations/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUserProfile: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/generations/users/${userId}`, requestConfig);
    return response.data;
  },

  getAnalytics: async (requestConfig = {}) => {
    const response = await api.get('/api/generations/analytics', requestConfig);
    return response.data;
  },

  claim: async (generationId, requestConfig = {}) => {
    const response = await api.post(`/api/generations/${generationId}/claim`, {}, requestConfig);
    return response.data;
  },

  revokeClaim: async (generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}/claim`, requestConfig);
    return response.data;
  },

  // Admin only: upload or replace the card's video. The file goes straight to
  // R2 (presigned, multipart for big files) and the API only attaches it: a
  // request carrying the video itself is cut off by the proxy in front of the
  // API for large files (68 MB failed with no error body, 6 MB was fine).
  uploadVideo: async (generationId, file, { onProgress, ...requestConfig } = {}) => {
    const uploaded = await fileAPI.uploadFiles([file], {
      onProgress: (percent) => onProgress?.(Math.min(99, Math.round(percent))),
      allowLegacyFallback: false,
      signal: requestConfig.signal,
    });
    const attachment = uploaded?.data?.[0];
    if (!attachment?.path) throw new Error('The video upload did not finish. Try again.');
    const response = await api.put(
      `/api/generations/${generationId}/video/uploaded`,
      // uploaderSig: proof this admin uploaded the file (round 11, SEC-R11-B1-07).
      { key: attachment.path, fileName: file.name, uploaderSig: attachment.uploaderSig },
      { ...requestConfig, timeout: 0 },
    );
    onProgress?.(100);
    return response.data;
  },

  removeVideo: async (generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}/video`, requestConfig);
    return response.data;
  },

  deleteGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}`, requestConfig);
    return response.data;
  },

  // Admin only: enter / reset the card's credits.
  setCredits: async (generationId, credits, requestConfig = {}) => {
    const response = await api.put(`/api/generations/${generationId}/credits`, { credits }, requestConfig);
    return response.data;
  },

  resetCredits: async (generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/generations/${generationId}/credits`, requestConfig);
    return response.data;
  },
};

// Admin only: replace / remove a provider capture card's media, or delete the
// card (Freepik, Higgsfield, HeyGen, Suno, ElevenLabs, Envato, Flow) - the
// provider-generic twin of generationRecordsAPI's Kling card edits above.
export const providerCardAdminAPI = {
  // Same direct-to-R2 route as generationRecordsAPI.uploadVideo: the file
  // never passes the API's proxy, which cuts off large request bodies.
  uploadMedia: async (provider, generationId, file, { onProgress, ...requestConfig } = {}) => {
    const uploaded = await fileAPI.uploadFiles([file], {
      onProgress: (percent) => onProgress?.(Math.min(99, Math.round(percent))),
      allowLegacyFallback: false,
      signal: requestConfig.signal,
    });
    const attachment = uploaded?.data?.[0];
    if (!attachment?.path) throw new Error('The upload did not finish. Try again.');
    const response = await api.put(
      `/api/providers/${provider}/generations/${generationId}/media/uploaded`,
      { key: attachment.path, fileName: file.name, uploaderSig: attachment.uploaderSig },
      { ...requestConfig, timeout: 0 },
    );
    onProgress?.(100);
    return response.data;
  },

  removeMedia: async (provider, generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/providers/${provider}/generations/${generationId}/media`, requestConfig);
    return response.data;
  },

  deleteGeneration: async (provider, generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/providers/${provider}/generations/${generationId}`, requestConfig);
    return response.data;
  },

  setCredits: async (provider, generationId, credits, requestConfig = {}) => {
    const response = await api.put(`/api/providers/${provider}/generations/${generationId}/credits`, { credits }, requestConfig);
    return response.data;
  },

  resetCredits: async (provider, generationId, requestConfig = {}) => {
    const response = await api.delete(`/api/providers/${provider}/generations/${generationId}/credits`, requestConfig);
    return response.data;
  },
};

export const generationRecoveryAPI = {
  reconcile: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/admin/generation-recovery/reconcile',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  previewMissing: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/admin/generation-recovery/missing',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listAudits: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/admin/generation-recovery/audits',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  importAudit: async (auditId, requestConfig = {}) => {
    const response = await api.post(
      `/api/admin/generation-recovery/import/${auditId}`,
      {},
      requestConfig
    );
    return response.data;
  },
};

// ==================== CHATGPT CAPTURE CENTER API (read-only) ====================
export const chatgptCaptureAPI = {
  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/chatgpt/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/chatgpt/events/${eventId}`, requestConfig);
    return response.data;
  },

  listConversations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/chatgpt/conversations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getConversation: async (conversationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/chatgpt/conversations/${conversationId}`, requestConfig);
    return response.data;
  },

  getConversationMessages: async (conversationId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/providers/chatgpt/conversations/${conversationId}/messages`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getConversationAttachments: async (conversationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/chatgpt/conversations/${conversationId}/attachments`, requestConfig);
    return response.data;
  },

  getConversationMedia: async (conversationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/chatgpt/conversations/${conversationId}/media`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/chatgpt/metrics', requestConfig);
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/chatgpt/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/chatgpt/users/${userId}`, requestConfig);
    return response.data;
  },

  getUserConversations: async (userId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/providers/chatgpt/users/${userId}/conversations`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },
};

// ==================== CLAUDE CAPTURE CENTER API ====================
// Mirrors chatgptCaptureAPI's shape above (same envelope, same provider-
// agnostic conversation_* tables under the hood - see backend
// providers/claude/__init__.py) - trimmed to the endpoints
// providers/claude/router.py actually exposes: input file attachments
// (images, PDFs, etc a prompt was submitted with) are captured, but no
// /media (generated-output-image capture - normal Claude responses don't
// produce a separate generated-asset URL the way ChatGPT's image tool
// does) or /users/{id}/conversations, since list_users already returns each
// user's own conversations inline (see queries.py's get_user_detail).
export const claudeCaptureAPI = {
  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/claude/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/claude/events/${eventId}`, requestConfig);
    return response.data;
  },

  listConversations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/claude/conversations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getConversation: async (conversationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/claude/conversations/${conversationId}`, requestConfig);
    return response.data;
  },

  getConversationMessages: async (conversationId, paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      `/api/providers/claude/conversations/${conversationId}/messages`,
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getConversationAttachments: async (conversationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/claude/conversations/${conversationId}/attachments`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/claude/metrics', requestConfig);
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/claude/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/claude/users/${userId}`, requestConfig);
    return response.data;
  },
};

// ==================== FREEPIK / MAGNIFIC CAPTURE CENTER API ====================
export const freepikCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/freepik/generations/${generationId}`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/freepik/metrics', requestConfig);
    return response.data;
  },

  getCreditsByOwner: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/analytics/credits-by-owner',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/freepik/users/${userId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/freepik/events/${eventId}`, requestConfig);
    return response.data;
  },

  getLinkedTasks: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/freepik/generations/linked-tasks', requestConfig);
    return response.data;
  },

  getLinkedClients: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/freepik/generations/linked-clients', requestConfig);
    return response.data;
  },

  // ---- Search + Download capture (added 2026-08-06) - see
  // providers/freepik/models.py's FreepikSearchQuery/FreepikDownload
  // docstrings for why these are separate endpoints from listGenerations
  // above, not just a filter on it.
  listSearchQueries: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/search-queries',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getSearchQuery: async (searchQueryId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/freepik/search-queries/${searchQueryId}`, requestConfig);
    return response.data;
  },

  listDownloads: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/freepik/downloads',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getDownload: async (downloadId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/freepik/downloads/${downloadId}`, requestConfig);
    return response.data;
  },
};

// ==================== ENVATO CAPTURE CENTER API ====================
// Mirrors freepikCaptureAPI's shape exactly, minus the search/download
// methods - Envato's capture scope is generation-only (see
// providers/envato/README-worthy design notes in constants.py/models.py).
// Cross-tool feed of everything tagged with the "Buffer" client (see
// backend/utils/buffer_feed.py for why this is one fan-out endpoint instead
// of a per-provider one like envatoCaptureAPI below).
export const bufferAPI = {
  getFeed: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/buffer/feed',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  // Self-upload: add a file straight into Buffer, for something a user did
  // that no provider's own capture flow could tag with the Buffer client.
  // The bytes go through fileAPI.uploadFiles (the same presigned-R2 path
  // every attachment in this app uses) - this just records the resulting
  // attachment metadata. Open to any authenticated user, not admin-only
  // (see backend/routers/buffer_router.py's module docstring for why).
  createSelfUpload: async (payload, requestConfig = {}) => {
    const response = await api.post('/api/buffer/self-uploads', payload, requestConfig);
    return response.data;
  },

  getMySelfUploads: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/buffer/self-uploads/mine',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  updateSelfUpload: async (uploadId, payload, requestConfig = {}) => {
    const response = await api.patch(`/api/buffer/self-uploads/${uploadId}`, payload, requestConfig);
    return response.data;
  },

  deleteSelfUpload: async (uploadId, requestConfig = {}) => {
    const response = await api.delete(`/api/buffer/self-uploads/${uploadId}`, requestConfig);
    return response.data;
  },

  // Every self-upload download must name a real client + purpose (a
  // self-upload has no client of its own - see BufferSelfUpload's docstring
  // in backend/models_new.py) - called right before the actual file save is
  // triggered, see BufferDownloadGateModal.jsx.
  recordSelfUploadDownload: async (uploadId, payload, requestConfig = {}) => {
    const response = await api.post(`/api/buffer/self-uploads/${uploadId}/download`, payload, requestConfig);
    return response.data;
  },

  getSelfUploadDownloadHistory: async (uploadId, requestConfig = {}) => {
    const response = await api.get(`/api/buffer/self-uploads/${uploadId}/downloads`, requestConfig);
    return response.data;
  },

  // Purpose Sheet: the event-grouped Audio Name / Client / Editor Name
  // tracking sheet (Janmashtami, Teacher's Day, ...) - see
  // backend/routers/buffer_router.py's "Purpose Sheet" section for the
  // shared-write access model (any Buffer-access user can edit any group
  // or row, same as a real shared spreadsheet).
  getSheet: async (requestConfig = {}) => {
    const response = await api.get('/api/buffer/sheet', requestConfig);
    return response.data;
  },

  createPurpose: async (payload, requestConfig = {}) => {
    const response = await api.post('/api/buffer/sheet/purposes', payload, requestConfig);
    return response.data;
  },

  updatePurpose: async (purposeId, payload, requestConfig = {}) => {
    const response = await api.patch(`/api/buffer/sheet/purposes/${purposeId}`, payload, requestConfig);
    return response.data;
  },

  deletePurpose: async (purposeId, requestConfig = {}) => {
    const response = await api.delete(`/api/buffer/sheet/purposes/${purposeId}`, requestConfig);
    return response.data;
  },

  // No createRow: every row is created server-side by the Client/Purpose
  // download gate (BufferDownloadGateModal -> recordSelfUploadDownload), not
  // typed in by hand - see buffer_router.py's Purpose Sheet section.
  updateRow: async (rowId, payload, requestConfig = {}) => {
    const response = await api.patch(`/api/buffer/sheet/rows/${rowId}`, payload, requestConfig);
    return response.data;
  },

  deleteRow: async (rowId, requestConfig = {}) => {
    const response = await api.delete(`/api/buffer/sheet/rows/${rowId}`, requestConfig);
    return response.data;
  },

  // Returns the raw axios blob response so callers can hand it to
  // downloadBlobResponse() (services/reports.js) - same convention as
  // reportsAPI.aiWorkbook/usageWorkbook.
  exportSheet: async (params = {}, requestConfig = {}) =>
    api.get('/api/buffer/sheet/export.xlsx', { params, responseType: 'blob', ...requestConfig }),
};

export const envatoCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/envato/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/envato/generations/${generationId}`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/envato/metrics', requestConfig);
    return response.data;
  },

  getCreditsByOwner: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/envato/analytics/credits-by-owner',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/envato/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/envato/users/${userId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/envato/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/envato/events/${eventId}`, requestConfig);
    return response.data;
  },

  getLinkedTasks: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/envato/generations/linked-tasks', requestConfig);
    return response.data;
  },

  getLinkedClients: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/envato/generations/linked-clients', requestConfig);
    return response.data;
  },

  // ---- Downloads (Envato Elements stock-asset downloads) - see
  // providers/envato/models.py's EnvatoDownload docstring for why this is a
  // separate endpoint from listGenerations above, not just a filter on it.
  listDownloads: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/envato/downloads',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getDownload: async (downloadId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/envato/downloads/${downloadId}`, requestConfig);
    return response.data;
  },
};

// ==================== FLOW CAPTURE CENTER API ====================
// Leaner than envatoCaptureAPI - Flow's backend only exposes
// capture/events, generations, generations/{id}, events, events/{id} (no
// metrics/users/downloads/analytics/linked-tasks routes yet - see
// providers/flow/README.md's "what this pass deliberately does not
// include").
export const flowCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/flow/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/flow/generations/${generationId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/flow/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/flow/events/${eventId}`, requestConfig);
    return response.data;
  },
};

// ==================== ELEVENLABS CAPTURE CENTER API ====================
// Same shape as flowCaptureAPI above - ElevenLabs' backend only exposes
// capture/events, generations, generations/{id}, events, events/{id} (no
// metrics/users/downloads/analytics routes - see
// providers/elevenlabs/router.py's own docstring).
export const elevenlabsCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/elevenlabs/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/elevenlabs/generations/${generationId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/elevenlabs/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/elevenlabs/events/${eventId}`, requestConfig);
    return response.data;
  },
};

// ==================== SUNO CAPTURE CENTER API ====================
// Same shape as elevenlabsCaptureAPI above - Suno's backend only exposes
// capture/events, generations, generations/{id}, events, events/{id} (no
// metrics/users/downloads/analytics routes, same as ElevenLabs).
export const sunoCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/suno/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/suno/generations/${generationId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/suno/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/suno/events/${eventId}`, requestConfig);
    return response.data;
  },
};

// ==================== EPIDEMIC SOUND CAPTURE CENTER API ====================
// Leaner still than elevenlabsCaptureAPI/sunoCaptureAPI above - Epidemic
// Sound (epidemicsound.com) is a stock music/sound-effects licensing
// library at its core, not a general AI generator (see
// providers/epidemicsound/constants.py's own docstring) - downloads +
// events. listDownloads/getDownload hit /downloads (not /generations),
// same shape as envatoCaptureAPI's own Downloads methods. Adaptations
// (below) are the one real prompt-based AI regeneration feature this
// provider has, hitting their own /adaptations route.
export const epidemicCaptureAPI = {
  listDownloads: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/epidemicsound/downloads',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getDownload: async (downloadId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/epidemicsound/downloads/${downloadId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/epidemicsound/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/epidemicsound/events/${eventId}`, requestConfig);
    return response.data;
  },

  // Adaptations are Epidemic Sound's real prompt-based AI regeneration
  // feature (a track a user already has, re-styled from a text prompt) -
  // NOT a download, so it gets its own /adaptations route rather than
  // reusing /downloads. listAdaptations/getAdaptation mirror
  // listDownloads/getDownload's own shape exactly (query-param/pagination
  // for list, plain id lookup for detail).
  listAdaptations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/epidemicsound/adaptations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getAdaptation: async (adaptationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/epidemicsound/adaptations/${adaptationId}`, requestConfig);
    return response.data;
  },
};

// ==================== SPLICE CAPTURE CENTER API ====================
// Same lean shape as epidemicCaptureAPI above minus the Adaptations methods -
// Splice (splice.com) is a sample/loop library, not an AI generator, so
// there is no generation/adaptation surface at all, only downloads + events.
export const spliceCaptureAPI = {
  listDownloads: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/splice/downloads',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getDownload: async (downloadId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/splice/downloads/${downloadId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/splice/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/splice/events/${eventId}`, requestConfig);
    return response.data;
  },
};

// ==================== CURSOR CAPTURE CENTER API ====================
// Cursor is a desktop app: prompts arrive from the Cursor extension (authenticated
// with the personal tracker token minted below), and tokens/cost from the usage
// CSV an admin exports from cursor.com and uploads here.
export const cursorCaptureAPI = {
  listPrompts: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/cursor/prompts',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getPrompt: async (promptId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/cursor/prompts/${promptId}`, requestConfig);
    return response.data;
  },

  getView: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/cursor/view',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getSummary: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/cursor/summary',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listAccounts: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/cursor/accounts', requestConfig);
    return response.data;
  },

  uploadUsageCsv: async (csvText, { accountEmail, fileName } = {}, requestConfig = {}) => {
    const response = await api.post('/api/providers/cursor/usage/upload', csvText, {
      ...requestConfig,
      params: { account_email: accountEmail || undefined, file_name: fileName || undefined },
      headers: { ...(requestConfig.headers || {}), 'Content-Type': 'text/csv' },
    });
    return response.data;
  },

  listPeople: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/cursor/people', requestConfig);
    return response.data;
  },

  createSetupCode: async (userId, requestConfig = {}) => {
    const response = await api.post('/api/providers/cursor/setup-codes', { user_id: userId }, requestConfig);
    return response.data;
  },

  listDevices: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/cursor/devices', requestConfig);
    return response.data;
  },

  disconnectDevice: async (deviceId, requestConfig = {}) => {
    const response = await api.post(`/api/providers/cursor/devices/${deviceId}/disconnect`, null, requestConfig);
    return response.data;
  },
};

// ==================== CLAUDE CODE CAPTURE CENTER API ====================
// Claude Code (terminal + VS Code) reports its own usage over OpenTelemetry,
// switched on per computer by the same Cursor Usage Tracker extension - so a
// computer is connected through Cursor's People & devices first.
export const figmaCaptureAPI = {
  getView: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/figma/view',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },
};

export const claudeCodeCaptureAPI = {
  getView: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/claude-code/view',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listConnections: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/claude-code/connections', requestConfig);
    return response.data;
  },
};

// ==================== GRAMMARLY DOCS CAPTURE CENTER API ====================
// RMW Data -> per-tool Excel workbooks (backend/routers/rmw_data_export_router.py).
// Returns the raw axios response so downloadBlobResponse() can read the
// server's filename from Content-Disposition.
export const rmwDataExportAPI = {
  listTools: async (requestConfig = {}) => {
    const response = await api.get('/api/rmw-data/export/tools', requestConfig);
    return response.data;
  },
  // Filters (with values and counts) a tool's export offers.
  getOptions: async (tool, requestConfig = {}) => {
    const response = await api.get(`/api/rmw-data/export/${encodeURIComponent(tool)}/options`, requestConfig);
    return response.data;
  },
  // One sheet's records with the same filters (tool tabs' Records view).
  getRows: async (tool, params = {}, requestConfig = {}) => {
    const response = await api.get(`/api/rmw-data/export/${encodeURIComponent(tool)}/rows`, { params, timeout: 60000, ...requestConfig });
    return response.data;
  },
  // Rows per sheet the export would contain with these params.
  preview: async (tool, params = {}, requestConfig = {}) => {
    const response = await api.get(`/api/rmw-data/export/${encodeURIComponent(tool)}/preview`, { params, ...requestConfig });
    return response.data;
  },
  exportTool: async (tool, params = {}, requestConfig = {}) =>
    api.get(`/api/rmw-data/export/${encodeURIComponent(tool)}`, {
      params,
      responseType: 'blob',
      timeout: 180000,
      ...requestConfig,
    }),
};

export const grammarlyDocsCaptureAPI = {
  listSessions: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/grammarly-docs/sessions',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getSession: async (sessionId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/grammarly-docs/sessions/${sessionId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/grammarly-docs/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/grammarly-docs/events/${eventId}`, requestConfig);
    return response.data;
  },
};

// ==================== HEYGEN CAPTURE CENTER API ====================
export const heygenCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/heygen/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/heygen/generations/${generationId}`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/heygen/metrics', requestConfig);
    return response.data;
  },

  getCreditsByOwner: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/heygen/analytics/credits-by-owner',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/heygen/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/heygen/users/${userId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/heygen/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/heygen/events/${eventId}`, requestConfig);
    return response.data;
  },

  getLinkedTasks: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/heygen/generations/linked-tasks', requestConfig);
    return response.data;
  },

  getLinkedClients: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/heygen/generations/linked-clients', requestConfig);
    return response.data;
  },

  getHealth: async (userId, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/heygen/health',
      buildParamRequestConfig({ user_id: userId }, requestConfig)
    );
    return response.data;
  },
};

export const higgsfieldCaptureAPI = {
  listGenerations: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/higgsfield/generations',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getGeneration: async (generationId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/higgsfield/generations/${generationId}`, requestConfig);
    return response.data;
  },

  getMetrics: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/higgsfield/metrics', requestConfig);
    return response.data;
  },

  getCreditsByOwner: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/higgsfield/analytics/credits-by-owner',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  listUsers: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/higgsfield/users',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getUser: async (userId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/higgsfield/users/${userId}`, requestConfig);
    return response.data;
  },

  listEvents: async (paramsOrConfig = {}, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/higgsfield/events',
      buildParamRequestConfig(paramsOrConfig, requestConfig)
    );
    return response.data;
  },

  getEvent: async (eventId, requestConfig = {}) => {
    const response = await api.get(`/api/providers/higgsfield/events/${eventId}`, requestConfig);
    return response.data;
  },

  getLinkedTasks: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/higgsfield/generations/linked-tasks', requestConfig);
    return response.data;
  },

  getLinkedClients: async (requestConfig = {}) => {
    const response = await api.get('/api/providers/higgsfield/generations/linked-clients', requestConfig);
    return response.data;
  },

  getHealth: async (userId, requestConfig = {}) => {
    const response = await api.get(
      '/api/providers/higgsfield/health',
      buildParamRequestConfig({ user_id: userId }, requestConfig)
    );
    return response.data;
  },
};

// ==================== IT PROFILE / TOOL VAULT API ====================
export const itToolsAPI = {
  getAccessStatus: async (requestConfig = {}) => {
    const response = await api.get('/api/it-tools/access-status', requestConfig);
    return response.data;
  },

  listTools: async (requestConfig = {}) => {
    const response = await api.get('/api/it-tools/tools', requestConfig);
    return response.data;
  },

  getSingleSeatStatus: async (requestConfig = {}) => {
    const response = await api.get('/api/it-tools/tools-single-seat-status', requestConfig);
    return response.data;
  },

  // Tool Renewals -> History: billing periods + timeline, for one account,
  // a whole tool, or everything (backend utils/tool_subscription_history.py).
  getSubscriptionHistory: async ({ toolId = null, credentialId = null } = {}, requestConfig = {}) => {
    const params = {};
    if (toolId) params.tool_id = toolId;
    if (credentialId) params.credential_id = credentialId;
    const response = await api.get('/api/it-tools/admin/subscription-history', { params, ...requestConfig });
    return response.data;
  },

  createTool: async (payload) => {
    const response = await api.post('/api/it-tools/tools', payload);
    return response.data;
  },

  updateTool: async (toolId, payload) => {
    const response = await api.patch(`/api/it-tools/tools/${toolId}`, payload);
    return response.data;
  },

  deleteTool: async (toolId) => {
    const response = await api.delete(`/api/it-tools/tools/${toolId}`);
    return response.data;
  },

  listCredentials: async (toolId) => {
    const response = await api.get(`/api/it-tools/tools/${toolId}/credentials`);
    return response.data;
  },

  getToolCredentials: async (toolId) => {
    const response = await api.get(`/api/it-tools/tools/${toolId}/credentials`);
    return response.data;
  },

  listMailboxConfigs: async (toolId) => {
    const response = await api.get(`/api/it-tools/${toolId}/mailboxes`);
    return response.data;
  },

  upsertMailboxConfig: async (toolId, payload) => {
    const response = await api.post(`/api/it-tools/${toolId}/mailboxes`, payload);
    return response.data;
  },

  deleteMailboxConfig: async (toolId, mailboxId) => {
    const response = await api.delete(`/api/it-tools/${toolId}/mailboxes/${mailboxId}`);
    return response.data;
  },

  testMailboxConfig: async (toolId, mailboxId) => {
    const response = await api.post(`/api/it-tools/${toolId}/mailboxes/${mailboxId}/test`);
    return response.data;
  },

  upsertCredential: async (toolId, payload) => {
    const response = await api.post(`/api/it-tools/tools/${toolId}/credentials`, payload);
    return response.data;
  },

  deleteCredential: async (toolId, credentialId) => {
    const response = await api.delete(`/api/it-tools/tools/${toolId}/credentials/${credentialId}`);
    return response.data;
  },

  launchTool: async (toolId) => {
    const response = await api.post(`/api/it-tools/tools/${toolId}/launch`);
    return response.data;
  },

  releaseToolSession: async (toolId) => {
    const response = await api.post(`/api/it-tools/tools/${toolId}/session/release`);
    return response.data;
  },

  getUsageReport: async ({ signal, ...params } = {}) => {
    const response = await api.get('/api/it-tools/usage-report', { params, signal });
    return response.data;
  },

  exportKlingUsageReport: async ({ signal, ...params } = {}) => {
    const response = await api.get('/api/it-tools/usage-report/kling/export', {
      params,
      signal,
      responseType: 'blob',
      timeout: 60000,
    });
    return response;
  },

  exportKlingRawUsageReport: async ({ signal, ...params } = {}) => {
    const response = await api.get('/api/it-tools/usage-report/kling/export/raw', {
      params,
      signal,
      responseType: 'blob',
      timeout: 60000,
    });
    return response;
  },

  getLaunchHistory: async ({ signal, ...params } = {}) => {
    const response = await api.get('/api/it-tools/launch-history', { params, signal });
    return response.data;
  },
};

// Credit -> rupee rates per tool account, used to cost generations/clients.
export const creditRatesAPI = {
  list: async (requestConfig = {}) => {
    const response = await api.get('/api/reports/credit-rates', requestConfig);
    return response.data;
  },

  upsert: async (payload) => {
    const response = await api.post('/api/reports/credit-rates', payload);
    return response.data;
  },
};

export default api;
