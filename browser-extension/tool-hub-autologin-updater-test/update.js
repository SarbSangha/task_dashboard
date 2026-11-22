// The one-click updater page (opened from the popup). See updater-core.js for
// every safety check; this file only handles the folder permission, the
// download and the restart.
(function () {
  'use strict';

  const core = globalThis.RMWUpdaterCore;
  const config = globalThis.RMW_UPDATE_CONFIG || {};
  const DEFAULT_API_BASE = 'https://dashboard.ritzmediaworld.in';
  const RELOAD_FLAG_KEY = 'rmw_update_reload_v1';
  const $ = (id) => document.getElementById(id);
  const manifest = chrome.runtime.getManifest();
  let latest = null;

  const setStatus = (text, kind = '') => {
    $('status').textContent = text;
    $('status').className = `status ${kind}`;
  };

  // ---- the extension folder handle, remembered across updates (IndexedDB) ----
  function idb(mode, run) {
    return new Promise((resolve, reject) => {
      const open = indexedDB.open('rmw-updater', 1);
      open.onupgradeneeded = () => open.result.createObjectStore('handles');
      open.onerror = () => reject(open.error);
      open.onsuccess = () => {
        const tx = open.result.transaction('handles', mode);
        const request = run(tx.objectStore('handles'));
        tx.oncomplete = () => resolve(request?.result);
        tx.onerror = () => reject(tx.error);
      };
    });
  }
  const loadHandle = () => idb('readonly', (s) => s.get('extensionFolder')).catch(() => null);
  const saveHandle = (h) => idb('readwrite', (s) => s.put(h, 'extensionFolder'));
  const forgetHandle = () => idb('readwrite', (s) => s.delete('extensionFolder'));

  async function releaseBase() {
    const stored = await chrome.storage.local.get(['apiBase']);
    return `${(stored.apiBase || DEFAULT_API_BASE).replace(/\/+$/, '')}${config.releasePath || '/api/extension-release'}`;
  }

  async function check() {
    $('current').textContent = manifest.version;
    $('update').disabled = true;
    setStatus('');
    try {
      const base = await releaseBase();
      const response = await fetch(`${base}/version.json`, { cache: 'no-store' });
      if (!response.ok) {
        // Usually: a new install still pointing at the default server. Opening
        // the dashboard (signed in) switches the extension to that server.
        throw new Error(`the server ${new URL(base).host} has no extension release (${response.status}). `
          + 'Open your dashboard and sign in so the extension connects to the right server, then click "Check again".');
      }
      latest = await response.json();
      $('latest').textContent = latest.version;
      $('notes').hidden = !latest.notes;
      $('notes').textContent = latest.notes || '';
      if (core.compareVersions(latest.version, manifest.version) > 0) {
        $('update').disabled = false;
        setStatus(`Version ${latest.version} is ready to install.`, 'info');
      } else {
        setStatus('You already have the latest version.', 'ok');
      }
    } catch (error) {
      $('latest').textContent = '—';
      setStatus(`Could not check for updates: ${error.message}`, 'error');
    }
    $('forget').hidden = !(await loadHandle());
  }

  // Must run first in the click: the browser only allows the folder picker /
  // permission prompt right after a user gesture, not after a slow download.
  async function getFolder() {
    let handle = await loadHandle();
    if (handle) {
      let permission = await handle.queryPermission({ mode: 'readwrite' });
      if (permission !== 'granted') permission = await handle.requestPermission({ mode: 'readwrite' });
      if (permission !== 'granted') throw new Error('Permission to update the extension folder was not given.');
    } else {
      if (!window.showDirectoryPicker) throw new Error('This browser cannot update extensions in place.');
      handle = await window.showDirectoryPicker({ id: 'rmw-extension-folder', mode: 'readwrite' });
      handle = await core.resolveExtensionFolder(handle, manifest);   // C:\RMW EXT -> C:\RMW EXT\RMW Extension
    }
    await core.assertSameExtension(handle, manifest);
    await saveHandle(handle);
    return handle;
  }

  // Admin-forced / required updates: tell the dashboard how far we got.
  const params = new URLSearchParams(location.search);
  const mode = params.get('mode');                       // 'force' | 'required' | null
  async function reportCommand(state, message = '') {
    if (mode !== 'force') return;
    try {
      const stored = await chrome.storage.local.get(['apiBase', 'sessionToken', 'rmw_install_id_v1']);
      if (!stored.sessionToken || !stored.rmw_install_id_v1) return;
      await fetch(`${(stored.apiBase || DEFAULT_API_BASE).replace(/\/+$/, '')}/api/extension-release/installs/command/status`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json', 'X-Session-Id': stored.sessionToken },
        body: JSON.stringify({ install_id: stored.rmw_install_id_v1, state, message: `${message}`.slice(0, 300) }),
      });
    } catch {
      // the version report after the restart still marks it done
    }
  }

  async function update() {
    if (!latest) return;
    $('update').disabled = true;
    $('check').disabled = true;
    void reportCommand('installing');
    try {
      setStatus('Waiting for folder permission… If Chrome offers “Allow on every visit”, choose it — future updates then need no clicks.', 'info');
      const folder = await getFolder();

      setStatus(`Downloading ${latest.version}…`);
      const response = await fetch(`${await releaseBase()}/extension.zip`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`download failed (${response.status})`);
      const zipBytes = await response.arrayBuffer();

      setStatus('Checking signature and files…');
      const prepared = await core.prepareRelease({ versionInfo: latest, zipBytes, currentManifest: manifest, publicKey: config.publicKey });

      $('progress').hidden = false;
      $('progress').max = prepared.order.length;
      await core.writeRelease(folder, prepared, (done, total, path) => {
        $('progress').value = done;
        setStatus(`Installing ${done}/${total}: ${path}`);
      });

      await chrome.storage.local.set({
        [RELOAD_FLAG_KEY]: { from: manifest.version, to: prepared.version, tools: $('reloadTools').checked, at: Date.now() },
      });
      setStatus(`Installed ${prepared.version}. Restarting the extension…`, 'ok');
      setTimeout(() => chrome.runtime.reload(), 400);   // this page closes; the new version reopens it
    } catch (error) {
      const cancelled = error?.name === 'AbortError';
      setStatus(cancelled ? 'Cancelled - nothing was changed.' : `Update not installed: ${error.message}`, cancelled ? '' : 'error');
      void reportCommand(cancelled ? 'waiting_user' : 'failed', cancelled ? 'User cancelled the folder prompt' : error.message);
      $('update').disabled = false;
    } finally {
      $('check').disabled = false;
    }
  }

  $('update').addEventListener('click', update);
  $('check').addEventListener('click', check);
  $('forget').addEventListener('click', async () => { await forgetHandle(); $('forget').hidden = true; setStatus('You will be asked to pick the folder again.'); });

  // First install (opened by background-updater.js): let the user grant the
  // folder permission now, so their first real update is one click.
  if (params.get('welcome')) {
    $('welcome').hidden = false;
    $('updateTitle').textContent = 'Updates';
    $('setupFolder').addEventListener('click', async () => {
      try {
        await getFolder();
        $('welcomeStatus').textContent = 'Done — future updates install by themselves while you are away from the computer.';
        $('welcomeStatus').className = 'status ok';
        $('setupFolder').disabled = true;
      } catch (error) {
        $('welcomeStatus').textContent = error?.name === 'AbortError' ? 'Skipped — you can do this at your first update.' : error.message;
        $('welcomeStatus').className = `status ${error?.name === 'AbortError' ? '' : 'error'}`;
      }
    });
  }

  if (mode === 'force' || mode === 'required') {
    $('forced').hidden = false;
    $('forced').textContent = mode === 'required'
      ? `Your admin requires version ${params.get('target') || 'the latest'} or newer. Auto-fill and tool launches are paused until you update.`
      : 'Your admin has asked you to update the extension now.';
  }

  const done = params.get('updated');
  void check().then(async () => {
    if (done) setStatus(`Updated to ${manifest.version}. Open tabs were refreshed.`, 'ok');
    if (!mode || $('update').disabled) return;
    // Forced / required: install by itself when Chrome still holds the folder
    // permission (no prompt needed); otherwise one click on "Update now".
    const handle = await loadHandle();
    let permission = 'prompt';
    try { permission = handle ? await handle.queryPermission({ mode: 'readwrite' }) : 'prompt'; } catch { /* keep prompt */ }
    if (permission === 'granted') {
      setStatus('Installing the required update automatically…', 'info');
      void update();
    } else {
      $('update').classList.add('pulse');
      setStatus('Click “Update now” to install the required update.', 'info');
      void reportCommand('waiting_user', handle ? 'Chrome needs the user to allow folder access again' : 'User has not set up one-click updates yet');
    }
  });
})();
