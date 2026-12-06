// SEC-001 regression: a look-alike page (*.workers.dev, *.onrender.com, a
// plain-http copy) must never become the extension's API server or receive
// the dashboard session cookie. Loads the REAL background-main.js with a
// stubbed chrome API. Run: node tests/dashboard_origin_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '..');
let failures = 0;
function check(cond, msg) {
  if (cond) console.log('ok -', msg);
  else { failures += 1; console.log('FAIL -', msg); }
}

const DASHBOARD = 'https://dashboard.ritzmediaworld.in';
const storage = { apiBase: DASHBOARD, sessionToken: 'real-token' };
const cookieReads = [];
let messageListener = null;
const noopEvent = { addListener() {}, removeListener() {}, hasListener: () => false };

function deepNoop() {
  return new Proxy(function () { return Promise.resolve(undefined); }, {
    get(target, prop) {
      if (prop === 'then') return undefined;
      if (prop === 'addListener' || prop === 'removeListener') return () => {};
      if (prop === 'hasListener') return () => false;
      return deepNoop();
    },
    apply() { return Promise.resolve(undefined); },
  });
}
const withDefault = (obj) => new Proxy(obj, { get: (t, p) => (p in t ? t[p] : deepNoop()) });

const chromeStub = withDefault({
  runtime: withDefault({
    onMessage: { addListener(fn) { messageListener = fn; }, removeListener() {} },
    lastError: undefined,
    id: 'test-ext',
    getManifest: () => ({ version: 'test' }),
  }),
  storage: {
    local: {
      async get(keys) {
        const list = Array.isArray(keys) ? keys : (typeof keys === 'string' ? [keys] : Object.keys(storage));
        const out = {};
        list.forEach((k) => { if (k in storage) out[k] = JSON.parse(JSON.stringify(storage[k])); });
        return out;
      },
      async set(obj) { Object.assign(storage, JSON.parse(JSON.stringify(obj))); },
      async remove(keys) { [].concat(keys).forEach((k) => delete storage[k]); },
    },
    session: deepNoop(),
    onChanged: noopEvent,
  },
  // The real HttpOnly session cookie lives on the dashboard host only.
  cookies: withDefault({
    async get({ url, name }) {
      cookieReads.push(url);
      return url.startsWith(`${DASHBOARD}/`) && name === 'session_id' ? { value: 'real-token' } : null;
    },
    async getAll() { return []; },
    async remove() { return null; },
  }),
  tabs: withDefault({ async get() { throw new Error('no tab'); }, async query() { return []; },
    onRemoved: noopEvent, onUpdated: noopEvent, onCreated: noopEvent, onReplaced: noopEvent, onActivated: noopEvent }),
  alarms: withDefault({ async get() { return null; }, async create() {}, async clear() {}, onAlarm: noopEvent }),
});

const context = vm.createContext({
  chrome: chromeStub,
  fetch: async () => ({ ok: false, status: 404, headers: { get: () => null }, json: async () => ({}), text: async () => '' }),
  console: { log() {}, info() {}, warn() {}, error() {}, debug() {} },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  URL, URLSearchParams, TextEncoder, TextDecoder, AbortController, Blob,
  atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  crypto: globalThis.crypto,
  WebSocket: function () { return { addEventListener() {}, send() {}, close() {} }; },
  navigator: { userAgent: 'node' },
  self: {},
  importScripts() {},
});
context.self = context;
context.globalThis = context;
vm.runInContext(fs.readFileSync(path.join(ROOT, 'background-main.js'), 'utf8'), context, { filename: 'background-main.js' });

function send(message, senderUrl) {
  return new Promise((resolve) => {
    messageListener(message, { url: senderUrl, tab: { id: 7, url: senderUrl } }, resolve);
  });
}

(async () => {
  // 1. Pure allow-list checks.
  const allowed = (u) => context.isAllowedDashboardUrl(u);
  check(allowed(`${DASHBOARD}/workspace`), 'real dashboard (https) is allowed');
  check(allowed('https://dashboard.ritzmediaworld.com/'), '.com dashboard is allowed');
  check(allowed('http://localhost:5173/'), 'localhost over http is allowed (local development)');
  check(!allowed('https://evil.workers.dev/'), '*.workers.dev page is NOT allowed');
  check(!allowed('https://evil.onrender.com/'), '*.onrender.com page is NOT allowed');
  check(!allowed('https://tools.ritzmediaworld.in/'), 'other ritzmediaworld.in subdomains are NOT allowed');
  check(!allowed('http://dashboard.ritzmediaworld.in/'), 'dashboard over plain http is NOT allowed');
  check(!allowed('https://dashboard.ritzmediaworld.in.evil.com/'), 'suffix trick host is NOT allowed');
  check(!allowed('http://192.168.1.15/') && !allowed('https://192.168.1.15/'), 'office LAN IP 192.168.1.15 is NOT allowed (SEC-004)');
  check(allowed('http://127.0.0.1:8000/'), '127.0.0.1 is still allowed (this computer only)');

  // 2. An attacker page cannot sync auth at all.
  const evil = 'https://evil.workers.dev';
  cookieReads.length = 0;
  const r1 = await send({ type: 'TOOL_HUB_SYNC_AUTH_CONTEXT', apiBase: evil, dashboardUrl: `${evil}/`, sessionToken: '', allowApiBaseSwitch: true }, `${evil}/`);
  check(r1 && r1.ok === false, 'auth sync from *.workers.dev is refused');
  check(storage.apiBase === DASHBOARD, 'apiBase is unchanged after the attacker page');
  check(cookieReads.length === 0, 'no cookie is read for the attacker page');

  // 3. Even a message that claims a foreign apiBase from the real dashboard never stores it.
  cookieReads.length = 0;
  const r2 = await send({ type: 'TOOL_HUB_SYNC_AUTH_CONTEXT', apiBase: evil, dashboardUrl: `${DASHBOARD}/`, sessionToken: '', allowApiBaseSwitch: true }, `${DASHBOARD}/`);
  check(r2 && r2.ok === true && r2.apiBase === DASHBOARD, 'foreign apiBase in the message falls back to the real dashboard');
  check(storage.apiBase === DASHBOARD, 'stored apiBase stays the real dashboard');
  check(cookieReads.every((u) => u.startsWith(`${DASHBOARD}/`)), 'cookies are only read for the dashboard host');

  // 4. A poisoned value left by an older build is cleaned up.
  storage.apiBase = evil;
  storage.sessionToken = 'leaked-token';
  storage.sessionTokenByApiBase = { [evil]: 'leaked-token', [DASHBOARD]: 'real-token' };
  await context.sanitizeStoredApiBase();
  check(storage.apiBase === DASHBOARD, 'startup clean-up resets a foreign stored apiBase');
  check(!('sessionToken' in storage), 'startup clean-up drops the token that may have leaked');
  check(!(evil in storage.sessionTokenByApiBase) && storage.sessionTokenByApiBase[DASHBOARD] === 'real-token',
    'startup clean-up keeps only allow-listed per-server tokens');

  storage.apiBase = evil;
  const settings = await context.getSettings();
  check(settings.apiBase === DASHBOARD, 'getSettings never returns a foreign apiBase');

  console.log(failures ? `\n${failures} check(s) failed` : '\nall dashboard-origin checks passed');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
