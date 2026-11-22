// Suno credits left: page relay -> background -> backend request body.
// Run: node tests/suno_balance_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const root = path.join(__dirname, '..');
const BILLING = {
  is_active: false, subscription_type: false, total_credits_left: 100, monthly_limit: 100,
  monthly_usage: 0, credits: 0, visuals_credits_left: 0,
  download_usage: { current_period_downloads_used: 0, current_period_downloads_limit: 0, additional_download_remaining: 7 },
};
let passed = 0;
const ok = (label, fn) => { fn(); passed += 1; console.log(`ok - ${label}`); };

(async () => {
  // ---- isolated-world relay ----
  const listeners = [];
  const sent = [];
  const win = {
    __rmwSunoBalanceRelay: false,
    addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn); },
  };
  win.top = win;
  const relayCtx = {
    window: win, location: { origin: 'https://suno.com', hostname: 'suno.com', href: 'https://suno.com/create' },
    STATE: { credential: { id: 42 } }, console,
    chrome: { runtime: { lastError: null, sendMessage: (msg, cb) => { sent.push(msg); cb({ ok: true, changed: true }); } } },
  };
  vm.createContext(relayCtx);
  vm.runInContext(fs.readFileSync(path.join(root, 'content-suno-balance.js'), 'utf8'), relayCtx);
  const post = (data, origin = 'https://suno.com', source = win) => listeners.forEach((fn) => fn({ data, origin, source }));
  const msg = { source: 'rmw-suno-balance', type: 'SUNO_BILLING_INFO', payload: { billing: BILLING, accountEmail: 'a@b.c', accountUserId: 'u-1' } };

  post(msg);
  ok('relay forwards Suno billing as SUNO_SYNC_BALANCE with the launched account', () => {
    assert.strictEqual(sent.length, 1);
    assert.strictEqual(sent[0].type, 'SUNO_SYNC_BALANCE');
    assert.strictEqual(sent[0].credentialId, 42);
    assert.strictEqual(sent[0].billing.total_credits_left, 100);
    assert.strictEqual(sent[0].accountEmail, 'a@b.c');
  });
  post(msg);
  ok('an unchanged balance is not re-sent right away', () => assert.strictEqual(sent.length, 1));
  post({ ...msg, payload: { ...msg.payload, billing: { ...BILLING, total_credits_left: 90 } } });
  ok('a changed balance is sent', () => assert.strictEqual(sent.length, 2));
  post(msg, 'https://evil.example');
  post({ ...msg, source: 'something-else' });
  post({ ...msg, payload: { billing: { clips: [] } } });
  ok('other origins, sources and non-billing payloads are ignored', () => assert.strictEqual(sent.length, 2));

  // ---- background handler ----
  let onMessage = null;
  const requests = [];
  const bgCtx = {
    console,
    chrome: { runtime: { onMessage: { addListener: (fn) => { onMessage = fn; } } } },
    getSettings: async () => ({ apiBase: 'http://localhost:8000', sessionToken: 'sess' }),
    getActiveLaunch: async (tabId) => (tabId === 7 ? { ticket: 'T', usageTrackingTicket: 'U' } : null),
    fetch: async (url, init) => { requests.push({ url, init }); return { ok: true, status: 200, json: async () => ({ success: true, changed: true }) }; },
  };
  vm.createContext(bgCtx);
  vm.runInContext(fs.readFileSync(path.join(root, 'background-suno-balance.js'), 'utf8'), bgCtx);
  const reply = await new Promise((resolve) => {
    const keepOpen = onMessage(sent[0], { tab: { id: 7 } }, resolve);
    assert.strictEqual(keepOpen, true);
  });
  ok('background posts to the Suno balance endpoint with the launch tickets', () => {
    assert.strictEqual(reply.ok, true);
    assert.strictEqual(requests[0].url, 'http://localhost:8000/api/it-tools/extension/suno/balance');
    const body = JSON.parse(requests[0].init.body);
    assert.strictEqual(body.tool_slug, 'suno');
    assert.strictEqual(body.extension_ticket, 'T');
    assert.strictEqual(body.usage_ticket, 'U');
    assert.strictEqual(body.credential_id, 42);
    assert.strictEqual(body.billing.total_credits_left, 100);
    assert.strictEqual(body.account_user_id, 'u-1');
    assert.strictEqual(requests[0].init.headers['X-Session-Id'], 'sess');
  });
  ok('background ignores other message types', () => assert.strictEqual(onMessage({ type: 'OTHER' }, {}, () => {}), false));

  console.log(`\nall ${passed} Suno balance extension checks passed`);
})().catch((error) => { console.error('FAIL', error); process.exit(1); });
