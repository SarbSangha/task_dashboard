// The dashboard can tell the extension is installed (Settings -> Browser
// Extension): the REAL content-dashboard.js marks <html data-rmw-extension-version>
// and answers the page's ping - but only on dashboard pages.
// Run: node tests/presence_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

let failures = 0;
const check = (cond, msg) => { console.log(`${cond ? 'ok' : 'FAIL'} - ${msg}`); if (!cond) failures += 1; };
const SRC = fs.readFileSync(path.join(__dirname, '..', 'content-dashboard.js'), 'utf8');
const noop = () => {};

function load(hostname, protocol = 'https:') {
  const posted = [];
  const listeners = {};
  const html = { dataset: {} };
  const win = {
    location: { hostname, protocol, origin: `${protocol}//${hostname}` },
    addEventListener: (type, fn) => { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener: noop, dispatchEvent: noop,
    postMessage: (data) => posted.push(data),
    setInterval: () => 0, setTimeout: () => 0, localStorage: { getItem: () => null }, sessionStorage: { getItem: () => null },
  };
  const ctx = vm.createContext({
    window: win, document: { documentElement: html, addEventListener: noop, hidden: false, cookie: '' },
    chrome: new Proxy({
      runtime: { getManifest: () => ({ name: 'RMW Tool Hub Auto Login', version: '0.1.96' }), sendMessage: noop, onMessage: { addListener: noop }, lastError: undefined },
      storage: { local: { get: async () => ({}), set: async () => {}, remove: async () => {} } },
    }, { get: (t, p) => t[p] || {} }),
    console: { log: noop, warn: noop, error: noop, debug: noop }, URL, CustomEvent: function CustomEvent() {}, Promise, setTimeout: () => 0,
    localStorage: { getItem: () => null }, sessionStorage: { getItem: () => null },
  });
  ctx.self = ctx;
  vm.runInContext(SRC, ctx, { filename: 'content-dashboard.js' });
  const ping = () => (listeners.message || []).forEach((fn) => fn({
    source: win, origin: win.location.origin, data: { source: 'rmw-tool-hub-page', type: 'RMW_EXTENSION_PING' } }));
  return { html, posted, ping };
}

const dash = load('dashboard.ritzmediaworld.in');
check(dash.html.dataset.rmwExtensionVersion === '0.1.96', 'dashboard page: <html> is marked with the installed version on load');
check(dash.posted.some((m) => m.type === 'RMW_EXTENSION_PONG' && m.version === '0.1.96'), 'dashboard page: announces itself on load');
dash.posted.length = 0;
dash.ping();
check(dash.posted.length === 1 && dash.posted[0].source === 'rmw-tool-hub-extension' && dash.posted[0].version === '0.1.96',
  'dashboard page: answers the Settings panel\'s ping with its version');

const other = load('example.com');
check(!other.html.dataset.rmwExtensionVersion && !other.posted.some((m) => m.type === 'RMW_EXTENSION_PONG'),
  'any other website: reveals nothing (no marker, no answer)');
other.ping();
check(!other.posted.some((m) => m.type === 'RMW_EXTENSION_PONG'), 'any other website: ignores the ping');

// SEC-001: free hosting suffixes and wildcard subdomains are no longer "the dashboard".
for (const host of ['evil.workers.dev', 'evil.onrender.com', 'anything.ritzmediaworld.in']) {
  const page = load(host);
  page.ping();
  check(!page.html.dataset.rmwExtensionVersion && !page.posted.some((m) => m.type === 'RMW_EXTENSION_PONG'),
    `look-alike host ${host}: not treated as the dashboard`);
}
const plainHttp = load('dashboard.ritzmediaworld.in', 'http:');
check(!plainHttp.html.dataset.rmwExtensionVersion, 'dashboard over plain http: not trusted (https only for public hosts)');
const local = load('localhost', 'http:');
check(local.html.dataset.rmwExtensionVersion === '0.1.96', 'localhost over http: still trusted for local development');

console.log(failures ? `\n${failures} check(s) failed` : '\nall presence checks passed');
process.exit(failures ? 1 : 0);
