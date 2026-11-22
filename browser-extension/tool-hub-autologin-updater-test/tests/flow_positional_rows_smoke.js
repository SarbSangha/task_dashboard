// Flow's project workflow list (batchexecute, positional arrays) -> live rows.
// Seen live 2026-11-06: a video made from a start frame shows that frame's
// image as its tile, so asset observation saw nothing new and the video was
// never captured; the workflow list is the only place it appears.
// 1. content-flow-network.js turns the positional rows into workflow rows.
// 2. content-flow.js reports only the one created after the click, with its
//    task, named by its media id.
// Run: node tests/flow_positional_rows_smoke.js
const fs = require('fs');
const vm = require('vm');
const path = require('path');
const { setup } = require('./flow_slow_result_smoke');

const NETWORK_SRC = path.join(__dirname, '..', 'content-flow-network.js');
const PROJECT = 'b2ae4546-2703-439a-8d9a-3df4caeb4b6d';
const sec = (iso) => Math.floor(Date.parse(iso) / 1000);
const wf = (id, title, created, updated, media) => [
  id, null, null, [title, [sec(created), 466621000], null, null, media, 'A248BA0A-14C3-4952-8E38-00CD7BA89D6B', [sec(updated), 743488000]], PROJECT,
];
// Same layout and times as the live Zzl0ze response (ids shortened there).
const OLD_VIDEO = wf('b9dac96f-ec44-4f83-9426-1b4281a6f9e8', 'Racing car generating video', '2026-11-06T06:17:43Z', '2026-11-06T06:17:48Z', 'a8280ef0-f38a-4827-aafd-4edcb3fea350');
const OLD_IMAGE = wf('d2359bbd-68df-4374-8a33-64477ab4d9c7', 'generate image of car ', '2026-11-06T06:38:38Z', '2026-11-06T07:02:50Z', '2329a04d-c59f-44ad-8f20-2ac95f36d81c');
const NEW_VIDEO = wf('6c4ed3a0-1111-4222-8333-444444444444', 'generate the video ', '2026-11-06T07:02:46Z', '2026-11-06T07:02:52Z', '7394ce6f-1111-4222-8333-444444444444');

function envelope(rpcid, payload) {
  const chunk = JSON.stringify([['wrb.fr', rpcid, JSON.stringify(payload), null, null, null, 'generic']]);
  return `)]}'\n\n${Buffer.byteLength(chunk, 'utf8')}\n${chunk}\n`;
}

async function decodeWithNetworkScript(body) {
  const posted = [];
  const win = {
    __rmwFlowNetworkTelemetryInstalled: false, postMessage: (m) => posted.push(m), addEventListener() {},
    getComputedStyle: () => ({ display: 'block', visibility: 'visible' }), XMLHttpRequest: function XHR() {},
    fetch: () => Promise.resolve({ url: '', headers: { get: () => 'application/json' }, clone: () => ({ text: () => Promise.resolve(body) }) }),
  };
  win.window = win;
  const sb = {
    window: win, document: { addEventListener() {}, body: {} },
    location: { href: `https://flow.google.com/project/${PROJECT}`, origin: 'https://flow.google.com' },
    console: { debug() {}, warn() {}, error() {} }, URL, URLSearchParams, Set, Map, Promise, JSON, Math, Date, Object,
    Array, Number, String, Boolean, DOMException: class extends Error {}, Event: class {}, setTimeout, clearTimeout,
  };
  sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(fs.readFileSync(NETWORK_SRC, 'utf8'), sb, { filename: NETWORK_SRC });
  await sb.window.fetch('https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute?rpcids=Zzl0ze&rt=c');
  await new Promise((r) => setTimeout(r, 30));
  return posted.filter((m) => m && m.type === 'FLOW_NETWORK_GENERATION').flatMap((m) => m.payload.rows);
}

(async () => {
  let fails = 0;
  const check = (n, c, x) => {
    console.log((c ? 'PASS  ' : 'FAIL  ') + n);
    if (!c) { fails += 1; if (x !== undefined) console.log('      ', JSON.stringify(x).slice(0, 400)); }
  };

  // 1. decoding
  const rows = await decodeWithNetworkScript(envelope('Zzl0ze', [null, [NEW_VIDEO, OLD_VIDEO, OLD_IMAGE]]));
  check('all three positional workflows decoded', rows.length === 3, rows);
  const nv = rows.find((r) => r.metadata.rmwWorkflowId === NEW_VIDEO[0]);
  check('row named by its media id, with project, prompt and times',
    nv && nv.name === NEW_VIDEO[3][4] && nv.projectId === PROJECT && nv.metadata.primaryMediaId === NEW_VIDEO[3][4]
      && nv.metadata.displayName === 'generate the video' && nv.metadata.createTime.startsWith('2026-11-06T07:02:46'), nv);
  const credits = await decodeWithNetworkScript(envelope('nzlxg', [46, 3, 4, 1, null, 46, [1793949954, 176640000]]));
  check('the credit balance is not mistaken for a workflow', credits.length === 0, credits);
  const noise = await decodeWithNetworkScript(envelope('x', [['a', null, null, ['t', [1, 2], null, null, 'b', 'c', [1, 2]], 'd']]));
  check('look-alike arrays without real ids/times are ignored', noise.length === 0, noise);

  // 2. live capture: clicked at 07:02:40, the list arrives while waiting
  const h = setup({ agent: false, settingsText: ' Video · 360p · 4s crop_16_9 x1 ' });
  await h.advance(Date.parse('2026-11-06T07:02:40Z') - h.now());
  await h.generate();
  await h.advance(15 * 1000);
  h.postNetworkRows(rows);
  await h.advance(1000);
  const sent = h.rows();
  check('only the video created after the click is reported', sent.length === 1 && sent[0].creation_id === NEW_VIDEO[3][4],
    sent.map((r) => r.creation_id));
  if (sent[0]) {
    const md = sent[0].payload.metadata;
    check('with its task and client', sent[0].linked_task_id === 1161 && sent[0].linked_client_id === 2, sent[0]);
    check('with the settings for costing (video, 360p, 4s)',
      md.rmwSettings && md.rmwSettings.type === 'video' && md.rmwSettings.resolution === '360p' && md.rmwSettings.durationSeconds === 4, md);
    check('grouped by the click', Boolean(sent[0].family_id) && String(sent[0].family_id).startsWith('flowgen_'), sent[0].family_id);
  }
  check('an older item Flow updated after the click (the car image) is not taken as new',
    !sent.some((r) => r.creation_id === OLD_IMAGE[3][4]), sent.map((r) => r.creation_id));

  // 3. not armed: a plain project load reports nothing
  const idle = setup({ agent: false, settingsText: ' Video · 360p · 4s crop_16_9 x1 ' });
  idle.postNetworkRows(rows);
  await idle.advance(1000);
  check('opening a project without generating reports nothing', idle.rows().length === 0, idle.rows());

  console.log(fails ? `${fails} FAILED` : 'ALL CHECKS PASSED');
  process.exit(fails ? 1 : 0);
})();
