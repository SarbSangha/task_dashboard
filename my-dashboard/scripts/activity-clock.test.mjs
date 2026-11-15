// Branch-by-branch check of src/utils/activityClock.js.
// Run:  node scripts/activity-clock.test.mjs
import {
  STATUS, IDLE_TIMEOUT_MS, MAX_GAP_MS, DAY_SECONDS, STATUS_RETRY_MS, TAB_ALIVE_MS, DEVICE_ID_PATTERN,
  utcDay, freshClock, normalizeClock, advanceClock, statusToPost, heartbeatDue, clockCounters,
  offsetFromServer, touchTab, removeTab, otherTabsAlive, makeDeviceId,
} from '../src/utils/activityClock.js';

const failures = [];
function check(name, ok, detail = '') {
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${!ok && detail !== '' ? `  (${JSON.stringify(detail)})` : ''}`);
  if (!ok) failures.push(name);
}

const T0 = Date.UTC(2026, 10, 13, 6, 0, 0); // 13 Nov 2026 06:00 UTC = 11:30 IST
const U = 'user-7';

// Run one browser for `seconds`, ticking every second, from a given clock.
function run(clock, { from, seconds, visible = true, interactEvery = 10 }) {
  let c = clock;
  // Like the hook: a page starts with "last interaction = page load".
  let lastInteraction = c.interactionAt || from;
  for (let s = 1; s <= seconds; s += 1) {
    const now = from + s * 1000;
    if (visible && interactEvery && s % interactEvery === 0) lastInteraction = now;
    c = advanceClock(c, { now, visible, lastInteractionAt: lastInteraction });
  }
  return c;
}

// 1. Reload keeps the day's totals (the reported bug: 2 h, reload, 1 h = 3 h).
{
  let c = normalizeClock(null, U, T0);
  c = run(c, { from: T0, seconds: 7200 });
  const stored = JSON.parse(JSON.stringify(c));           // page unload: saved
  let after = normalizeClock(stored, U, T0 + 7200_000 + 5000); // new page, 5 s later
  after = run(after, { from: T0 + 7205_000, seconds: 3600 });
  check('reload keeps counting: ~3 h active', Math.abs(after.active - 10805) <= 2, after.active);
}

// 2. Switching between two dashboard tabs never shows "away".
{
  let c = run(normalizeClock(null, U, T0), { from: T0, seconds: 10 });
  // tab A goes hidden at T0+10s; A ticks once (hidden), then B (visible) ticks
  c = advanceClock(c, { now: T0 + 10_500, visible: false });
  const bucketDuringSwitch = c.bucket;
  c = advanceClock(c, { now: T0 + 11_000, visible: true, lastInteractionAt: T0 + 11_000 });
  check('tab switch stays ACTIVE', bucketDuringSwitch === STATUS.ACTIVE && c.bucket === STATUS.ACTIVE,
    [bucketDuringSwitch, c.bucket]);
  check('tab switch posts no status change', statusToPost({ ...c, postedStatus: STATUS.ACTIVE }, T0 + 11_000) === null);
}

// 3. All tabs hidden -> AWAY after ~3 s, and away seconds are counted.
{
  let c = run(normalizeClock(null, U, T0), { from: T0, seconds: 5 });
  c = run(c, { from: T0 + 5000, seconds: 60, visible: false });
  check('no visible tab -> AWAY', c.bucket === STATUS.AWAY, c.bucket);
  check('away seconds counted (~57 s)', c.away >= 55 && c.away <= 58, c.away);
}

// 4. Idle after 5 min without interaction; an interaction in ANOTHER tab
//    (shared interactionAt) keeps the browser active.
{
  let c = run(normalizeClock(null, U, T0), { from: T0, seconds: 1, interactEvery: 1 });
  c = run(c, { from: T0 + 1000, seconds: IDLE_TIMEOUT_MS / 1000 + 5, interactEvery: 0 });
  check('5 min without interaction -> IDLE', c.bucket === STATUS.IDLE, c.bucket);
  const otherTabTouched = { ...c, interactionAt: T0 + 400_000 }; // another tab saw a click
  const d = advanceClock(otherTabTouched, { now: T0 + 400_500, visible: true, lastInteractionAt: 0 });
  check('interaction in another tab -> ACTIVE', d.bucket === STATUS.ACTIVE, d.bucket);
}

// 5. Throttled hidden tab (one tick a minute) still counts the minute as away;
//    a computer-sleep gap (> MAX_GAP) is not counted at all.
{
  let c = run(normalizeClock(null, U, T0), { from: T0, seconds: 5, visible: false });
  const before = c.away;
  c = advanceClock(c, { now: T0 + 5000 + 60_000, visible: false });
  check('60 s throttled tick counted as away', Math.abs(c.away - before - 60) < 0.01, c.away - before);
  const beforeSleep = c.away;
  c = advanceClock(c, { now: c.countedAt + MAX_GAP_MS + 3_600_000, visible: false });
  check('sleep gap not counted', c.away === beforeSleep, c.away - beforeSleep);
}

// 6. Clock moved back: nothing counted, no negative values.
{
  let c = run(normalizeClock(null, U, T0), { from: T0, seconds: 10 });
  const a = c.active;
  c = advanceClock(c, { now: T0 - 60_000, visible: true });
  check('clock moved back counts nothing', c.active === a && c.countedAt === T0 - 60_000, c.active);
  c = advanceClock(c, { now: T0 - 59_000, visible: true });
  check('...and counting resumes after', c.active > a, c.active);
}

// 7. New UTC day: counters restart, presence carries over (no idle flicker).
{
  const late = Date.UTC(2026, 10, 13, 23, 59, 50);
  let c = run(normalizeClock(null, U, late), { from: late, seconds: 5, interactEvery: 1 });
  const next = normalizeClock(JSON.parse(JSON.stringify(c)), U, late + 15_000);
  check('new day restarts counters', next.day === '2026-11-14' && next.active === 0, [next.day, next.active]);
  const ticked = advanceClock(next, { now: late + 16_000, visible: true, lastInteractionAt: 0 });
  check('new day keeps last interaction (still ACTIVE)', ticked.bucket === STATUS.ACTIVE, ticked.bucket);
}

// 8. Another user in this browser starts from zero; corrupt storage -> fresh.
{
  const c = run(normalizeClock(null, U, T0), { from: T0, seconds: 30 });
  const other = normalizeClock(JSON.parse(JSON.stringify(c)), 'user-9', T0 + 31_000);
  check('other user starts at 0', other.active === 0 && other.userKey === 'user-9');
  const junk = normalizeClock({ v: 2, userKey: U, day: utcDay(T0), active: 'x', idle: -5, away: 1e12, countedAt: 'y' }, U, T0);
  check('corrupt values sanitised', junk.active === 0 && junk.idle === 0 && junk.away === DAY_SECONDS && junk.countedAt === T0,
    [junk.active, junk.idle, junk.away, junk.countedAt]);
  check('non-object storage -> fresh', normalizeClock('garbage', U, T0).active === 0);
}

// 9. Status posting: only on change; never while a retry is pending.
{
  const c = { ...freshClock(U, T0), bucket: STATUS.AWAY, postedStatus: STATUS.ACTIVE };
  check('posts on change', statusToPost(c, T0) === STATUS.AWAY);
  check('no post when unchanged', statusToPost({ ...c, postedStatus: STATUS.AWAY }, T0) === null);
  check('no post while retry pending', statusToPost({ ...c, statusRetryAt: T0 + STATUS_RETRY_MS }, T0) === null);
  check('posts after retry time', statusToPost({ ...c, statusRetryAt: T0 + STATUS_RETRY_MS }, T0 + STATUS_RETRY_MS) === STATUS.AWAY);
  check('no post before the first count', statusToPost(freshClock(U, T0), T0) === null);
}

// 10. Heartbeat spacing shared by all tabs.
{
  const c = { ...freshClock(U, T0), heartbeatAt: T0 };
  check('heartbeat not due inside gap', !heartbeatDue(c, T0 + 49_000, 50_000));
  check('heartbeat due after gap', heartbeatDue(c, T0 + 50_000, 50_000));
  check('heartbeat due if clock went back', heartbeatDue(c, T0 - 1000, 50_000));
}

// 11. Server clock correction.
{
  check('small skew ignored', offsetFromServer(new Date(T0 + 5000).toISOString(), T0, 0) === 0);
  check('large skew used', offsetFromServer(new Date(T0 + 3 * 3600_000).toISOString(), T0, 0) === 3 * 3600_000);
  check('bad server time keeps current', offsetFromServer('nope', T0, 1234) === 1234);
  // PC 3 h behind: at server 01:00 UTC on the 14th the PC says 22:00 on the 13th.
  const pcNow = Date.UTC(2026, 10, 13, 22, 0, 0);
  const c = normalizeClock({ ...freshClock(U, pcNow), offsetMs: 3 * 3600_000, day: '2026-11-14' }, U, pcNow);
  check('day follows the server with offset', c.day === '2026-11-14', c.day);
}

// 12. Counters payload: whole seconds, clamped, carries the day.
{
  const p = clockCounters({ ...freshClock(U, T0), active: 12.9, idle: 1e9, away: -3 });
  check('payload floored/clamped', p.active_seconds === 12 && p.idle_seconds === DAY_SECONDS && p.away_seconds === 0
    && p.counter_day === utcDay(T0), p);
}

// 13. Open-tab registry.
{
  let tabs = touchTab({ stale: T0 - TAB_ALIVE_MS - 1, future: T0 + 10 * TAB_ALIVE_MS, junk: 'x' }, 'A', T0);
  check('stale / future / junk tabs pruned', Object.keys(tabs).join() === 'A', tabs);
  tabs = touchTab(tabs, 'B', T0 + 1000);
  check('other tab alive', otherTabsAlive(tabs, 'A', T0 + 2000));
  check('last tab: none other alive', !otherTabsAlive(removeTab(tabs, 'B'), 'A', T0 + 2000));
  check('hidden tab checked in 60 s ago still alive', otherTabsAlive({ B: T0 }, 'A', T0 + 60_000));
  check('tab gone after 90 s', !otherTabsAlive({ B: T0 }, 'A', T0 + TAB_ALIVE_MS + 1));
}

// 14. Two tabs racing on the shared clock never double count.
{
  let shared = normalizeClock(null, U, T0);
  shared = advanceClock(shared, { now: T0, visible: true, lastInteractionAt: T0 });
  for (let s = 1; s <= 600; s += 1) {
    const now = T0 + s * 1000;
    // both tabs read the same stored clock, A (visible) and B (hidden) advance it, last write wins
    const a = advanceClock(shared, { now, visible: true, lastInteractionAt: now });
    const b = advanceClock(shared, { now: now + 3, visible: false });
    shared = s % 2 ? a : b;
  }
  const total = shared.active + shared.idle + shared.away;
  check('two tabs: counted time == wall time (no double count)', Math.abs(total - 600) <= 1, total);
  check('two tabs: it was all active time', shared.away < 1, shared.away);
}

// 15. Device ids match what the server accepts.
{
  const ids = Array.from({ length: 50 }, makeDeviceId);
  check('device ids valid for the server', ids.every((id) => DEVICE_ID_PATTERN.test(id)), ids.find((id) => !DEVICE_ID_PATTERN.test(id)));
  check('device ids unique', new Set(ids).size === ids.length);
}

console.log(`\nFAILURES: ${failures.length}${failures.length ? ` ${JSON.stringify(failures)}` : ''}`);
process.exit(failures.length ? 1 : 0);
