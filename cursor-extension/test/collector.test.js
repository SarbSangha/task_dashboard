// node --test test/collector.test.js   (from cursor-extension/; needs Node 22.5+ for node:sqlite)
// Round 11 (PERF-R11-A-02): the history read is composer-first and runs on a worker thread.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { DatabaseSync } = require('node:sqlite');
const collector = require('../lib/collector');

const NOW = Date.now();
const DAY = 24 * 60 * 60 * 1000;
const SINCE = NOW - 3 * DAY;

function makeDb() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cursor-state-'));
  const file = path.join(dir, 'state.vscdb');
  const db = new DatabaseSync(file);
  db.exec('CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)');
  db.exec('CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value BLOB)');
  const put = db.prepare('INSERT INTO cursorDiskKV (key, value) VALUES (?, ?)');
  const row = (key, obj) => put.run(key, JSON.stringify(obj));

  // An old conversation (last changed 30 days ago): must not be read at all.
  row('composerData:old', {
    name: 'Old chat', createdAt: NOW - 31 * DAY, lastUpdatedAt: NOW - 30 * DAY,
    fullConversationHeadersOnly: [{ bubbleId: 'b1', type: 1 }],
  });
  row('bubbleId:old:b1', { type: 1, text: 'old prompt', createdAt: NOW - 30 * DAY });

  // A recent conversation: its prompt and the answer's tokens are read; the answer's text is not needed.
  row('composerData:new', {
    name: 'New chat', createdAt: NOW - DAY, lastUpdatedAt: NOW - DAY + 60_000,
    fullConversationHeadersOnly: [{ bubbleId: 'b2', type: 1 }, { bubbleId: 'b3', type: 2 }],
  });
  row('bubbleId:new:b2', { type: 1, text: 'new prompt', createdAt: NOW - DAY, unifiedMode: 2 });
  row('bubbleId:new:b3', {
    type: 2, text: 'x'.repeat(50_000), createdAt: NOW - DAY + 30_000,
    tokenCount: { inputTokens: 1200, outputTokens: 340 }, modelInfo: { modelName: 'claude-4.5-sonnet' },
  });

  // A conversation with no lastUpdatedAt and no header list: read by key prefix (safe default).
  row('composerData:nohdr', { name: 'No headers', createdAt: NOW - 2 * DAY });
  row('bubbleId:nohdr:b4', { type: 1, text: 'prefix prompt', createdAt: NOW - 2 * DAY });

  // A recent-looking old conversation with a prompt older than the window: filtered at the end as before.
  row('composerData:mixed', {
    name: 'Mixed', createdAt: NOW - 10 * DAY, lastUpdatedAt: NOW - DAY,
    fullConversationHeadersOnly: [{ bubbleId: 'b5', type: 1 }, { bubbleId: 'b6', type: 1 }],
  });
  row('bubbleId:mixed:b5', { type: 1, text: 'too old', createdAt: NOW - 10 * DAY });
  row('bubbleId:mixed:b6', { type: 1, text: 'recent in old chat', createdAt: NOW - DAY });
  db.close();
  return file;
}

test('readPrompts reads only conversations changed inside the window, by key', async () => {
  const file = makeDb();
  const seen = [];
  const db = await collector.openDb(file);
  const all = db.all;
  db.all = (sql, params) => { seen.push({ sql, params }); return all(sql, params); };
  const prompts = collector.readPrompts(db, { sinceMs: SINCE });
  db.close();

  assert.deepEqual(prompts.map(p => p.id).sort(), ['mixed:b6', 'new:b2', 'nohdr:b4']);
  const fresh = prompts.find(p => p.id === 'new:b2');
  assert.equal(fresh.text, 'new prompt');
  assert.equal(fresh.inputTokens, 1200);
  assert.equal(fresh.outputTokens, 340);
  assert.equal(fresh.responses, 1);
  assert.deepEqual(fresh.models, ['claude-4.5-sonnet']);
  assert.equal(fresh.mode, 'agent');

  // No statement scanned every bubble: the bubble reads are by exact key or by one conversation's prefix.
  const bubbleReads = seen.filter(s => /bubbleId/.test(s.sql) || (s.params || []).some(p => String(p).startsWith('bubbleId:')));
  assert.ok(bubbleReads.length >= 2, 'bubbles were read');
  for (const s of bubbleReads) {
    assert.ok(!/LIKE 'bubbleId:%'/.test(s.sql), `full bubble scan: ${s.sql}`);
    assert.ok(/key IN \(/.test(s.sql) || /key LIKE \?/.test(s.sql), s.sql);
  }
  // The old conversation's keys were never asked for.
  const asked = bubbleReads.flatMap(s => s.params || []);
  assert.ok(!asked.some(k => String(k).startsWith('bubbleId:old:')), 'old conversation was skipped');
  assert.ok(asked.includes('bubbleId:new:b2') && asked.includes('bubbleId:new:b3'));
  assert.ok(asked.includes('bubbleId:nohdr:%'));
});

test('readPrompts with no window still returns everything (first sync)', async () => {
  const file = makeDb();
  const db = await collector.openDb(file);
  const prompts = collector.readPrompts(db, { sinceMs: 0 });
  db.close();
  assert.deepEqual(prompts.map(p => p.id).sort(), ['mixed:b5', 'mixed:b6', 'new:b2', 'nohdr:b4', 'old:b1']);
});

test('collectLocal reads on a worker thread and returns auth + prompts', async () => {
  const file = makeDb();
  const result = await collector.collectLocal(file, { sinceMs: SINCE, includeText: true, maxTextChars: 5 });
  assert.equal(result.worker, true);
  assert.equal(result.engine, 'node:sqlite');
  assert.equal(result.auth.token, null);
  assert.deepEqual(result.prompts.map(p => p.id).sort(), ['mixed:b6', 'new:b2', 'nohdr:b4']);
  assert.equal(result.prompts.find(p => p.id === 'new:b2').text, 'new p');
  assert.equal(result.prompts.find(p => p.id === 'new:b2').textTruncated, true);
});

test('collectLocal reports a missing database as an error, not a crash', async () => {
  await assert.rejects(collector.collectLocal(path.join(os.tmpdir(), 'no-such-dir', 'state.vscdb'), {}), /not found/);
});
