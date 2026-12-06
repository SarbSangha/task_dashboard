// Figma subscription capture (content-figma-subscription-network.js): loads
// the REAL page script with a fake fetch and XHR, plays Figma's own billing
// responses (shapes seen live 2026-11-25) through it and checks what it would
// hand on. Run: node tests/figma_subscription_capture_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

const TEAM = '1517745398236144499';
const upcoming = {
  meta: {
    invoices: [{
      id: `team::${TEAM}-pending-month-subscription_renewed`, billing_interval: 'month',
      issued_at: '2026-12-15T05:22:46Z', past_due_at: '2026-12-15T05:22:46Z',
      period_starts_at: '2026-12-15T05:22:46Z', period_ends_at: '2027-01-15T05:22:46Z', paid_at: null,
      total: 5900, subtotal: 5900, currency: 'usd', state: 'pending', subtype: 'subscription_renewed',
      plan_parent_type: 'team', tier: 'pro', billing_mechanics: 'prorated',
      hosted_invoice_url: 'https://invoice.stripe.com/secret', invoice_pdf_url: 'https://pay.stripe.com/secret.pdf',
      seats_breakdown: { full: { users: [{ email: 'designer@x.test', name: 'Designer' }] } },
      aggregated_lines: [{ full_period_unit_amount: 500 }],
    }],
  },
};
const open = {
  meta: {
    invoices: [{
      id: 'in_open_secret', issued_at: '2026-11-15T05:22:46Z', past_due_at: '2026-11-15T05:22:46Z',
      total: 6568, currency: 'usd', state: 'open', subtype: 'subscription_renewed',
      hosted_invoice_url: 'https://invoice.stripe.com/open-secret',
    }],
  },
};
const responses = {
  [`/api/plans/team/${TEAM}/invoices/upcoming`]: upcoming,
  [`/api/plans/team/${TEAM}/invoices/open`]: open,
};

const posted = [];
const location = { href: `https://www.figma.com/files/team/${TEAM}/admin?tab=billing`, origin: 'https://www.figma.com' };

class FakeXhr {
  constructor() { this.listeners = {}; this.responseType = ''; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  open(method, url) { this.url = url; }
  send() {
    const body = responses[new URL(this.url, location.href).pathname];
    this.status = body ? 200 : 404;
    this.responseText = JSON.stringify(body || {});
    (this.listeners.load || []).forEach((fn) => fn());
  }
}

const windowStub = {
  location,
  postMessage: (message) => posted.push(message),
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  XMLHttpRequest: FakeXhr,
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
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'content-figma-subscription-network.js'), 'utf8'), sandbox);

const settle = () => new Promise((resolve) => setImmediate(resolve));

(async () => {
  // open invoices alone: nothing to send yet (price/date come from upcoming)
  await windowStub.fetch(`/api/plans/team/${TEAM}/invoices/open`);
  await settle(); await settle();
  check('open invoices alone send nothing', posted.length === 0);

  // upcoming via XHR (Figma's own client uses both)
  const xhr = new windowStub.XMLHttpRequest();
  xhr.open('GET', `/api/plans/team/${TEAM}/invoices/upcoming`);
  xhr.send();
  await settle();
  check('billing page: one message for the team', posted.length === 1 && posted[0].payload.parentId === TEAM
    && posted[0].payload.parentType === 'team' && posted[0].source === 'rmw-figma-subscription');
  const p = posted[0].payload;
  check('next charge, price, interval and tier captured', p.upcoming.issued_at === '2026-12-15T05:22:46Z'
    && p.upcoming.total === 5900 && p.upcoming.currency === 'usd' && p.upcoming.billing_interval === 'month'
    && p.upcoming.tier === 'pro');
  check('open (unpaid) invoice kept as state/date only', p.openInvoices.length === 1 && p.openInvoices[0].state === 'open'
    && p.openInvoices[0].past_due_at === '2026-11-15T05:22:46Z');
  const { fieldNames, ...values } = p;
  check('no invoice links, ids, seat lists or emails', !JSON.stringify(values).match(/stripe|secret|designer@|Designer|in_open|seats_breakdown/));
  check('field names are key names only', fieldNames.includes('total') && !JSON.stringify(fieldNames).match(/stripe|designer@|in_open/));

  const before = posted.length;
  await windowStub.fetch('/api/plans/team/123/invoices');   // invoice history: not watched
  await windowStub.fetch('https://evil.test/api/plans/team/1/invoices/upcoming');
  await settle(); await settle();
  check('other endpoints and origins ignored', posted.length === before);

  console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.error(error); process.exit(1); });
