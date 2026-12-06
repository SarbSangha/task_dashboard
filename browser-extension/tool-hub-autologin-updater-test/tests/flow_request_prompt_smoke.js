// The Flow prompt read from the generate request body (content-flow-network.js
// extractPromptFromRequestBody) - user report 2026-12-01: the composer listener saw
// nothing, so only Flow's cut title reached the dashboard. Runs the REAL functions cut
// out of the file. Run: node tests/flow_request_prompt_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok, extra) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) { failures += 1; if (extra !== undefined) console.log('        ' + String(extra).slice(0, 400)); }
}

const src = fs.readFileSync(path.join(__dirname, '..', 'content-flow-network.js'), 'utf8');
const start = src.indexOf('const PROMPT_MIN_WORDS');
const end = src.indexOf('function postGeneratePrompt');
check('the functions are in content-flow-network.js', start > 0 && end > start);
const sandbox = { URLSearchParams, JSON, Array, Object, Set, decodeURIComponent, FormData: undefined };
vm.createContext(sandbox);
vm.runInContext(`${src.slice(start, end)}\nthis.extract = extractPromptFromRequestBody; this.batchIds = batchIdsInRequestBody;`, sandbox);

const PROMPT = 'Luxury apartment living room interior in Gurgaon, floor-to-ceiling windows at dusk, warm lamps, '
  + 'marble floor, a grey sofa with cushions, photorealistic, 16:9, no text or watermarks.';
const TOKEN = '03AFcWeA' + 'x'.repeat(900) + 'Q9';
const inner = [null, PROMPT, 1, [null, '16:9', null, 'daec0266-6cf1-47f0-9ec7-8b51c78d90ec'], TOKEN, 'https://flow.google.com/project/abc'];
const freq = JSON.stringify([[['as29s', JSON.stringify(inner), null, 'generic']]]);
const body = `f.req=${encodeURIComponent(freq)}&at=${encodeURIComponent('AFl' + 'y'.repeat(60) + ':1764589000000')}&`;

check('batchexecute body (f.req, JSON inside JSON) -> the prompt', sandbox.extract(body) === PROMPT, sandbox.extract(body));
check('a URLSearchParams body works too', sandbox.extract(new URLSearchParams(body)) === PROMPT);
check('a plain JSON body works', sandbox.extract(JSON.stringify({ prompt: PROMPT, token: TOKEN, id: 'x' })) === PROMPT);
check('the reCAPTCHA token / ids / URL never win', !/^03AFcWeA|^https?:/.test(sandbox.extract(body)));
check('no words -> nothing', sandbox.extract('f.req=' + encodeURIComponent(JSON.stringify([['as29s', '"abc"']]))) === '');
check('empty / binary bodies -> nothing', sandbox.extract('') === '' && sandbox.extract(null) === '' && sandbox.extract(new Uint8Array(4)) === '');
check('a huge prompt is cut to 2000 characters', sandbox.extract(JSON.stringify({ p: 'word '.repeat(1000) })).length === 2000);

const withBatch = `f.req=${encodeURIComponent(JSON.stringify([[['as29s', JSON.stringify([PROMPT, 'flowgen_1796125258144_r9voud', 2]), null, 'generic']]]))}&`;
check('the batch id minted by the page is found in the generate request', JSON.stringify(sandbox.batchIds(withBatch)) === '["flowgen_1796125258144_r9voud"]');
check('... none when there is none', sandbox.batchIds(body).length === 0);

const flow = fs.readFileSync(path.join(__dirname, '..', 'content-flow.js'), 'utf8');
check('content-flow.js takes the FLOW_NETWORK_PROMPT message as the prompt for this cycle',
  flow.includes("data.type === 'FLOW_NETWORK_PROMPT'") && flow.includes('flowPromptAtArm = prompt;'));
check('the fetch and XHR paths both post the prompt of a held generate call', (src.match(/postGeneratePrompt\(/g) || []).length === 4);
check('a fetch(Request) call (how Flow sends it, seen live) is read from a clone of the Request',
  src.includes('input instanceof Request') && src.includes('input.clone().text().then((text) => postGeneratePrompt(text, url))'));

console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
process.exit(failures ? 1 : 0);
