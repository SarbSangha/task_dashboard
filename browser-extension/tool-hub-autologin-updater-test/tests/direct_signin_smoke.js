// Direct sign-in exception: loads the REAL background-main.js +
// background-direct-signin.js with a stubbed chrome/fetch, then drives
// TOOL_HUB_GET_LAUNCH_STATE exactly as a tool page's content script does.
// Run: node tests/direct_signin_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '..');
let failures = 0;
function check(cond, msg) {
  if (cond) console.log('ok -', msg);
  else { failures += 1; console.log('FAIL -', msg); }
}

// ---- chrome stub ---------------------------------------------------------
// apiBase must be an allow-listed dashboard origin (SEC-001); any other stored
// value is reset by getSettings.
const storage = { sessionToken: 'sess-123', apiBase: 'https://dashboard.ritzmediaworld.in' };
const tabs = {}; // id -> { id, url }
let messageListener = null;
const consoleLines = [];
const browsingDataCleared = [];
const noopEvent = { addListener() {}, removeListener() {}, hasListener: () => false };

function deepNoop() {
  // Any unknown chrome API: an event-like object / callable returning a resolved promise.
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

const chromeStub = new Proxy({
  runtime: new Proxy({
    onMessage: { addListener(fn) { messageListener = fn; }, removeListener() {} },
    lastError: undefined,
    id: 'test-ext',
    getManifest: () => ({ version: 'test' }),
  }, { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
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
  tabs: new Proxy({
    async get(id) { if (!tabs[id]) throw new Error('no tab'); return tabs[id]; },
    async query() { return Object.values(tabs); },
    onRemoved: noopEvent,
    onUpdated: noopEvent,
    onCreated: noopEvent,
    onReplaced: noopEvent,
    onActivated: noopEvent,
  }, { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
  cookies: new Proxy({ async getAll() { return []; }, async remove() { return null; } },
    { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
  browsingData: { remove(_options, _types, callback) { browsingDataCleared.push(_options); callback && callback(); } },
  alarms: new Proxy({ async get() { return null; }, async create() {}, async clear() {}, onAlarm: noopEvent },
    { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
}, { get: (t, p) => (p in t ? t[p] : deepNoop()) });

// ---- backend stub --------------------------------------------------------
const grants = new Set(); // backend tool slugs this user may sign in to directly
const calls = [];
let launchCounter = 0;
let launchCredentialId = 7; // the saved login the backend picks for a direct sign-in
function b64url(obj) { return Buffer.from(JSON.stringify(obj)).toString('base64url'); }
async function fetchStub(url, options = {}) {
  const body = options.body ? JSON.parse(options.body) : {};
  calls.push({ url, body, headers: options.headers || {} });
  const json = (status, data) => ({ ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data) });
  if (url.endsWith('/api/it-tools/direct-signin/extension/check')) {
    return json(200, { success: true, allowed: grants.has(body.tool_slug) });
  }
  if (url.endsWith('/api/it-tools/direct-signin/extension/launch')) {
    if (!grants.has(body.tool_slug)) return json(403, { detail: 'Launch this tool from the dashboard before auto-fill can run' });
    launchCounter += 1;
    const now = Math.floor(Date.now() / 1000);
    return json(200, {
      success: true,
      toolSlug: body.tool_slug,
      credentialId: launchCredentialId,
      extensionTicket: `${b64url({ kind: 'extension_autofill', toolId: 10, userId: 2, iat: now, exp: now + 1200, n: launchCounter })}.sig`,
      extensionTicketExpiresAt: now + 1200,
      usageTrackingTicket: `${b64url({ kind: 'tool_usage_tracking', toolId: 10, userId: 2, iat: now, exp: now + 86400 })}.sig`,
      usageTrackingTicketExpiresAt: now + 86400,
      serverTime: now,
    });
  }
  if (url.endsWith('/api/it-tools/extension/usage-event') || url.endsWith('/extension/freepik/balance')) {
    return json(200, { success: true });
  }
  if (url.endsWith('/api/it-tools/extension/credential')) {
    return json(200, { success: true, credential: { loginIdentifier: 'shared@example.test', password: 'pw' } });
  }
  return json(404, {});
}

// ---- load the real scripts ----------------------------------------------
const context = vm.createContext({
  chrome: chromeStub,
  fetch: fetchStub,
  console: Object.fromEntries(['log', 'info', 'warn', 'error', 'debug'].map((level) => [level, (...args) => {
    consoleLines.push(args.map((a) => { try { return typeof a === 'string' ? a : JSON.stringify(a); } catch { return String(a); } }).join(' '));
  }])),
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
// Same order as background.js: capture modules, then main, then direct sign-in.
for (const file of ['background-freepik-capture.js', 'background-main.js', 'background-direct-signin.js']) {
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), context, { filename: file });
}

function getLaunchState(tabId, toolSlug, pageUrl) {
  tabs[tabId] = { id: tabId, url: pageUrl };
  return new Promise((resolve) => {
    messageListener(
      { type: 'TOOL_HUB_GET_LAUNCH_STATE', toolSlug, hostname: new URL(pageUrl).hostname, pageUrl },
      { tab: { id: tabId, url: pageUrl, incognito: false } },
      resolve,
    );
  });
}
const launchCalls = () => calls.filter((c) => c.url.endsWith('/extension/launch')).length;
const checkCalls = () => calls.filter((c) => c.url.endsWith('/extension/check')).length;

(async () => {
  check(typeof messageListener === 'function', 'background-main.js registered its message listener');

  // 1. No grant: unchanged behaviour (not authorized), and the "no" is cached.
  let res = await getLaunchState(101, 'freepik', 'https://www.freepik.com/');
  check(res.ok && res.authorized === false, 'no grant: direct visit stays unauthorized (current behaviour)');
  check(launchCalls() === 1, 'no grant: backend asked once');
  res = await getLaunchState(102, 'freepik', 'https://www.freepik.com/pricing');
  check(res.authorized === false && launchCalls() === 1, 'no grant: negative answer cached (no repeat backend call)');

  // 2. OAuth/login pages of other providers never trigger it.
  const before = calls.length;
  res = await getLaunchState(103, 'elevenlabs', 'https://accounts.google.com/v3/signin');
  check(res.authorized === false && calls.length === before, 'accounts.google.com never triggers direct sign-in');

  // 3. Granted: a direct visit becomes an ordinary authorized root launch.
  grants.add('elevenlabs');
  res = await getLaunchState(201, 'elevenlabs', 'https://elevenlabs.io/app/sign-in');
  check(res.ok && res.authorized === true, 'granted: direct visit is authorized');
  const map = storage.activeExtensionTabLaunches || {};
  const rec = map['201'];
  check(rec && rec.ticket && rec.usageTrackingTicket, 'launch record has extension + usage-tracking tickets (capture works as usual)');
  check(rec && rec.isRootLaunch === true, 'launch is a root launch (session cleared on close, same as dashboard)');
  check((storage.rmw_root_session_tabs_v1 || {})['201'] === 'elevenlabs',
    'tab registered for clear-session-on-close, same as dashboard');
  check(browsingDataCleared.length === 1, 'fresh-launch Google session clear ran, same as dashboard');
  check(calls.at(-1).headers['X-Session-Id'] === 'sess-123', 'request authenticated with the dashboard session');
  check(calls.at(-1).body.tool_slug === 'elevenlabs', 'backend slug sent');

  // 3b. The content script's credential request now goes through, with the minted ticket.
  const cred = await new Promise((resolve) => messageListener(
    { type: 'TOOL_HUB_GET_CREDENTIAL', toolSlug: 'elevenlabs', hostname: 'elevenlabs.io', pageUrl: 'https://elevenlabs.io/app/sign-in' },
    { tab: { id: 201, url: 'https://elevenlabs.io/app/sign-in' } },
    resolve,
  ));
  const credCall = calls.filter((c) => c.url.endsWith('/extension/credential')).at(-1);
  check(cred.ok === true && credCall && credCall.body.extension_ticket === rec.ticket,
    'granted: credential fill request succeeds with the direct sign-in ticket');

  // 4. Page reload of the same tab: existing launch reused, no new mint.
  const mintedSoFar = launchCalls();
  res = await getLaunchState(201, 'elevenlabs', 'https://elevenlabs.io/app/home');
  check(res.authorized === true && launchCalls() === mintedSoFar, 'reload: existing launch reused, nothing re-minted');

  // 5. Second tab typed directly while the first is open: shares the session.
  res = await getLaunchState(202, 'elevenlabs', 'https://elevenlabs.io/app/speech-synthesis');
  const map2 = storage.activeExtensionTabLaunches || {};
  check(res.authorized === true && launchCalls() === mintedSoFar && checkCalls() === 1,
    'second tab: grant re-checked, sibling launch shared (no fresh session wipe)');
  check(map2['202'] && map2['202'].ticket === map2['201'].ticket && map2['202'].isRootLaunch === false,
    'second tab holds a non-root copy of the first tab\'s launch');

  // 6. Grant revoked: new tabs are refused again.
  grants.delete('elevenlabs');
  delete tabs[201]; delete tabs[202];
  res = await getLaunchState(301, 'elevenlabs', 'https://elevenlabs.io/');
  check(res.authorized === false, 'after revoke: new direct visit refused');

  // 7. Kling: extension slug kling-ai -> backend slug kling.
  grants.add('kling');
  res = await getLaunchState(401, 'kling-ai', 'https://app.klingai.com/global/');
  check(res.authorized === true && calls.at(-1).body.tool_slug === 'kling', 'kling-ai maps to backend slug kling');

  // 8. CAPTURE on a direct sign-in tab: the page itself has NO ticket in its
  //    URL/storage (that only comes from a dashboard launch URL), so every
  //    capture path must pick the usage ticket up from the tab's launch record.
  const klingRec = (storage.activeExtensionTabLaunches || {})['401'];
  const usageEvent = await new Promise((resolve) => messageListener(
    {
      type: 'TOOL_HUB_REPORT_USAGE_EVENT', eventId: 'evt-1', toolSlug: 'kling-ai',
      hostname: 'app.klingai.com', pageUrl: 'https://app.klingai.com/global/',
      usageTicket: '', extensionTicket: '', eventType: 'generation', status: 'completed',
    },
    { tab: { id: 401, url: 'https://app.klingai.com/global/' } },
    resolve,
  ));
  const usageCall = calls.filter((c) => c.url.endsWith('/extension/usage-event')).at(-1);
  check(usageCall && usageCall.body.usage_ticket === klingRec.usageTrackingTicket && usageCall.body.extension_ticket === klingRec.ticket,
    'capture (Kling usage event): sent with the direct sign-in usage ticket even though the page has none');
  check(usageEvent && usageEvent.ok !== false, 'capture (Kling usage event): background accepted it');

  vm.runInContext('directSigninDeniedUntil.clear()', context);
  grants.add('freepik');
  res = await getLaunchState(501, 'freepik', 'https://www.freepik.com/pikaso');
  check(res.authorized === true, 'granted Freepik: direct visit authorized');
  const fpRec = (storage.activeExtensionTabLaunches || {})['501'];

  await context.handleFreepikBalanceMessage(
    { hostname: 'www.freepik.com', pageUrl: 'https://www.freepik.com/pikaso', wallet: { credits: 120 } }, 501, 0);
  const balCall = calls.filter((c) => c.url.endsWith('/extension/freepik/balance')).at(-1);
  check(balCall && balCall.body.usage_ticket === fpRec.usageTrackingTicket,
    'capture (Freepik credit balance): uses the direct sign-in usage ticket');

  const before8 = JSON.stringify(storage);
  await context.handleFreepikCaptureEventMessage(
    { event: { event_type: 'generation_completed', client_event_id: 'fp-1' } }, 501, 0);
  check(JSON.stringify(storage) !== before8 && JSON.stringify(storage).includes(fpRec.usageTrackingTicket),
    'capture (Freepik generation event): queued with the direct sign-in usage ticket');

  await context.handleFreepikFetchMyActiveTasksMessage({}, 501, 0).catch(() => null);
  const tasksCall = calls.filter((c) => c.url.includes('/api/tasks/my-active')).at(-1);
  // LEAK-009 (round 10): tickets go in headers, never in the URL (access logs).
  check(tasksCall && tasksCall.headers['X-Usage-Ticket'] === fpRec.usageTrackingTicket
    && !new URL(tasksCall.url).searchParams.has('usage_ticket') && !new URL(tasksCall.url).searchParams.has('extension_ticket'),
    'task/client picker before generating: authorized with the direct sign-in tickets (in headers, not the URL)');

  // 8b. Browser restore: 3 tabs of a GRANTED tool load at the same moment.
  vm.runInContext('directSigninDeniedUntil.clear()', context);
  grants.add('epidemic-sound');
  const mintsBefore = launchCalls();
  const wipesBefore = browsingDataCleared.length;
  const restore = await Promise.all([701, 702, 703].map((id) => getLaunchState(id, 'epidemic-sound', 'https://www.epidemicsound.com/')));
  const launchMap = storage.activeExtensionTabLaunches || {};
  check(restore.every((r) => r.authorized === true), 'restore: all 3 simultaneous tabs authorized');
  check(launchCalls() - mintsBefore === 1, `restore: exactly ONE launch minted for 3 simultaneous tabs (${launchCalls() - mintsBefore})`);
  check(browsingDataCleared.length - wipesBefore === 1, 'restore: session cleared once, not 3 times (tabs don\'t sign each other out)');
  check(new Set([701, 702, 703].map((id) => launchMap[id]?.ticket)).size === 1
    && [701, 702, 703].filter((id) => launchMap[id]?.isRootLaunch).length === 1,
  'restore: one root launch, the other two tabs share it');
  check(vm.runInContext('directSigninToolQueue.size', context) === 0, 'per-tool queue drained (no leak)');
  grants.delete('epidemic-sound');

  // 9. LEAKS: in-flight map drained, negative cache bounded, no secrets in logs.
  const inflightSize = () => vm.runInContext('directSigninInFlight.size', context);
  const deniedSize = () => vm.runInContext('directSigninDeniedUntil.size', context);
  check(inflightSize() === 0, 'no in-flight direct sign-in requests left behind');
  vm.runInContext('directSigninDeniedUntil.clear()', context);
  const slugs = ['behance', 'canva', 'claude', 'enhancor', 'envato', 'genspark', 'grammarly', 'higgsfield', 'heygen', 'pinterest', 'suno', 'splice', 'semrush', 'figma'];
  const hosts = { behance: 'www.behance.net', canva: 'www.canva.com', claude: 'claude.ai', enhancor: 'app.enhancor.ai', envato: 'elements.envato.com', genspark: 'www.genspark.ai', grammarly: 'app.grammarly.com', higgsfield: 'higgsfield.ai', heygen: 'app.heygen.com', pinterest: 'www.pinterest.com', suno: 'suno.com', splice: 'splice.com', semrush: 'www.semrush.com', figma: 'www.figma.com' };
  const before9 = launchCalls();
  let tab = 9000;
  const burst = [];
  for (let round = 0; round < 20; round += 1) {
    for (const slug of slugs) {
      tab += 1;
      burst.push(getLaunchState(tab, slug, `https://${hosts[slug]}/`));
    }
  }
  const burstResults = await Promise.all(burst);
  check(burstResults.every((r) => r.ok && r.authorized === false), '280 unauthorised direct visits across 14 tools: all refused');
  check(inflightSize() === 0, 'in-flight map drained after a 280-request burst (no leak)');
  check(deniedSize() <= slugs.length, `"no exception" cache bounded by tool count (${deniedSize()} entries for 280 visits)`);
  check(launchCalls() - before9 <= slugs.length, `backend asked at most once per tool during the burst (${launchCalls() - before9} calls, not 280)`);
  const allTickets = Object.values(storage.activeExtensionTabLaunches || {}).flatMap((l) => [l.ticket, l.usageTrackingTicket]).filter(Boolean);
  const logBlob = consoleLines.join('\n');
  check(allTickets.length > 0 && allTickets.every((t) => !logBlob.includes(t)), `no launch/usage ticket printed to the console (${consoleLines.length} lines scanned)`);
  check(!logBlob.includes('shared@example.test') && !logBlob.includes('"password":"pw"'), 'no credential printed to the console');

  // ---- 2026-11-24: Figma signed out by a "fresh session" on a Figma Make tab ----
  // A direct sign-in launch for the SAME login that already owns this
  // browser's Figma session must keep it (launch arrives prepared, so the
  // content script skips its wipe); a different login still starts fresh.
  grants.add('figma');
  vm.runInContext('directSigninDeniedUntil.clear()', context);
  storage.activeExtensionTabLaunches = {};
  await vm.runInContext("rememberOwnedToolSession('figma', 7)", context);
  const reuse = await getLaunchState(13001, 'figma', 'https://www.figma.com/make/abc');
  check(reuse.ok && reuse.authorized && reuse.prepared === true, 'same login already signed in: new launch reuses the session (prepared, no wipe)');

  storage.activeExtensionTabLaunches = {};
  vm.runInContext('directSigninDeniedUntil.clear()', context);
  launchCredentialId = 8;
  const other = await getLaunchState(13002, 'figma', 'https://www.figma.com/files/recents');
  check(other.ok && other.authorized && other.prepared === false, 'a different login still gets a fresh session');
  launchCredentialId = 7;

  await vm.runInContext("clearToolSession('figma', { reason: 'test' })", context);
  check(!(storage.rmw_owned_tool_sessions || {}).figma, 'a session wipe forgets which login owned it');
  storage.activeExtensionTabLaunches = {};
  vm.runInContext('directSigninDeniedUntil.clear()', context);
  const afterWipe = await getLaunchState(13003, 'figma', 'https://www.figma.com/files/recents');
  check(afterWipe.ok && afterWipe.authorized && afterWipe.prepared === false, 'after a wipe the next launch starts fresh again');

  // A signed-in tab's pass survives a night's sleep / an extension update.
  const extended = await vm.runInContext("extendActiveLaunch(13003, 'figma')", context);
  const pass = storage.activeExtensionTabLaunches['13003'];
  check(extended && pass.expiresAt - Date.now() > 3 * 24 * 3600 * 1000, 'signed-in pass renewed for days, not hours');

  console.log(failures ? `\n${failures} check(s) failed` : '\nall direct sign-in extension checks passed');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
