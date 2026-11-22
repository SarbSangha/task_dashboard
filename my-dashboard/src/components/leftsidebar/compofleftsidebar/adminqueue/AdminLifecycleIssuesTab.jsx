import { useCallback, useEffect, useMemo, useState } from 'react';
import { stateMachinesAPI } from '../../../../services/stateMachinesAPI';
import { formatDateTimeIndia } from '../../../../utils/dateTime';
import './AdminLifecycleIssuesTab.css';

/**
 * Admin Queue -> Lifecycle Issues.
 * Every status column in the app (tasks, approvals, uploads, captures, ...)
 * has a declared lifecycle (backend/state_machines/catalog.py). The server
 * watches every status change and saves the ones the lifecycle does not
 * allow - with how often, when, which rows and where in the code - so they
 * can be fixed. Nothing is blocked; this is a review list.
 */

const FILTERS = [
  { id: 'open', label: 'Open' },
  { id: 'resolved', label: 'Resolved' },
  { id: 'all', label: 'All' },
];

const humanize = (value) => `${value || ''}`.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase());

const stateLabel = (value) => {
  if (value === '(new)') return 'new row';
  if (value === '(null)') return 'empty';
  if (value === '?') return 'unknown';
  return value;
};

function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() ? detail : (error?.message || fallback);
}

function IssueCard({ issue, busy, onResolve, onReopen }) {
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState('');
  const resolved = issue.status === 'resolved';

  return (
    <li className={`ali-card${resolved ? ' ali-card--resolved' : ''}`}>
      <div className="ali-card-top">
        <div className="ali-card-title">
          <strong>{humanize(issue.machine)}</strong>
          <span className={`ali-badge ali-badge--${issue.problem}`}>{issue.problemLabel}</span>
          {issue.reopenedCount > 0 && (
            <span className="ali-badge ali-badge--reopened" title="Marked resolved, then happened again">
              Came back {issue.reopenedCount}×
            </span>
          )}
        </div>
        <span className="ali-count" title="Times seen">×{issue.count}</span>
      </div>

      <div className="ali-transition">
        <code>{stateLabel(issue.from)}</code>
        <span aria-hidden="true">→</span>
        <code>{stateLabel(issue.to)}</code>
        <span className="ali-column">{issue.column}</span>
      </div>

      <div className="ali-meta">
        <span>Last seen {formatDateTimeIndia(issue.lastSeenAt)}</span>
        <span>First seen {formatDateTimeIndia(issue.firstSeenAt)}</span>
      </div>

      <button type="button" className="ali-toggle" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        {open ? 'Hide details' : 'Details'}
      </button>

      {open && (
        <div className="ali-details">
          {issue.machineDescription && <p className="ali-desc">{issue.machineDescription}</p>}
          {issue.detail && <p className="ali-desc">{issue.detail}</p>}
          <div className="ali-detail-block">
            <span>Where in the code</span>
            {issue.codeLocations.length
              ? <ul>{issue.codeLocations.map((loc) => <li key={loc}><code>{loc}</code></li>)}</ul>
              : <em>Not captured</em>}
          </div>
          <div className="ali-detail-block">
            <span>Example rows (id)</span>
            {issue.sampleRowIds.length
              ? <p className="ali-rows">{issue.sampleRowIds.join(', ')}</p>
              : <em>None</em>}
          </div>
        </div>
      )}

      {resolved ? (
        <div className="ali-resolved">
          <span>
            Resolved {formatDateTimeIndia(issue.resolvedAt)}
            {issue.resolutionNote ? ` — ${issue.resolutionNote}` : ''}
          </span>
          <button type="button" className="ali-btn" onClick={() => onReopen(issue)} disabled={busy}>Reopen</button>
        </div>
      ) : (
        <div className="ali-resolve">
          <input
            type="text"
            value={note}
            maxLength={2000}
            placeholder="What was fixed? (optional)"
            onChange={(e) => setNote(e.target.value)}
            disabled={busy}
            aria-label={`Resolution note for ${issue.machine}`}
          />
          <button type="button" className="ali-btn ali-btn--primary" onClick={() => onResolve(issue, note)} disabled={busy}>
            Mark resolved
          </button>
        </div>
      )}
    </li>
  );
}

const AdminLifecycleIssuesTab = ({ search = '' }) => {
  const [filter, setFilter] = useState('open');
  const [machine, setMachine] = useState('');
  const [data, setData] = useState({ issues: [], counts: { open: 0, resolved: 0, all: 0 }, machines: [], logger: null });
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const body = await stateMachinesAPI.listIssues({ state: filter, machine });
      setData({
        issues: body.issues || [],
        counts: body.counts || { open: 0, resolved: 0, all: 0 },
        machines: body.machines || [],
        logger: body.logger || null,
      });
      setError('');
    } catch (err) {
      setError(errorText(err, 'Could not load lifecycle issues.'));
    } finally {
      setLoading(false);
    }
  }, [filter, machine]);

  useEffect(() => { void load(); }, [load]);

  const act = async (issue, action) => {
    setBusyId(issue.id);
    try {
      await action();
      await load();
    } catch (err) {
      setError(errorText(err, 'Could not update the issue.'));
    } finally {
      setBusyId(null);
    }
  };

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) return data.issues;
    return data.issues.filter((i) => [i.machine, i.problemLabel, i.from, i.to, i.column, ...(i.codeLocations || [])]
      .some((v) => `${v || ''}`.toLowerCase().includes(q)));
  }, [data.issues, search]);

  const logger = data.logger;

  return (
    <div className="ali-root">
      <p className="ali-hint">
        Status changes that don&apos;t match their declared lifecycle, saved by the server as they happen
        (updated about every {Math.round(logger?.flushSeconds || 30)}s). Nothing is blocked — fix the code shown,
        then mark the issue resolved. If it happens again it reopens on its own.
      </p>

      <div className="ali-toolbar">
        <div className="ali-filters" role="tablist" aria-label="Issue status">
          {FILTERS.map((f) => (
            <button
              key={f.id}
              type="button"
              role="tab"
              aria-selected={filter === f.id}
              className={`ali-filter${filter === f.id ? ' ali-filter--active' : ''}`}
              onClick={() => setFilter(f.id)}
            >
              {f.label} <span className="ali-filter-n">{data.counts[f.id] ?? 0}</span>
            </button>
          ))}
        </div>
        <select value={machine} onChange={(e) => setMachine(e.target.value)} aria-label="Lifecycle">
          <option value="">All lifecycles</option>
          {data.machines.map((m) => <option key={m} value={m}>{humanize(m)}</option>)}
        </select>
        <button type="button" className="ali-btn" onClick={() => void load()} disabled={loading}>
          {loading ? 'Loading…' : 'Refresh'}
        </button>
      </div>

      {error && <div className="ali-alert ali-alert--error" role="alert">{error}</div>}
      {logger && (logger.lastError || logger.dropped > 0) && (
        <div className="ali-alert ali-alert--warn" role="status">
          {logger.lastError ? `The log could not be saved just now (${logger.lastError}); it will retry. ` : ''}
          {logger.dropped > 0 ? `${logger.dropped} problem(s) were not kept because the buffer was full.` : ''}
        </div>
      )}

      {loading && !data.issues.length ? (
        <p className="ali-empty">Loading…</p>
      ) : !visible.length ? (
        <p className="ali-empty">
          {search.trim()
            ? 'No issues match your search.'
            : filter === 'open'
              ? 'No open lifecycle issues — every status change matched its declared lifecycle.'
              : 'Nothing here yet.'}
        </p>
      ) : (
        <ul className="ali-list">
          {visible.map((issue) => (
            <IssueCard
              key={issue.id}
              issue={issue}
              busy={busyId === issue.id}
              onResolve={(i, note) => act(i, () => stateMachinesAPI.resolveIssue(i.id, note))}
              onReopen={(i) => act(i, () => stateMachinesAPI.reopenIssue(i.id))}
            />
          ))}
        </ul>
      )}
    </div>
  );
};

export default AdminLifecycleIssuesTab;
