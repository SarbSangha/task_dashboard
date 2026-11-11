// Filters and sorting for Admin Queue -> Tool Renew. Pure functions over the
// rows AdminToolRenewalsTab builds (one per company tool account).
import { PLAN_PERIOD_MONTHS, SUBSCRIPTION_PLANS, OTHER_PLANS } from './toolPlans';

export const DEFAULT_FILTERS = {
  tool: 'all',
  plan: 'all',
  status: 'all',
  renewal: 'all',
  credits: 'all',
  autoRenew: 'all',
  cost: 'all',
  assigned: 'all',
};

export const DEFAULT_SORT = { key: 'tool', dir: 'asc' };

// Most urgent first: the order "Status" sorts by.
const STATUS_ORDER = [
  'renewal_required',
  'credits_exhausted',
  'due_soon',
  'renews_soon',
  'credits_low',
  'needs_setup',
  'ok',
  'free',
  'not_applicable',
  'not_purchased',
];

export const STATUS_LABELS = {
  renewal_required: 'Overdue',
  credits_exhausted: 'Credits used up',
  due_soon: 'Due within 7 days',
  renews_soon: 'Auto-renews within 7 days',
  credits_low: 'Credits low',
  needs_setup: 'Needs setup',
  ok: 'OK',
  free: 'Free',
  not_applicable: 'No renewal date',
  not_purchased: 'Not purchased',
};

const NO_DATE_PLANS = new Set(['NOT_PURCHASED', 'FREE', 'CREDIT_CONSUMPTION']);

const todayIso = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};

const monthOf = (iso) => (iso || '').slice(0, 7);

const nextMonthOf = (iso) => {
  const [y, m] = iso.split('-').map(Number);
  return m === 12 ? `${y + 1}-01` : `${y}-${String(m + 1).padStart(2, '0')}`;
};

const hasRenewalDate = (row) => Boolean(row.renewalDate) && !NO_DATE_PLANS.has(row.renewalType);

export const creditShare = (row) => {
  if (!row.creditEnabled || row.renewalType === 'NOT_PURCHASED' || row.totalCredits == null) return null;
  if (!(row.totalCredits > 0)) return 0;
  const left = row.remainingCredits ?? row.totalCredits;
  return Math.max(0, Math.min(1, left / row.totalCredits));
};

// Cost spread to one month: a subscription's fee / its months. Packs and
// custom dates have no fixed period, so they have no monthly figure.
export const monthlyCost = (row) => {
  if (row.toolCost == null || row.renewalType === 'FREE' || row.renewalType === 'NOT_PURCHASED') return null;
  const months = PLAN_PERIOD_MONTHS[row.renewalType];
  return months ? row.toolCost / months : null;
};

// Each filter: its options (value, label) and how a row matches one.
export const FILTER_DEFS = [
  {
    key: 'tool',
    label: 'Tool',
    allLabel: 'All tools',
    options: (rows) => [...new Set(rows.map((r) => r.toolName))].sort((a, b) => a.localeCompare(b)).map((t) => ({ value: t, label: t })),
    match: (row, value) => row.toolName === value,
  },
  {
    key: 'plan',
    label: 'Plan',
    allLabel: 'All plans',
    options: () => [...SUBSCRIPTION_PLANS, ...OTHER_PLANS].map((p) => ({ value: p.value, label: p.label })),
    match: (row, value) => row.renewalType === value,
  },
  {
    key: 'status',
    label: 'Status',
    allLabel: 'Any status',
    options: () => STATUS_ORDER.map((s) => ({ value: s, label: STATUS_LABELS[s] })),
    match: (row, value) => row.renewalStatus === value,
  },
  {
    key: 'renewal',
    label: 'Renewal',
    allLabel: 'Any time',
    options: () => [
      { value: 'overdue', label: 'Overdue' },
      { value: 'next7', label: 'Next 7 days' },
      { value: 'next30', label: 'Next 30 days' },
      { value: 'this_month', label: 'This month' },
      { value: 'next_month', label: 'Next month' },
      { value: 'later', label: 'After 30 days' },
      { value: 'none', label: 'No renewal date' },
    ],
    match: (row, value, today) => {
      const dated = hasRenewalDate(row);
      const days = row.daysToRenewal;
      switch (value) {
        case 'overdue': return dated && days != null && days < 0;
        case 'next7': return dated && days != null && days >= 0 && days <= 7;
        case 'next30': return dated && days != null && days >= 0 && days <= 30;
        case 'this_month': return dated && monthOf(row.renewalDate) === monthOf(today);
        case 'next_month': return dated && monthOf(row.renewalDate) === nextMonthOf(today);
        case 'later': return dated && days != null && days > 30;
        case 'none': return !dated;
        default: return true;
      }
    },
  },
  {
    key: 'credits',
    label: 'Credits',
    allLabel: 'Any credits',
    options: () => [
      { value: 'on', label: 'Credits tracked' },
      { value: 'off', label: 'Credits off' },
      { value: 'low', label: 'Low (10% or less)' },
      { value: 'empty', label: 'Used up' },
      { value: 'unset', label: 'Total not set' },
    ],
    match: (row, value) => {
      const on = row.creditEnabled && row.renewalType !== 'NOT_PURCHASED';
      const share = creditShare(row);
      switch (value) {
        case 'on': return on;
        case 'off': return !on;
        case 'low': return share != null && share > 0 && share <= 0.1;
        case 'empty': return share != null && share <= 0;
        case 'unset': return on && row.totalCredits == null;
        default: return true;
      }
    },
  },
  {
    key: 'autoRenew',
    label: 'Auto-renew',
    allLabel: 'Any',
    options: () => [
      { value: 'on', label: 'Auto-renews' },
      { value: 'off', label: 'Manual renewal' },
    ],
    match: (row, value) => {
      const auto = Boolean(PLAN_PERIOD_MONTHS[row.renewalType] && row.autoRenew);
      return value === 'on' ? auto : !auto;
    },
  },
  {
    key: 'cost',
    label: 'Cost',
    allLabel: 'Any cost',
    options: () => [
      { value: 'set', label: 'Cost set' },
      { value: 'unset', label: 'Cost not set' },
      { value: 'free', label: 'Free / not purchased' },
    ],
    match: (row, value) => {
      const free = row.renewalType === 'FREE' || row.renewalType === 'NOT_PURCHASED';
      if (value === 'free') return free;
      if (value === 'set') return !free && row.toolCost != null;
      return !free && row.toolCost == null;
    },
  },
  {
    key: 'assigned',
    label: 'Assigned',
    allLabel: 'Anyone',
    options: () => [
      { value: 'yes', label: 'Has users' },
      { value: 'no', label: 'No users' },
    ],
    match: (row, value) => (value === 'yes' ? (row.assignedCount || 0) > 0 : !(row.assignedCount > 0)),
  },
];

export const countActiveFilters = (filters) =>
  FILTER_DEFS.filter((def) => (filters[def.key] || 'all') !== 'all').length;

export function applyFilters(rows, filters, { except, today = todayIso() } = {}) {
  return rows.filter((row) =>
    FILTER_DEFS.every((def) => {
      const value = filters[def.key] || 'all';
      return def.key === except || value === 'all' || def.match(row, value, today);
    })
  );
}

// Options for every filter, each counted against the rows the *other*
// filters leave, so a count says what picking it would show.
export function filterOptionsWithCounts(rows, filters) {
  const today = todayIso();
  return FILTER_DEFS.map((def) => {
    const pool = applyFilters(rows, filters, { except: def.key, today });
    const options = def.options(rows).map((opt) => ({
      ...opt,
      count: pool.filter((row) => def.match(row, opt.value, today)).length,
    }));
    return { ...def, total: pool.length, options };
  });
}

const SORT_VALUES = {
  tool: (r) => `${(r.toolName || '').toLowerCase()}\u0000${(r.account || '').toLowerCase()}`,
  account: (r) => (r.account || '').toLowerCase(),
  assigned: (r) => r.assignedCount,
  purchase: (r) => (r.purchaseDate && r.renewalType !== 'NOT_PURCHASED' ? r.purchaseDate : null),
  renewal: (r) => (hasRenewalDate(r) ? r.renewalDate : null),
  credits: (r) => creditShare(r),
  cost: (r) => (r.renewalType === 'FREE' || r.renewalType === 'NOT_PURCHASED' ? 0 : r.toolCost),
  status: (r) => {
    const i = STATUS_ORDER.indexOf(r.renewalStatus);
    return i === -1 ? STATUS_ORDER.length : i;
  },
};

export const SORTABLE = new Set(Object.keys(SORT_VALUES));

// Blank values (no date, no credits, no cost) always go last.
export function sortRows(rows, sort) {
  const read = SORT_VALUES[sort?.key] || SORT_VALUES.tool;
  const dir = sort?.dir === 'desc' ? -1 : 1;
  return [...rows].sort((a, b) => {
    const va = read(a);
    const vb = read(b);
    const blankA = va == null || va === '';
    const blankB = vb == null || vb === '';
    if (blankA || blankB) return blankA === blankB ? SORT_VALUES.tool(a).localeCompare(SORT_VALUES.tool(b)) : blankA ? 1 : -1;
    const cmp = typeof va === 'number' && typeof vb === 'number' ? va - vb : String(va).localeCompare(String(vb));
    return cmp * dir || SORT_VALUES.tool(a).localeCompare(SORT_VALUES.tool(b));
  });
}
