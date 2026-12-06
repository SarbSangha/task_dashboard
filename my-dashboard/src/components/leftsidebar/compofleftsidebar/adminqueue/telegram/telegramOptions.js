// Shared labels/options for Tool Renewals -> Telegram alerts.
// Mirrors ALERT_TYPES / TOPICS / defaults in backend services/telegram_alerts.py.
import { useCallback, useEffect, useState } from 'react';
import { telegramAlertsAPI } from '../../../../../services/telegramAlertsAPI';

export const ALERT_TYPES = [
  { key: 'overdue', label: 'Renewal overdue', hint: 'The renewal date has passed and the plan does not auto-renew.', tone: 'danger' },
  { key: 'renewal', label: 'Upcoming renewal', hint: 'Plans you renew by hand, on the reminder days you pick below.', tone: 'warning' },
  { key: 'auto_renew', label: 'Auto-renew heads-up', hint: 'Before an automatic charge, so the card has funds.', tone: 'info' },
  { key: 'credits_low', label: 'Credits low', hint: 'Credits left at or below the threshold you set.', tone: 'warning' },
  { key: 'credits_out', label: 'Credits used up', hint: 'Nothing left this credit period.', tone: 'danger' },
];

export const REMINDER_OPTIONS = [30, 14, 7, 3, 2, 1, 0];
export const AUTO_RENEW_OPTIONS = [7, 3, 1, 0];
export const STALE_OPTIONS = [
  { value: 0, label: 'Always use it' },
  { value: 2, label: 'Ignore if older than 2 days' },
  { value: 3, label: 'Ignore if older than 3 days' },
  { value: 7, label: 'Ignore if older than 7 days' },
  { value: 14, label: 'Ignore if older than 14 days' },
];
export const TOPIC_OPTIONS = [
  { value: 'all', label: 'Everything' },
  { value: 'renewals', label: 'Renewals only' },
  { value: 'credits', label: 'Credits only' },
];
export const SCOPE_OPTIONS = [
  { value: 'all', label: 'All accounts' },
  { value: 'assigned', label: 'Their assigned accounts' },
];
export const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']; // backend: Mon=0

export const dayLabel = (d) => (d === 0 ? 'On the day' : d === 1 ? '1 day before' : `${d} days before`);

export function weekdaysText(days = []) {
  const set = [...new Set(days)].sort((a, b) => a - b);
  if (set.length === 7) return 'every day';
  if (set.length === 5 && set.every((d, i) => d === i)) return 'Mon–Fri';
  if (set.length === 6 && set.every((d, i) => d === i)) return 'Mon–Sat';
  if (!set.length) return 'no days';
  return set.map((d) => WEEKDAYS[d]).join(', ');
}

export function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return detail[0].msg;
  return error?.message || fallback;
}

// Every tool that has accounts in Tool Renewals gets an explicit rule in the
// draft, so "include tools added later" only ever affects tools that appear
// after this save (mirrors in_alert_scope in backend services/telegram_alerts.py).
export function toolRulesFor(data, accounts = []) {
  const rules = { ...(data.tools || {}) };
  for (const row of accounts) {
    const key = String(row.toolId);
    if (!rules[key]) rules[key] = { enabled: data.newToolsIncluded !== false, accounts: 'all' };
  }
  return Object.fromEntries(Object.entries(rules).map(([k, v]) => [k, {
    enabled: v.enabled !== false,
    accounts: Array.isArray(v.accounts) ? [...v.accounts].sort((a, b) => a - b) : 'all',
  }]));
}

// Does this Tool Renewals row get automatic alerts under these settings?
export function inAlertScope(row, settings) {
  if (!settings) return true;
  if (settings.assignedOnly && !row.assignedCount) return false;
  const rule = (settings.tools || {})[String(row.toolId)];
  if (!rule) return settings.newToolsIncluded !== false;
  if (rule.enabled === false) return false;
  return !Array.isArray(rule.accounts) || rule.accounts.includes(row.id);
}

// The editable part of the settings (what PUT /settings takes).
export function draftFrom(data, accounts = []) {
  return {
    tools: toolRulesFor(data, accounts),
    newToolsIncluded: data.newToolsIncluded !== false,
    assignedOnly: Boolean(data.assignedOnly),
    enabled: data.enabled,
    digestEnabled: data.digestEnabled,
    digestTime: data.digestTime,
    digestDays: data.digestDays,
    digestWhenClear: data.digestWhenClear,
    instantAlerts: data.instantAlerts,
    instantFrom: data.instantFrom,
    instantUntil: data.instantUntil,
    alertTypes: { ...data.alertTypes },
    reminderDays: data.reminderDays,
    autoRenewDays: data.autoRenewDays,
    lowCreditPercent: data.lowCreditPercent,
    staleBalanceDays: data.staleBalanceDays,
    showCost: data.showCost,
    groups: data.groups.map(({ chatId, title, enabled, topics }) => ({ chatId, title: title || '', enabled, topics: topics || 'all' })),
    people: data.people.map(({ userId, scope, enabled, topics }) => ({ userId, scope, enabled, topics: topics || 'all' })),
  };
}

// Loads the Telegram alert settings once for the Tool Renewals tab; the bar,
// the settings dialog and the row menus share this one copy.
export function useTelegramAlerts() {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      setData(await telegramAlertsAPI.get());
      setError('');
    } catch (err) {
      setError(errorText(err, 'Could not load Telegram alert settings.'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void reload(); }, [reload]);

  return { data, setData, error, loading, reload };
}
