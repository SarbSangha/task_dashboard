import React, { useEffect, useMemo, useState } from 'react';
import { itToolsAPI } from '../../../../services/api';
import Menu from '../../../ui/Menu';
import ConfigureToolAccountModal from './ConfigureToolAccountModal';
import SubscriptionHistoryModal from './SubscriptionHistoryModal';
import ToolRenewFilterBar from './ToolRenewFilterBar';
import TelegramAlertsBar from './telegram/TelegramAlertsBar';
import TelegramAlertsModal from './telegram/TelegramAlertsModal';
import { errorText as telegramErrorText, inAlertScope, useTelegramAlerts } from './telegram/telegramOptions';
import { telegramAlertsAPI } from '../../../../services/telegramAlertsAPI';
import {
  DEFAULT_FILTERS,
  DEFAULT_SORT,
  SORTABLE,
  applyFilters,
  countActiveFilters,
  monthlyCost,
  sortRows,
} from './toolRenewFilters';
import {
  ATTENTION_STATUSES,
  PERIOD_TEXT,
  PLAN_LABELS,
  PLAN_PERIOD_MONTHS,
  formatDate,
  formatNumber,
  relativeDays,
} from './toolPlans';
import './AdminClientsTab.css';
import './AdminToolRenewalsTab.css';

const FILTERS = [
  { key: 'all', label: 'All', match: () => true },
  { key: 'attention', label: 'Needs attention', match: (row) => ATTENTION_STATUSES.has(row.renewalStatus) },
  { key: 'not_purchased', label: 'Not purchased', match: (row) => row.renewalType === 'NOT_PURCHASED' },
  { key: 'free', label: 'Free', match: (row) => row.renewalType === 'FREE' },
];

function EmptyState({ message, action }) {
  return (
    <div className="act-empty">
      <svg className="act-empty-icon" viewBox="0 0 48 48" fill="none" aria-hidden="true">
        <circle cx="24" cy="24" r="20" stroke="currentColor" strokeWidth="1.8" opacity=".25" />
        <path d="M24 14v12l8 6" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" opacity=".4" />
      </svg>
      <p className="act-empty-text">{message}</p>
      {action}
    </div>
  );
}

// Filter and sort choices survive switching tabs and reloads, for this browser tab.
const VIEW_STORAGE_KEY = 'rmw_tool_renew_view_v1';
const readSavedView = () => {
  try {
    const saved = JSON.parse(window.sessionStorage.getItem(VIEW_STORAGE_KEY) || 'null');
    return saved && typeof saved === 'object' ? saved : {};
  } catch {
    return {};
  }
};

const COLUMNS = [
  { key: 'tool', label: 'Tool / plan' },
  { key: 'account', label: 'Account' },
  { key: 'assigned', label: 'Assigned' },
  { key: 'purchase', label: 'Purchase date' },
  { key: 'renewal', label: 'Renewal date' },
  { key: 'credits', label: 'Credits left' },
  { key: 'cost', label: 'Cost' },
  { key: 'status', label: 'Status' },
];

function SortHeader({ column, sort, onSort }) {
  const active = sort.key === column.key;
  const ariaSort = active ? (sort.dir === 'asc' ? 'ascending' : 'descending') : 'none';
  if (!SORTABLE.has(column.key)) return <th scope="col">{column.label}</th>;
  return (
    <th scope="col" aria-sort={ariaSort}>
      <button
        type="button"
        className={`art-sort${active ? ' is-active' : ''}`}
        onClick={() => onSort(column.key)}
        title={`Sort by ${column.label.toLowerCase()}`}
      >
        {column.label}
        <span className="art-sort-icon" aria-hidden="true">{active ? (sort.dir === 'asc' ? '▲' : '▼') : '↕'}</span>
      </button>
    </th>
  );
}

// Status from backend utils/tool_renewal_service.calculate_renewal_status,
// worded with the days left where that's what matters.
function StatusPill({ row }) {
  const days = row.daysToRenewal;
  const meta = {
    ok: ['OK', 'active'],
    free: ['Free', 'active'],
    not_purchased: ['Not purchased', 'inactive'],
    renews_soon: [days === 0 ? 'Renews today' : `Renews in ${days}d`, 'info'],
    due_soon: [days === 0 ? 'Due today' : `Due in ${days}d`, 'warning'],
    renewal_required: [days != null ? `Overdue ${-days}d` : 'Renewal overdue', 'danger'],
    credits_low: ['Credits low', 'warning'],
    credits_exhausted: ['Credits used up', 'danger'],
    needs_setup: ['Needs setup', 'warning'],
    not_applicable: ['No renewal date', 'inactive'],
  }[row.renewalStatus] || ['—', 'inactive'];
  return <span className={`act-status act-status--${meta[1]}`}>{meta[0]}</span>;
}

function PlanCell({ row }) {
  const auto = PLAN_PERIOD_MONTHS[row.renewalType] && row.autoRenew;
  return (
    <>
      <span className="act-name">{row.toolName}</span>
      <div><small className="art-muted">{PLAN_LABELS[row.renewalType] || row.renewalType}{auto ? ' · Auto-renew' : ''}</small></div>
    </>
  );
}

// "Pro · monthly · from Claude 2h ago" - what the tool's own billing page said
// (backend utils/tool_subscription.py keeps the dates in step with it).
function SubscriptionNote({ sub }) {
  if (!sub) return null;
  const parts = [sub.plan, sub.interval].filter(Boolean).join(' · ');
  const ending = sub.endsAt && !sub.nextChargeDate;
  const overdue = sub.status === 'past_due';
  const cancelledNoEnd = sub.status === 'cancelled' && !sub.endsAt && !sub.nextChargeDate;
  return (
    <small className={`art-sub-note${ending || cancelledNoEnd ? ' art-sub-note--ending' : ''}${overdue ? ' art-sub-note--overdue' : ''}`}
      title={`Read from ${sub.source || 'the tool'}'s billing page ${liveAge(sub.lastSeenAt)}${sub.status ? ` · status: ${sub.status}` : ''}`}>
      {overdue ? 'Payment overdue · ' : ''}
      {cancelledNoEnd ? 'Cancelled - won\'t renew · ' : ''}
      {ending ? `Ends ${formatDate((sub.endsAt || '').slice(0, 10))} · ` : ''}
      {parts ? `${parts} · ` : ''}from {sub.source || 'the tool'} {liveAge(sub.lastSeenAt)}
    </small>
  );
}

function RenewalCell({ row }) {
  if (row.renewalType === 'NOT_PURCHASED' || row.renewalType === 'FREE') return <span className="art-muted">—</span>;
  if (row.renewalType === 'CREDIT_CONSUMPTION') return <span className="art-muted">When credits run out</span>;
  if (!row.renewalDate) {
    return row.liveSubscription ? <><span className="art-muted">Not set</span><SubscriptionNote sub={row.liveSubscription} /></> : <span className="art-muted">Not set</span>;
  }
  return (
    <>
      {formatDate(row.renewalDate)}
      <div><small className="art-muted">{relativeDays(row.daysToRenewal)}</small></div>
      <SubscriptionNote sub={row.liveSubscription} />
    </>
  );
}

const formatReportedPrice = (sub) => {
  if (sub?.amount == null) return '';
  try {
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: sub.currency || 'USD', maximumFractionDigits: 2 }).format(sub.amount);
  } catch {
    return `${sub.currency || ''} ${sub.amount}`.trim();
  }
};

function liveAge(iso) {
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (!Number.isFinite(minutes)) return '';
  if (minutes < 60) return minutes < 1 ? 'just now' : `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  return hours < 48 ? `${hours}h ago` : `${Math.round(hours / 24)}d ago`;
}

// What the tool itself reported (Kling's Credit Details, Freepik's wallet)
// wins over the computed figure.
function LiveCreditsCell({ live, toolName }) {
  const shortDay = (iso) => new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
  const parts = [
    live.plan || null,
    live.membership ? `Membership ${formatNumber(live.membership)}` : null,
    live.topup ? `Top-up ${formatNumber(live.topup)}` : null,
    live.bonus ? `Bonus ${formatNumber(live.bonus)}` : null,
    live.tickets?.length ? `${live.tickets.reduce((s, t) => s + (t.left || 0), 0)} free video tickets` : null,
  ].filter(Boolean);
  return (
    <div className="art-credits" title={parts.join(' · ') || undefined}>
      <span>
        {formatNumber(live.total)}{' '}
        <small className="art-muted">
          {live.periodTotal != null ? `of ${formatNumber(live.periodTotal)} ` : ''}left · {toolName}
        </small>
      </span>
      {live.periodTotal > 0 && (
        <div className="art-credit-bar art-credit-bar--ok" aria-hidden="true">
          <span style={{ width: `${Math.max(0, Math.min(1, live.total / live.periodTotal)) * 100}%` }} />
        </div>
      )}
      <small className={live.stale ? 'art-live art-live--stale' : 'art-live'}>
        {live.stale ? 'stale · ' : ''}updated {liveAge(live.lastSeenAt)}
      </small>
      {live.renewsAt ? (
        <small className="art-muted">{live.plan ? `${live.plan} · ` : ''}renews {shortDay(live.renewsAt)}</small>
      ) : live.soonestExpiryAt ? (
        <small className="art-muted">{formatNumber(live.soonestExpiryCredits)} expire {shortDay(live.soonestExpiryAt)}</small>
      ) : null}
    </div>
  );
}

function CreditsCell({ row }) {
  if (row.liveCredits) return <LiveCreditsCell live={row.liveCredits} toolName={row.toolName} />;
  if (row.renewalType === 'NOT_PURCHASED' || !row.creditEnabled) return <span className="art-muted">Off</span>;
  if (row.totalCredits == null) return <span className="art-muted">Not set</span>;
  const left = row.remainingCredits ?? row.totalCredits;
  const share = row.totalCredits > 0 ? Math.max(0, Math.min(1, left / row.totalCredits)) : 0;
  const tone = share <= 0 ? 'empty' : share <= 0.1 ? 'low' : 'ok';
  return (
    <div className="art-credits">
      <span>{formatNumber(left)} <small className="art-muted">/ {formatNumber(row.totalCredits)}</small></span>
      <div className={`art-credit-bar art-credit-bar--${tone}`} aria-hidden="true"><span style={{ width: `${share * 100}%` }} /></div>
      {row.creditsResetOn && <small className="art-muted">resets {formatDate(row.creditsResetOn)}</small>}
    </div>
  );
}

function CostCell({ row }) {
  if (row.renewalType === 'NOT_PURCHASED') return <span className="art-muted">—</span>;
  if (row.renewalType === 'FREE') return <span className="art-muted">Free</span>;
  const reported = formatReportedPrice(row.liveSubscription);
  const reportedNote = reported && row.liveSubscription.currency !== 'INR' ? (
    <small className="art-sub-note" title={`${row.liveSubscription.source || 'The tool'} bills ${reported} per ${row.liveSubscription.interval || 'period'}`}>
      {row.liveSubscription.source || 'Tool'}: {reported}/{(row.liveSubscription.interval || '').replace(/ly$/, '') || 'period'}
    </small>
  ) : null;
  if (row.toolCost == null) return <><span className="art-muted">Not set</span>{reportedNote}</>;
  const months = PLAN_PERIOD_MONTHS[row.renewalType];
  const per = months ? `per ${PERIOD_TEXT[months]}` : row.renewalType === 'CREDIT_CONSUMPTION' ? 'per pack' : '';
  return (
    <>
      ₹{row.toolCost.toLocaleString(undefined, { maximumFractionDigits: 2 })}
      {per && <div><small className="art-muted">{per}</small></div>}
      {reportedNote}
    </>
  );
}

export default function AdminToolRenewalsTab({ search }) {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState('');
  const [removingId, setRemovingId] = useState(null);
  const [configuringRow, setConfiguringRow] = useState(null);
  const [historyFor, setHistoryFor] = useState(null);       // { toolId, credentialId } -> History modal
  const [filterKey, setFilterKey] = useState(() => readSavedView().chip || 'all');
  const [filters, setFilters] = useState(() => ({ ...DEFAULT_FILTERS, ...(readSavedView().filters || {}) }));
  const [sort, setSort] = useState(() => readSavedView().sort || DEFAULT_SORT);
  const telegram = useTelegramAlerts();
  const [telegramSection, setTelegramSection] = useState(null);   // open settings dialog at this section
  const [telegramNotice, setTelegramNotice] = useState('');
  const [telegramBusyId, setTelegramBusyId] = useState(null);
  const mutedIds = useMemo(() => new Set(telegram.data?.mutedAccounts || []), [telegram.data]);
  const telegramReady = Boolean(telegram.data?.configured)
    && ((telegram.data?.groups || []).some((g) => g.enabled && !g.removed)
      || (telegram.data?.people || []).some((p) => p.enabled && p.linked));

  const sendToTelegram = async (row) => {
    setTelegramBusyId(row.id);
    try {
      const result = await telegramAlertsAPI.notifyAccount(row.id);
      const ok = (result?.sent || []).filter((e) => e.ok).length;
      const failed = (result?.sent || []).length - ok;
      setTelegramNotice(`${row.toolName} (${row.account}) sent to ${ok} chat${ok === 1 ? '' : 's'} on Telegram${failed ? `, ${failed} failed` : ''}.`);
      void telegram.reload();
    } catch (error) {
      setTelegramNotice(telegramErrorText(error, 'Could not send to Telegram.'));
    } finally {
      setTelegramBusyId(null);
    }
  };

  const toggleMute = async (row) => {
    const muted = !mutedIds.has(row.id);
    setTelegramBusyId(row.id);
    try {
      const result = await telegramAlertsAPI.muteAccount(row.id, muted);
      telegram.setData((prev) => (prev ? { ...prev, mutedAccounts: result.mutedAccounts } : prev));
      setTelegramNotice(muted
        ? `Telegram alerts muted for ${row.toolName} (${row.account}).`
        : `Telegram alerts back on for ${row.toolName} (${row.account}).`);
    } catch (error) {
      setTelegramNotice(telegramErrorText(error, 'Could not change Telegram alerts for this account.'));
    } finally {
      setTelegramBusyId(null);
    }
  };

  useEffect(() => {
    try {
      window.sessionStorage.setItem(VIEW_STORAGE_KEY, JSON.stringify({ chip: filterKey, filters, sort }));
    } catch {
      // Storage blocked: the view just won't be remembered.
    }
  }, [filterKey, filters, sort]);

  // Same column again flips the direction; a new column starts ascending
  // (status: most urgent first).
  const toggleSort = (key) =>
    setSort((prev) => (prev.key === key ? { key, dir: prev.dir === 'asc' ? 'desc' : 'asc' } : { key, dir: 'asc' }));

  const loadAccounts = async () => {
    setLoading(true);
    try {
      const toolsResult = await itToolsAPI.listTools();
      const tools = toolsResult?.tools || [];
      const summariesByToolId = toolsResult?.credentialSummariesByToolId || {};
      const flat = [];
      for (const tool of tools) {
        const summaries = summariesByToolId[`${tool.id}`] || [];
        for (const summary of summaries) {
          if (summary.scope !== 'company' || !summary.isActive) continue;
          flat.push({
            id: summary.id,
            toolId: tool.id,
            toolName: tool.name,
            account: summary.loginIdentifierPreview || `Saved login #${summary.id}`,
            assignedCount: Array.isArray(summary.assignedUsers) ? summary.assignedUsers.length : null,
            renewalDate: summary.renewalDate || '',
            purchaseDate: summary.purchaseDate || '',
            creditEnabled: Boolean(summary.creditEnabled),
            renewalType: summary.renewalType || 'MANUAL',
            autoRenew: Boolean(summary.autoRenew),
            creditReset: summary.creditReset || 'CYCLE',
            totalCredits: summary.totalCredits ?? null,
            costPerCredit: summary.costPerCredit ?? null,
            remainingCredits: summary.remainingCredits ?? null,
            usedCredits: summary.usedCredits ?? null,
            creditPeriodStart: summary.creditPeriodStart || '',
            creditsResetOn: summary.creditsResetOn || '',
            renewalStatus: summary.renewalStatus || 'not_applicable',
            daysToRenewal: summary.daysToRenewal ?? null,
            toolCost: summary.toolCost ?? null,
            liveCredits: summary.liveCredits || null,   // the tool's own reported balance (Kling)
            liveSubscription: summary.liveSubscription || null,   // the tool's own plan / price / next charge (Claude)
          });
        }
      }
      flat.sort((a, b) => (a.toolName || '').localeCompare(b.toolName || '') || (a.account || '').localeCompare(b.account || ''));
      setRows(flat);
      setMessage('');
    } catch (error) {
      setMessage(error?.response?.data?.detail || 'Failed to load tool accounts');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { loadAccounts(); }, []);

  const searched = useMemo(() => {
    const q = (search || '').trim().toLowerCase();
    if (!q) return rows;
    return rows.filter((row) => `${row.toolName} ${row.account}`.toLowerCase().includes(q));
  }, [rows, search]);

  // Search -> quick chip -> filter bar -> sort. Chip counts reflect the
  // filter bar; the filter bar's counts reflect the chip.
  const refined = useMemo(() => applyFilters(searched, filters), [searched, filters]);
  const counts = useMemo(
    () => Object.fromEntries(FILTERS.map((f) => [f.key, refined.filter(f.match).length])),
    [refined],
  );
  const activeFilter = FILTERS.find((f) => f.key === filterKey) || FILTERS[0];
  const chipRows = useMemo(() => searched.filter(activeFilter.match), [searched, activeFilter]);
  const filtered = useMemo(
    () => sortRows(refined.filter(activeFilter.match), sort),
    [refined, activeFilter, sort],
  );
  const shownMonthlyCost = useMemo(
    () => filtered.reduce((sum, row) => sum + (monthlyCost(row) || 0), 0),
    [filtered],
  );
  const shownAttention = useMemo(
    () => filtered.filter((row) => ATTENTION_STATUSES.has(row.renewalStatus)).length,
    [filtered],
  );
  const activeFilterCount = countActiveFilters(filters);
  const clearAll = () => {
    setFilters({ ...DEFAULT_FILTERS });
    setFilterKey('all');
  };

  const removeRow = async (row) => {
    const confirmed = window.confirm(
      `Remove ${row.account} from ${row.toolName}? This also removes any users currently assigned to it and its renewal/credit configuration.`,
    );
    if (!confirmed) return;

    setRemovingId(row.id);
    try {
      await itToolsAPI.deleteCredential(row.toolId, row.id);
      setMessage('');
      await loadAccounts();
    } catch (error) {
      setMessage(error?.response?.data?.detail || 'Failed to remove account');
    } finally {
      setRemovingId(null);
    }
  };

  return (
    <div className="act-root">
      <p className="art-hint">
        Use the ⋮ menu on a row to set its plan (monthly, quarterly, half-yearly or yearly subscription, credit pack,
        custom dates, free, or not purchased), whether it auto-renews, and its credits. Renewals are flagged a week
        ahead; credit usage still feeds the Consolidated report&apos;s Client Usage and Department tables.
      </p>
      {!loading && rows.length > 0 && (
        <div className="art-history-bar">
          <button
            type="button"
            className="act-btn art-history-btn"
            onClick={() => {
              // Open on the tool the table is filtered to, else all tools.
              const tool = filters.tool !== 'all' ? rows.find((r) => r.toolName === filters.tool) : null;
              setHistoryFor({ toolId: tool?.toolId || null, credentialId: null });
            }}
          >
            🕘 Subscription history
          </button>
          <span className="art-muted">Every plan, price, renewal and edit over time - per tool or per account.</span>
        </div>
      )}
      {message && <div className="act-message" role="alert">{message}</div>}

      <TelegramAlertsBar
        data={telegram.data}
        error={telegram.error}
        notice={telegramNotice}
        onDismissNotice={() => setTelegramNotice('')}
        onOpen={(section) => setTelegramSection(section)}
      />

      {!loading && rows.length > 0 && (
        <div className="art-sticky">
          <div className="art-filters" role="tablist" aria-label="Filter tool accounts">
            {FILTERS.map((f) => (
              <button
                key={f.key}
                type="button"
                role="tab"
                aria-selected={filterKey === f.key}
                className={`art-filter${filterKey === f.key ? ' is-active' : ''}${f.key === 'attention' && counts.attention ? ' has-alert' : ''}`}
                onClick={() => setFilterKey(f.key)}
              >
                {f.label} <span className="art-filter-count">{counts[f.key]}</span>
              </button>
            ))}
          </div>
          <ToolRenewFilterBar
            rows={chipRows}
            filters={filters}
            onChange={setFilters}
            shown={filtered.length}
            total={rows.length}
            monthlyCost={shownMonthlyCost}
            attention={shownAttention}
          />
        </div>
      )}

      {loading ? (
        <EmptyState message="Loading tool accounts…" />
      ) : filtered.length === 0 ? (
        <EmptyState
          message={!rows.length ? 'No shared tool accounts saved yet.'
            : activeFilterCount || filterKey !== 'all' ? 'No accounts match these filters.'
              : search ? 'No tool accounts match the search.' : `No accounts under “${activeFilter.label}”.`}
          action={rows.length > 0 && (activeFilterCount > 0 || filterKey !== 'all') ? (
            <button type="button" className="art-clear" onClick={clearAll}>Clear filters</button>
          ) : null}
        />
      ) : (
        <div className="act-table-wrap art-table-scroll">
          <table className="act-table" aria-label="Tool renewal and credit configuration">
            <thead>
              <tr>
                {COLUMNS.map((column) => (
                  <SortHeader key={column.key} column={column} sort={sort} onSort={toggleSort} />
                ))}
                <th scope="col" aria-label="Actions" />
              </tr>
            </thead>
            <tbody>
              {filtered.map((row) => (
                <tr key={row.id} className="act-row">
                  <td><PlanCell row={row} /></td>
                  <td>{row.account}</td>
                  <td>
                    {row.assignedCount === null ? (
                      <span className="art-muted">—</span>
                    ) : (
                      <span className={`act-status ${row.assignedCount > 0 ? 'act-status--active' : 'act-status--inactive'}`}>
                        {row.assignedCount} user{row.assignedCount === 1 ? '' : 's'}
                      </span>
                    )}
                  </td>
                  <td>{row.purchaseDate && row.renewalType !== 'NOT_PURCHASED' ? formatDate(row.purchaseDate) : <span className="art-muted">—</span>}</td>
                  <td><RenewalCell row={row} /></td>
                  <td><CreditsCell row={row} /></td>
                  <td><CostCell row={row} /></td>
                  <td>
                    <StatusPill row={row} />
                    {mutedIds.has(row.id) ? (
                      <span className="tga-row-muted" title="Telegram alerts are muted for this account">🔕 Muted</span>
                    ) : telegram.data?.configured && !inAlertScope(row, telegram.data) ? (
                      <span className="tga-row-scope" title="Not included under Telegram alerts → Alert rules → Which tools and accounts">
                        🔕 Not in alerts
                      </span>
                    ) : null}
                  </td>
                  <td>
                    <Menu
                      align="end"
                      menuLabel={`Actions for ${row.toolName} (${row.account})`}
                      items={[
                        { key: 'configure', label: 'Configure…', icon: '⚙️', onSelect: () => setConfiguringRow(row) },
                        {
                          key: 'history',
                          label: 'History & timeline',
                          icon: '🕘',
                          onSelect: () => setHistoryFor({ toolId: row.toolId, credentialId: row.id }),
                        },
                        ...(telegram.data?.configured ? [
                          { type: 'separator' },
                          {
                            key: 'telegram-send',
                            label: telegramBusyId === row.id ? 'Sending…' : 'Send to Telegram now',
                            icon: '✈',
                            disabled: !telegramReady || telegramBusyId === row.id,
                            onSelect: () => sendToTelegram(row),
                          },
                          {
                            key: 'telegram-mute',
                            label: mutedIds.has(row.id) ? 'Unmute Telegram alerts' : 'Mute Telegram alerts',
                            icon: mutedIds.has(row.id) ? '🔔' : '🔕',
                            disabled: telegramBusyId === row.id,
                            onSelect: () => toggleMute(row),
                          },
                        ] : []),
                        { type: 'separator' },
                        {
                          key: 'remove',
                          label: removingId === row.id ? 'Removing…' : 'Remove account',
                          icon: '🗑',
                          variant: 'danger',
                          disabled: removingId === row.id,
                          onSelect: () => removeRow(row),
                        },
                      ]}
                      renderTrigger={(triggerProps) => (
                        <button {...triggerProps} type="button" className="act-btn art-row-menu-btn" aria-label={`Actions for ${row.toolName} account`}>
                          ⋮
                        </button>
                      )}
                    />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {configuringRow && (
        <ConfigureToolAccountModal
          key={configuringRow.id}
          row={configuringRow}
          onClose={() => setConfiguringRow(null)}
          onSaved={loadAccounts}
        />
      )}

      {historyFor && (
        <SubscriptionHistoryModal
          key={`${historyFor.toolId || 'all'}-${historyFor.credentialId || 'all'}`}
          rows={rows}
          initialToolId={historyFor.toolId}
          initialCredentialId={historyFor.credentialId}
          onClose={() => setHistoryFor(null)}
        />
      )}

      {telegramSection && telegram.data && (
        <TelegramAlertsModal
          data={telegram.data}
          setData={telegram.setData}
          accounts={rows}
          initialSection={telegramSection}
          onClose={() => setTelegramSection(null)}
        />
      )}
    </div>
  );
}
