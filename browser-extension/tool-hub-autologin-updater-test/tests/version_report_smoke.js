// Version tracking + first install + "do settings survive an update?"
// Loads the REAL background-updater.js (+ update-config.js, updater-core.js)
// with a stubbed chrome/fetch and plays: first install -> sign in -> update
// -> browser restart -> 6-hourly alarm.
// Run: node tests/version_report_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '..');
let failures = 0;
const check = (cond, msg) => { console.log(`${cond ? 'ok' : 'FAIL'} - ${msg}`); if (!cond) failures += 1; };

const storage = {};
const listeners = { installed: [], startup: [], alarm: [], changed: [], message: [] };
const createdTabs = [];
const reports = [];
let manifestVersion = '0.1.91';
const evt = (list) => ({ addListener: (fn) => list.push(fn) });

const chrome = {
  runtime: {
    getManifest: () => ({ name: 'RMW Tool Hub Auto Login (Updater test)', version: manifestVersion, content_scripts: [] }),
    getURL: (p) => `chrome-extension://test/${p}`,
    onInstalled: evt(listeners.installed), onStartup: evt(listeners.startup), onMessage: evt(listeners.message),
  },
  storage: {
    local: {
      async get(keys) { const o = {}; [].concat(keys).forEach((k) => { if (k in storage) o[k] = JSON.parse(JSON.stringify(storage[k])); }); return o; },
      async set(obj) {
        const changes = {};
        for (const [k, v] of Object.entries(obj)) { changes[k] = { oldValue: storage[k], newValue: v }; storage[k] = JSON.parse(JSON.stringify(v)); }
        listeners.changed.forEach((fn) => fn(changes, 'local'));
      },
      async remove(keys) { [].concat(keys).forEach((k) => delete storage[k]); },
    },
    onChanged: evt(listeners.changed),
  },
  alarms: { create() {}, onAlarm: evt(listeners.alarm) },
  action: { setBadgeText: async () => {}, setBadgeBackgroundColor: async () => {} },
  tabs: { create: async (o) => { createdTabs.push(o.url); }, query: async () => [], reload: async () => {} },
};

async function fakeFetch(url, opts = {}) {
  if (url.endsWith('/version.json')) return { ok: true, json: async () => ({ version: '0.1.92' }) };
  if (url.endsWith('/installs/report')) {
    reports.push({ url, token: opts.headers['X-Session-Id'], body: JSON.parse(opts.body) });
    return { ok: true, json: async () => ({ success: true }) };
  }
  return { ok: false, json: async () => ({}) };
}

const ctx = vm.createContext({
  chrome, fetch: fakeFetch, console, URL, setTimeout, clearTimeout, TextDecoder, TextEncoder, Blob, Response,
  DecompressionStream, atob, btoa, crypto: globalThis.crypto,
  navigator: { userAgent: 'Mozilla/5.0 Chrome/157.0.0.0', userAgentData: { brands: [{ brand: 'Chromium', version: '157' }, { brand: 'Google Chrome', version: '157' }, { brand: 'Not.A/Brand', version: '99' }], platform: 'Windows' } },
});
ctx.globalThis = ctx;
for (const file of ['update-config.js', 'updater-core.js', 'background-updater.js']) {
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), ctx, { filename: file });
}
const settle = () => new Promise((r) => setTimeout(r, 50));
const fire = async (list, ...args) => { list.forEach((fn) => fn(...args)); await settle(); };

(async () => {
  // ── first install, not signed in yet ──
  await chrome.storage.local.set({ apiBase: 'http://localhost:8000' });
  await fire(listeners.installed, { reason: 'install' });
  check(createdTabs.some((u) => u.includes('update.html?welcome=1')), 'first install opens the welcome / setup page');
  check(reports.length === 0, 'not signed in yet: nothing reported');

  // ── user signs in on the dashboard (session token syncs) ──
  await chrome.storage.local.set({ sessionToken: 'sess-abc' });
  await settle();
  check(reports.length === 1 && reports[0].token === 'sess-abc' && reports[0].url === 'http://localhost:8000/api/extension-release/installs/report',
    'signing in triggers a report, with the session, to the configured backend');
  const first = reports[0].body;
  check(first.version === '0.1.91' && /^[0-9a-f-]{36}$/.test(first.install_id) && first.browser === 'Google Chrome 157' && first.platform === 'Windows',
    `report carries version, install id, browser, platform (${first.browser}, ${first.platform})`);

  // ── settings the user has, then a one-click update ──
  const before = JSON.parse(JSON.stringify(storage));
  manifestVersion = '0.1.92';
  createdTabs.length = 0;
  await fire(listeners.installed, { reason: 'update', previousVersion: '0.1.91' });
  check(reports.length === 2 && reports[1].body.version === '0.1.92', 'after the update the new version is reported immediately');
  check(reports[1].body.install_id === first.install_id, 'same install id after the update (one row per browser, not a new one)');
  check(!createdTabs.some((u) => u.includes('welcome')), 'no welcome page on an update');
  const kept = ['apiBase', 'sessionToken', 'rmw_install_id_v1'].every((k) => JSON.stringify(storage[k]) === JSON.stringify(before[k]));
  check(kept && storage.apiBase === 'http://localhost:8000' && storage.sessionToken === 'sess-abc',
    'settings survive the update (backend URL, session, install id unchanged)');

  // ── not spamming the server ──
  await fire(listeners.alarm, { name: 'rmwExtensionUpdateCheck' });
  check(reports.length === 2, '6-hourly alarm right after a report: skipped (max one routine report per 30 min)');
  await fire(listeners.startup);
  check(reports.length === 3, 'browser restart: reported');
  await fire(listeners.alarm, { name: 'someOtherAlarm' });
  check(reports.length === 3, 'other alarms are ignored');

  // ── signed out ──
  delete storage.sessionToken;
  await fire(listeners.startup);
  check(reports.length === 3, 'signed out: nothing reported (waits for the next sign-in)');

  console.log(failures ? `\n${failures} check(s) failed` : '\nall version report checks passed');
  process.exit(failures ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
