// Shared formatting + date helpers for the Reports module.

// Round 9 (BUG-F5-02): the LOCAL calendar date (India time for our users).
// toISOString() is UTC, so before 05:30 IST "Today" was yesterday and
// "Last month" came out as Sep 30 - Oct 30.
export const toISODate = (d) => {
  if (typeof d === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(d)) return d;
  const dt = d instanceof Date ? d : new Date(d);
  if (Number.isNaN(dt.getTime())) return '';
  const pad = (n) => String(n).padStart(2, '0');
  return `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
};

export const presetRange = (preset) => {
  const end = new Date();
  const start = new Date();
  if (preset === 'all') {
    // Round 9 (PERF-F5-06 / PERF-B5-03): the last 2 years (730 days) - the server's
    // period limit. 2000-01-01 built a ~9,800-day daily series per section (and is
    // now refused); the platform's data is younger than two years.
    start.setDate(start.getDate() - 729);
    return { start: toISODate(start), end: toISODate(end) };
  }
  if (preset === 'today') {
    // start = end = today
  } else if (preset === 'tomorrow') {
    start.setDate(end.getDate() + 1);
    end.setDate(end.getDate() + 1);
  } else if (preset === 'yesterday') {
    start.setDate(end.getDate() - 1);
    end.setDate(end.getDate() - 1);
  } else if (preset === '7d') {
    start.setDate(end.getDate() - 6);
  } else if (preset === '15d') {
    start.setDate(end.getDate() - 14);
  } else if (preset === '30d') {
    start.setDate(end.getDate() - 29);
  } else if (preset === '90d') {
    start.setDate(end.getDate() - 89);
  } else if (preset === 'month') {
    start.setDate(1);
  } else if (preset === 'prev_month') {
    const firstThis = new Date(end.getFullYear(), end.getMonth(), 1);
    const lastPrev = new Date(firstThis.getTime() - 86400000);
    start.setTime(new Date(lastPrev.getFullYear(), lastPrev.getMonth(), 1).getTime());
    end.setTime(lastPrev.getTime());
  } else if (preset === 'quarter') {
    const q = Math.floor(end.getMonth() / 3) * 3;
    start.setMonth(q, 1);
  }
  return { start: toISODate(start), end: toISODate(end) };
};

export const formatNumber = (value) => {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(n % 1_000_000 === 0 ? 0 : 1)}M`;
  if (Math.abs(n) >= 10_000) return `${(n / 1000).toFixed(n % 1000 === 0 ? 0 : 1)}K`;
  return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
};

export const formatFull = (value) => {
  if (value == null || Number.isNaN(Number(value))) return '—';
  return Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 });
};

// A cost from the reports API: null means the generation's tool account has
// no credit rate yet (Admin Queue → Tool Renew), so there is no cost to show.
export const formatCost = (value) => (value == null ? 'Not set' : formatFull(value));

export const formatPct = (value) => {
  if (value == null || Number.isNaN(Number(value))) return '—';
  const n = Number(value);
  return `${n > 0 ? '+' : ''}${n.toFixed(1)}%`;
};

export const formatDayLabel = (iso) => {
  const dt = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
};

export const formatHour = (h) => {
  const hour = Number(h);
  if (hour === 0) return '12a';
  if (hour === 12) return '12p';
  return hour < 12 ? `${hour}a` : `${hour - 12}p`;
};

export const initialsOf = (name) =>
  `${name || '?'}`
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0]?.toUpperCase())
    .join('') || '?';
