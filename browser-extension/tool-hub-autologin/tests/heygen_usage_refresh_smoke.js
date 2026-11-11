// HeyGen "credits left" no longer waits for Settings -> Usage & History:
// content-heygen-network.js asks api2.heygen.com/v1/space/usage.member itself
// on any HeyGen app page. Run: node tests/heygen_usage_refresh_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const SRC = path.join(__dirname, '..', 'content-heygen-network.js');
// Shape seen live 2026-11-11 (numbers only; no member data).
const USAGE = {
  code: 100,
  data: {
    workspace_info: { id: 'ws-1', name: 'Workspace' },
    period_start: '2026-11-04T00:00:00Z',
    plan_info: {
      tier: 'creator', tier_id: 't1', plan_name: 'Creator', amount: 29, period: 'month', is_paid: true,
      expired_ts: 1796342400, available_quota_v2: { plan_credit: { amount: 573, total: 600 } },
    },
  },
};

function load(hostname) {
  const posted = [];
  const fetched = [];
  const listeners = {};
  const win = {
    postMessage: (m) => posted.push(m),
    addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    XMLHttpRequest: function XHR() {},
    fetch: (url, init) => {
      fetched.push({ url: String(url), credentials: init && init.credentials });
      return Promise.resolve({
        ok: true, status: 200, url: String(url), headers: { get: () => 'application/json' },
        text: () => Promise.resolve(JSON.stringify(USAGE)),
        clone() { return this; },
      });
    },
  };
  win.window = win;
  const location = { hostname, href: `https://${hostname}/home`, origin: `https://${hostname}` };
  const sb = {
    window: win, location, document: { visibilityState: 'visible', addEventListener: (t, fn) => { (listeners[`doc:${t}`] = listeners[`doc:${t}`] || []).push(fn); }, body: {} },
    console: { debug() {}, warn() {}, error() {}, log() {} }, URL, URLSearchParams, Set, Map, Promise, JSON, Math, Date,
    Object, Array, Number, String, Boolean, Error, RegExp, setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  };
  sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(fs.readFileSync(SRC, 'utf8'), sb, { filename: SRC });
  return {
    posted, fetched, win,
    request(reason) {
      for (const fn of listeners.message || []) {
        fn({ source: win, data: { source: 'rmw-heygen-network-telemetry', type: 'HEYGEN_REQUEST_WORKSPACE_USAGE', payload: { reason } } });
      }
    },
    usages: () => posted.filter((m) => m && m.type === 'HEYGEN_WORKSPACE_USAGE').map((m) => m.payload.usage),
  };
}

const wait = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let fails = 0;
  const check = (name, cond, extra) => {
    console.log((cond ? 'PASS  ' : 'FAIL  ') + name);
    if (!cond) { fails += 1; if (extra !== undefined) console.log('      ', JSON.stringify(extra).slice(0, 400)); }
  };

  const app = load('app.heygen.com');
  await wait(300);
  check('nothing fetched before the page settles', app.fetched.length === 0, app.fetched);
  await wait(5200);
  const usageCalls = app.fetched.filter((f) => f.url === 'https://api2.heygen.com/v1/space/usage.member');
  check('on any HeyGen app page, usage.member is fetched (signed-in cookies, no member params)',
    usageCalls.length === 1 && usageCalls[0].credentials === 'include', app.fetched);
  const usage = app.usages()[0];
  check('balance forwarded: 573 of 600, Creator plan',
    usage && usage.quotas.plan_credit.amount === 573 && usage.quotas.plan_credit.total === 600 && usage.tier === 'creator', usage);
  check('no member names or emails leave the page',
    !JSON.stringify(app.posted).match(/email|username|member_list/i), app.posted);

  app.request('render_finished');
  await wait(50);
  check('another request within a minute is skipped (no hammering HeyGen)',
    app.fetched.filter((f) => f.url.includes('usage.member')).length === 1, app.fetched);

  const marketing = load('www.heygen.com');
  await wait(5300);
  check('not on HeyGen\'s marketing site', marketing.fetched.length === 0, marketing.fetched);

  console.log(fails ? `${fails} FAILED` : 'ALL CHECKS PASSED');
  process.exit(fails ? 1 : 0);
})();
