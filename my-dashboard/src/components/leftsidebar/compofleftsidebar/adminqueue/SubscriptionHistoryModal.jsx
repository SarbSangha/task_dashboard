import { useEffect, useMemo, useState } from 'react';
import { itToolsAPI } from '../../../../services/api';
import { formatDateTimeIndia } from '../../../../utils/dateTime';
import { PLAN_PERIOD_MONTHS } from './toolPlans';
import './SubscriptionHistoryModal.css';

// Tool Renewals -> History. One account (row ⋮ -> History & timeline) or a
// whole tool (the "Subscription history" button): every billing period kept
// after the next renewal, and a timeline of what the tool reported and what
// was changed on the dashboard. Backend: utils/tool_subscription_history.py.

const INTERVAL_MONTHS = { monthly: 1, quarterly: 3, half_yearly: 6, yearly: 12 };
const SIGNS = { USD: '$', INR: '₹', EUR: '€', GBP: '£', AUD: 'A$' };
const SOURCE_FILTERS = [
  { key: 'all', label: 'Everything' },
  { key: 'tool', label: 'From the tool' },
  { key: 'admin', label: 'Admin edits' },
  { key: 'auto', label: 'Automatic' },
];
const KIND_TONE = {
  first_seen: 'info', renewed: 'success', resumed: 'success', payment_ok: 'success', synced: 'info',
  date_changed: 'neutral', plan_changed: 'neutral', interval_changed: 'neutral', price_changed: 'warning',
  cancelled: 'warning', past_due: 'danger', credential_deleted: 'danger', auto_renewed: 'neutral',
  credential_created: 'info', credential_updated: 'neutral', status_changed: 'neutral',
};
const KIND_ICON = {
  first_seen: '★', renewed: '↻', resumed: '▶', payment_ok: '✓', synced: '⇅', date_changed: '⇢',
  plan_changed: '⇄', interval_changed: '⇄', price_changed: '¤', cancelled: '⏹', past_due: '!',
  credential_deleted: '✕', auto_renewed: '⟳', credential_created: '+', credential_updated: '✎', status_changed: '•',
};

const money = (amount, currency) => {
  if (amount == null) return '';
  const code = `${currency || ''}`.toUpperCase();
  const text = Number(amount).toLocaleString('en-IN', code === 'INR'
    ? { maximumFractionDigits: 2 } : { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return SIGNS[code] ? `${SIGNS[code]}${text}` : `${text} ${code}`.trim();
};

const fmtDate = (iso) => {
  if (!iso) return '—';
  const [y, m, d] = iso.slice(0, 10).split('-').map(Number);
  return new Date(y, m - 1, d).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
};

const monthKey = (iso) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? 'Earlier'
    : d.toLocaleDateString('en-IN', { month: 'long', year: 'numeric', timeZone: 'Asia/Kolkata' });
};

const daysBetween = (a, b) => Math.round((new Date(b) - new Date(a)) / 86400000);

// Yearly spend for an account, in each currency it is billed in.
function yearlySpend(account) {
  const live = account.live;
  if (live?.amount != null && live.currency && live.status !== 'cancelled') {
    const months = INTERVAL_MONTHS[live.interval];
    if (months) return { [live.currency]: (live.amount * 12) / months };
  }
  const months = PLAN_PERIOD_MONTHS[account.renewalType];
  if (account.toolCost != null && months && account.isActive) return { INR: (account.toolCost * 12) / months };
  return {};
}

const SOURCE_TEXT = {
  tool: (p) => `From ${p.sourceLabel || 'the tool'}`,
  admin: () => 'Entered by admin',
  auto: () => 'Rolled forward automatically',
  account: () => 'Current settings',
};

function PeriodRow({ period, today }) {
  const current = period.state === 'current';
  const elapsed = current && period.start
    ? Math.min(100, Math.max(0, (daysBetween(period.start, today) / Math.max(1, daysBetween(period.start, period.end))) * 100))
    : null;
  const price = period.amount != null ? money(period.amount, period.currency) : '';
  const inr = period.costInr != null && period.currency !== 'INR' ? money(period.costInr, 'INR') : '';
  return (
    <tr className={`shm-period is-${period.state}`}>
      <td>
        <div className="shm-period-range">
          {period.start ? fmtDate(period.start) : <span className="shm-muted">start unknown</span>}
          <span aria-hidden="true"> → </span>
          {fmtDate(period.end)}
        </div>
        {period.estimatedStart && <small className="shm-muted">start estimated from the billing period</small>}
        {elapsed != null && (
          <div className="shm-progress" title={`${Math.round(elapsed)}% of this period used`}>
            <span style={{ width: `${elapsed}%` }} />
          </div>
        )}
      </td>
      <td>{period.days != null ? `${period.days} days` : '—'}</td>
      <td>{[period.plan, period.interval].filter(Boolean).join(' · ') || '—'}</td>
      <td>
        {price || inr ? (
          <>
            {price && <div>{price}</div>}
            {inr && <small className="shm-muted">{price ? 'cost ' : ''}{inr}</small>}
          </>
        ) : <span className="shm-muted">—</span>}
      </td>
      <td><span className={`shm-chip is-${period.source}`}>{SOURCE_TEXT[period.source]?.(period)}</span></td>
      <td>
        <span className={`shm-state is-${period.state}`}>
          {current ? `Current · ${Math.max(0, daysBetween(today, period.end))} days left` : period.state === 'past' ? 'Ended' : 'Upcoming'}
        </span>
      </td>
    </tr>
  );
}

function AccountPeriods({ account, today, showTool }) {
  return (
    <section className="shm-account">
      <header className="shm-account-head">
        <div>
          <strong>{showTool ? `${account.toolName} · ` : ''}{account.account}</strong>
          {!account.isActive && <span className="shm-chip is-removed">Removed</span>}
          <div className="shm-muted">
            {account.planLabel}{account.autoRenew ? ' · auto-renews' : ''}
            {account.renewalDate ? ` · renews ${fmtDate(account.renewalDate)}` : ''}
          </div>
        </div>
        {account.live && (
          <div className="shm-live" title={`Last read from ${account.live.source} ${formatDateTimeIndia(account.live.lastSeenAt)}`}>
            <span className="shm-live-dot" aria-hidden="true" />
            {[account.live.plan, account.live.interval, money(account.live.amount, account.live.currency)].filter(Boolean).join(' · ')}
          </div>
        )}
      </header>
      {account.periods.length ? (
        <div className="shm-table-wrap">
          <table className="shm-table">
            <thead>
              <tr><th>Billing period</th><th>Length</th><th>Plan</th><th>Price</th><th>Recorded by</th><th>State</th></tr>
            </thead>
            <tbody>
              {account.periods.map((p) => <PeriodRow key={`${p.end}-${p.source}`} period={p} today={today} />)}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="shm-empty-line">No billing period on record yet - set the purchase and renewal dates, or open the tool&apos;s billing page.</p>
      )}
    </section>
  );
}

function Timeline({ events, showAccount }) {
  const groups = useMemo(() => {
    const out = [];
    for (const event of events) {
      const key = monthKey(event.at);
      if (!out.length || out[out.length - 1].key !== key) out.push({ key, items: [] });
      out[out.length - 1].items.push(event);
    }
    return out;
  }, [events]);
  if (!events.length) return <p className="shm-empty-line">Nothing recorded here yet.</p>;
  return (
    <div className="shm-timeline">
      {groups.map((group) => (
        <section key={group.key}>
          <h4 className="shm-month">{group.key}</h4>
          <ol className="shm-events">
            {group.items.map((event) => (
              <li key={event.id} className={`shm-event tone-${KIND_TONE[event.kind] || 'neutral'}`}>
                <span className="shm-event-dot" aria-hidden="true">{KIND_ICON[event.kind] || '•'}</span>
                <div className="shm-event-body">
                  <div className="shm-event-title">{event.title}</div>
                  {event.lines?.map((line) => <div key={line} className="shm-event-line">{line}</div>)}
                  <div className="shm-event-meta">
                    <time dateTime={event.at}>{formatDateTimeIndia(event.at)}</time>
                    <span className={`shm-chip is-${event.source}`}>
                      {event.source === 'admin' ? `by ${event.sourceLabel || 'an admin'}`
                        : event.source === 'auto' ? 'Automatic' : event.sourceLabel ? `From ${event.sourceLabel}` : 'From the tool'}
                    </span>
                    {showAccount && <span className="shm-muted">{event.toolName} · {event.account}</span>}
                  </div>
                </div>
              </li>
            ))}
          </ol>
        </section>
      ))}
    </div>
  );
}

export default function SubscriptionHistoryModal({ rows, initialToolId = null, initialCredentialId = null, onClose }) {
  const tools = useMemo(() => {
    const byId = new Map();
    for (const row of rows) {
      const entry = byId.get(row.toolId) || { id: row.toolId, name: row.toolName, count: 0 };
      entry.count += 1;
      byId.set(row.toolId, entry);
    }
    return [...byId.values()].sort((a, b) => a.name.localeCompare(b.name));
  }, [rows]);

  const [toolId, setToolId] = useState(initialToolId ? Number(initialToolId) : '');
  const [credentialId, setCredentialId] = useState(initialCredentialId ? Number(initialCredentialId) : '');
  const [view, setView] = useState('timeline');
  const [source, setSource] = useState('all');
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    const onKey = (event) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    itToolsAPI.getSubscriptionHistory({ toolId: toolId || null, credentialId: credentialId || null }, { signal: controller.signal })
      .then((result) => setData(result))
      .catch((err) => {
        if (controller.signal.aborted) return;
        const detail = err?.response?.data?.detail;
        setError(typeof detail === 'string' && err?.response?.status < 500 ? detail : 'Could not load the history. Try again.');
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [toolId, credentialId]);

  // Account choices: the tool's accounts in the table, plus removed ones that
  // still have a record (they come back in a tool-wide history).
  const [removedAccounts, setRemovedAccounts] = useState([]);
  useEffect(() => {
    if (!credentialId && data?.accounts) setRemovedAccounts(data.accounts.filter((a) => !a.isActive));
  }, [data, credentialId]);
  const accountOptions = useMemo(() => {
    if (!toolId) return [];
    const live = rows.filter((r) => r.toolId === Number(toolId)).map((r) => ({ id: r.id, label: r.account }));
    const gone = removedAccounts.filter((a) => a.toolId === Number(toolId) && !live.some((l) => l.id === a.credentialId))
      .map((a) => ({ id: a.credentialId, label: `${a.account} (removed)` }));
    return [...live.sort((a, b) => a.label.localeCompare(b.label)), ...gone];
  }, [rows, removedAccounts, toolId]);

  const accounts = useMemo(() => data?.accounts || [], [data]);
  const today = data?.today || new Date().toISOString().slice(0, 10);
  const events = useMemo(
    () => (data?.events || []).filter((e) => source === 'all' || e.source === source),
    [data, source],
  );
  const singleAccount = Boolean(credentialId);
  const multiTool = !toolId && !credentialId;

  const summary = useMemo(() => {
    const spend = {};
    let live = 0;
    let next = null;
    for (const account of accounts) {
      if (!account.isActive) continue;
      if (account.live) live += 1;
      for (const [code, value] of Object.entries(yearlySpend(account))) spend[code] = (spend[code] || 0) + value;
      if (account.renewalDate && account.renewalDate >= today && (!next || account.renewalDate < next.renewalDate)) next = account;
    }
    return { active: accounts.filter((a) => a.isActive).length, live, spend, next };
  }, [accounts, today]);

  const title = singleAccount && accounts[0] ? `${accounts[0].toolName} · ${accounts[0].account}`
    : toolId ? `${tools.find((t) => t.id === Number(toolId))?.name || 'Tool'} — all accounts` : 'All tools';

  return (
    <>
      <div className="shm-overlay" onClick={onClose} />
      <div className="shm-modal" role="dialog" aria-modal="true" aria-label="Subscription history">
        <header className="shm-header">
          <div>
            <h3 className="shm-title">Subscription history</h3>
            <p className="shm-subtitle">{title}</p>
          </div>
          <button type="button" className="shm-close" onClick={onClose} aria-label="Close">✕</button>
        </header>

        <div className="shm-controls">
          <label className="shm-field">
            <span>Tool</span>
            <select
              value={toolId}
              onChange={(e) => { setToolId(e.target.value ? Number(e.target.value) : ''); setCredentialId(''); setRemovedAccounts([]); }}
            >
              <option value="">All tools</option>
              {tools.map((t) => <option key={t.id} value={t.id}>{t.name} ({t.count})</option>)}
            </select>
          </label>
          <label className="shm-field">
            <span>Account</span>
            <select
              value={credentialId}
              onChange={(e) => setCredentialId(e.target.value ? Number(e.target.value) : '')}
              disabled={!toolId}
              title={!toolId ? 'Pick a tool first' : undefined}
            >
              <option value="">All accounts</option>
              {accountOptions.map((a) => <option key={a.id} value={a.id}>{a.label}</option>)}
              {credentialId && !accountOptions.some((a) => a.id === credentialId) && accounts[0] && (
                <option value={credentialId}>{accounts[0].account}</option>
              )}
            </select>
          </label>
          <div className="shm-tabs" role="tablist" aria-label="History view">
            {[['timeline', 'Timeline'], ['periods', 'Billing periods']].map(([key, label]) => (
              <button key={key} type="button" role="tab" aria-selected={view === key}
                className={`shm-tab${view === key ? ' is-active' : ''}`} onClick={() => setView(key)}>
                {label}
              </button>
            ))}
          </div>
        </div>

        {!loading && !error && accounts.length > 0 && (
          <div className="shm-summary">
            <div><span>{singleAccount ? 'Plan' : 'Accounts'}</span>
              <strong>{singleAccount ? (accounts[0].live?.plan || accounts[0].planLabel) : summary.active}</strong></div>
            <div><span>Read from the tool</span><strong>{summary.live} of {summary.active}</strong></div>
            <div><span>Next renewal</span>
              <strong>{summary.next ? fmtDate(summary.next.renewalDate) : '—'}</strong>
              {summary.next && !singleAccount && <small className="shm-muted">{summary.next.toolName} · {summary.next.account}</small>}
            </div>
            <div><span>Per year</span>
              <strong>{Object.keys(summary.spend).length
                ? Object.entries(summary.spend).map(([code, v]) => money(v, code)).join(' + ') : '—'}</strong>
              <small className="shm-muted">tool price where read, else the cost set here</small>
            </div>
          </div>
        )}

        <div className="shm-body">
          {loading ? (
            <div className="shm-loading"><span className="shm-spinner" aria-hidden="true" /> Loading history…</div>
          ) : error ? (
            <p className="shm-error" role="alert">{error}</p>
          ) : !accounts.length ? (
            <p className="shm-empty-line">No accounts to show.</p>
          ) : view === 'timeline' ? (
            <>
              <div className="shm-sources" role="group" aria-label="Show">
                {SOURCE_FILTERS.map((f) => (
                  <button key={f.key} type="button" aria-pressed={source === f.key}
                    className={`shm-source${source === f.key ? ' is-active' : ''}`} onClick={() => setSource(f.key)}>
                    {f.label}
                  </button>
                ))}
              </div>
              <Timeline events={events} showAccount={!singleAccount} />
              {data?.truncated && <p className="shm-muted shm-note">Showing the latest entries only - pick a tool or account to see all of it.</p>}
            </>
          ) : (
            <>
              {/* Removed accounts only when they have periods; their events stay on the timeline. */}
              {accounts.filter((a) => a.isActive || a.periods.length).map((account) => (
                <AccountPeriods key={account.credentialId} account={account} today={today} showTool={multiTool} />
              ))}
              {accounts.some((a) => !a.isActive && !a.periods.length) && (
                <p className="shm-muted shm-note">
                  {accounts.filter((a) => !a.isActive && !a.periods.length).length} removed account(s) with no billing
                  period are on the Timeline only.
                </p>
              )}
            </>
          )}
        </div>

        <footer className="shm-footer">
          <span className="shm-muted">
            Records start when an account is first read from its tool or edited here; past periods stay after each renewal.
          </span>
        </footer>
      </div>
    </>
  );
}
