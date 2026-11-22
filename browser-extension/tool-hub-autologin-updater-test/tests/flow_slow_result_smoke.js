// Flow capture timing: Agent requests and videos can take minutes to show a
// result; the session must keep waiting for that first result (bounded by
// the 10 min max) while images keep the 90s rule. Loads the real
// content-flow.js on a fake clock. Run: node tests/flow_slow_result_smoke.js
const fs = require('fs');
const vm = require('vm');

const SRC = require('path').join(__dirname, '..', 'content-flow.js');

function setup({ agent, settingsText }) {
  let clock = Date.parse('2026-11-06T06:17:00Z');
  const queue = [];
  let seq = 0;
  const fakeSetTimeout = (fn, ms) => { const id = ++seq; queue.push({ id, at: clock + (ms || 0), fn }); return id; };
  const fakeClear = (id) => { for (let i = queue.length - 1; i >= 0; i -= 1) if (queue[i].id === id) queue.splice(i, 1); };
  const fakeSetInterval = (fn, ms) => {
    const id = ++seq;
    const schedule = (at) => queue.push({ id, at, fn: () => { fn(); schedule(clock + ms); } });
    schedule(clock + ms);
    return id;
  };
  const RealDate = Date;
  class FakeDate extends RealDate {
    constructor(...a) { super(...(a.length ? a : [clock])); }
    static now() { return clock; }
  }
  const flush = () => new Promise((r) => setImmediate(r));
  async function advance(ms) {
    const end = clock + ms;
    for (;;) {
      queue.sort((a, b) => a.at - b.at);
      const next = queue[0];
      if (!next || next.at > end) break;
      queue.shift();
      clock = next.at;
      next.fn();
      await flush(); await flush();
    }
    clock = end;
    await flush();
  }

  const sent = [];
  const listeners = {};
  const mk = (tag, p) => Object.assign({
    tagName: tag, nodeType: 1, style: {}, isContentEditable: false, getAttribute: () => null, setAttribute() {},
    appendChild() {}, remove() {}, addEventListener() {}, querySelectorAll: () => [],
    getBoundingClientRect: () => ({ width: 100, height: 40 }),
  }, p || {});
  const composer = mk('TEXTAREA', { value: '' });
  const icons = settingsText ? [mk('MAT-ICON', { textContent: 'crop_16_9' })] : [];
  const bySel = {};
  if (settingsText) {
    bySel['[aria-label="Settings trigger"]'] = mk('BUTTON', {
      textContent: settingsText, querySelectorAll: (s) => (s === 'mat-icon' ? icons : []),
    });
  }
  bySel['.agent-mode-chip'] = mk('BUTTON', { getAttribute: (n) => (n === 'aria-pressed' ? String(Boolean(agent)) : null) });
  let perfCb = null;
  const doc = {
    readyState: 'complete',
    body: mk('BODY', { innerText: 'Flow app shell with enough text to look authenticated for the gate checks.' }),
    documentElement: mk('HTML'),
    activeElement: composer,
    addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    removeEventListener() {},
    getElementById: () => null,
    createElement: (t) => mk(String(t).toUpperCase()),
    querySelector: (s) => bySel[s] || null,
    querySelectorAll: (s) => (String(s).includes('textarea') ? [composer] : []),
  };
  const perf = { getEntriesByType: () => [], now: () => clock, timeOrigin: clock };
  class PO { constructor(cb) { perfCb = cb; } observe() {} disconnect() {} }
  const win = {
    location: {
      hostname: 'flow.google.com', pathname: '/project/b2ae4546-2703-439a-8d9a-3df4caeb4b6d',
      href: 'https://flow.google.com/project/b2ae4546-2703-439a-8d9a-3df4caeb4b6d', search: '',
      origin: 'https://flow.google.com', replace() {},
    },
    addEventListener: (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); },
    setTimeout: fakeSetTimeout, clearTimeout: fakeClear, setInterval: fakeSetInterval, clearInterval: fakeClear,
    postMessage() {},
    getComputedStyle: () => ({ display: 'block', visibility: 'visible' }),
    performance: perf, PerformanceObserver: PO,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    MutationObserver: class { observe() {} disconnect() {} },
  };
  win.window = win;
  const storage = {};
  const chrome = {
    runtime: { lastError: null, sendMessage: (m, cb) => { sent.push(m); if (cb) setImmediate(() => cb({ ok: true, queued: true })); } },
    storage: { local: { get: (k, cb) => cb(storage), set: (o, cb) => { Object.assign(storage, o); if (cb) cb(); } } },
  };
  const sb = {
    window: win, document: doc, location: win.location, navigator: { userAgent: 'harness' }, chrome,
    performance: perf, PerformanceObserver: PO,
    console: { debug() {}, warn() {}, error() {}, log() {} },
    setTimeout: fakeSetTimeout, clearTimeout: fakeClear, setInterval: fakeSetInterval, clearInterval: fakeClear,
    MutationObserver: class { observe() {} disconnect() {} },
    URL, URLSearchParams, Set, Map, Promise, JSON, Math, Date: FakeDate, Object, Array, Number, String, Boolean,
    Error, RegExp, isNaN, parseInt, parseFloat,
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) }),
    openFlowTaskSelectionModal: () => Promise.resolve({ taskId: 1161, taskName: 'asa', clientId: 2, clientName: 'Sika' }),
  };
  sb.globalThis = sb;
  sb.self = sb;
  vm.createContext(sb);
  vm.runInContext(fs.readFileSync(SRC, 'utf8'), sb, { filename: SRC });

  return {
    advance,
    async generate() {
      composer.value = 'generate the video of racing car';
      for (const fn of listeners.input || []) fn({ target: composer });
      const btn = mk('BUTTON', { getAttribute: (n) => (n === 'aria-label' ? 'Start generation' : null) });
      btn.closest = () => btn;
      for (const fn of listeners.pointerdown || []) fn({ target: btn });
      for (const fn of listeners.message || []) {
        fn({ source: win, data: { source: 'rmw-flow-network-telemetry', type: 'FLOW_GENERATE_GATE_REQUEST', payload: { gateId: 'g1' } } });
      }
      await flush(); await flush(); await flush();
    },
    loadAsset(id, kind = 'video') {
      const e = { name: `https://flow-content.google/${kind}/${id}?Expires=1788900000&Signature=x`, entryType: 'resource', startTime: clock };
      if (perfCb) perfCb({ getEntries: () => [e] });
    },
    postNetworkRows(rows) {
      for (const fn of listeners.message || []) {
        fn({ source: win, data: { source: 'rmw-flow-network-telemetry', type: 'FLOW_NETWORK_GENERATION', payload: { rows, transport: 'http' } } });
      }
    },
    now: () => clock,
    rows: () => sent
      .filter((m) => m && m.type === 'FLOW_CAPTURE_EVENT' && m.event.event_type === 'generation_workflow_row')
      .map((m) => m.event),
  };
}

module.exports = { setup };
if (require.main === module) (async () => {
  let fails = 0;
  const check = (n, c, x) => {
    console.log((c ? 'PASS  ' : 'FAIL  ') + n);
    if (!c) { fails += 1; if (x !== undefined) console.log('      ', JSON.stringify(x).slice(0, 300)); }
  };
  const S = 1000;

  let h = setup({ agent: true, settingsText: null }); // Agent mode: no settings trigger
  await h.generate(); await h.advance(150 * S);
  h.loadAsset('aaaaaaaa-1111-2222-3333-444444444444'); await h.advance(6 * S);
  check('Agent video showing up 2.5 min after the click is captured, with its task',
    h.rows().length === 1 && h.rows()[0].linked_task_id === 1161, h.rows());

  h = setup({ agent: false, settingsText: ' Video · 360p · 4s crop_16_9 x1 ' });
  await h.generate(); await h.advance(4 * 60 * S);
  h.loadAsset('bbbbbbbb-1111-2222-3333-444444444444'); await h.advance(6 * S);
  check('normal-mode video arriving after 4 min is captured', h.rows().length === 1, h.rows());

  h = setup({ agent: false, settingsText: ' Nano Banana 2.1 crop_16_9 x1 ' });
  await h.generate(); await h.advance(20 * S);
  h.loadAsset('cccccccc-1111-2222-3333-444444444444', 'image'); await h.advance(6 * S);
  check('image within seconds still captured', h.rows().length === 1, h.rows());

  h = setup({ agent: false, settingsText: ' Nano Banana 2.1 crop_16_9 x1 ' });
  await h.generate(); await h.advance(150 * S);
  h.loadAsset('dddddddd-1111-2222-3333-444444444444', 'image'); await h.advance(6 * S);
  check('image mode keeps the 90s rule: media appearing at 2.5 min is not taken as new', h.rows().length === 0, h.rows());

  h = setup({ agent: true, settingsText: null });
  await h.generate(); await h.advance(11 * 60 * S);
  h.loadAsset('eeeeeeee-1111-2222-3333-444444444444'); await h.advance(6 * S);
  check('slow wait is still bounded: nothing within 10 min -> stops watching', h.rows().length === 0, h.rows());

  h = setup({ agent: true, settingsText: null });
  await h.generate(); await h.advance(60 * S);
  h.loadAsset('ffffffff-1111-2222-3333-444444444444'); await h.advance(6 * S);
  await h.advance(100 * S);
  h.loadAsset('99999999-1111-2222-3333-444444444444'); await h.advance(6 * S);
  check('after the result arrives the 90s quiet period applies again', h.rows().length === 1, h.rows().map((r) => r.creation_id));

  console.log(fails ? `${fails} FAILED` : 'ALL CHECKS PASSED');
  process.exit(fails ? 1 : 0);
})();
