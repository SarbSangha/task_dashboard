// Harness for ChatGPT response capture (chatgpt-stream-reducer.js +
// content-chatgpt-network.js). Loads the REAL MAIN-world scripts into a
// stubbed page, streams ChatGPT-shaped SSE through their fetch hook, and
// checks the CHATGPT_RESPONSE_STARTED / CHATGPT_RESPONSE_COMPLETED signals.
//
// Regression (2026-11-19): ChatGPT's "delta_encoding v1" stream makes p/o
// STICKY - a frame that omits them reuses the previous frame's. The old
// parser required explicit p/o, so it:
//   - dropped every {v:[...ops]} batch frame -> lost the heading words and
//     the whole copyable-prompt block (dashboard showed only "Revised
//     Animation" instead of a ~5,000 character prompt),
//   - dropped every {v:{message}} new-message frame -> reported the id of
//     the turn's FIRST message (a hidden, empty system message) instead of
//     the visible reply, so the authoritative re-fetch read the wrong message,
//   - dropped repeated identical tokens as "duplicate frames".
// Frame shapes below are copied from a live gpt-6-thinking stream captured
// with Claude in Chrome (values shortened). The reducer was also checked
// in-page against the full 66 KB live stream: message id, all 1,620
// characters of raw text and fallbackMarkdown matched ChatGPT's stored copy
// exactly.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..');
const reducerApi = require(path.join(ROOT, 'chatgpt-stream-reducer.js'));

const CONV = '6afe8d2e-0000-0000-0000-000000000001';
const FINAL_ID = '8e7a4527-0000-0000-0000-00000000f1a1';
const HIDDEN_SYSTEM_ID = '309c95d0-0000-0000-0000-0000000005e5';

function sse(frames) {
  return frames.map((frame) => (frame === '[DONE]'
    ? 'data: [DONE]\n\n'
    : `event: delta\ndata: ${typeof frame === 'string' ? frame : JSON.stringify(frame)}\n\n`)).join('');
}

const msg = (id, role, extra = {}) => ({
  id,
  author: { role, name: null, metadata: {} },
  content: { content_type: 'text', parts: [''] },
  status: 'finished_successfully',
  end_turn: null,
  weight: 1,
  metadata: {},
  recipient: 'all',
  channel: null,
  ...extra,
});

const FALLBACK = '### 5-Second Animation Prompt — Sun Drags a Chair\n\n'
  + '*Style: Cute 3D &#124; 9:16 vertical &amp; pastel*\n\n'
  + '**References\\:** Image 1 (`4.jpg`\\) as the START FRAME.\n\n'
  + '**VIDEO PROMPT** [Copy]\n\n'
  + ':::writing{variant="standard" id="58392"}\n'
  + 'The sun drags the chair slowly slowly slowly.\n\n**0–1s | Close-Up**\n\nPush in.\n'
  + ':::';

// Live shape: sticky p/o, several messages per turn, UI-component reply.
const STICKY_STREAM = sse([
  '"v1"',
  { type: 'resume_conversation_token', kind: 'topic', token: 'REDACTED', conversation_id: CONV },
  { p: '', o: 'add', v: { message: msg(HIDDEN_SYSTEM_ID, 'system', { metadata: { is_visually_hidden_from_conversation: true } }), conversation_id: CONV, error: null }, c: 0 },
  { type: 'input_message', input_message: msg('user-1', 'user', { content: { content_type: 'text', parts: ['make a prompt'] } }), conversation_id: CONV },
  { v: { message: msg('ctx-1', 'assistant', { content: { content_type: 'model_editable_context', model_set_context: '' }, metadata: { is_visually_hidden_from_conversation: true } }), conversation_id: CONV }, c: 1 },
  { v: { message: msg('sys-2', 'system', { metadata: { is_visually_hidden_from_conversation: true, rebase_system_message: true } }), conversation_id: CONV }, c: 2 },
  { type: 'message_marker', conversation_id: CONV, message_id: 'recap-1', marker: 'cot_token', event: 'first' },
  { v: { message: msg('recap-1', 'assistant', { content: { content_type: 'reasoning_recap', content: 'Worked for 5s' }, end_turn: false }), conversation_id: CONV }, c: 3 },
  { v: { message: msg(FINAL_ID, 'assistant', { status: 'in_progress', end_turn: false, channel: 'final', metadata: { is_visually_hidden_from_conversation: true } }), conversation_id: CONV }, c: 4 },
  { o: 'patch', v: [
    { p: '/message/content/parts/0', o: 'append', v: '### 5-' },
    { p: '/message/end_turn', o: 'replace', v: null },
    { p: '/message/metadata/is_visually_hidden_from_conversation', o: 'remove' },
    { p: '/message/metadata', o: 'append', v: { model_slug: 'gpt-6-thinking', model_dil_v2: { code: 'DIL', constants: { 0: '5-' }, fallbackMarkdown: '### 5-' } } },
  ] },
  { v: [
    { p: '/message/content/parts/0', o: 'append', v: 'Second Animation Prompt — Sun Drags a Chair\n\n<box border radius="lg">\n  <row>\n    **VIDEO PROMPT**\n    <button onClick={() => GenUI.copy("The sun' },
    { p: '/message/metadata/model_dil_v2/constants', o: 'append', v: { 1: 'VIDEO PROMPT' } },
    { p: '/message/metadata/model_dil_v2/fallbackMarkdown', o: 'append', v: 'Second Animation Prompt' },
  ] },
  { p: '/message/content/parts/0', o: 'append', v: ' drags the chair' },
  { v: ' slowly' },
  { v: ' slowly' },
  { v: ' slowly' },
  { p: '', o: 'patch', v: [
    { p: '/message/content/parts/0', o: 'append', v: '.")}>Copy</button>\n  </row>\n  <WritingBlock id="58392" variant="standard">The sun drags the chair slowly slowly slowly.' },
    { p: '/message/metadata/model_dil_v2/fallbackMarkdown', o: 'replace', v: FALLBACK.slice(0, 120) },
  ] },
  { v: [
    { p: '/message/content/parts/0', o: 'append', v: '</WritingBlock>\n</box>' },
    { p: '/message/metadata/model_dil_v2/fallbackMarkdown', o: 'replace', v: FALLBACK.slice(0, -10) },
  ] },
  { v: [
    { p: '/message/metadata/model_dil_v2/fallbackMarkdown', o: 'append', v: FALLBACK.slice(-10) },
    { p: '/message/status', o: 'replace', v: 'finished_successfully' },
    { p: '/message/end_turn', o: 'replace', v: true },
    { p: '/message/metadata', o: 'append', v: { finish_details: { type: 'stop' }, is_complete: true } },
  ] },
  { p: '/message/metadata/conversation_followup_suggestions_eligible', o: 'replace', v: true },
  { type: 'message_stream_complete', conversation_id: CONV },
  '[DONE]',
]);
const STICKY_RAW = '### 5-Second Animation Prompt — Sun Drags a Chair\n\n<box border radius="lg">\n  <row>\n    **VIDEO PROMPT**\n    <button onClick={() => GenUI.copy("The sun drags the chair slowly slowly slowly.")}>Copy</button>\n  </row>\n  <WritingBlock id="58392" variant="standard">The sun drags the chair slowly slowly slowly.</WritingBlock>\n</box>';
const STICKY_DISPLAY = '### 5-Second Animation Prompt — Sun Drags a Chair\n\n'
  + '*Style: Cute 3D | 9:16 vertical & pastel*\n\n'
  + '**References:** Image 1 (`4.jpg`) as the START FRAME.\n\n'
  + '**VIDEO PROMPT**\n\n'
  + 'The sun drags the chair slowly slowly slowly.\n\n**0–1s | Close-Up**\n\nPush in.';

// Older wire shape: one full message object per frame (must keep working).
const LEGACY_STREAM = sse([
  { message: msg('legacy-1', 'assistant', { status: 'in_progress', content: { content_type: 'text', parts: ['Hello'] } }), conversation_id: CONV },
  { message: msg('legacy-1', 'assistant', { end_turn: true, content: { content_type: 'text', parts: ['Hello world'] } }), conversation_id: CONV },
  '[DONE]',
]);

// Plain-text reply streamed as bare string deltas only.
const PLAIN_STREAM = sse([
  { p: '', o: 'add', v: { message: msg('plain-1', 'assistant', { channel: 'final', status: 'in_progress' }), conversation_id: CONV } },
  { v: 'the' },
  { v: ' the' },
  { v: ' the' },
  { v: ' end' },
  { p: '/message/status', o: 'replace', v: 'finished_successfully' },
  '[DONE]',
]);

// ---- stubbed page ---------------------------------------------------------

const posted = [];
let nextStream = '';
const fetchStub = async () => new Response(nextStream, { status: 200, headers: { 'content-type': 'text/event-stream; charset=utf-8' } });

const windowStub = {
  location: { href: `https://chatgpt.com/c/${CONV}`, origin: 'https://chatgpt.com', hostname: 'chatgpt.com' },
  postMessage: (message) => posted.push(message),
  addEventListener: () => {},
  fetch: fetchStub,
  setTimeout, clearTimeout,
};
windowStub.window = windowStub;

class XMLHttpRequestStub {
  open() {}
  send() {}
  setRequestHeader() {}
  addEventListener() {}
}

const sandbox = {
  window: windowStub,
  location: windowStub.location,
  history: { pushState() {}, replaceState() {} },
  document: { readyState: 'complete', addEventListener: () => {} },
  XMLHttpRequest: XMLHttpRequestStub,
  URL: class extends URL {},
  URLSearchParams, FormData: class {}, Blob, ArrayBuffer, WeakSet, WeakMap, Map, Set, Promise, JSON, Math,
  Date, Object, Array, Number, String, Boolean, Error, RegExp, TextDecoder, TextEncoder, Response,
  structuredClone, isNaN, parseInt, parseFloat, setTimeout, clearTimeout, console,
};
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
// The reducer installs itself on globalThis (= the page window in MAIN world).
windowStub.__rmwChatGptStreamReducer = undefined;
vm.createContext(sandbox);
for (const file of ['chatgpt-stream-reducer.js', 'content-chatgpt-network.js']) {
  vm.runInContext(fs.readFileSync(path.join(ROOT, file), 'utf8'), sandbox, { filename: file });
}
windowStub.__rmwChatGptStreamReducer = sandbox.__rmwChatGptStreamReducer;

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function sendTurn(stream) {
  posted.length = 0;
  nextStream = stream;
  const res = await windowStub.fetch('https://chatgpt.com/backend-api/f/conversation', {
    method: 'POST',
    headers: { authorization: 'Bearer test-token' },
    body: JSON.stringify({ action: 'next', conversation_id: CONV, model: 'gpt-6-thinking', messages: [{ id: 'u1', author: { role: 'user' }, content: { content_type: 'text', parts: ['make a prompt'] } }] }),
  });
  await res.text(); // the page consumes its own copy, like ChatGPT does
  for (let i = 0; i < 50; i += 1) {
    if (posted.some((m) => m?.type === 'CHATGPT_RESPONSE_COMPLETED')) break;
    await wait(10);
  }
  const signals = posted.filter((m) => m?.source === 'rmw-chatgpt-network-telemetry');
  return {
    started: signals.filter((m) => m.type === 'CHATGPT_RESPONSE_STARTED').map((m) => m.payload),
    completed: signals.filter((m) => m.type === 'CHATGPT_RESPONSE_COMPLETED').map((m) => m.payload),
  };
}

async function run() {
  let failures = 0;
  const check = (name, cond, extra) => {
    console.log((cond ? 'PASS  ' : 'FAIL  ') + name);
    if (!cond) { failures += 1; if (extra !== undefined) console.log('        ' + JSON.stringify(extra).slice(0, 800)); }
  };

  check('reducer installed in the MAIN-world sandbox', Boolean(sandbox.__rmwChatGptStreamReducer));

  // ---- sticky p/o stream through the real network script ------------------
  const sticky = await sendTurn(STICKY_STREAM);
  const done = sticky.completed[0] || {};
  check('sticky stream: exactly one started + one completed', sticky.started.length === 1 && sticky.completed.length === 1,
    { started: sticky.started.length, completed: sticky.completed.length });
  check('sticky stream: started names the visible reply, not the hidden system message',
    sticky.started[0]?.messageId === FINAL_ID, sticky.started[0]);
  check('sticky stream: completed names the visible reply', done.messageId === FINAL_ID, done.messageId);
  check('sticky stream: text is the full clean reply (fallbackMarkdown, cleaned)', done.text === STICKY_DISPLAY, done.text);
  check('sticky stream: rawText keeps the literal parts incl. repeated tokens', done.rawText === STICKY_RAW, done.rawText);
  check('sticky stream: model from the reply metadata', done.model === 'gpt-6-thinking', done.model);
  check('sticky stream: stopReason end_turn', done.stopReason === 'end_turn', done.stopReason);
  check('sticky stream: auth header relayed for the authoritative fetch', done.authorizationHeader === 'Bearer test-token');

  // ---- legacy full-message frames still work -------------------------------
  const legacy = await sendTurn(LEGACY_STREAM);
  check('legacy frames: completed with full text', legacy.completed[0]?.text === 'Hello world' && legacy.completed[0]?.messageId === 'legacy-1', legacy.completed[0]);
  check('legacy frames: no rawText when identical to text', legacy.completed[0]?.rawText === undefined);

  // ---- repeated identical bare deltas are all kept -------------------------
  const plain = await sendTurn(PLAIN_STREAM);
  check('bare deltas: identical repeated tokens are not dropped', plain.completed[0]?.text === 'the the the end', plain.completed[0]?.text);

  check('completed carries the prompt id (for the deferred-reply wait)', done.promptMessageId === 'u1', done.promptMessageId);

  // ---- stream closes with no reply (Plus, image prompt, 2026-11-19) --------
  const EMPTY_STREAM = sse([
    '"v1"',
    { type: 'resume_conversation_token', kind: 'topic', token: 'REDACTED', conversation_id: CONV },
    { p: '', o: 'add', v: { message: msg(HIDDEN_SYSTEM_ID, 'system', { metadata: { is_visually_hidden_from_conversation: true } }), conversation_id: CONV } },
    { type: 'message_stream_complete', conversation_id: CONV },
    '[DONE]',
  ]);
  const empty = await sendTurn(EMPTY_STREAM);
  const emptyDone = empty.completed[0] || {};
  check('empty stream: one degraded completion, never the hidden message id',
    empty.completed.length === 1 && emptyDone.messageId === null && emptyDone.stopReason === 'no_response_started', emptyDone);
  check('empty stream: carries prompt id + auth header so the reply can be fetched later',
    emptyDone.promptMessageId === 'u1' && emptyDone.authorizationHeader === 'Bearer test-token', emptyDone);

  // ---- display helpers --------------------------------------------------------
  const PUA = (code) => String.fromCharCode(code);
  const entity = (name) => `${PUA(0xe200)}entity${PUA(0xe202)}["software","${name}"]${PUA(0xe201)}`;
  check('entity markers become their names (not "such as , , or .")',
    reducerApi.cleanFallbackMarkdown(`such as ${entity('Claude Code')}, ${entity('Cursor')}, or ${entity('OpenAI Codex')}.`) === 'such as Claude Code, Cursor, or OpenAI Codex.');
  check('citation markers are removed',
    reducerApi.cleanFallbackMarkdown(`Fact.${PUA(0xe200)}cite${PUA(0xe202)}turn0search1${PUA(0xe201)}`) === 'Fact.');
  check('raw <Entity value=".."/> tags become their value',
    reducerApi.cleanGenUiMarkup('such as <Entity category="software" value="Cursor"/>.') === 'such as Cursor.');
  const noFallback = msg('x', 'assistant', { content: { content_type: 'text', parts: ['### Title\n\n<text color="secondary" size="xs">5 seconds | 9:16</text>\n\n<WritingBlock id="1" variant="standard">Prompt body.</WritingBlock>'] } });
  check('toDisplayMarkdown without fallback strips WritingBlock/text tags',
    reducerApi.toDisplayMarkdown(noFallback) === '### Title\n\n5 seconds | 9:16\n\nPrompt body.', reducerApi.toDisplayMarkdown(noFallback));
  check('cleanFallbackMarkdown keeps escaped pipes inside table rows',
    reducerApi.cleanFallbackMarkdown('| a &#124; b | c |\n|---|---|') === '| a &#124; b | c |\n|---|---|');
  check('cleanFallbackMarkdown leaves code fences untouched',
    reducerApi.cleanFallbackMarkdown('```\n:::\n&amp; \\:\n```') === '```\n:::\n&amp; \\:\n```');

  // ---- visibility picking on a conversation-fetch payload ---------------------
  const fetched = [
    msg(HIDDEN_SYSTEM_ID, 'system', { metadata: { is_visually_hidden_from_conversation: true, turn_exchange_id: 't1' } }),
    msg('recap', 'assistant', { content: { content_type: 'reasoning_recap', content: 'Worked for 7s' }, metadata: { turn_exchange_id: 't1' } }),
    msg(FINAL_ID, 'assistant', { channel: 'final', content: { content_type: 'text', parts: ['answer'] }, metadata: { turn_exchange_id: 't1' } }),
  ];
  check('pickResponseMessage skips hidden system + reasoning recap', reducerApi.pickResponseMessage(fetched)?.id === FINAL_ID);
  check('tool image-gen message still counts as a visible reply',
    reducerApi.isUserVisibleResponse(msg('tool-1', 'tool', { content: { content_type: 'multimodal_text', parts: [{ content_type: 'image_asset_pointer', asset_pointer: 'sediment://file_1' }] } })));

  console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
  process.exit(failures ? 1 : 0);
}

run().catch((error) => { console.error(error); process.exit(1); });
