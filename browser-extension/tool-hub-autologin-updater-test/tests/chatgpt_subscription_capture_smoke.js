// ChatGPT subscription capture (content-chatgpt-subscription-network.js):
// loads the REAL page script with a fake fetch, plays ChatGPT's own responses
// (shapes seen live 2026-11-25) through it and checks what it would hand on.
// Run: node tests/chatgpt_subscription_capture_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

const WS = 'a59365ba-39e3-4912-af7e-ea767bfede96';
const FREE = '11111111-2222-3333-4444-555555555555';
const responses = {
  '/backend-api/accounts/check/v4-2023-04-27': {
    accounts: {
      [FREE]: { account: { account_id: FREE, plan_type: 'free', name: 'Personal' }, entitlement: { has_active_subscription: false } },
      [WS]: {
        account: { account_id: WS, plan_type: 'plus', structure: 'personal', name: 'Ritz media', email: 'tools@x.test' },
        entitlement: {
          subscription_id: 'sub_secret', has_active_subscription: true, is_active_subscription_gratis: false,
          subscription_plan: 'chatgptplusplan', expires_at: '2026-12-06T11:26:48+00:00', renews_at: '2026-12-06T05:26:48+00:00',
          cancels_at: null, billing_period: 'monthly', billing_currency: 'INR', is_delinquent: false,
          discount: { code: 'X' }, grace_period_id: 'gp_1',
        },
      },
    },
    account_ordering: [WS, FREE],
  },
  '/backend-api/subscriptions': {
    id: 'sub_secret', plan_type: 'plus', is_active: true, active_until: '2026-12-06T05:26:48Z', billing_period: 'monthly',
    will_renew: true, billing_currency: 'INR', seats_entitled: 1, is_delinquent: false,
  },
  '/backend-api/payments/transaction-history': {
    transactions: [
      { type: 'invoice', id: 'in_1', created_at: '2026-11-06T05:27:49Z', amount: 169407, currency: 'inr', status: 'paid',
        invoice_url: 'https://pay.openai.com/i/secret', product: { type: 'subscription', plan: 'chatgptplusplan' },
        payment_method: { brand: 'visa', last4: '4242' } },
      { type: 'invoice', id: 'in_0', created_at: '2026-10-06T05:27:23Z', amount: 169407, currency: 'inr', status: 'paid',
        product: { type: 'subscription' } },
    ],
  },
};

const posted = [];
const location = { href: 'https://chatgpt.com/settings/billing', origin: 'https://chatgpt.com' };
const windowStub = {
  location,
  postMessage: (message) => posted.push(message),
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  fetch: (input) => {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    const body = responses[url.pathname];
    return Promise.resolve({ ok: Boolean(body), clone() { return { json: () => Promise.resolve(JSON.parse(JSON.stringify(body || {}))) }; } });
  },
};
windowStub.window = windowStub;
windowStub.top = windowStub;
const sandbox = { window: windowStub, location, URL, JSON, Object, Array, Date, Number, Promise, console };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'content-chatgpt-subscription-network.js'), 'utf8'), sandbox);

const settle = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
  await windowStub.fetch('/backend-api/accounts/check/v4-2023-04-27');
  await settle(); await settle();
  check('every page: one message, for the paid workspace only', posted.length === 1 && posted[0].payload.accountId === WS);
  const first = posted[0].payload;
  check('plan and renewal captured', first.planType === 'plus' && first.entitlement.renews_at === '2026-12-06T05:26:48+00:00'
    && first.entitlement.billing_currency === 'INR' && first.entitlement.billing_period === 'monthly');
  check('no ids, discounts or account details from the check', !JSON.stringify(first).match(/sub_secret|gp_1|tools@x|Ritz media|"code"/));

  await windowStub.fetch(`/backend-api/subscriptions?account_id=${WS}`);
  await windowStub.fetch(`/backend-api/payments/transaction-history?account_id=${WS}&limit=4`);
  await settle(); await settle();
  const last = posted[posted.length - 1].payload;
  check('billing page adds the subscription', last.subscription.will_renew === true && last.subscription.active_until === '2026-12-06T05:26:48Z');
  check('and the newest paid invoice as the price', last.latestInvoice && last.latestInvoice.amount === 169407
    && last.latestInvoice.currency === 'inr' && last.latestInvoice.createdAt === '2026-11-06T05:27:49Z');
  check('no invoice link, invoice id or card details', !JSON.stringify(last).match(/pay\.openai|in_1|4242|visa|sub_secret/));

  console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
