'use strict';

// Round 11 (BUG-R11-E-07): where a sync starts reading local history.
//
// It used to be "now minus lookbackDays" (3) on every sync after the first. After any outage
// longer than that - the laptop off over a long weekend, the dashboard unreachable for days -
// the prompts from the gap were never sent. Now a sync reaches back to the LAST SUCCESSFUL sync
// (minus a safety margin for late token counts), or lookbackDays if that is further back, and
// never more than firstSyncDays.
const DAY = 24 * 60 * 60 * 1000;
const SAFETY_MARGIN_MS = DAY;

function computeSinceMs(nowMs, lastSyncMs, { lookbackDays, firstSyncDays }) {
  const oldestAllowed = nowMs - firstSyncDays * DAY;
  if (!lastSyncMs || !Number.isFinite(Number(lastSyncMs))) return oldestAllowed;
  const fromLastSync = Number(lastSyncMs) - SAFETY_MARGIN_MS;
  const lookback = nowMs - lookbackDays * DAY;
  return Math.max(oldestAllowed, Math.min(lookback, fromLastSync));
}

module.exports = { computeSinceMs, SAFETY_MARGIN_MS };
