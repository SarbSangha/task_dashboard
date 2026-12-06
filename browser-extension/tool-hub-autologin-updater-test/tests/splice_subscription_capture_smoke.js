// Splice subscription reader (content-splice-subscription.js): loads the REAL
// script against a tiny fake of splice.com/profile/plans (structure seen live
// 2026-11-25) and checks what it would send.
// Run: node tests/splice_subscription_capture_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

function el(tag, cls, children) {
  const node = { tagName: tag, className: cls || '', children: [], kids: children || [], parentElement: null };
  node.kids.forEach((child) => { if (typeof child === 'object') { child.parentElement = node; node.children.push(child); } });
  Object.defineProperty(node, 'textContent', { get: () => node.kids.map((c) => (typeof c === 'string' ? c : c.textContent)).join('') });
  const all = () => { const out = []; (function walk(n) { n.children.forEach((c) => { out.push(c); walk(c); }); })(node); return out; };
  const matches = (n, sel) => sel.split(',').some((s) => {
    s = s.trim();
    if (s.startsWith('.')) return n.className.split(/\s+/).includes(s.slice(1));
    return n.tagName === s.toUpperCase() || s === '*';
  });
  node.querySelectorAll = (sel) => all().filter((n) => matches(n, sel));
  node.querySelector = (sel) => all().find((n) => matches(n, sel)) || null;
  node.closest = (sel) => { for (let n = node; n; n = n.parentElement) if (matches(n, sel)) return n; return null; };
  return node;
}

function plansPage(cards) {
  return el('body', '', [
    el('nav', '', [el('a', '', ['Sounds']), el('a', '', ['Pricing'])]),
    el('div', 'tabs', [el('a', '', ['Account']), el('a', '', ['Billing']), el('a', '', ['Plans'])]),
    el('h1', '', ['Plans']),
    ...cards.map((c) => el('div', 'card-row svelte-1umyx0b', [
      el('div', 'card-text svelte-1umyx0b', [
        el('div', 'title', [el('span', '', [c.name]), el('span', 'badge default default-size', [c.status])]),
        el('div', 'card-details svelte-1umyx0b', [c.price]),
        el('div', 'card-info svelte-1umyx0b', [c.info]),
      ]),
      el('a', 'card-cta', ['Resubscribe']),
    ])),
    el('div', 'card-row', [el('span', '', ['Visa ending 4895']), el('span', '', ['Ritesh'])]),
  ]);
}

function run(body, pathname = '/profile/plans') {
  const sent = [];
  const store = {};
  const windowStub = { setTimeout: (fn) => { fn(); return 1; } };
  windowStub.top = windowStub;
  const sandbox = {
    window: windowStub,
    document: { body, documentElement: body },
    location: { hostname: 'splice.com', origin: 'https://splice.com', pathname },
    sessionStorage: { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; } },
    chrome: { runtime: { sendMessage: (message, cb) => { sent.push(message); cb({ ok: true }); } } },
    MutationObserver: class { observe() {} disconnect() {} },
    JSON, Date, console: { ...console, debug() {} },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'content-splice-subscription.js'), 'utf8'), sandbox);
  return sent;
}

const live = run(plansPage([{ name: 'Sounds+', status: 'Canceled', price: '$129.99/yr', info: 'Canceled on November 19, 2026' }]));
check('one message on the Plans page', live.length === 1 && live[0].type === 'SPLICE_SYNC_SUBSCRIPTION');
check('the card: name, badge, price, info', JSON.stringify(live[0].cards)
  === JSON.stringify([{ name: 'Sounds+', status: 'Canceled', price: '$129.99/yr', info: 'Canceled on November 19, 2026' }]));
check('no card digits, names or nav text', !JSON.stringify(live[0]).match(/4895|Ritesh|Visa|Pricing|Resubscribe/));

const two = run(plansPage([
  { name: 'Sounds+', status: 'Canceled', price: '$129.99/yr', info: 'Canceled on November 19, 2026' },
  { name: 'Creator', status: 'Active', price: '$19.99/mo', info: 'Renews on December 11, 2026' },
]));
check('every plan card sent', two.length === 1 && two[0].cards.length === 2 && two[0].cards[1].price === '$19.99/mo');

check('other pages send nothing', run(plansPage([{ name: 'Sounds+', status: '', price: '$129.99/yr', info: '' }]), '/sounds').length === 0);

console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
process.exit(failures ? 1 : 0);
