// Flow prompt titles (content-flow.js withFullFlowPrompt): Flow names a
// generation "Regenerate frame without stamp i..." - the extension reports the
// full prompt typed in the composer instead. Runs the REAL function, cut out
// of content-flow.js, against the composer state it reads.
// Run: node tests/flow_prompt_title_smoke.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let failures = 0;
function check(name, ok) {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`);
  if (!ok) failures += 1;
}

const src = fs.readFileSync(path.join(__dirname, '..', 'content-flow.js'), 'utf8');
const start = src.indexOf('const FLOW_TITLE_ELLIPSIS_RE');
const end = src.indexOf('function onFlowNetworkGenerationMessage');
check('the function is in content-flow.js', start > 0 && end > start);
const sandbox = { flowPromptAtArm: '', flowLastPromptText: '' };
vm.createContext(sandbox);
vm.runInContext(`${src.slice(start, end)}\nthis.withFullFlowPrompt = withFullFlowPrompt;`, sandbox);

const FULL = 'Regenerate frame without stamp in the corner, keep the paper texture and warm light';
const row = (displayName) => ({ name: 'f5e03a27', metadata: { displayName, primaryMediaId: 'f5e03a27', batchId: 'b1' } });

sandbox.flowPromptAtArm = FULL;
const fixed = sandbox.withFullFlowPrompt(row('Regenerate frame without stamp i...'));
check('a cut title becomes the full typed prompt', fixed.metadata.displayName === FULL);
check("Flow's own title is kept as rmwFlowTitle", fixed.metadata.rmwFlowTitle === 'Regenerate frame without stamp i...');
check('the other row fields are untouched', fixed.name === 'f5e03a27' && fixed.metadata.batchId === 'b1');

check('a different prompt in the box is not used',
  sandbox.withFullFlowPrompt(row('Boy paragliding over hills i...')).metadata.displayName === 'Boy paragliding over hills i...');
check('a title without "..." is left as it is',
  sandbox.withFullFlowPrompt(row('Regenerate frame')).metadata.displayName === 'Regenerate frame');

sandbox.flowPromptAtArm = '';
sandbox.flowLastPromptText = FULL;
check('falls back to the last typed text', sandbox.withFullFlowPrompt(row('Regenerate frame without stamp i…')).metadata.displayName === FULL);
sandbox.flowLastPromptText = '';
check('nothing typed -> Flow title kept', sandbox.withFullFlowPrompt(row('Regenerate frame without stamp i...')).metadata.displayName === 'Regenerate frame without stamp i...');

console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
process.exit(failures ? 1 : 0);
