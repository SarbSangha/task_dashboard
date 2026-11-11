// Flow files (video + thumbnail) reach the dashboard without anyone pressing play:
// 1. content-flow-network.js reads each media item's file token from Flow's
//    project data (record shape seen live 2026-11-11);
// 2. background-flow-capture.js asks the backend which captured generations
//    still lack files, downloads those in the signed-in browser, uploads them.
// Run: node tests/flow_asset_upload_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const MEDIA = '8213eeef-4046-44a1-8f10-dc9f8030908d';
const OTHER = '2329a04d-c59f-44ad-8f20-2ac95f36d81c';
const TOKEN = 'ANqvLOaBA8GzKBRdWh0tnH3NXKDCoPq30BiJfd6ylsaxpgYa3SorX69l9H4HsGgrS84mVJh6';
const TOKEN2 = 'ANqvLOb-Myvf4atJMnhjNi27o5iIqfpdc02mAn18N3iwokIksEJk_3IWoFeLBbyKLNQmQOnl';
const record = (id, token) => [id, null, null, null, null,
  [[1794373153, 77725000], 'generate a video ', null, null, null, `https://lh3.googleusercontent.com/asb/${token}`,
    [null, [['macaron_cookie_t2v_5s_360p', 1, null, null, 2, 4]]], null, [3], 1, `https://lh3.googleusercontent.com/asb/${token}`, null, null, 1558330],
  null, [[null, 778896, null, null, null, null, null, 'generate a video ', `https://lh3.googleusercontent.com/asb/${token}`]]];

function envelope(rpcid, payload) {
  const chunk = JSON.stringify([['wrb.fr', rpcid, JSON.stringify(payload), null, null, null, 'generic']]);
  return `)]}'\n\n${Buffer.byteLength(chunk, 'utf8')}\n${chunk}\n`;
}

async function tokensFrom(body) {
  const posted = [];
  const win = {
    __rmwFlowNetworkTelemetryInstalled: false, postMessage: (m) => posted.push(m), addEventListener() {},
    getComputedStyle: () => ({ display: 'block', visibility: 'visible' }), XMLHttpRequest: function XHR() {},
    fetch: () => Promise.resolve({ url: '', headers: { get: () => 'application/json' }, clone: () => ({ text: () => Promise.resolve(body) }) }),
  };
  win.window = win;
  const sb = {
    window: win, document: { addEventListener() {}, body: {} },
    location: { href: 'https://flow.google.com/project/p', origin: 'https://flow.google.com' },
    console: { debug() {}, warn() {}, error() {} }, URL, URLSearchParams, Set, Map, Promise, JSON, Math, Date, Object,
    Array, Number, String, Boolean, DOMException: class extends Error {}, Event: class {}, setTimeout, clearTimeout,
  };
  sb.globalThis = sb;
  vm.createContext(sb);
  const src = path.join(__dirname, '..', 'content-flow-network.js');
  vm.runInContext(fs.readFileSync(src, 'utf8'), sb, { filename: src });
  await sb.window.fetch('https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids=Zzl0ze&rt=c');
  await new Promise((r) => setTimeout(r, 30));
  return posted.filter((m) => m && m.type === 'FLOW_NETWORK_MEDIA_TOKENS').flatMap((m) => m.payload.items);
}

function loadBackground(fetchImpl) {
  const sb = {
    console: { debug() {}, warn() {}, error() {}, log() {} }, URL, URLSearchParams, Set, Map, Promise, JSON, Math, Date,
    Object, Array, Number, String, Boolean, Error, RegExp, setTimeout, clearTimeout, FormData, Blob, encodeURIComponent,
    fetch: fetchImpl,
    chrome: { storage: { local: { get: (k, cb) => cb && cb({}), set: (o, cb) => cb && cb() } }, alarms: { create() {}, onAlarm: { addListener() {} } }, runtime: { onMessage: { addListener() {} } } },
    getSettings: async () => ({ apiBase: 'https://dash.example', sessionToken: 'sess' }),
    getActiveLaunch: async () => ({ ticket: 'ext-t', usageTrackingTicket: 'use-t' }),
    buildApiErrorMessage: () => 'err',
  };
  sb.globalThis = sb;
  sb.self = sb;
  vm.createContext(sb);
  const src = path.join(__dirname, '..', 'background-flow-capture.js');
  vm.runInContext(fs.readFileSync(src, 'utf8'), sb, { filename: src });
  return sb;
}

(async () => {
  let fails = 0;
  const check = (name, cond, extra) => {
    console.log((cond ? 'PASS  ' : 'FAIL  ') + name);
    if (!cond) { fails += 1; if (extra !== undefined) console.log('      ', JSON.stringify(extra).slice(0, 500)); }
  };

  // 1. tokens from the project data
  const items = await tokensFrom(envelope('Zzl0ze', [null, [], [record(MEDIA, TOKEN), record(OTHER, TOKEN2)]]));
  check('each media item\'s file token is read from Flow\'s project data',
    items.length === 2 && items.some((i) => i.mediaId === MEDIA && i.asbPath === `/asb/${TOKEN}`), items);
  const none = await tokensFrom(envelope('nzlxg', [46, 3, 4, 1, null, 46, [1793949954, 176640000]]));
  check('nothing from unrelated responses (the credit balance)', none.length === 0, none);

  // 2. background: needed -> download -> upload
  const calls = [];
  const bg = loadBackground(async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method || 'GET', credentials: init.credentials, body: init.body });
    const href = String(url);
    if (href.endsWith('/assets/needed')) {
      return { ok: true, json: async () => ({ needed: [{ mediaId: MEDIA, generationId: 7, kinds: ['video', 'thumbnail'] }] }) };
    }
    if (href.startsWith('https://flow.google.com/asb/')) {
      const video = href.endsWith('=mm,18,15');
      const blob = new Blob([video ? 'mp4-bytes' : 'jpg-bytes'], { type: video ? 'video/mp4' : 'image/jpeg' });
      return { ok: true, status: 200, headers: { get: () => blob.type }, blob: async () => blob };
    }
    if (href.includes('/capture/assets/')) return { ok: true, json: async () => ({ success: true }) };
    return { ok: false, status: 404 };
  });
  const result = await bg.handleFlowAssetsSyncMessage({ items }, 5, 0);
  const asked = calls.find((c) => c.url.endsWith('/assets/needed'));
  check('asks the dashboard which captured generations still lack files', asked && JSON.parse(asked.body).media_ids.length === 2
    && JSON.parse(asked.body).usage_ticket === 'use-t', asked);
  const downloads = calls.filter((c) => c.url.startsWith('https://flow.google.com/asb/'));
  check('downloads the video (Flow player\'s =mm,18,15) and the thumbnail with the signed-in session',
    downloads.length === 2 && downloads.some((d) => d.url === `https://flow.google.com/asb/${TOKEN}=mm,18,15`)
      && downloads.some((d) => d.url === `https://flow.google.com/asb/${TOKEN}`) && downloads.every((d) => d.credentials === 'include'), downloads);
  const uploads = calls.filter((c) => c.method === 'POST' && c.url.includes(`/capture/assets/${MEDIA}`));
  check('uploads both to the dashboard as files', uploads.length === 2 && uploads.every((u) => u.body instanceof FormData)
    && uploads.map((u) => u.body.get('kind')).sort().join() === 'thumbnail,video', uploads.map((u) => u.url));
  check('reports what was uploaded', result.ok && result.results.length === 2 && result.results.every((r) => r.ok), result);

  calls.length = 0;
  await bg.handleFlowAssetsSyncMessage({ items }, 5, 0);
  check('a file already uploaded in this session is not downloaded again',
    !calls.some((c) => c.url.startsWith('https://flow.google.com/asb/')), calls.map((c) => c.url));

  // An HTML sign-in page is never uploaded.
  const bg2 = loadBackground(async (url, init = {}) => {
    const href = String(url);
    if (href.endsWith('/assets/needed')) return { ok: true, json: async () => ({ needed: [{ mediaId: MEDIA, kinds: ['video'] }] }) };
    if (href.startsWith('https://flow.google.com/asb/')) {
      const blob = new Blob(['<html>sign in</html>'], { type: 'text/html' });
      return { ok: true, status: 200, headers: { get: () => 'text/html' }, blob: async () => blob };
    }
    calls.push({ url: href, method: init.method });
    return { ok: true, json: async () => ({}) };
  });
  calls.length = 0;
  const r2 = await bg2.handleFlowAssetsSyncMessage({ items }, 5, 0);
  check('an HTML page instead of a video is not uploaded', !calls.some((c) => c.url.includes('/capture/assets/'))
    && r2.results[0] && !r2.results[0].ok && /not a video/.test(r2.results[0].error), r2);

  console.log(fails ? `${fails} FAILED` : 'ALL CHECKS PASSED');
  process.exit(fails ? 1 : 0);
})();
