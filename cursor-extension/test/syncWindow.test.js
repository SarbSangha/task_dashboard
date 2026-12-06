// node --test test/syncWindow.test.js   (from cursor-extension/)
// Round 11 (BUG-R11-E-07): a sync after a long outage reaches back to the last successful sync.
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { computeSinceMs, SAFETY_MARGIN_MS } = require('../lib/syncWindow');

const DAY = 24 * 60 * 60 * 1000;
const NOW = Date.UTC(2026, 11, 2, 12);
const C = { lookbackDays: 3, firstSyncDays: 30 };

test('first sync reads firstSyncDays back', () => {
  assert.equal(computeSinceMs(NOW, undefined, C), NOW - 30 * DAY);
});

test('a regular sync (last one minutes ago) still re-reads lookbackDays for late token counts', () => {
  assert.equal(computeSinceMs(NOW, NOW - 5 * 60 * 1000, C), NOW - 3 * DAY);
});

test('after a 10-day outage the gap is covered (was: only the last 3 days)', () => {
  const lastSync = NOW - 10 * DAY;
  assert.equal(computeSinceMs(NOW, lastSync, C), lastSync - SAFETY_MARGIN_MS);
});

test('never further back than firstSyncDays', () => {
  assert.equal(computeSinceMs(NOW, NOW - 90 * DAY, C), NOW - 30 * DAY);
});
