// BUG-005 (round 10): a report or capture event added WHILE a queue flush is uploading
// must survive. Loads the REAL background scripts in a vm with an in-memory
// chrome.storage, makes the upload slow, enqueues mid-upload, then reads the queue.
// Run: node tests/queue_lock_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.join(__dirname, '..');
let failures = 0;
function check(cond, msg) {
  if (cond) console.log('ok -', msg);
  else { failures += 1; console.log('FAIL -', msg); }
}

const storage = { sessionToken: 'sess-1', apiBase: 'https://dashboard.ritzmediaworld.in' };
const noopEvent = { addListener() {}, removeListener() {}, hasListener: () => false };
function deepNoop() {
  return new Proxy(function () { return Promise.resolve(undefined); }, {
    get(target, prop) {
      if (prop === 'then') return undefined;
      if (prop === 'addListener' || prop === 'removeListener') return () => {};
      if (prop === 'hasListener') return () => false;
      return deepNoop();
    },
    apply() { return Promise.resolve(undefined); },
  });
}
const chromeStub = new Proxy({
  runtime: new Proxy({ onMessage: noopEvent, lastError: undefined, id: 'test-ext', getManifest: () => ({ version: 'test' }) },
    { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
  storage: {
    local: {
      async get(keys) {
        const list = Array.isArray(keys) ? keys : (typeof keys === 'string' ? [keys] : Object.keys(storage));
        const out = {};
        list.forEach((k) => { if (k in storage) out[k] = JSON.parse(JSON.stringify(storage[k])); });
        return out;
      },
      async set(obj) { Object.assign(storage, JSON.parse(JSON.stringify(obj))); },
      async remove(keys) { [].concat(keys).forEach((k) => delete storage[k]); },
    },
    session: deepNoop(),
    onChanged: noopEvent,
  },
  alarms: new Proxy({ async get() { return null; }, async create() {}, async clear() {}, onAlarm: noopEvent },
    { get: (t, p) => (p in t ? t[p] : deepNoop()) }),
}, { get: (t, p) => (p in t ? t[p] : deepNoop()) });

const context = vm.createContext({
  chrome: chromeStub,
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ success: true }), text: async () => '{}' }),
  console: { log() {}, info() {}, warn() {}, error() {}, debug() {} },
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  URL, URLSearchParams, TextEncoder, TextDecoder, AbortController, Blob,
  atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  crypto: globalThis.crypto,
  WebSocket: function () { return { addEventListener() {}, send() {}, close() {} }; },
  navigator: { userAgent: 'node' },
  self: {},
  importScripts() {},
});
context.self = context;
context.globalThis = context;
for (const file of ['background-freepik-capture.js', 'background-chatgpt-capture.js', 'background-main.js']) {
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), context, { filename: file });
}
const run = (code) => vm.runInContext(code, context);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  // ---- usage-event retry queue -------------------------------------------------
  run(`postUsageEvent = async () => { await new Promise((r) => setTimeout(r, 60)); return { success: true }; };`);
  run('scheduleUsageRetry = () => {};');
  storage[run('USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY')] = [
    { key: 'kling|1|A', payload: { tool_slug: 'kling', credential_id: 1, generation_id: 'A' }, attempts: 1, nextAttemptAt: 0 },
  ];
  const flushing = run('flushPendingUsageEvents()');
  const second = run('flushPendingUsageEvents()');
  await sleep(10); // the upload of A is in progress
  await run(`enqueueUsageEventRetry({ tool_slug: 'kling', credential_id: 1, generation_id: 'B' }, new Error('offline'))`);
  const [r1, r2] = await Promise.all([flushing, second]);
  const usageQueue = storage[run('USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY')].map((i) => i.payload.generation_id);
  check(usageQueue.includes('B') && !usageQueue.includes('A'),
    `usage retry queue: a report queued during a flush survives; the uploaded one is removed (${JSON.stringify(usageQueue)})`);
  check(r1 === r2, 'a second flush started meanwhile joins the running one (no double upload)');

  // ---- ChatGPT capture queue ----------------------------------------------------
  run('scheduleChatGptCaptureFlush = () => {}; scheduleChatGptCaptureRetry = () => {};');
  context.uploaded = [];
  run(`runChatGptCaptureFlush = () => {};`); // only the flush this test starts
  run(`postChatGptCaptureEventsBatch = async (settings, events) => {
    await new Promise((r) => setTimeout(r, 60));
    events.forEach((e) => uploaded.push(e.client_event_id));
    return { results: events.map((e) => ({ client_event_id: e.client_event_id, status: 'created' })) };
  };`);
  await run(`enqueueChatGptCaptureEvent({ client_event_id: 'c1', event_type: 'prompt' })`);
  const cgFlush = run('flushChatGptCaptureQueue()');
  await sleep(10);
  await run(`enqueueChatGptCaptureEvent({ client_event_id: 'c2', event_type: 'prompt' })`);
  await cgFlush;
  const cgQueue = storage[run('CHATGPT_CAPTURE_QUEUE_STORAGE_KEY')].map((i) => i.key);
  check(cgQueue.includes('c2') && !cgQueue.includes('c1') && context.uploaded.join() === 'c1',
    `ChatGPT capture queue: an event captured during an upload is kept for the next flush; the uploaded one is removed (queue ${JSON.stringify(cgQueue)}, uploaded ${JSON.stringify(context.uploaded)})`);

  console.log(failures ? `\n${failures} check(s) failed` : '\nAll queue lock checks passed.');
  process.exit(failures ? 1 : 0);
})().catch((error) => { console.log('FAIL -', error && error.stack || error); process.exit(1); });
