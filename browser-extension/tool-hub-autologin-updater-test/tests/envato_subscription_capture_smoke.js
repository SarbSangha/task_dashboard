// Envato subscription reader (content-envato-subscription.js): loads the REAL
// script against a tiny fake of account.envato.com's dashboard (structure seen
// live 2026-11-25) and checks what it would send.
// Run: node tests/envato_subscription_capture_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

function el(tag, attrs, children) {
  const node = { tagName: tag, attrs: attrs || {}, children: children || [], parentElement: null };
  node.children.forEach((child) => { if (typeof child === 'object') child.parentElement = node; });
  Object.defineProperty(node, 'textContent', {
    get: () => node.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(''),
  });
  node.getAttribute = (name) => node.attrs[name];
  return node;
}
function all(node, out = []) {
  if (typeof node !== 'object') return out;
  out.push(node);
  node.children.forEach((child) => all(child, out));
  return out;
}

function page({ withPrice = true, sentence } = {}) {
  const price = el('div', { 'data-testid': 'individualRenewalPrice' }, ['USD $198.00']);
  const heading = el('span', { role: 'heading' }, sentence ? [sentence] : [
    'Your subscription renews ', el('strong', {}, ['yearly']), '. Your next payment of ',
    el('strong', {}, withPrice ? [price] : ['']), ' (excluding tax) is scheduled for ',
    el('strong', {}, ['Dec 13, 2026']), ' — in 18 days.',
  ]);
  const body = el('body', {}, [
    el('div', { 'data-testid': 'currentPlanLabel' }, ['Current Plan']),
    el('h1', { 'data-testid': 'dashboardTitle' }, ['Core Individual Subscription']),
    heading,
    el('div', { 'data-testid': 'currentPlanLabel' }, ['Payment method']),
    el('span', {}, ['VISA **** **** **** 0063']),
    el('span', {}, ['nishi']),
  ]);
  const nodes = all(body);
  return {
    readyState: 'complete',
    documentElement: body,
    querySelector(selector) {
      if (selector.includes('dashboardTitle')) return nodes.find((n) => n.attrs['data-testid'] === 'dashboardTitle') || null;
      if (selector.includes('RenewalPrice')) return nodes.find((n) => /RenewalPrice/i.test(n.attrs['data-testid'] || '')) || null;
      return null;
    },
    querySelectorAll() { return nodes.filter((n) => n.attrs.role === 'heading' || ['p', 'span'].includes(n.tagName)); },
    addEventListener() {},
  };
}

function run(document) {
  const sent = [];
  const store = {};
  const windowStub = { setTimeout: () => 1 };
  windowStub.top = windowStub;
  const sandbox = {
    window: windowStub, document, location: { hostname: 'account.envato.com', origin: 'https://account.envato.com', pathname: '/' },
    sessionStorage: { getItem: (k) => store[k] || null, setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; } },
    chrome: { runtime: { sendMessage: (message, cb) => { sent.push(message); cb({ ok: true, changed: true }); } } },
    MutationObserver: class { observe() {} disconnect() {} },
    JSON, Date, console: { ...console, debug() {} },
  };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'content-envato-subscription.js'), 'utf8'), sandbox);
  return sent;
}

const live = run(page());
check('one message', live.length === 1 && live[0].type === 'ENVATO_SYNC_SUBSCRIPTION');
check('plan title and the renewal sentence', live[0].planName === 'Core Individual Subscription'
  && live[0].renewalText === 'Your subscription renews yearly. Your next payment of USD $198.00 (excluding tax) is scheduled for Dec 13, 2026 — in 18 days.');
check('no card, username or other page text', !JSON.stringify(live[0]).match(/0063|VISA|nishi|Payment method/));

const cancelled = run(page({ sentence: 'Your subscription has been cancelled and will end on Dec 13, 2026.' }));
check('no price on the page: the sentence alone', cancelled.length === 1 && /will end on Dec 13, 2026/.test(cancelled[0].renewalText));

console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
process.exit(failures ? 1 : 0);
