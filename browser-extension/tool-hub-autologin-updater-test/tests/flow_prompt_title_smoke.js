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
const sandbox = { flowPromptAtArm: '', flowLastPromptText: '', flowPromptByBatchId: new Map() };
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
check('a one-word title without "..." is left as it is',
  sandbox.withFullFlowPrompt(row('Regenerate')).metadata.displayName === 'Regenerate');

// User report (2026-12-01): newer Flow writes a summary title, not the prompt's start.
const LONG = 'A photorealistic image of a luxury high-rise residential tower in Delhi NCR, captured at golden hour with warm '
  + 'sunlight reflecting off its glass facade. The building rises above lush landscaped gardens with palm trees, manicured '
  + 'lawns and a glowing infinity pool in the foreground. A few residents stroll along stone pathways while soft clouds drift '
  + 'across a pastel sky. Style: cinematic architectural photography, 16:9 aspect ratio, no text, logos or watermarks.';
sandbox.flowPromptAtArm = LONG;
check('a SUMMARY title whose words all occur in the typed prompt becomes the full prompt',
  sandbox.withFullFlowPrompt(row('Residential tower and residents ...')).metadata.displayName === LONG);
check('a summary title about something else is kept',
  sandbox.withFullFlowPrompt(row('Boy paragliding over hills ...')).metadata.displayName === 'Boy paragliding over hills ...');
check('a one-word title is not trusted as a summary',
  sandbox.withFullFlowPrompt(row('Tower ...')).metadata.displayName === 'Tower ...');
// Third report (2026-12-01): a summary title with NO ellipsis.
check('a summary title WITHOUT "..." becomes the full prompt when its words are all in it',
  sandbox.withFullFlowPrompt(row('Residential tower in Delhi NCR')).metadata.displayName === LONG);
check('... and an unrelated title without "..." is kept',
  sandbox.withFullFlowPrompt(row('Create an excel page')).metadata.displayName === 'Create an excel page');
// Fourth report (2026-12-01): a paraphrased summary ("speeding" / "speeds", "racing" / "race").
const RACE = 'Cinematic shot of a sleek red Formula race car that speeds along a coastal mountain road at sunset, '
  + 'dust and gravel flying from the rear tyres, low tracking camera, motion blur, golden light, 9:16 vertical, '
  + 'photorealistic, high detail, no text or logos.';
sandbox.flowPromptAtArm = RACE;
check('a paraphrased summary title (word forms differ) becomes the full prompt',
  sandbox.withFullFlowPrompt(row('Red racing car speeding')).metadata.displayName === RACE);
sandbox.flowPromptAtArm = '';
sandbox.flowPromptByBatchId.set('flowgen_1796125258144_r9voud', RACE);
const bound = sandbox.withFullFlowPrompt({ name: 'x', metadata: { displayName: 'Totally different words', batchId: 'flowgen_1796125258144_r9voud' } });
check('a row whose batch id was in the generate request gets that request\'s prompt, whatever the title says',
  bound.metadata.displayName === RACE && bound.metadata.rmwPromptSource === 'request-batch');
check('... another batch id is not touched by it',
  sandbox.withFullFlowPrompt({ name: 'y', metadata: { displayName: 'Totally different words', batchId: 'flowgen_1_other' } }).metadata.displayName === 'Totally different words');
sandbox.flowPromptByBatchId.clear();
// Seen live 2026-12-01 (test generation in the user's Flow): 'swimming' is not in the prompt ('gliding').
const LAKE = 'A cinematic photograph of a quiet mountain lake at sunrise, mist drifting over still water, a small wooden rowboat '
  + 'tied to an old pier, pine forests on both shores reflected in the lake, soft pink and orange sky, a pair of ducks gliding '
  + 'near the boat, gentle golden light touching the treetops, no text, logos or watermarks.';
sandbox.flowPromptAtArm = LAKE;
check('live case: "Ducks swimming on mountain lake" becomes the full lake prompt (3 of 4 words)',
  sandbox.withFullFlowPrompt(row('Ducks swimming on mountain lake')).metadata.displayName === LAKE);
sandbox.flowPromptAtArm = 'Residential tower in Delhi NCR at dusk';
check('... and a typed prompt barely longer than the title is not treated as a different, fuller prompt',
  sandbox.withFullFlowPrompt(row('Residential tower in Delhi NCR')).metadata.displayName === 'Residential tower in Delhi NCR');
sandbox.flowPromptAtArm = LONG;

sandbox.flowPromptAtArm = '';
sandbox.flowLastPromptText = FULL;
check('falls back to the last typed text', sandbox.withFullFlowPrompt(row('Regenerate frame without stamp i…')).metadata.displayName === FULL);
sandbox.flowLastPromptText = '';
check('nothing typed -> Flow title kept', sandbox.withFullFlowPrompt(row('Regenerate frame without stamp i...')).metadata.displayName === 'Regenerate frame without stamp i...');

console.log(failures ? `\n${failures} CHECK(S) FAILED` : '\nALL CHECKS PASSED');
process.exit(failures ? 1 : 0);
