import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { subscribeRealtimeNotifications, taskAPI } from '../../../services/api';
import { formatDateTimeIndia } from '../../../utils/dateTime';
import { loadSoundConfig } from '../../../utils/notificationSoundPlayer';
import NotificationSoundSettings from './NotificationSoundSettings';
import { isSilentRealtimeEvent } from '../../../hooks/useBackgroundRealtimeAlerts';
import './NotificationCenter.css';

// Settings -> Notifications. Replaces NotificationsPanel.jsx (kept on disk)
// with a list-first layout:
//   - All / Unread tabs with counts (filtered client-side from one fetch)
//   - grouped by Today / Yesterday / Earlier, icon + colour per event type
//   - relative times ("5m ago", exact time on hover)
//   - click an unread item to mark it read; compact read/remove icon buttons
//   - sound settings folded into an expandable row instead of pushing the
//     list below the fold
//   - background refreshes never blank the list (skeleton on first load only)

const EVENT_STYLES = [
  // Order matters: "task_approver_designated" must read as Assigned, not
  // Approved, so the assignment patterns are tested before /approv/.
  { test: /reject|declin|return|fail/i, icon: 'x', tone: 'error', label: 'Rejected' },
  { test: /assign|receiv|designat/i, icon: 'user', tone: 'primary', label: 'Assigned' },
  { test: /approv/i, icon: 'check', tone: 'success', label: 'Approved' },
  { test: /submit/i, icon: 'upload', tone: 'info', label: 'Submitted' },
  { test: /start/i, icon: 'play', tone: 'primary', label: 'Started' },
  { test: /comment|message/i, icon: 'chat', tone: 'info', label: 'Comment' },
  { test: /edit|updat/i, icon: 'pencil', tone: 'muted', label: 'Edited' },
  { test: /due|overdue|remind/i, icon: 'clock', tone: 'warning', label: 'Reminder' },
];

function eventStyle(eventType) {
  const type = `${eventType || ''}`;
  return EVENT_STYLES.find((style) => style.test.test(type))
    || { icon: 'bell', tone: 'muted', label: type ? type.replace(/_/g, ' ') : 'Update' };
}

const PATHS = {
  check: 'M5 12.5l4.5 4.5L19 7.5',
  x: 'M7 7l10 10M17 7L7 17',
  upload: 'M12 16V5m0 0l-4 4m4-4l4 4M5 19h14',
  play: 'M8 5.5v13l11-6.5z',
  user: 'M15 19a5 5 0 0 0-10 0M10 11a3.5 3.5 0 1 0 0-7 3.5 3.5 0 0 0 0 7zM19 8v6M16 11h6',
  chat: 'M21 15a2 2 0 0 1-2 2H8l-4 4V5a2 2 0 0 1 2-2h13a2 2 0 0 1 2 2z',
  pencil: 'M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4',
  clock: 'M12 7v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z',
  bell: 'M18 16v-5a6 6 0 1 0-12 0v5l-2 2h16zM10 21h4',
  trash: 'M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13',
  close: 'M6 6l12 12M18 6L6 18',
  checks: 'M2 12.5l4 4L15 7M10 16.5l1 1L22 7',
  speaker: 'M11 5L6 9H3v6h3l5 4zM15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13',
  mute: 'M11 5L6 9H3v6h3l5 4zM17 9l5 6M22 9l-5 6',
  chevron: 'M6 9l6 6 6-6',
  refresh: 'M20 11a8 8 0 0 0-14.9-3M4 4v4h4M4 13a8 8 0 0 0 14.9 3M20 20v-4h-4',
  inbox: 'M3 13h5l1.5 3h5L16 13h5M5 5h14l2 8v6H3v-6z',
};

function Icon({ name, size = 16, stroke = 2 }) {
  const isFilled = name === 'play';
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill={isFilled ? 'currentColor' : 'none'}
      stroke={isFilled ? 'none' : 'currentColor'}
      strokeWidth={stroke}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d={PATHS[name]} />
    </svg>
  );
}

function toDate(value) {
  const date = value ? new Date(value) : null;
  return date && !Number.isNaN(date.getTime()) ? date : null;
}

function relativeTime(value, now) {
  const date = toDate(value);
  if (!date) return '';
  const seconds = Math.max(0, Math.round((now - date.getTime()) / 1000));
  if (seconds < 45) return 'just now';
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 7) return `${days}d ago`;
  return date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: date.getFullYear() === new Date(now).getFullYear() ? undefined : 'numeric' });
}

function dayBucket(value, now) {
  const date = toDate(value);
  if (!date) return 'Earlier';
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  const startOfItemDay = new Date(date);
  startOfItemDay.setHours(0, 0, 0, 0);
  const diffDays = Math.round((today - startOfItemDay) / 86400000);
  if (diffDays <= 0) return 'Today';
  if (diffDays === 1) return 'Yesterday';
  if (diffDays < 7) return 'This week';
  return 'Earlier';
}

const BUCKET_ORDER = ['Today', 'Yesterday', 'This week', 'Earlier'];

function errorText(err, fallback) {
  const detail = err?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() ? detail : fallback;
}

export default function NotificationCenter({ isOpen, onClose, onUnreadChange }) {
  const [items, setItems] = useState([]);
  const [initialLoading, setInitialLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  const [tab, setTab] = useState('all');
  const [busyId, setBusyId] = useState(null);
  const [markingAll, setMarkingAll] = useState(false);
  const [soundOpen, setSoundOpen] = useState(false);
  const [soundSummary, setSoundSummary] = useState(null);
  const [now, setNow] = useState(() => Date.now());
  const loadedOnceRef = useRef(false);

  const unreadCount = useMemo(() => items.filter((item) => !item.isRead).length, [items]);

  useEffect(() => {
    onUnreadChange?.(unreadCount);
  }, [unreadCount, onUnreadChange]);

  // Round 11 (BUG-R11-F4-02): one list load at a time. Every realtime event used to start
  // another GET, answers arrived in any order and the last one won - a burst (a task forwarded
  // to 20 people) sent N parallel reads and an older list could flip read items back to
  // unread. Now: events within 400 ms are one reload, a trigger during a load just asks for one
  // more afterwards, and an answer started before a local change (mark read / remove) is
  // dropped (loadSeqRef is bumped by those changes).
  const loadSeqRef = useRef(0);
  const inFlightRef = useRef(false);
  const pendingRef = useRef(false);
  const reloadTimerRef = useRef(null);
  const loadRef = useRef(null);
  const load = useCallback(async () => {
    if (inFlightRef.current) {
      pendingRef.current = true;
      return;
    }
    inFlightRef.current = true;
    const seq = ++loadSeqRef.current;
    if (loadedOnceRef.current) setRefreshing(true);
    else setInitialLoading(true);
    try {
      const response = await taskAPI.getNotifications(false);
      if (seq === loadSeqRef.current) {
        setItems(response?.notifications || []);
        setError('');
        loadedOnceRef.current = true;
      }
    } catch (err) {
      if (seq === loadSeqRef.current) setError(errorText(err, 'Could not load notifications.'));
    } finally {
      inFlightRef.current = false;
      setInitialLoading(false);
      setRefreshing(false);
      setNow(Date.now());
      if (pendingRef.current) {
        pendingRef.current = false;
        void loadRef.current?.();
      }
    }
  }, []);
  loadRef.current = load;
  const scheduleReload = useCallback(() => {
    if (reloadTimerRef.current) window.clearTimeout(reloadTimerRef.current);
    reloadTimerRef.current = window.setTimeout(() => {
      reloadTimerRef.current = null;
      void loadRef.current?.();
    }, 400);
  }, []);
  // a local change makes any list already on its way out of date
  const supersedeLoads = () => {
    loadSeqRef.current += 1;
    if (inFlightRef.current) pendingRef.current = true;
  };

  useEffect(() => {
    if (!isOpen) {
      loadedOnceRef.current = false;
      loadSeqRef.current += 1;          // an answer arriving after close is not applied
      pendingRef.current = false;
      setSoundOpen(false);
      return undefined;
    }
    void load();
    const unsubscribe = subscribeRealtimeNotifications({
      onMessage: (payload) => {
        if (!payload || payload.eventType === 'group_message' || isSilentRealtimeEvent(payload.eventType)) return;
        scheduleReload();
      },
      onOpen: () => scheduleReload(),
    });
    const poll = window.setInterval(() => {
      if (document.visibilityState === 'visible') void load();
    }, 180000);
    // keeps "5m ago" labels honest while the panel stays open
    const tick = window.setInterval(() => setNow(Date.now()), 60000);
    return () => {
      unsubscribe();
      window.clearInterval(poll);
      window.clearInterval(tick);
      if (reloadTimerRef.current) window.clearTimeout(reloadTimerRef.current);
      reloadTimerRef.current = null;
    };
  }, [isOpen, load, scheduleReload]);

  const refreshSoundSummary = useCallback(async () => {
    try {
      const config = await loadSoundConfig();
      setSoundSummary({ enabled: config?.enabled !== false, volume: Number(config?.volume ?? 80) });
    } catch {
      setSoundSummary(null);
    }
  }, []);

  useEffect(() => {
    if (isOpen && !soundOpen) void refreshSoundSummary();
  }, [isOpen, soundOpen, refreshSoundSummary]);

  const markAsRead = async (id) => {
    setBusyId(id);
    try {
      await taskAPI.markNotificationRead(id);
      supersedeLoads();
      setItems((prev) => prev.map((item) => (item.id === id ? { ...item, isRead: true } : item)));
    } catch (err) {
      setError(errorText(err, 'Could not mark that notification as read.'));
    } finally {
      setBusyId(null);
    }
  };

  const markAllRead = async () => {
    const ids = items.filter((item) => !item.isRead).map((item) => item.id);
    if (!ids.length) return;
    setMarkingAll(true);
    try {
      // Round 9 (PERF-F4-01): one bulk call (was one POST per notification, up to 200).
      await taskAPI.markNotificationsRead(ids);
      const sent = new Set(ids);
      supersedeLoads();
      setItems((prev) => prev.map((item) => (sent.has(item.id) ? { ...item, isRead: true } : item)));
    } catch (err) {
      setError(errorText(err, 'Could not mark all notifications as read.'));
      void load();
    } finally {
      setMarkingAll(false);
    }
  };

  const remove = async (id) => {
    setBusyId(id);
    try {
      await taskAPI.deleteNotification(id);
      supersedeLoads();
      setItems((prev) => prev.filter((item) => item.id !== id));
    } catch (err) {
      setError(errorText(err, 'Could not remove that notification.'));
    } finally {
      setBusyId(null);
    }
  };

  const visible = useMemo(
    () => (tab === 'unread' ? items.filter((item) => !item.isRead) : items),
    [items, tab]
  );

  const groups = useMemo(() => {
    const byBucket = new Map();
    visible.forEach((item) => {
      const bucket = dayBucket(item.createdAt, now);
      if (!byBucket.has(bucket)) byBucket.set(bucket, []);
      byBucket.get(bucket).push(item);
    });
    return BUCKET_ORDER.filter((bucket) => byBucket.has(bucket)).map((bucket) => ({ bucket, items: byBucket.get(bucket) }));
  }, [visible, now]);

  if (!isOpen) return null;

  return (
    <>
      <div className="ntc-overlay" onClick={onClose} aria-hidden="true" />
      <section className="ntc-panel" role="dialog" aria-label="Notifications">
        <header className="ntc-header">
          <div className="ntc-title">
            <h3>Notifications</h3>
            {unreadCount > 0 ? (
              <span className="ntc-count">{unreadCount} new</span>
            ) : (
              <span className="ntc-count is-zero">All caught up</span>
            )}
            {refreshing && <span className="ntc-spinner" aria-label="Refreshing" />}
          </div>
          <div className="ntc-header-actions">
            <button
              type="button"
              className="ntc-text-btn"
              onClick={markAllRead}
              disabled={markingAll || unreadCount === 0}
              title="Mark all as read"
            >
              <Icon name="checks" size={15} />
              <span>{markingAll ? 'Marking…' : 'Mark all read'}</span>
            </button>
            <button type="button" className="ntc-icon-btn" onClick={onClose} aria-label="Close notifications">
              <Icon name="close" size={16} />
            </button>
          </div>
        </header>

        <div className="ntc-tabs" role="tablist" aria-label="Filter notifications">
          {[
            { id: 'all', label: 'All', count: items.length },
            { id: 'unread', label: 'Unread', count: unreadCount },
          ].map((entry) => (
            <button
              key={entry.id}
              type="button"
              role="tab"
              aria-selected={tab === entry.id}
              className={`ntc-tab${tab === entry.id ? ' is-on' : ''}`}
              onClick={() => setTab(entry.id)}
            >
              {entry.label}
              <span className="ntc-tab-count">{entry.count}</span>
            </button>
          ))}
        </div>

        <div className="ntc-list" aria-live="polite">
          {error && (
            <div className="ntc-error" role="alert">
              <span>{error}</span>
              <button type="button" onClick={() => { setError(''); void load(); }}>
                <Icon name="refresh" size={14} /> Retry
              </button>
            </div>
          )}

          {initialLoading && (
            <div className="ntc-skeletons" aria-label="Loading notifications">
              {[0, 1, 2].map((key) => <div key={key} className="ntc-skeleton" />)}
            </div>
          )}

          {!initialLoading && !error && visible.length === 0 && (
            <div className="ntc-empty">
              <span className="ntc-empty-icon"><Icon name={tab === 'unread' ? 'checks' : 'inbox'} size={26} stroke={1.6} /></span>
              <strong>{tab === 'unread' ? "You're all caught up" : 'No notifications yet'}</strong>
              <span>{tab === 'unread' ? 'New task updates will show up here.' : 'Task updates and approvals will appear here.'}</span>
            </div>
          )}

          {!initialLoading && groups.map((group) => (
            <div key={group.bucket} className="ntc-group">
              <div className="ntc-group-title">{group.bucket}</div>
              {group.items.map((item) => {
                const style = eventStyle(item.eventType);
                const busy = busyId === item.id;
                const actor = item.actorName || item.metadata?.actorName;
                return (
                  <article
                    key={item.id}
                    className={`ntc-item tone-${style.tone}${item.isRead ? '' : ' is-unread'}${busy ? ' is-busy' : ''}`}
                    onClick={() => { if (!item.isRead && !busy) void markAsRead(item.id); }}
                  >
                    <span className="ntc-item-icon"><Icon name={style.icon} size={16} /></span>
                    <div className="ntc-item-main">
                      <div className="ntc-item-top">
                        <strong className="ntc-item-title">{item.title}</strong>
                        <time className="ntc-item-time" dateTime={item.createdAt} title={formatDateTimeIndia(item.createdAt)}>
                          {relativeTime(item.createdAt, now)}
                        </time>
                      </div>
                      {item.message && <p className="ntc-item-message">{item.message}</p>}
                      <div className="ntc-item-meta">
                        <span className="ntc-chip ntc-chip-type">{style.label}</span>
                        {item.taskNumber && <span className="ntc-chip" title="Task">{item.taskNumber}</span>}
                        {item.projectId && <span className="ntc-chip" title="Project">{item.projectId}</span>}
                        {actor && <span className="ntc-item-actor">by {actor}</span>}
                      </div>
                    </div>
                    <div className="ntc-item-actions" onClick={(event) => event.stopPropagation()}>
                      {!item.isRead && (
                        <button
                          type="button"
                          className="ntc-icon-btn"
                          onClick={() => void markAsRead(item.id)}
                          disabled={busy}
                          title="Mark as read"
                          aria-label={`Mark "${item.title}" as read`}
                        >
                          <Icon name="check" size={15} />
                        </button>
                      )}
                      <button
                        type="button"
                        className="ntc-icon-btn is-danger"
                        onClick={() => void remove(item.id)}
                        disabled={busy}
                        title="Remove"
                        aria-label={`Remove "${item.title}"`}
                      >
                        <Icon name="trash" size={15} />
                      </button>
                    </div>
                    {!item.isRead && <span className="ntc-unread-dot" aria-label="Unread" />}
                  </article>
                );
              })}
            </div>
          ))}
        </div>

        <div className={`ntc-sound${soundOpen ? ' is-open' : ''}`}>
          <button
            type="button"
            className="ntc-sound-toggle"
            onClick={() => setSoundOpen((open) => !open)}
            aria-expanded={soundOpen}
          >
            <span className="ntc-sound-icon">
              <Icon name={soundSummary && !soundSummary.enabled ? 'mute' : 'speaker'} size={16} />
            </span>
            <span className="ntc-sound-text">
              <span className="ntc-sound-label">Sound</span>
              <span className="ntc-sound-hint">
                {soundSummary
                  ? (soundSummary.enabled ? `On · ${soundSummary.volume}% volume` : 'Off')
                  : 'Alert sounds'}
              </span>
            </span>
            <span className="ntc-sound-chevron"><Icon name="chevron" size={16} /></span>
          </button>
          {soundOpen && (
            <div className="ntc-sound-body">
              <NotificationSoundSettings />
            </div>
          )}
        </div>
      </section>
    </>
  );
}
