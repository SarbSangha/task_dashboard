// Claude subscription capture (content-claude-subscription-network.js): loads
// the REAL page script with a fake fetch, plays Claude's own responses through
// it and checks what it would hand to the extension.
// Run: node tests/claude_subscription_capture_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

const ORG = 'bc240360-d1e0-41ec-a1d8-dfe5af7a7a6c';
const responses = {
  [`/api/organizations/${ORG}/subscription_details`]: {
    billing_interval: 'monthly', currency: 'USD', next_charge_at: '2026-11-26T12:42:34Z', next_charge_date: '2026-11-26',
    plan_ending_at: null, plan_ending_before: null, has_discounts: false, manual_pause_scheduled_at: null,
    payment_auth_hosted_invoice_url: 'https://pay.example/inv_123', gift_details: null,
    // fields that must never leave the page
    payment_method: { brand: 'visa', last4: '4895', exp_month: 1, exp_year: 2033 },
    card_last4: '4895', billing_details: { name: 'Someone', address: 'Somewhere' }, customer_email: 'x@y.z',
    price: { amount: 20, currency: 'USD', card_brand: 'visa' },
  },
  '/api/account': {
    uuid: 'acct-1', email_address: 'team@contenaissance.com', full_name: 'Someone',
    memberships: [{ organization: { uuid: ORG, name: 'Org', capabilities: ['chat', 'claude_pro'] } }],
  },
};

const posted = [];
const location = { href: 'https://claude.ai/new', origin: 'https://claude.ai', hostname: 'claude.ai', pathname: '/new' };
const windowStub = {
  location,
  postMessage: (message) => posted.push(message),
  setTimeout: (fn) => fn(),            // run "wait for the account response" immediately
  XMLHttpRequest: undefined,
  fetch: (input) => {
    const url = new URL(typeof input === 'string' ? input : input.url, location.href);
    const body = responses[url.pathname];
    return Promise.resolve({
      ok: Boolean(body),
      clone() { return { json: () => Promise.resolve(JSON.parse(JSON.stringify(body || {}))) }; },
    });
  },
};
windowStub.window = windowStub;
windowStub.top = windowStub;
const sandbox = { window: windowStub, location, URL, JSON, Object, Array, Set, Date, Number, Promise, console };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'content-claude-subscription-network.js'), 'utf8'), sandbox);

(async () => {
  await windowStub.fetch('/api/account');
  await windowStub.fetch('/api/chat_conversations/123');          // ignored
  await windowStub.fetch(`/api/organizations/${ORG}/subscription_details`);
  await new Promise((resolve) => setImmediate(resolve));
  await new Promise((resolve) => setImmediate(resolve));

  check('one subscription message posted', posted.length === 1);
  const message = posted[0] || {};
  const p = message.payload || {};
  check('right source/type', message.source === 'rmw-claude-subscription' && message.type === 'CLAUDE_SUBSCRIPTION');
  check('organization id from the URL', p.organizationId === ORG);
  check('plan from the organization capabilities', p.planName === 'Pro');
  check('signed-in login captured', p.accountEmail === 'team@contenaissance.com');
  const s = p.subscription || {};
  check('plan/date fields kept', s.billing_interval === 'monthly' && s.currency === 'USD'
    && s.next_charge_date === '2026-11-26' && s.next_charge_at === '2026-11-26T12:42:34Z' && 'plan_ending_at' in s);
  check('price kept (without the card field inside it)', s.price && s.price.amount === 20 && !('card_brand' in s.price));
  const text = JSON.stringify(s);
  check('no card or payment details leave the page',
    !/4895|visa|exp_|payment|billing_details|Somewhere|x@y\.z|inv_123/i.test(text));
  check('field names sent as names only', Array.isArray(p.fieldNames) && p.fieldNames.includes('next_charge_date')
    && !JSON.stringify(p.fieldNames).includes('4895'));

  console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
