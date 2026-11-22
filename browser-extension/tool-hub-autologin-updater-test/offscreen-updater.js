// Silent install, run inside an offscreen document (background-updater.js
// creates it, asks, then closes it). Same checks as the update page
// (updater-core.js: signature, sha256, version, safe paths, right folder) -
// but it NEVER prompts: if Chrome does not already hold the folder
// permission it answers "needs_permission" and the update page takes over.
(function () {
  'use strict';

  const core = globalThis.RMWUpdaterCore;
  const config = globalThis.RMW_UPDATE_CONFIG || {};

  function loadHandle() {
    return new Promise((resolve) => {
      const open = indexedDB.open('rmw-updater', 1);
      open.onupgradeneeded = () => open.result.createObjectStore('handles');
      open.onerror = () => resolve(null);
      open.onsuccess = () => {
        try {
          const request = open.result.transaction('handles', 'readonly').objectStore('handles').get('extensionFolder');
          request.onsuccess = () => resolve(request.result || null);
          request.onerror = () => resolve(null);
        } catch {
          resolve(null);
        }
      };
    });
  }

  async function silentUpdate({ releaseBase, manifest, probeOnly }) {
    const handle = await loadHandle();
    if (!handle) return { ok: false, reason: 'no_folder' };
    let permission = 'prompt';
    try { permission = await handle.queryPermission({ mode: 'readwrite' }); } catch { /* treat as prompt */ }
    if (permission !== 'granted') return { ok: false, reason: 'needs_permission' };
    if (probeOnly) return { ok: false, reason: 'ready' };          // permission is there; nothing written

    const versionInfo = await (await fetch(`${releaseBase}/version.json`, { cache: 'no-store' })).json();
    if (core.compareVersions(versionInfo.version, manifest.version) <= 0) return { ok: false, reason: 'up_to_date' };
    const response = await fetch(`${releaseBase}/extension.zip`, { cache: 'no-store' });
    if (!response.ok) throw new Error(`download failed (${response.status})`);
    const prepared = await core.prepareRelease({
      versionInfo, zipBytes: await response.arrayBuffer(), currentManifest: manifest, publicKey: config.publicKey,
    });
    await core.assertSameExtension(handle, manifest);
    await core.writeRelease(handle, prepared);
    return { ok: true, version: prepared.version };
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type !== 'RMW_OFFSCREEN_SILENT_UPDATE') return false;
    silentUpdate(message)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, reason: 'error', message: `${error?.message || error}`.slice(0, 280) }));
    return true;
  });
})();
