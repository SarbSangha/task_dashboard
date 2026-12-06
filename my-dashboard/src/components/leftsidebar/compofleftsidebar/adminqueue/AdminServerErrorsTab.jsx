import { useCallback, useEffect, useState } from 'react';
import { serverErrorsAPI } from '../../../../services/serverErrorsAPI';
import { formatDateTimeIndia } from '../../../../utils/dateTime';
import './AdminLifecycleIssuesTab.css';
import './AdminServerErrorsTab.css';

/**
 * Admin Queue -> Server Errors.
 * Every crash on the server (with a reference code the user sees instead of
 * the raw error), every other 5xx answer and every slow request, grouped by
 * endpoint and cause, with how often, when, who and where in the code.
 * Messages are cleaned of emails, tokens and values before they are saved.
 * Backend: backend/utils/server_errors.py, backend/routers/server_errors_router.py.
 */

const STATES = [
  { id: 'open', label: 'Open' },
  { id: 'resolved', label: 'Resolved' },
  { id: 'all', label: 'All' },
];

const KINDS = [
  { id: 'all', label: 'Everything' },
  { id: 'error', label: 'Crashes' },
  { id: 'status', label: 'Error responses (5xx)' },
  { id: 'slow', label: 'Slow requests' },
];

// Database connections right now: the early warning for connections that are
// not given back (they pile up "idle in transaction" until the pool runs out).
function DatabasePanel({ database }) {
  const pool = database?.pool;
  const server = database?.server;
  if (!pool && !server) return null;
  const stuck = server?.idleInTransaction || 0;
  const oldest = server?.oldestIdleInTransactionSeconds || 0;
  const nearFull = server?.maxConnections && server.total >= server.maxConnections * 0.8;
  const warn = (stuck > 0 && oldest >= 60) || nearFull;
  return (
    <div className={`ase-db${warn ? ' ase-db--warn' : ''}`} role="status">
      <strong>Database connections</strong>
      {pool?.inUse != null && (
        <span title={pool.status}>This server process: <b>{pool.inUse}</b> in use{pool.size != null ? ` (pool of ${pool.size} + overflow)` : ''}</span>
      )}
      {server && (
        <>
          <span>
            Postgres: <b>{server.total}</b>{server.maxConnections ? ` of ${server.maxConnections}` : ''} open
            {' · '}{server.active} working · {server.idle} idle
          </span>
          <span className={stuck ? 'ase-db-stuck' : ''}>
            {stuck
              ? `${stuck} held open without working (idle in transaction), oldest ${Math.round(oldest)} s`
              : 'none held open without working'}
          </span>
        </>
      )}
      {warn && (
        <span className="ase-db-hint">
          {nearFull ? 'Close to the connection limit. ' : ''}
          {stuck && oldest >= 60 ? 'Something is holding connections without using them - see the slow requests below. ' : ''}
        </span>
      )}
    </div>
  );
}

const ms = (value) => (value == null ? '—' : value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${value} ms`);

function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() && error?.response?.status < 500 ? detail : fallback;
}

function CopyRef({ value }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="ase-ref"
      title="Copy reference"
      onClick={async () => {
        try { await navigator.clipboard.writeText(value); setCopied(true); window.setTimeout(() => setCopied(false), 1200); } catch { /* ignore */ }
      }}
    >
      {copied ? 'Copied' : value}
    </button>
  );
}

function ErrorCard({ item, busy, onResolve, onReopen }) {
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState('');
  const resolved = item.status === 'resolved';
  const lastRef = item.sampleRefs[item.sampleRefs.length - 1];

  return (
    <li className={`ali-card ase-card ase-card--${item.kind}${resolved ? ' ali-card--resolved' : ''}`}>
      <div className="ali-card-top">
        <div className="ali-card-title">
          <span className={`ase-kind ase-kind--${item.kind}`}>{item.kindLabel}</span>
          <code className="ase-route"><b>{item.method}</b> {item.route}</code>
          {item.kind !== 'slow' && <span className="ali-badge ase-type">{item.errorType}</span>}
          {item.reopenedCount > 0 && (
            <span className="ali-badge ali-badge--reopened" title="Marked resolved, then happened again">
              Came back {item.reopenedCount}×
            </span>
          )}
        </div>
        <span className="ali-count" title="Times seen">×{item.count}</span>
      </div>

      {item.message && <p className="ase-message">{item.message}</p>}
      {item.kind === 'slow' && (
        <p className="ase-message ase-message--plain">
          Slowest {ms(item.maxElapsedMs)} · average {ms(item.avgElapsedMs)}
          {item.lastStatus ? ` · last answered ${item.lastStatus}` : ''}
        </p>
      )}
      {item.codeLocation && (
        <div className="ali-transition"><span className="ali-column">at</span><code>{item.codeLocation}</code></div>
      )}

      <div className="ali-meta">
        <span>Last seen {formatDateTimeIndia(item.lastSeenAt)}</span>
        <span>First seen {formatDateTimeIndia(item.firstSeenAt)}</span>
        {item.users.length > 0 && <span>Users: {item.users.map((u) => u.name).join(', ')}</span>}
        {lastRef && <span>Latest ref <CopyRef value={lastRef} /></span>}
      </div>

      {(item.stack.length > 0 || item.sampleRefs.length > 1 || item.kind !== 'slow') && (
        <button type="button" className="ali-toggle" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
          {open ? 'Hide details' : 'Details'}
        </button>
      )}

      {open && (
        <div className="ali-details">
          <div className="ali-detail-block">
            <span>Where in our code (outermost first)</span>
            {item.stack.length
              ? <ol className="ase-stack">{item.stack.map((frame, i) => <li key={`${frame}-${i}`}><code>{frame}</code></li>)}</ol>
              : <em>{item.kind === 'error' ? 'Outside our code (a library)' : 'Not applicable - the server answered with an error code'}</em>}
          </div>
          {item.sampleRefs.length > 0 && (
            <div className="ali-detail-block">
              <span>Reference codes users saw (newest last)</span>
              <div className="ase-refs">{item.sampleRefs.map((ref) => <CopyRef key={ref} value={ref} />)}</div>
            </div>
          )}
          {item.avgElapsedMs != null && item.kind !== 'slow' && (
            <div className="ali-detail-block"><span>Time taken</span>slowest {ms(item.maxElapsedMs)} · average {ms(item.avgElapsedMs)}</div>
          )}
        </div>
      )}

      {resolved ? (
        <div className="ali-resolved">
          <span>
            Resolved {formatDateTimeIndia(item.resolvedAt)}{item.resolvedByName ? ` by ${item.resolvedByName}` : ''}
            {item.resolutionNote ? ` — ${item.resolutionNote}` : ''}
          </span>
          <button type="button" className="ali-btn" onClick={() => onReopen(item)} disabled={busy}>Reopen</button>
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
            aria-label={`Resolution note for ${item.method} ${item.route}`}
          />
          <button type="button" className="ali-btn ali-btn--primary" onClick={() => onResolve(item, note)} disabled={busy}>
            Mark resolved
          </button>
        </div>
      )}
    </li>
  );
}

const AdminServerErrorsTab = ({ search = '' }) => {
  const [state, setState] = useState('open');
  const [kind, setKind] = useState('all');
  const [query, setQuery] = useState(search.trim());
  const [data, setData] = useState({ errors: [], counts: {}, logger: null, database: null });
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState(null);
  const [error, setError] = useState('');

  // The header search box (route, error, code line or an ERR- reference), debounced.
  useEffect(() => {
    const t = window.setTimeout(() => setQuery(search.trim()), 350);
    return () => window.clearTimeout(t);
  }, [search]);

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      // A reference code is looked up in every state, not just the open ones.
      const isRef = /^err-/i.test(query);
      const body = await serverErrorsAPI.list({ state: isRef ? 'all' : state, kind, q: query }, { signal });
      setData({ errors: body.errors || [], counts: body.counts || {}, logger: body.logger || null, database: body.database || null });
      setError('');
    } catch (err) {
      if (signal?.aborted) return;
      setError(errorText(err, 'Could not load the server errors.'));
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [state, kind, query]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const act = async (item, action) => {
    setBusyId(item.id);
    try {
      await action();
      await load();
    } catch (err) {
      setError(errorText(err, 'Could not update it.'));
    } finally {
      setBusyId(null);
    }
  };

  const { counts, logger } = data;

  return (
    <div className="ali-root">
      <p className="ali-hint">
        Crashes, error answers (5xx) and requests slower than {Math.round((logger?.slowMs || 3000) / 1000)} s, grouped by
        endpoint and cause and saved about every {Math.round(logger?.flushSeconds || 15)} s. When something crashes the user
        sees a reference like <code>ERR-7K3QX2</code> — type it in the search box to find it. Messages are saved without
        emails, tokens or values. Mark an entry resolved once fixed; if it happens again it reopens on its own.
      </p>

      <div className="ali-toolbar">
        <div className="ali-filters" role="tablist" aria-label="Status">
          {STATES.map((f) => (
            <button
              key={f.id}
              type="button"
              role="tab"
              aria-selected={state === f.id}
              className={`ali-filter${state === f.id ? ' ali-filter--active' : ''}`}
              onClick={() => setState(f.id)}
            >
              {f.label} <span className="ali-filter-n">{counts[f.id] ?? 0}</span>
            </button>
          ))}
        </div>
        <select value={kind} onChange={(e) => setKind(e.target.value)} aria-label="Kind">
          {KINDS.map((k) => (
            <option key={k.id} value={k.id}>
              {k.label}{k.id !== 'all' && counts[k.id] ? ` (${counts[k.id]} open)` : ''}
            </option>
          ))}
        </select>
        <button type="button" className="ali-btn" onClick={() => void load()} disabled={loading}>
          {loading ? 'Loading…' : 'Refresh'}
        </button>
      </div>

      {error && <div className="ali-alert ali-alert--error" role="alert">{error}</div>}
      <DatabasePanel database={data.database} />
      {logger && !logger.enabled && (
        <div className="ali-alert ali-alert--warn" role="status">Recording is switched off on this server (SERVER_ERROR_LOG=off).</div>
      )}
      {logger && (logger.lastError || logger.dropped > 0) && (
        <div className="ali-alert ali-alert--warn" role="status">
          {logger.lastError ? `The log could not be saved just now (${logger.lastError}); it will retry. ` : ''}
          {logger.dropped > 0 ? `${logger.dropped} problem(s) were not kept because the buffer was full.` : ''}
        </div>
      )}

      {loading && !data.errors.length ? (
        <p className="ali-empty">Loading…</p>
      ) : !data.errors.length ? (
        <p className="ali-empty">
          {query
            ? 'Nothing matches your search.'
            : state === 'open'
              ? 'No open server errors — nothing has crashed, failed or run slow since the last review.'
              : 'Nothing here yet.'}
        </p>
      ) : (
        <ul className="ali-list">
          {data.errors.map((item) => (
            <ErrorCard
              key={item.id}
              item={item}
              busy={busyId === item.id}
              onResolve={(i, note) => act(i, () => serverErrorsAPI.resolve(i.id, note))}
              onReopen={(i) => act(i, () => serverErrorsAPI.reopen(i.id))}
            />
          ))}
        </ul>
      )}
    </div>
  );
};

export default AdminServerErrorsTab;
