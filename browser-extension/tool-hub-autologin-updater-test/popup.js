const DEFAULT_API_BASE = 'https://dashboard.ritzmediaworld.in';

const apiBaseInput = document.getElementById('apiBase');
const sessionTokenInput = document.getElementById('sessionToken');
const statusEl = document.getElementById('status');
const saveButton = document.getElementById('save');
const clearButton = document.getElementById('clearToken');

function setStatus(message) {
  statusEl.textContent = message;
}

async function loadSettings() {
  const stored = await chrome.storage.local.get(['apiBase', 'sessionToken', 'sessionTokenSyncedAt']);
  apiBaseInput.value = stored.apiBase || DEFAULT_API_BASE;
  sessionTokenInput.value = stored.sessionToken || '';
  if (stored.sessionToken) {
    setStatus(stored.sessionTokenSyncedAt ? 'Session token synced.' : 'Session token saved.');
  } else {
    setStatus('Open the dashboard in another tab to sync your session automatically.');
  }
}

async function saveSettings() {
  const apiBase = (apiBaseInput.value || DEFAULT_API_BASE).trim().replace(/\/+$/, '');
  const sessionToken = (sessionTokenInput.value || '').trim();
  await chrome.storage.local.set({ apiBase, sessionToken });
  setStatus('Saved.');
}

async function clearToken() {
  await chrome.storage.local.remove('sessionToken');
  sessionTokenInput.value = '';
  setStatus('Session token cleared.');
}

saveButton.addEventListener('click', saveSettings);
clearButton.addEventListener('click', clearToken);
loadSettings();

// One-click update (update.html). Shows the version, and "Update to X" when
// background-updater.js has found a newer release.
const versionEl = document.getElementById('version');
const openUpdateButton = document.getElementById('openUpdate');

function showUpdateState(available, lastAuto) {
  const current = chrome.runtime.getManifest().version;
  versionEl.textContent = `Version ${current}`;
  // Installed in the background recently (background-updater.js): say so for a day.
  if (lastAuto?.to === current && Date.now() - Number(lastAuto.at || 0) < 24 * 3600 * 1000) {
    versionEl.textContent = `Version ${current} · updated automatically from ${lastAuto.from}`;
  }
  if (available?.version) {
    openUpdateButton.textContent = `Update to ${available.version}`;
    openUpdateButton.classList.remove('secondary');
  }
}

const POPUP_UPDATE_KEYS = ['rmw_update_available_v1', 'rmw_last_auto_update_v1'];
const refreshUpdateState = () => chrome.storage.local.get(POPUP_UPDATE_KEYS)
  .then((stored) => showUpdateState(stored.rmw_update_available_v1, stored.rmw_last_auto_update_v1));

openUpdateButton.addEventListener('click', () => {
  chrome.tabs.create({ url: chrome.runtime.getURL('update.html') });
});
void refreshUpdateState();
chrome.runtime.sendMessage({ type: 'RMW_CHECK_EXTENSION_UPDATE' }, () => {
  void chrome.runtime.lastError;
  void refreshUpdateState();
});
