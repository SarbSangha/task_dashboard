// Silent (no-tab) install: the REAL background-updater.js + the REAL
// offscreen-updater.js (two separate contexts, messages routed between them),
// against the newest signed release on this machine, writing into a
// throwaway copy of the installed extension. We control: is the user away
// (chrome.idle) and does Chrome still hold the folder permission.
// Run: node tests/silent_update_smoke.js
const fs = require('fs');
const os = require('os');
const vm = require('vm');
const path = require('path');
const core = require('../updater-core.js');

const EXT = path.join(__dirname, '..');
const RELEASE = [path.join(EXT, '..', 'release-output'), path.join(EXT, '..', '..', 'backend', 'extension_releases')]
  .filter((d) => fs.existsSync(path.join(d, 'version.json')))
  .sort((a, b) => core.compareVersions(JSON.parse(fs.readFileSync(path.join(b, 'version.json'), 'utf8')).version,
    JSON.parse(fs.readFileSync(path.join(a, 'version.json'), 'utf8')).version))[0];
const RELEASE_INFO = JSON.parse(fs.readFileSync(path.join(RELEASE, 'version.json'), 'utf8'));
let failures = 0;
const check = (cond, msg) => { console.log(`${cond ? 'ok' : 'FAIL'} - ${msg}`); if (!cond) failures += 1; };
const noop = () => {};
const settle = (ms = 80) => new Promise((r) => setTimeout(r, ms));

// ---- a disposable "installed" copy at an older version ----------------------
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'rmw-silent-'));
const INSTALLED = path.join(TMP, 'ext');
(function copy(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const e of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, e.name), d = path.join(dst, e.name);
    if (e.isDirectory()) copy(s, d); else fs.copyFileSync(s, d);
  }
})(EXT, INSTALLED);
const installedManifest = JSON.parse(fs.readFileSync(path.join(INSTALLED, 'manifest.json'), 'utf8'));
installedManifest.version = '0.1.0';
fs.writeFileSync(path.join(INSTALLED, 'manifest.json'), JSON.stringify(installedManifest));
const installedVersion = () => JSON.parse(fs.readFileSync(path.join(INSTALLED, 'manifest.json'), 'utf8')).version;

let permission = 'granted';
function dirHandle(dir) {
  return {
    kind: 'directory',
    queryPermission: async () => permission,
    async getDirectoryHandle(name, o = {}) { const p = path.join(dir, name); if (!fs.existsSync(p)) { if (!o.create) throw new Error('NotFound'); fs.mkdirSync(p); } return dirHandle(p); },
    async getFileHandle(name, o = {}) {
      const p = path.join(dir, name);
      if (!fs.existsSync(p) && !o.create) throw new Error('NotFound');
      return { getFile: async () => ({ text: async () => fs.readFileSync(p, 'utf8') }),
        createWritable: async () => { const parts = []; return { write: async (d) => parts.push(Buffer.from(d)), close: async () => fs.writeFileSync(p, Buffer.concat(parts)) }; } };
    },
  };
}
let storedHandle = dirHandle(INSTALLED);

// ---- shared fake backend ------------------------------------------------------
let command = { forceUpdate: false, targetVersion: null, minVersion: null };
const statusReports = [];
async function fakeFetch(url, opts = {}) {
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data, arrayBuffer: async () => data });
  if (url.endsWith('/api/extension-release/version.json')) return json({ ...RELEASE_INFO, minVersion: command.minVersion });
  if (url.endsWith('/api/extension-release/extension.zip')) {
    const buf = fs.readFileSync(path.join(RELEASE, 'extension.zip'));
    return { ok: true, status: 200, arrayBuffer: async () => buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength) };
  }
  if (url.includes('/installs/command/status')) { statusReports.push(JSON.parse(opts.body).state); return json({ success: true }); }
  if (url.includes('/installs/command')) return json({ success: true, ...command });
  if (url.includes('/installs/report')) return json({ success: true });
  return json({}, 404);
}

// ---- offscreen context (real offscreen-updater.js) ----------------------------
let offscreenListener = null;
const fakeIndexedDB = {
  open() {
    const req = {};
    setTimeout(() => {
      req.result = { createObjectStore: noop, transaction: () => ({ objectStore: () => ({ get() {
        const g = {}; setTimeout(() => { g.result = storedHandle; g.onsuccess && g.onsuccess(); }); return g; } }) }) };
      req.onsuccess && req.onsuccess();
    });
    return req;
  },
};
const offCtx = vm.createContext({
  chrome: { runtime: { onMessage: { addListener: (fn) => { offscreenListener = fn; } } } },
  indexedDB: fakeIndexedDB, fetch: fakeFetch, console, setTimeout, TextDecoder, TextEncoder, Blob, Response,
  DecompressionStream, atob, btoa, crypto: globalThis.crypto,
});
offCtx.globalThis = offCtx;
for (const f of ['update-config.js', 'updater-core.js', 'offscreen-updater.js']) vm.runInContext(fs.readFileSync(path.join(EXT, f), 'utf8'), offCtx, { filename: f });

// ---- background context (real background-updater.js) ---------------------------
const storage = { apiBase: 'http://localhost:8000', sessionToken: 'sess-1', rmw_install_id_v1: 'aaaaaaaa-1111-4222-8333-444444444444' };
let manifestVersion = installedManifest.version;
let userState = 'active';
let offscreenOpen = false;
let reloads = 0;
const opened = [];
const reloadedTabs = [];
const L = { installed: [], startup: [], alarm: [], changed: [], message: [] };
const ev = (k) => ({ addListener: (fn) => L[k].push(fn) });
const chrome = {
  runtime: {
    getManifest: () => ({ name: installedManifest.name, version: manifestVersion, content_scripts: [
      { matches: ['http://localhost/*'], js: ['content-dashboard.js'] }, { matches: ['https://*.freepik.com/*'], js: ['content-freepik.js'] }] }),
    getURL: (p) => `chrome-extension://test/${p}`,
    getContexts: async ({ contextTypes }) => (contextTypes.includes('OFFSCREEN_DOCUMENT') && offscreenOpen ? [{}] : []),
    sendMessage: (msg) => new Promise((resolve) => {
      if (!offscreenOpen) throw new Error('no offscreen document');
      const keep = offscreenListener(msg, {}, resolve);
      if (keep !== true) resolve(undefined);
    }),
    reload: () => { reloads += 1; },
    onInstalled: ev('installed'), onStartup: ev('startup'), onMessage: ev('message'),
  },
  offscreen: {
    createDocument: async (o) => { check(o.url.endsWith('offscreen-updater.html'), 'offscreen document points at offscreen-updater.html'); offscreenOpen = true; },
    closeDocument: async () => { offscreenOpen = false; },
  },
  idle: { queryState: async (secs) => { check(secs === 60, 'idle threshold is 60 s'); return userState; } },
  storage: {
    local: {
      async get(keys) { const o = {}; [].concat(keys).forEach((k) => { if (k in storage) o[k] = JSON.parse(JSON.stringify(storage[k])); }); return o; },
      async set(obj) { Object.assign(storage, JSON.parse(JSON.stringify(obj))); },
      async remove(keys) { [].concat(keys).forEach((k) => delete storage[k]); },
    },
    onChanged: ev('changed'),
  },
  alarms: { create: noop, onAlarm: ev('alarm') },
  action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
  tabs: {
    create: async (o) => { opened.push(o.url); },
    update: async () => {},
    query: async ({ url }) => [{ id: 1, url: 'http://localhost/dashboard' }, { id: 2, url: 'https://www.freepik.com/pikaso' }]
      .filter((t) => url.some((p) => (p.includes('freepik') ? t.url.includes('freepik') : t.url.includes('localhost')))),
    reload: async (id) => { reloadedTabs.push(id); },
  },
};
const bgCtx = vm.createContext({
  chrome, fetch: fakeFetch, console: { log: noop, warn: noop, error: noop, debug: noop }, setTimeout, clearTimeout,
  URL, TextDecoder, TextEncoder, Blob, Response, DecompressionStream, atob, btoa, crypto: globalThis.crypto,
  navigator: { userAgent: 'Chrome/157', userAgentData: { brands: [], platform: 'Windows' } },
});
bgCtx.globalThis = bgCtx;
for (const f of ['update-config.js', 'updater-core.js', 'background-updater.js']) vm.runInContext(fs.readFileSync(path.join(EXT, f), 'utf8'), bgCtx, { filename: f });
const forcePoll = async () => { L.alarm.forEach((fn) => fn({ name: 'rmwForceUpdatePoll' })); await settle(900); };
const routineCheck = async () => { L.alarm.forEach((fn) => fn({ name: 'rmwExtensionUpdateCheck' })); await settle(900); };
const reset = () => { opened.length = 0; statusReports.length = 0; reloadedTabs.length = 0; reloads = 0; };

(async () => {
  await settle();
  console.log(`(release ${RELEASE_INFO.version} from ${path.basename(RELEASE)}; installed copy at ${manifestVersion})`);

  // ── 1. admin forces an update while the user is busy ──
  command = { forceUpdate: true, targetVersion: RELEASE_INFO.version, minVersion: null };
  userState = 'active';
  await forcePoll();
  check(installedVersion() === '0.1.0' && reloads === 0, 'user busy: nothing installed, nothing restarted');
  check(opened.length === 0, 'user busy: no page pops up');
  check(statusReports.join() === 'scheduled', 'dashboard shows "Scheduled" (installs when they step away)');
  check(!offscreenOpen, 'the hidden page is closed again');
  await forcePoll();
  check(statusReports.join() === 'scheduled', '"Scheduled" reported once, not on every poll');

  // ── 2. the user steps away -> silent install ──
  reset();
  userState = 'idle';
  await forcePoll();
  await settle(400);
  check(installedVersion() === RELEASE_INFO.version, `user away: installed silently ${'0.1.0'} -> ${installedVersion()}`);
  check(opened.length === 0, 'no tab was opened at any point');
  check(statusReports.join() === 'installing' && reloads === 1, 'reported "Installing" to the dashboard, then restarted the extension');
  check(storage.rmw_update_reload_v1?.silent === true && storage.rmw_update_reload_v1.tools === true, 'after restart: refresh dashboard + tool tabs, quietly');

  // ── 3. after the restart (Chrome fires onInstalled "update") ──
  manifestVersion = RELEASE_INFO.version;
  L.installed.forEach((fn) => fn({ reason: 'update', previousVersion: '0.1.0' }));
  await settle(400);
  check(reloadedTabs.sort().join() === '1,2', 'open dashboard and Freepik tabs refreshed onto the new version');
  check(!opened.some((u) => u.includes('update.html')), 'no update page after a silent update');
  check(storage.rmw_last_auto_update_v1?.from === '0.1.0' && storage.rmw_last_auto_update_v1.to === RELEASE_INFO.version,
    'popup will say "updated automatically from 0.1.0"');

  // ── 4. no folder permission -> one-click page straight away ──
  reset();
  manifestVersion = '0.1.0';
  fs.writeFileSync(path.join(INSTALLED, 'manifest.json'), JSON.stringify(installedManifest));
  delete storage.rmw_force_pending_v1; delete storage.rmw_update_prompted_v1;
  permission = 'prompt';
  userState = 'idle';
  await forcePoll();
  check(installedVersion() === '0.1.0', 'no permission: never writes, never prompts from the background');
  check(opened.some((u) => u.includes('mode=force')), 'no permission: the one-click update page opens at once (no pointless waiting)');

  // ── 5. permission but the user is busy for 30+ minutes -> page ──
  reset();
  permission = 'granted';
  userState = 'active';
  delete storage.rmw_update_prompted_v1;
  storage.rmw_force_pending_v1 = { target: RELEASE_INFO.version, since: Date.now() - 31 * 60 * 1000, reported: 'scheduled' };
  await forcePoll();
  check(installedVersion() === '0.1.0' && opened.some((u) => u.includes('mode=force')), 'busy for 30+ minutes: falls back to the one-click page');

  // ── 6. a new release with NO force: silent when away, just "NEW" when busy ──
  reset();
  command = { forceUpdate: false, targetVersion: null, minVersion: null };
  delete storage.rmw_force_pending_v1;
  userState = 'active';
  await routineCheck();
  check(installedVersion() === '0.1.0' && opened.length === 0 && storage.rmw_update_available_v1?.version === RELEASE_INFO.version,
    'routine check, user busy: only the NEW badge, no page, nothing installed');
  userState = 'locked';
  await routineCheck();
  await settle(400);
  check(installedVersion() === RELEASE_INFO.version && opened.length === 0 && reloads === 1,
    'routine check, screen locked: the new release installs itself — nobody clicked anything');

  // ── 7. forced to a version the server no longer offers (rolled back) ──
  reset();
  manifestVersion = RELEASE_INFO.version;                                      // step 6 installed it
  delete storage.rmw_update_prompted_v1;
  command = { forceUpdate: true, targetVersion: '9.9.9', minVersion: null };   // server serves what is installed
  userState = 'idle';
  await forcePoll();
  check(opened.length === 0 && !storage.rmw_force_pending_v1 && reloads === 0,
    'nothing newer on the server: no "already up to date" page keeps popping up, nothing restarts');

  fs.rmSync(TMP, { recursive: true, force: true });
  console.log(failures ? `\n${failures} check(s) failed` : '\nall silent update checks passed');
  process.exit(failures ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
