// Kling's Credit Details ledger (what each generation really cost) no longer
// waits for someone to open Credit Details: content-kling-network.js reads it
// itself once a Kling page has loaded the balance. Run:
//   node tests/kling_ledger_refresh_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const SRC = path.join(__dirname, '..', 'content-kling-network.js');
const API = 'https://api-app-global.klingai.com';
const BALANCE = { status: 200, data: { total: 4250, points: [{ orderId: 'o1', balance: 425000 }], tickets: [] } };
const LEDGER = {
  status: 200,
  data: {
    list: [
      { taskId: '325852130530118', amount: -2500, createTime: 1793881048000, taskType: 'm2v_img2video_hq', type: 'consume' },
      { taskId: '325852000000001', amount: -5000, createTime: 1793881050000, type: 'consume' },
    ],
  },
};

function load() {
  const posted = [];
  const fetched = [];
  const listeners = {};
  const storage = {};
  const fetchStub = async (url, init) => {
    const href = String(url);
    fetched.push({ url: href, credentials: init && init.credentials, method: (init && init.method) || 'GET' });
    const body = JSON.stringify(/pointAndTicket/.test(href) ? BALANCE : /\/api\/account\/trade/.test(href) ? LEDGER : { status: 200, data: {} });
    const make = () => ({ ok: true, status: 200, url: href, headers: { get: () => 'application/json' }, text: async () => body, json: async () => JSON.parse(body) });
    return { ...make(), clone: make };
  };
  const windowStub = {
    location: { href: 'https://app.klingai.com/global/', origin: 'https://app.klingai.com', hostname: 'app.klingai.com' },
    postMessage: (msg) => posted.push(msg),
    addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    fetch: fetchStub,
    setTimeout, clearTimeout,
  };
  windowStub.window = windowStub;
  class XMLHttpRequestStub { open() {} send() {} setRequestHeader() {} addEventListener() {} }
  const sandbox = {
    window: windowStub, location: windowStub.location,
    document: { addEventListener: () => {}, readyState: 'complete', documentElement: {}, querySelectorAll: () => [], visibilityState: 'visible' },
    localStorage: { getItem: (k) => (k in storage ? storage[k] : null), setItem: (k, v) => { storage[k] = String(v); } },
    navigator: { userAgent: 'harness' }, XMLHttpRequest: XMLHttpRequestStub, WebSocket: class {}, EventSource: class {},
    MediaSource: undefined, URL, URLSearchParams, FormData: class {}, Blob: class {}, ArrayBuffer, WeakMap, Map, Set, Promise,
    JSON, Math, Date, Object, Array, Number, String, Boolean, Error, RegExp, TextDecoder, isNaN, parseInt, parseFloat,
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {}, console: { debug() {}, log() {}, warn() {}, error() {} },
  };
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(SRC, 'utf8'), sandbox, { filename: SRC });
  return {
    win: windowStub, posted, fetched, storage,
    request(reason) {
      for (const fn of listeners.message || []) {
        fn({ source: windowStub, origin: windowStub.location.origin, data: { source: 'rmw-kling-content-telemetry', type: 'KLING_REQUEST_TRADE_HISTORY', payload: { reason } } });
      }
    },
    ledgerMessages: () => posted.filter((m) => m && m.type === 'KLING_TRADE_HISTORY').map((m) => m.payload),
    tradeCalls: () => fetched.filter((f) => /\/api\/account\/trade/.test(f.url)),
  };
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let fails = 0;
  const check = (name, cond, extra) => {
    console.log((cond ? 'PASS  ' : 'FAIL  ') + name);
    if (!cond) { fails += 1; if (extra !== undefined) console.log('      ', JSON.stringify(extra).slice(0, 500)); }
  };

  // A Kling page loads its balance (as every page does).
  const h = load();
  await wait(1000);
  check('nothing is asked before Kling itself has loaded the balance', h.tradeCalls().length === 0, h.fetched);
  await h.win.fetch(`${API}/api/account/pointAndTicket?caver=2&scope=PERSONAL`, { method: 'GET' });
  await wait(3300);
  const calls = h.tradeCalls();
  check('about 3s after the balance loads, Credit Details is read without opening it', calls.length === 1, h.fetched);
  if (calls[0]) {
    const u = new URL(calls[0].url);
    check('same API host and session params as the balance call, page 1, 50 rows, signed-in cookies',
      u.origin === API && u.pathname === '/api/account/trade' && u.searchParams.get('caver') === '2'
        && u.searchParams.get('page') === '1' && u.searchParams.get('pageSize') === '50'
        && !u.searchParams.has('scope') && calls[0].credentials === 'include', calls[0]);
  }
  const ledger = h.ledgerMessages().find((m) => m.source === 'trade_history_refresh');
  check('its charges go to the same ledger pipeline (task id + amount)',
    ledger && ledger.rows.length === 2 && ledger.rows[0].taskId === '325852130530118' && ledger.rows[0].amount === -2500, ledger);

  h.request('usage_reported');
  await wait(50);
  check('asked again within a minute -> skipped (no hammering Kling)', h.tradeCalls().length === 1, h.tradeCalls());

  // A plain Kling page: only ordinary /api/ calls, no balance, no Credit Details.
  const h3 = load();
  await h3.win.fetch(`${API}/api/user/profile?caver=2`, { method: 'GET' });
  await wait(3400);
  const balanceCall = h3.fetched.find((f) => /pointAndTicket/.test(f.url));
  check('with only the tool open, the balance is fetched itself (same API host)',
    balanceCall && new URL(balanceCall.url).origin === API && balanceCall.credentials === 'include', h3.fetched);
  const balanceMsg = h3.posted.find((m) => m && m.type === 'KLING_POINT_BALANCE');
  check('...and forwarded as credits left (4250)', balanceMsg && balanceMsg.payload.data.total === 4250, balanceMsg);
  check('...and Credit Details is read right after', h3.tradeCalls().length === 1 && h3.ledgerMessages().some((m) => m.rows.length === 2),
    h3.fetched.map((f) => f.url));

  // Someone opens Credit Details: that exact request is remembered and used from then on.
  const h2 = load();
  await h2.win.fetch(`${API}/api/account/trade?caver=2&tradeType=consume&pageNum=3&size=20`, { method: 'GET' });
  await wait(30);
  const saved = JSON.parse(h2.storage.rmw_kling_trade_request_v1 || 'null');
  check('the page\'s own Credit Details request is remembered', saved && saved.path === '/api/account/trade'
    && saved.params.some(([k, v]) => k === 'tradeType' && v === 'consume'), saved);
  await h2.win.fetch(`${API}/api/account/pointAndTicket?caver=2`, { method: 'GET' });
  await wait(3300);
  const replay = h2.tradeCalls().map((c) => new URL(c.url)).find((u) => u.searchParams.get('pageNum') === '1');
  check('later refreshes replay it exactly, from page 1 with 50 rows',
    replay && replay.searchParams.get('tradeType') === 'consume' && replay.searchParams.get('size') === '50' && !replay.searchParams.has('page'),
    h2.tradeCalls().map((c) => c.url));

  console.log(fails ? `${fails} FAILED` : 'ALL CHECKS PASSED');
  process.exit(fails ? 1 : 0);
})();
