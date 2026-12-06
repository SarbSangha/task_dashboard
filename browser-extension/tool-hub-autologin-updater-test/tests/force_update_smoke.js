// Admin "Force update" + "minimum required version", against the REAL
// background-main.js + background-updater.js (stubbed chrome/fetch).
// Run: node tests/force_update_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '..');
let failures = 0;
const check = (cond, msg) => { console.log(`${cond ? 'ok' : 'FAIL'} - ${msg}`); if (!cond) failures += 1; };

const storage = { apiBase: 'http://localhost:8000', sessionToken: 'sess-1', rmw_install_id_v1: 'aaaaaaaa-1111-4222-8333-444444444444' };
let manifestVersion = '0.1.92';
const opened = [];
const updatedTabs = [];
const badge = { text: '' };
let messageListener = null;
const alarms = {};
let server = { forceUpdate: false, targetVersion: null, minVersion: null, latest: '0.1.93' };
const fetchLog = [];

const noop = () => {};
const deep = () => new Proxy(function () { return Promise.resolve(undefined); }, {
  get: (t, p) => (p === 'then' ? undefined : (p === 'addListener' || p === 'removeListener') ? noop : deep()),
  apply: () => Promise.resolve(undefined),
});
const withDefault = (obj) => new Proxy(obj, { get: (t, p) => (p in t ? t[p] : deep()) });
const listenersOf = {};
const ev = (name) => ({ addListener: (fn) => { (listenersOf[name] = listenersOf[name] || []).push(fn); }, removeListener: noop, hasListener: () => false });

const chrome = withDefault({
  runtime: withDefault({
    id: 'test',
    getManifest: () => ({ name: 'RMW Tool Hub Auto Login (Updater test)', version: manifestVersion, content_scripts: [] }),
    getURL: (p) => `chrome-extension://test/${p}`,
    getContexts: async () => [],
    onMessage: { addListener: (fn) => { if (!messageListener) messageListener = fn; (listenersOf.message = listenersOf.message || []).push(fn); }, removeListener: noop },
    onInstalled: ev('installed'), onStartup: ev('startup'),
    lastError: undefined,
  }),
  storage: withDefault({
    local: {
      async get(keys) {
        const list = Array.isArray(keys) ? keys : typeof keys === 'string' ? [keys] : Object.keys(storage);
        const o = {}; list.forEach((k) => { if (k in storage) o[k] = JSON.parse(JSON.stringify(storage[k])); }); return o;
      },
      async set(obj) { Object.assign(storage, JSON.parse(JSON.stringify(obj))); },
      async remove(keys) { [].concat(keys).forEach((k) => delete storage[k]); },
    },
    session: deep(), onChanged: ev('changed'),
  }),
  tabs: withDefault({
    create: async (o) => { opened.push(o.url); return { id: 900 + opened.length }; },
    update: async (id) => { updatedTabs.push(id); },
    query: async () => [], get: async () => { throw new Error('no tab'); },
    onRemoved: ev('x'), onUpdated: ev('x'), onCreated: ev('x'), onReplaced: ev('x'), onActivated: ev('x'),
  }),
  alarms: withDefault({ create: (name, o) => { alarms[name] = o; }, get: async () => null, clear: async () => {}, onAlarm: ev('alarm') }),
  action: withDefault({ setBadgeText: async ({ text }) => { badge.text = text; }, setBadgeBackgroundColor: async () => {} }),
  cookies: withDefault({ getAll: async () => [], remove: async () => null, getAllCookieStores: async () => [] }),
  browsingData: { remove: (_o, _t, cb) => cb && cb() },
});

const statusReports = [];
async function fakeFetch(url, opts = {}) {
  fetchLog.push(url);
  const json = (data, status = 200) => ({ ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data) });
  if (url.includes('/api/extension-release/version.json')) return json({ version: server.latest, minVersion: server.minVersion });
  if (url.includes('/installs/command/status')) { statusReports.push(JSON.parse(opts.body).state); return json({ success: true }); }
  if (url.includes('/api/extension-release/installs/command')) {
    check(opts.headers?.['X-Session-Id'] === 'sess-1' && url.includes('install_id=aaaaaaaa-1111'), 'poll sends the session and this browser\'s install id');
    return json({ success: true, forceUpdate: server.forceUpdate, targetVersion: server.targetVersion, requestedAt: server.requestedAt, minVersion: server.minVersion });
  }
  if (url.includes('/installs/report')) return json({ success: true });
  if (url.includes('/extension/usage-event')) return json({ success: true, data: { id: 1 } });
  return json({}, 404);
}

const ctx = vm.createContext({
  chrome, fetch: fakeFetch, console: { log: noop, info: noop, warn: noop, error: noop, debug: noop },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: noop, URL, URLSearchParams, TextEncoder, TextDecoder,
  AbortController, Blob, Response, DecompressionStream, atob, btoa, crypto: globalThis.crypto,
  navigator: { userAgent: 'Chrome/157', userAgentData: { brands: [], platform: 'Windows' } },
  WebSocket: function () { return { addEventListener: noop, send: noop, close: noop }; }, importScripts: noop,
});
ctx.self = ctx; ctx.globalThis = ctx;
for (const file of ['background-main.js', 'update-config.js', 'updater-core.js', 'background-updater.js']) {
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), ctx, { filename: file });
}
const settle = (ms = 60) => new Promise((r) => setTimeout(r, ms));
const send = (message) => new Promise((resolve) => {
  const result = messageListener(message, { tab: { id: 77, url: 'https://www.freepik.com/' } }, resolve);
  if (result !== true) setTimeout(() => resolve('(no response)'), 300);
});
const fireAlarm = async (name) => { listenersOf.alarm.at(-1)({ name }); await settle(); };   // the updater's alarm handler

(async () => {
  await settle();
  listenersOf.startup.at(-1)();                                   // the updater's startup handler
  await settle();
  // CHK-003 (round 10): every 5 minutes, first check spread over 1-5 minutes.
  const forcePoll = alarms.rmwForceUpdatePoll || {};
  check(forcePoll.periodInMinutes === 5 && forcePoll.delayInMinutes >= 1 && forcePoll.delayInMinutes <= 5,
    'a 5-minute force-update poll is scheduled, its first run spread out (no fleet-wide minute tick)');

  // ── nothing requested ──
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 0, 'no force request: nothing opens');

  // ── admin clicks "Force update" ──
  server = { ...server, forceUpdate: true, targetVersion: '0.1.93', requestedAt: '2026-11-19T11:29:00Z' };
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 1 && opened[0].includes('update.html?mode=force&target=0.1.93'), 'forced: the update page opens in front of the user (mode=force)');
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 1, 'not re-opened on every poll (at most every 10 minutes)');
  check(statusReports.filter((s) => s === 'waiting_user').length === 1,
    'the background itself reports "Waiting for user" (once), so the admin sees it even if the page was already open');
  server = { ...server, requestedAt: '2026-11-19T11:35:54Z' };     // the admin clicks Force update AGAIN, 6 minutes later
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 2, 'a new admin click shows the update page again at once (no 10-minute wait)');
  check(statusReports.filter((s) => s === 'waiting_user').length === 2, '...and reports "Waiting for user" for the new request');
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 2, 'the new request is not re-shown on every poll either');
  storage.rmw_update_prompted_v1.at -= 11 * 60 * 1000;            // 11 minutes later, still not updated
  await fireAlarm('rmwForceUpdatePoll');
  check(opened.length === 3, 'reopens after 10 minutes if the user closed it without updating');
  server = { ...server, forceUpdate: false, targetVersion: null };

  // ── minimum version ──
  const before = await send({ type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'freepik', hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/' });
  check(!before?.updateRequired, 'no minimum set: auto-fill is not blocked');
  server.minVersion = '0.1.93';
  await fireAlarm('rmwExtensionUpdateCheck');
  check(badge.text === '!', 'below the minimum: red "!" badge on the extension icon');
  check(opened.some((u) => u.includes('mode=required&target=0.1.93')), 'below the minimum: the update page opens (mode=required)');
  const cred = await send({ type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'freepik', hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/' });
  check(cred?.ok === false && cred.updateRequired === true && /update required/i.test(cred.error), `auto-fill blocked: "${cred?.error}"`);
  const launch = await send({ type: 'TOOL_HUB_GET_LAUNCH_STATE', toolSlug: 'freepik', hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/' });
  check(launch?.authorized === false && launch.updateRequired === true, 'tool page authorisation blocked');
  const activate = await send({ type: 'TOOL_HUB_ACTIVATE_LAUNCH', toolSlug: 'freepik', extensionTicket: 'x' });
  check(activate?.updateRequired === true, 'dashboard launch activation blocked');
  const usage = await send({ type: 'TOOL_HUB_REPORT_USAGE_EVENT', toolSlug: 'freepik', eventId: 'e1', hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/' });
  check(!usage?.updateRequired, 'usage tracking is NOT blocked (capture keeps working)');

  // Service worker restarts: the block must survive it.
  ctx.rmwUpdateRequired = null;                                   // memory is gone after a restart
  await vm.runInContext('rmwRestoreRequiredState()', ctx);       // what the background runs when it wakes
  await settle();
  const afterRestart = await send({ type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'freepik' });
  check(afterRestart?.updateRequired === true, 'the block survives a service-worker restart (restored from storage)');

  // ── the user updates to 0.1.93 ──
  manifestVersion = '0.1.93';
  await fireAlarm('rmwExtensionUpdateCheck');
  const unblocked = await send({ type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'freepik', hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/' });
  check(!unblocked?.updateRequired && !('rmw_update_required_v1' in storage), 'after updating to the minimum, auto-fill works again');

  // ── admin removes the minimum while someone is still old ──
  manifestVersion = '0.1.92';
  server.minVersion = '0.1.93';
  await fireAlarm('rmwExtensionUpdateCheck');
  server.minVersion = null;
  await fireAlarm('rmwExtensionUpdateCheck');
  const lifted = await send({ type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'freepik' });
  check(!lifted?.updateRequired, 'admin removes the minimum: the block lifts on the next check');

  console.log(failures ? `\n${failures} check(s) failed` : '\nall force-update checks passed');
  process.exit(failures ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
