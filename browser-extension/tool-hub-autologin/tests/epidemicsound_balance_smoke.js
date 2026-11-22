// Epidemic Sound credits left: page hook -> relay -> background -> backend request body.
// Run: node tests/epidemicsound_balance_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const root = path.join(__dirname, '..');
const CREDITS = {                                   // live /json/workspace/credits/info, 2026-11-19
  workspace_id: 'ws-1', total: 2500, used: 0, remaining: 2500, renewal_policy: 'periodic',
  renews_at: '2026-11-21T06:41:24.578114Z', renewable_total: 2500, renewable_used: 0, otc_total: 0, otc_used: 0,
};
const SESSION = { sessionData: { user: { userName: 'team@example.com', isAnonymous: false,
  workspaces: [{ id: 'ws-1', productName: null, productCode: 'Free' }] } } };
let passed = 0;
const ok = (label, fn) => { fn(); passed += 1; console.log(`ok - ${label}`); };
const tick = (ms = 20) => new Promise((r) => setTimeout(r, ms));

(async () => {
  // ---- MAIN-world page hook ----
  const posted = [];
  const responses = {
    'https://www.epidemicsound.com/session/user/': SESSION,
    'https://www.epidemicsound.com/json/workspace/credits/info': CREDITS,
    'https://www.epidemicsound.com/json/other': { remaining: 1 },
  };
  const page = {
    location: { href: 'https://www.epidemicsound.com/music/featured/', origin: 'https://www.epidemicsound.com' },
    fetch: async (url) => {
      const body = responses[new URL(url, 'https://www.epidemicsound.com').href];
      const res = { ok: true, json: async () => body, clone: () => res };
      return res;
    },
    postMessage: (data) => posted.push(data),
    setTimeout,
    XMLHttpRequest: undefined,
    URL,
  };
  page.window = page;
  page.top = page;
  vm.createContext(page);
  vm.runInContext(fs.readFileSync(path.join(root, 'content-epidemicsound-balance-network.js'), 'utf8'), page);
  await page.fetch('/session/user/');
  await page.fetch('/json/workspace/credits/info');
  await page.fetch('/json/other');
  await tick();
  ok('hook relays the credits with the signed-in login and the plan', () => {
    assert.strictEqual(posted.length, 1);
    assert.strictEqual(posted[0].type, 'EPIDEMIC_SOUND_CREDITS');
    assert.strictEqual(posted[0].payload.credits.remaining, 2500);
    assert.strictEqual(posted[0].payload.accountEmail, 'team@example.com');
    assert.strictEqual(posted[0].payload.planName, 'Free');
  });

  // ---- isolated-world relay ----
  const listeners = [];
  const sent = [];
  const win = { addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); } };
  win.top = win;
  const relayCtx = {
    window: win, location: { origin: 'https://www.epidemicsound.com', hostname: 'www.epidemicsound.com', href: 'https://www.epidemicsound.com/' },
    STATE: { credential: { id: 361 } }, console,
    chrome: { runtime: { lastError: null, sendMessage: (msg, cb) => { sent.push(msg); cb({ ok: true, changed: true }); } } },
  };
  vm.createContext(relayCtx);
  vm.runInContext(fs.readFileSync(path.join(root, 'content-epidemicsound-balance.js'), 'utf8'), relayCtx);
  const post = (data, origin = 'https://www.epidemicsound.com') => listeners.forEach((fn) => fn({ data, origin, source: win }));
  post(posted[0]);
  post(posted[0]);
  ok('relay sends it once (unchanged balance not re-sent)', () => {
    assert.strictEqual(sent.length, 1);
    assert.strictEqual(sent[0].type, 'EPIDEMIC_SOUND_SYNC_BALANCE');
    assert.strictEqual(sent[0].credentialId, 361);
  });
  post({ ...posted[0], payload: { ...posted[0].payload, credits: { ...CREDITS, remaining: 2400 } } });
  post(posted[0], 'https://evil.example');
  ok('a changed balance is sent; other origins are ignored', () => assert.strictEqual(sent.length, 2));

  // ---- background handler ----
  let onMessage = null;
  const requests = [];
  const bgCtx = {
    console,
    chrome: { runtime: { onMessage: { addListener: (fn) => { onMessage = fn; } } } },
    getSettings: async () => ({ apiBase: 'http://localhost:8000', sessionToken: 'sess' }),
    getActiveLaunch: async (tabId, slug) => (tabId === 5 && slug === 'epidemic-sound' ? { ticket: 'T', usageTrackingTicket: 'U' } : null),
    fetch: async (url, init) => { requests.push({ url, init }); return { ok: true, status: 200, json: async () => ({ success: true }) }; },
  };
  vm.createContext(bgCtx);
  vm.runInContext(fs.readFileSync(path.join(root, 'background-epidemicsound-balance.js'), 'utf8'), bgCtx);
  const reply = await new Promise((resolve) => assert.strictEqual(onMessage(sent[0], { tab: { id: 5 } }, resolve), true));
  ok('background posts to the Epidemic Sound balance endpoint', () => {
    assert.strictEqual(reply.ok, true);
    assert.strictEqual(requests[0].url, 'http://localhost:8000/api/it-tools/extension/epidemic-sound/balance');
    const body = JSON.parse(requests[0].init.body);
    assert.deepStrictEqual([body.tool_slug, body.extension_ticket, body.credential_id], ['epidemic-sound', 'T', 361]);
    assert.deepStrictEqual([body.credits.remaining, body.plan_name, body.account_email], [2500, 'Free', 'team@example.com']);
  });
  ok('background ignores other message types', () => assert.strictEqual(onMessage({ type: 'OTHER' }, {}, () => {}), false));

  console.log(`\nall ${passed} Epidemic Sound balance extension checks passed`);
})().catch((error) => { console.error('FAIL', error); process.exit(1); });
