// Activity time counting shared by every dashboard tab of one browser.
//
// Pure functions only (no React, no storage, no network) so every rule can be
// tested on its own - see my-dashboard/scripts/activity-clock.test.mjs. The
// hook (hooks/useActivityTracker.js) loads the clock from localStorage, runs
// it forward and saves it back once a second.
//
// Why one shared clock: each tab used to count its own seconds from 0 and
// report them, and the server kept the largest number. A page reload restarted
// the count (2 h, reload, 1 h more was stored as 2 h), and every tab reported
// its own status, so a hidden tab's "away" could overwrite the visible tab's
// "active". Now the browser keeps one set of totals for the day that survives
// reloads, and the status comes from the whole browser: active or idle while
// any dashboard tab is visible, away when none is.

export const STATUS = Object.freeze({
  ACTIVE: 'ACTIVE',
  IDLE: 'IDLE',
  AWAY: 'AWAY',
  OFFLINE: 'OFFLINE',
});

export const IDLE_TIMEOUT_MS = 5 * 60 * 1000;
// A visible tab refreshes visibleAt every second. The browser counts as "on
// the dashboard" for this long after the last refresh, which also covers the
// moment of switching from one dashboard tab to another.
export const VISIBLE_FRESH_MS = 3 * 1000;
// Longer than this between two counts means the browser was not running
// (computer asleep, browser closed); that time is not counted at all. Hidden
// tabs are throttled by Chrome to about one timer a minute, so this must stay
// above 60 s.
export const MAX_GAP_MS = 150 * 1000;
// A tab that has not checked in for this long is treated as gone.
export const TAB_ALIVE_MS = 90 * 1000;
export const DAY_SECONDS = 24 * 60 * 60;
// A PC clock this far off the server's is corrected for choosing the day.
export const CLOCK_SKEW_MIN_MS = 60 * 1000;
export const STATUS_RETRY_MS = 15 * 1000;

const BUCKET_FIELD = Object.freeze({ ACTIVE: 'active', IDLE: 'idle', AWAY: 'away' });

const finite = (value, fallback = 0) => (typeof value === 'number' && Number.isFinite(value) ? value : fallback);
const daySeconds = (value) => Math.min(DAY_SECONDS, Math.max(0, finite(value)));

// UTC calendar day, the same day the server files activity under.
export function utcDay(ms) {
  return new Date(ms).toISOString().slice(0, 10);
}

export function freshClock(userKey, now, carry = {}) {
  const offsetMs = finite(carry.offsetMs);
  return {
    v: 2,
    userKey,
    day: utcDay(now + offsetMs),
    active: 0,
    idle: 0,
    away: 0,
    countedAt: now,
    bucket: BUCKET_FIELD[carry.bucket] ? carry.bucket : null,
    visibleAt: finite(carry.visibleAt),
    visibleIdle: Boolean(carry.visibleIdle),
    interactionAt: finite(carry.interactionAt),
    postedStatus: typeof carry.postedStatus === 'string' ? carry.postedStatus : null,
    statusRetryAt: 0,
    heartbeatAt: 0,
    offsetMs,
  };
}

// Whatever was stored (or nothing), as a valid clock for this user and day.
// A new day or another user starts the counters at 0; the presence fields
// (visibility, last interaction) carry over for the same user so the status
// does not flicker at midnight.
export function normalizeClock(raw, userKey, now) {
  const stored = raw && typeof raw === 'object' ? raw : null;
  const offsetMs = finite(stored?.offsetMs);
  const day = utcDay(now + offsetMs);
  if (!stored || stored.v !== 2 || stored.userKey !== userKey) {
    return freshClock(userKey, now, { offsetMs });
  }
  if (stored.day !== day) {
    return freshClock(userKey, now, stored);
  }
  return {
    v: 2,
    userKey,
    day,
    active: daySeconds(stored.active),
    idle: daySeconds(stored.idle),
    away: daySeconds(stored.away),
    countedAt: finite(stored.countedAt, now),
    bucket: BUCKET_FIELD[stored.bucket] ? stored.bucket : null,
    visibleAt: finite(stored.visibleAt),
    visibleIdle: Boolean(stored.visibleIdle),
    interactionAt: finite(stored.interactionAt),
    postedStatus: typeof stored.postedStatus === 'string' ? stored.postedStatus : null,
    statusRetryAt: finite(stored.statusRetryAt),
    heartbeatAt: finite(stored.heartbeatAt),
    offsetMs,
  };
}

// Run the clock forward to `now`, as seen from one tab.
export function advanceClock(clock, { now, visible, lastInteractionAt = 0 }) {
  const next = { ...clock };
  next.interactionAt = Math.max(finite(next.interactionAt), finite(lastInteractionAt));

  // 1. The time since the last count belongs to the state the browser was in
  //    during it. A gap that is too long (asleep), or negative (the PC clock
  //    moved back), is not counted.
  const elapsed = now - finite(next.countedAt, now);
  const field = BUCKET_FIELD[next.bucket];
  if (field && elapsed > 0 && elapsed <= MAX_GAP_MS) {
    next[field] = Math.min(DAY_SECONDS, next[field] + elapsed / 1000);
  }
  next.countedAt = now;

  // 2. The state from now on.
  if (visible) {
    next.visibleAt = now;
    next.visibleIdle = now - next.interactionAt >= IDLE_TIMEOUT_MS;
  }
  const sinceVisible = now - finite(next.visibleAt);
  const onDashboard = sinceVisible >= 0 && sinceVisible <= VISIBLE_FRESH_MS;
  next.bucket = onDashboard ? (next.visibleIdle ? STATUS.IDLE : STATUS.ACTIVE) : STATUS.AWAY;
  return next;
}

// The status to send now, or null: only when it changed since the last one
// sent (by any tab), and not while a failed send is waiting to be retried.
export function statusToPost(clock, now) {
  if (!clock.bucket || clock.bucket === clock.postedStatus) return null;
  if (now < finite(clock.statusRetryAt)) return null;
  return clock.bucket;
}

export function heartbeatDue(clock, now, minGapMs) {
  const last = finite(clock.heartbeatAt);
  return now < last || now - last >= minGapMs;
}

export function clockCounters(clock) {
  return {
    active_seconds: Math.floor(daySeconds(clock.active)),
    idle_seconds: Math.floor(daySeconds(clock.idle)),
    away_seconds: Math.floor(daySeconds(clock.away)),
    counter_day: clock.day,
  };
}

// Offset to add to this PC's clock to get the server's, from a heartbeat
// reply. Small differences (network delay, ordinary drift) count as none.
export function offsetFromServer(serverTimeIso, clientNow, currentOffset = 0) {
  const serverMs = Date.parse(serverTimeIso || '');
  if (!Number.isFinite(serverMs)) return finite(currentOffset);
  const offset = serverMs - clientNow;
  return Math.abs(offset) >= CLOCK_SKEW_MIN_MS ? Math.round(offset) : 0;
}

// --- Open dashboard tabs ---------------------------------------------------
// {tabId: lastCheckInMs}. Used only to decide whether closing a tab ends the
// session: it does only when no other dashboard tab is still open.
export function touchTab(tabs, tabId, now) {
  const next = {};
  Object.entries(tabs && typeof tabs === 'object' ? tabs : {}).forEach(([id, at]) => {
    if (finite(at, -1) >= 0 && now - at <= TAB_ALIVE_MS && at <= now + TAB_ALIVE_MS) next[id] = at;
  });
  next[tabId] = now;
  return next;
}

export function removeTab(tabs, tabId) {
  const next = { ...(tabs && typeof tabs === 'object' ? tabs : {}) };
  delete next[tabId];
  return next;
}

export function otherTabsAlive(tabs, tabId, now) {
  return Object.entries(tabs && typeof tabs === 'object' ? tabs : {}).some(
    ([id, at]) => id !== tabId && finite(at, -1) >= 0 && now - at <= TAB_ALIVE_MS,
  );
}

export function makeDeviceId() {
  try {
    if (globalThis.crypto?.randomUUID) return `b-${globalThis.crypto.randomUUID()}`;
  } catch {
    // fall through
  }
  return `b-${Math.random().toString(36).slice(2)}${Date.now().toString(36)}`;
}

export const DEVICE_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;
