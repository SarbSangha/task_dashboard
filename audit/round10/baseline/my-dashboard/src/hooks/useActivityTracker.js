import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { activityAPI } from '../services/api';
import {
  STATUS,
  STATUS_RETRY_MS,
  advanceClock,
  clockCounters,
  heartbeatDue,
  makeDeviceId,
  normalizeClock,
  offsetFromServer,
  otherTabsAlive,
  removeTab,
  statusToPost,
  touchTab,
  DEVICE_ID_PATTERN,
} from '../utils/activityClock';

// How the counting works (one clock per browser, shared by all dashboard
// tabs, kept across reloads) is described in utils/activityClock.js.

const TICK_MS = 1000;
// Heartbeats carry running totals, so a longer gap loses no accuracy. One per
// browser, not per tab. Not longer than 40 s: presence (direct messages,
// groups, the activity "active now" count) treats last_seen older than 90 s
// as offline, so even one missed heartbeat (80 s) must stay inside that.
const HEARTBEAT_MS = 40 * 1000;
const HEARTBEAT_MIN_GAP_MS = 35 * 1000;
const THROTTLE_MS = 5 * 1000;
const TAB_CHECK_IN_MS = 5 * 1000;
const ACTIVITY_AUTH_BLOCK_KEY = 'rmw_activity_auth_block_until_v1';
const ACTIVITY_AUTH_BLOCK_MS = 60 * 1000;
const START_SESSION_DELAY_MS = 2500;
const CLOCK_KEY_PREFIX = 'rmw_activity_clock_v2:';
const TABS_KEY_PREFIX = 'rmw_activity_tabs_v2:';
const DEVICE_KEY = 'rmw_activity_device_v1';
// The per-tab leader lock the previous version used; removed on start.
const OLD_LEADER_KEY = 'rmw_activity_heartbeat_leader_v1';

const API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000';

// Throws only when storage itself is unavailable; an unreadable value is
// treated as missing (the clock then starts fresh) rather than as broken
// storage.
function readJson(key) {
  const raw = localStorage.getItem(key);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export default function useActivityTracker({ enabled, onAuthFailure, userId }) {
  const [status, setStatus] = useState(STATUS.ACTIVE);
  const [loginTime, setLoginTime] = useState(null);
  const [activeTime, setActiveTime] = useState(0);
  const [idleTime, setIdleTime] = useState(0);
  const [awayTime, setAwayTime] = useState(0);

  const userKey = `${userId ?? 'anon'}`;
  const userKeyRef = useRef(userKey);
  userKeyRef.current = userKey;
  // Read in the effect cleanup: false there means the user logged out.
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;

  const lastInteractionRef = useRef(Date.now());
  const statusRef = useRef(STATUS.ACTIVE);
  const startedRef = useRef(false);
  const lastActivitySignalRef = useRef(0);
  const heartbeatBackoffUntilRef = useRef(0);
  const heartbeatInFlightRef = useRef(false);
  const heartbeatIntervalRef = useRef(null);
  const timerIntervalRef = useRef(null);
  const serverSessionStartedRef = useRef(false);
  const authFailedRef = useRef(false);
  const lastTabCheckInRef = useRef(0);
  const tabIdRef = useRef(`tab-${Math.random().toString(36).slice(2)}-${Date.now()}`);
  // Fallbacks when localStorage is unavailable (blocked, private mode, full):
  // the tab then counts on its own, like before, and reports as its own device.
  const storageBrokenRef = useRef(false);
  const memoryClockRef = useRef(null);
  const memoryTabsRef = useRef({});
  const deviceIdRef = useRef(null);

  const markAuthFailed = useCallback(() => {
    authFailedRef.current = true;
    try {
      localStorage.setItem(ACTIVITY_AUTH_BLOCK_KEY, `${Date.now() + ACTIVITY_AUTH_BLOCK_MS}`);
    } catch {
      // no-op
    }
    if (typeof onAuthFailure === 'function') {
      onAuthFailure();
    }
  }, [onAuthFailure]);

  const isActivityBlockedByAuth = useCallback(() => {
    try {
      const raw = localStorage.getItem(ACTIVITY_AUTH_BLOCK_KEY);
      const until = Number(raw || 0);
      return Number.isFinite(until) && until > Date.now();
    } catch {
      return false;
    }
  }, []);

  const getDeviceId = useCallback(() => {
    if (deviceIdRef.current) return deviceIdRef.current;
    let id = null;
    try {
      id = localStorage.getItem(DEVICE_KEY);
      if (!id || !DEVICE_ID_PATTERN.test(id)) {
        id = makeDeviceId();
        localStorage.setItem(DEVICE_KEY, id);
      }
    } catch {
      id = makeDeviceId(); // this page only
    }
    deviceIdRef.current = id;
    return id;
  }, []);

  // `forUser` defaults to the current user; the effect cleanup passes the
  // user it started for, because on logout the current one is already gone.
  const loadClock = useCallback((now, forUser = userKeyRef.current) => {
    let raw = memoryClockRef.current;
    if (!storageBrokenRef.current) {
      try {
        raw = readJson(`${CLOCK_KEY_PREFIX}${forUser}`);
      } catch {
        storageBrokenRef.current = true;
      }
    }
    return normalizeClock(raw, forUser, now);
  }, []);

  const saveClock = useCallback((clock) => {
    memoryClockRef.current = clock;
    if (storageBrokenRef.current) return;
    try {
      localStorage.setItem(`${CLOCK_KEY_PREFIX}${clock.userKey}`, JSON.stringify(clock));
    } catch {
      storageBrokenRef.current = true;
    }
  }, []);

  const loadTabs = useCallback((forUser = userKeyRef.current) => {
    if (storageBrokenRef.current) return memoryTabsRef.current;
    try {
      return readJson(`${TABS_KEY_PREFIX}${forUser}`) || {};
    } catch {
      return memoryTabsRef.current;
    }
  }, []);

  const saveTabs = useCallback((tabs, forUser = userKeyRef.current) => {
    memoryTabsRef.current = tabs;
    if (storageBrokenRef.current) return;
    try {
      localStorage.setItem(`${TABS_KEY_PREFIX}${forUser}`, JSON.stringify(tabs));
    } catch {
      // the in-memory copy is enough for this tab
    }
  }, []);

  const canTalkToServer = useCallback(() => (
    !authFailedRef.current && !isActivityBlockedByAuth()
  ), [isActivityBlockedByAuth]);

  const sendStatus = useCallback(async (nextStatus) => {
    try {
      await activityAPI.updateStatus({ status: nextStatus, timestamp: new Date().toISOString() });
    } catch (error) {
      if (error?.response?.status === 401) {
        markAuthFailed();
        return;
      }
      // Let a later tick (from any tab) retry, but not before STATUS_RETRY_MS.
      const now = Date.now();
      const latest = loadClock(now);
      if (latest.postedStatus === nextStatus) {
        saveClock({ ...latest, postedStatus: null, statusRetryAt: now + STATUS_RETRY_MS });
      }
      console.warn('Activity status sync failed:', error?.message || error);
    }
  }, [loadClock, saveClock, markAuthFailed]);

  // Count the time since the last tick into the shared clock, update this
  // tab's display, and send a status change if the browser's status changed.
  const tick = useCallback(() => {
    const now = Date.now();
    const clock = advanceClock(loadClock(now), {
      now,
      visible: document.visibilityState === 'visible',
      lastInteractionAt: lastInteractionRef.current,
    });

    const toPost = serverSessionStartedRef.current && canTalkToServer() ? statusToPost(clock, now) : null;
    saveClock(toPost ? { ...clock, postedStatus: toPost } : clock);
    if (toPost) void sendStatus(toPost);

    if (now - lastTabCheckInRef.current >= TAB_CHECK_IN_MS) {
      lastTabCheckInRef.current = now;
      saveTabs(touchTab(loadTabs(), tabIdRef.current, now));
    }

    statusRef.current = clock.bucket;
    setStatus(clock.bucket);
    setActiveTime(Math.floor(clock.active));
    setIdleTime(Math.floor(clock.idle));
    setAwayTime(Math.floor(clock.away));
    return clock;
  }, [loadClock, saveClock, loadTabs, saveTabs, sendStatus, canTalkToServer]);

  const sessionDuration = useMemo(() => {
    if (!loginTime) return 0;
    return Math.max(0, Math.floor((Date.now() - loginTime) / 1000));
  }, [loginTime, activeTime, idleTime, awayTime]);

  const onUserActivity = useCallback(() => {
    if (!enabled) return;
    const now = Date.now();
    if (now - lastActivitySignalRef.current < THROTTLE_MS) return;
    lastActivitySignalRef.current = now;
    lastInteractionRef.current = now;
    // Coming back from idle: report ACTIVE now rather than on the next tick.
    if (document.visibilityState === 'visible' && statusRef.current !== STATUS.ACTIVE) {
      tick();
    }
  }, [enabled, tick]);

  // The browser's final counters, sent when the last dashboard tab closes.
  const endSessionPayload = useCallback((clock) => ({
    status: STATUS.OFFLINE,
    timestamp: new Date().toISOString(),
    device_id: getDeviceId(),
    ...clockCounters(clock),
  }), [getDeviceId]);

  // Leaves the tab registry; true when no other dashboard tab of this
  // browser is still open (only then does closing end the session).
  const leaveAndCheckLast = useCallback((forUser = userKeyRef.current) => {
    const now = Date.now();
    const tabs = removeTab(loadTabs(forUser), tabIdRef.current);
    saveTabs(tabs, forUser);
    return !otherTabsAlive(tabs, tabIdRef.current, now);
  }, [loadTabs, saveTabs]);

  const flushEndSessionBeacon = useCallback(() => {
    if (!enabled || !startedRef.current) return;
    const clock = tick(); // count up to this moment
    const isLastTab = leaveAndCheckLast();
    if (!isLastTab) return;
    if (!canTalkToServer()) return;
    saveClock({ ...clock, postedStatus: STATUS.OFFLINE });
    const blob = new Blob([JSON.stringify(endSessionPayload(clock))], { type: 'application/json' });
    navigator.sendBeacon(`${API_BASE}/api/activity/end-session`, blob);
  }, [enabled, tick, leaveAndCheckLast, canTalkToServer, saveClock, endSessionPayload]);

  useEffect(() => {
    if (!enabled) {
      return undefined;
    }

    let disposed = false;
    let startSessionTimerId = null;
    let firstHeartbeatTimerId = null;
    const effectUserKey = userKey;

    try {
      localStorage.removeItem(OLD_LEADER_KEY);
    } catch {
      // no-op
    }

    const start = async () => {
      if (startedRef.current) return;
      if (isActivityBlockedByAuth()) return;
      startedRef.current = true;
      setLoginTime(Date.now());

      try {
        await activityAPI.startSession();
        try {
          localStorage.removeItem(ACTIVITY_AUTH_BLOCK_KEY);
        } catch {
          // no-op
        }
        serverSessionStartedRef.current = true;
        authFailedRef.current = false;
        startedRef.current = true;
        // start-session sets the server status to ACTIVE.
        saveClock({ ...loadClock(Date.now()), postedStatus: STATUS.ACTIVE });
        if (!disposed) tick();
      } catch (error) {
        if (error?.response?.status === 401) {
          markAuthFailed();
          return;
        }
        console.warn('Activity session start failed:', error?.message || error);
      }
    };

    const sendHeartbeat = async () => {
      if (disposed) return;
      if (!canTalkToServer()) return;
      if (document.visibilityState !== 'visible') return;
      const now = Date.now();
      if (heartbeatInFlightRef.current) return;
      if (now < heartbeatBackoffUntilRef.current) return;

      // Shared spacing: whichever visible tab gets here first sends it.
      const clock = tick();
      if (!heartbeatDue(clock, now, HEARTBEAT_MIN_GAP_MS)) return;
      saveClock({ ...loadClock(now), heartbeatAt: now });

      heartbeatInFlightRef.current = true;
      try {
        const response = await activityAPI.heartbeat({
          status: clock.bucket || STATUS.ACTIVE,
          timestamp: new Date().toISOString(),
          device_id: getDeviceId(),
          ...clockCounters(clock),
        });
        // Correct for a PC clock that is off, so the day matches the server's.
        const latest = loadClock(Date.now());
        const offsetMs = offsetFromServer(response?.serverTime, Date.now(), latest.offsetMs);
        if (offsetMs !== latest.offsetMs) saveClock({ ...latest, offsetMs });
      } catch (error) {
        if (error?.response?.status === 401) {
          markAuthFailed();
          return;
        }
        if (error?.response?.status === 429) {
          heartbeatBackoffUntilRef.current = Date.now() + 60 * 1000;
        } else {
          console.warn('Activity heartbeat failed:', error?.message || error);
        }
      } finally {
        heartbeatInFlightRef.current = false;
      }
    };

    const handleVisibility = () => {
      if (document.visibilityState === 'visible') {
        lastInteractionRef.current = Date.now();
      }
      tick();
    };

    const handleBeforeUnload = () => {
      flushEndSessionBeacon();
    };

    startSessionTimerId = window.setTimeout(() => {
      if (disposed) return;
      void start();
    }, START_SESSION_DELAY_MS);

    const events = ['mousemove', 'mousedown', 'keydown', 'keypress', 'scroll', 'touchstart'];
    events.forEach((eventName) => window.addEventListener(eventName, onUserActivity, { passive: true }));
    document.addEventListener('visibilitychange', handleVisibility);
    window.addEventListener('beforeunload', handleBeforeUnload);

    tick();
    timerIntervalRef.current = window.setInterval(tick, TICK_MS);
    heartbeatIntervalRef.current = window.setInterval(sendHeartbeat, HEARTBEAT_MS);
    firstHeartbeatTimerId = window.setTimeout(() => {
      void sendHeartbeat();
    }, 3000 + Math.floor(Math.random() * 4000));

    return () => {
      disposed = true;
      const loggingOut = !enabledRef.current;
      const shouldEndServerSession = startedRef.current && serverSessionStartedRef.current && !authFailedRef.current;
      events.forEach((eventName) => window.removeEventListener(eventName, onUserActivity));
      document.removeEventListener('visibilitychange', handleVisibility);
      window.removeEventListener('beforeunload', handleBeforeUnload);
      if (startSessionTimerId) window.clearTimeout(startSessionTimerId);
      if (firstHeartbeatTimerId) window.clearTimeout(firstHeartbeatTimerId);
      if (timerIntervalRef.current) window.clearInterval(timerIntervalRef.current);
      if (heartbeatIntervalRef.current) window.clearInterval(heartbeatIntervalRef.current);
      timerIntervalRef.current = null;
      heartbeatIntervalRef.current = null;
      heartbeatInFlightRef.current = false;
      heartbeatBackoffUntilRef.current = 0;

      // Count this user's last seconds. Not via tick(): on logout the current
      // user key is already 'anon', and tick() would count into that clock.
      let clock = null;
      if (shouldEndServerSession) {
        const now = Date.now();
        clock = advanceClock(loadClock(now, effectUserKey), {
          now,
          visible: document.visibilityState === 'visible',
          lastInteractionAt: lastInteractionRef.current,
        });
        saveClock(clock);
      }
      const isLastTab = leaveAndCheckLast(effectUserKey);
      // Logging out always ends the session; otherwise only the last tab does.
      if (clock && (loggingOut || isLastTab)) {
        saveClock({ ...clock, postedStatus: STATUS.OFFLINE });
        void activityAPI.endSession(endSessionPayload(clock)).catch(() => {});
      }
      serverSessionStartedRef.current = false;
      authFailedRef.current = false;
      startedRef.current = false;
      statusRef.current = STATUS.OFFLINE;
      setStatus(STATUS.OFFLINE);
    };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, userKey, onUserActivity, flushEndSessionBeacon, tick, markAuthFailed]);

  return {
    status,
    loginTime,
    activeTime,
    idleTime,
    awayTime,
    sessionDuration,
    // Kept for compatibility (nothing calls it today). As before, the next
    // tick replaces it with the measured status.
    setBreakMode: (away = true) => {
      if (!enabled || !canTalkToServer()) return;
      void sendStatus(away ? STATUS.AWAY : STATUS.ACTIVE);
    },
  };
}
