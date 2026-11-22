import { useCallback, useEffect, useMemo, useState } from 'react';
import { extensionReleaseAPI } from '../../../../services/extensionReleaseAPI';
import { formatDateTimeIndia } from '../../../../utils/dateTime';
import ExtensionReleasePublisher from './ExtensionReleasePublisher';
import './AdminExtensionVersionsTab.css';

/**
 * Admin Queue -> Extension Versions.
 * Each browser with the extension reports its version (at startup, after
 * every update, every 6 h, and when the user signs in). From here an admin
 * can force an update on one browser or on every outdated one, and set a
 * minimum version below which auto-fill and tool launches stop working.
 */

const STATUS = {
  latest: { label: 'Up to date', cls: 'aev-badge--ok' },
  outdated: { label: 'Needs update', cls: 'aev-badge--warn' },
  below_minimum: { label: 'Below minimum', cls: 'aev-badge--err' },
  stale: { label: 'Not seen 7+ days', cls: 'aev-badge--muted' },
};

const FORCE_STATE = {
  requested: { label: 'Update requested', cls: 'aev-badge--info', hint: 'Their extension picks this up within a minute or two while they are signed in.' },
  scheduled: { label: 'Scheduled', cls: 'aev-badge--info', hint: 'Installs by itself (no click) as soon as the user steps away from the computer; after 30 minutes it asks them instead.' },
  installing: { label: 'Installing…', cls: 'aev-badge--info', hint: 'The update is being installed.' },
  waiting_user: { label: 'Waiting for user', cls: 'aev-badge--warn', hint: 'Chrome needs one click from the user; the update page is open on their screen.' },
  failed: { label: 'Update failed', cls: 'aev-badge--err', hint: '' },
  done: { label: 'Updated', cls: 'aev-badge--ok', hint: '' },
};
const POLL_MS = 20000;
// A running, signed-in extension checks in every 1-2 minutes; quieter than
// this means it is switched off, Chrome is closed or the user signed out.
const QUIET_AFTER_MS = 15 * 60 * 1000;

function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() ? detail : (error?.message || fallback);
}

const AdminExtensionVersionsTab = ({ search = '' }) => {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [onlyOutdated, setOnlyOutdated] = useState(false);
  const [busy, setBusy] = useState('');
  const [minDraft, setMinDraft] = useState('');

  const load = useCallback(async ({ quiet = false } = {}) => {
    if (!quiet) setLoading(true);
    try {
      const body = await extensionReleaseAPI.listInstalls();
      setData(body);
      setMinDraft((prev) => (quiet ? prev : body.minVersion || ''));
      setError('');
    } catch (err) {
      if (!quiet) setError(errorText(err, 'Could not load extension versions.'));
    } finally {
      if (!quiet) setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // While any forced update is in flight, refresh quietly so progress shows up.
  const inFlight = (data?.installs || []).some((i) => ['requested', 'scheduled', 'installing', 'waiting_user'].includes(i.forceUpdate?.state));
  useEffect(() => {
    if (!inFlight) return undefined;
    const timer = window.setInterval(() => void load({ quiet: true }), POLL_MS);
    return () => window.clearInterval(timer);
  }, [inFlight, load]);

  const act = async (key, action, success) => {
    setBusy(key);
    setError('');
    setNotice('');
    try {
      const result = await action();
      setNotice(typeof success === 'function' ? success(result) : success);
      await load({ quiet: true });
    } catch (err) {
      setError(errorText(err, 'That did not work.'));
    } finally {
      setBusy('');
    }
  };

  const rows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return (data?.installs || []).filter((row) => {
      if (onlyOutdated && !['outdated', 'below_minimum'].includes(row.status)) return false;
      if (!q) return true;
      return [row.userName, row.userEmail, row.version, row.browser, row.platform]
        .some((v) => `${v || ''}`.toLowerCase().includes(q));
    });
  }, [data, search, onlyOutdated]);

  const summary = data?.summary;
  const latest = data?.latestVersion;

  return (
    <div className="aev-root">
      <p className="aev-hint">
        Every browser with the extension reports its version when it starts, after an update, every 6 hours and when
        the user signs in. <b>Force update</b> opens the update on that person&apos;s screen within a minute or two and installs it by
        itself when Chrome still has their folder permission — otherwise they get one “Update now” click.
      </p>

      {error && <div className="aev-alert" role="alert">{error}</div>}
      {notice && <div className="aev-notice" role="status">{notice}</div>}

      <ExtensionReleasePublisher latestVersion={latest} onPublished={() => void load({ quiet: true })} />

      {summary && (
        <div className="aev-stats">
          <div className="aev-stat"><span>{latest || '—'}</span><small>Latest release</small></div>
          <div className="aev-stat aev-stat--ok"><span>{summary.latest}</span><small>Up to date</small></div>
          <div className="aev-stat aev-stat--warn"><span>{summary.outdated}</span><small>Need update</small></div>
          <div className="aev-stat"><span>{summary.users}</span><small>Users</small></div>
          <div className="aev-stat aev-stat--muted"><span>{summary.stale}</span><small>Not seen 7+ days</small></div>
        </div>
      )}

      {summary && Object.keys(summary.perVersion).length > 0 && (
        <div className="aev-versions" aria-label="Browsers per version">
          {Object.entries(summary.perVersion).map(([version, count]) => (
            <span key={version} className={`aev-chip${version === latest ? ' aev-chip--latest' : ''}`}>
              v{version} · {count}
            </span>
          ))}
        </div>
      )}

      <form
        className="aev-min"
        onSubmit={(e) => {
          e.preventDefault();
          void act('min', () => extensionReleaseAPI.saveMinVersion(minDraft.trim()),
            (r) => (r.minVersion
              ? `Minimum set to ${r.minVersion}. Older extensions stop auto-filling and ask the user to update.`
              : 'Minimum version removed. Old versions keep working.'));
        }}
      >
        <label htmlFor="aev-min-input">Minimum required version</label>
        <input
          id="aev-min-input"
          value={minDraft}
          onChange={(e) => setMinDraft(e.target.value)}
          placeholder="none (any version works)"
          pattern="[0-9][0-9.]*"
          title="A version number like 0.1.93"
        />
        <button type="submit" className="aev-btn" disabled={busy === 'min'}>{busy === 'min' ? 'Saving…' : 'Save'}</button>
        {data?.minVersion && (
          <button type="button" className="aev-btn aev-btn--quiet" disabled={busy === 'min'}
            onClick={() => { setMinDraft(''); void act('min', () => extensionReleaseAPI.saveMinVersion(''), 'Minimum version removed. Old versions keep working.'); }}>
            Remove
          </button>
        )}
        <small>Below it, auto-fill and tool launches are paused until the user updates (usage tracking keeps working).</small>
      </form>

      <div className="aev-toolbar">
        <label>
          <input type="checkbox" checked={onlyOutdated} onChange={(e) => setOnlyOutdated(e.target.checked)} />
          Only show who needs an update
        </label>
        <div className="aev-toolbar-actions">
          <button
            type="button"
            className="aev-btn aev-btn--primary"
            disabled={!summary?.outdated || busy === 'all'}
            onClick={() => void act('all', () => extensionReleaseAPI.forceUpdateAllOutdated(),
              (r) => `Update to ${r.targetVersion} requested on ${r.requested} browser${r.requested === 1 ? '' : 's'}.`)}
          >
            {busy === 'all' ? 'Requesting…' : `Force update all outdated${summary?.outdated ? ` (${summary.outdated})` : ''}`}
          </button>
          <button type="button" className="aev-btn" onClick={() => void load()} disabled={loading}>
            {loading ? 'Loading…' : 'Refresh'}
          </button>
        </div>
      </div>

      {!loading && !rows.length ? (
        <p className="aev-empty">
          {data?.installs?.length ? 'No installs match.' : 'No extension has reported yet. Installs appear here once a user with the updater build signs in.'}
        </p>
      ) : (
        <div className="aev-table-wrap">
          <table className="aev-table">
            <thead>
              <tr><th>User</th><th>Version</th><th>Status</th><th>Browser</th><th>Last seen</th><th><span className="aev-sr">Actions</span></th></tr>
            </thead>
            <tbody>
              {rows.map((row) => {
                const status = STATUS[row.status] || STATUS.stale;
                // A finished force update only means something while the browser
                // still runs that version - an old "Updated" next to "Needs update"
                // reads as if the current update had worked.
                const force = row.forceUpdate?.state === 'done' && row.forceUpdate.targetVersion !== row.version
                  ? null : row.forceUpdate;
                const forceInfo = force ? FORCE_STATE[force.state] : null;
                const needsUpdate = ['outdated', 'below_minimum'].includes(row.status);
                const forceOpen = force && ['requested', 'scheduled', 'installing', 'waiting_user', 'failed'].includes(force.state);
                const quiet = Date.now() - Date.parse(row.lastSeenAt || '') > QUIET_AFTER_MS;
                return (
                  <tr key={row.installId}>
                    <td>
                      <strong>{row.userName || 'Unknown user'}</strong>
                      <small>{row.userEmail || ''}</small>
                    </td>
                    <td>
                      <code>v{row.version}</code>
                      {row.previousVersion && <small title="Previous version">from v{row.previousVersion}</small>}
                    </td>
                    <td>
                      <span className={`aev-badge ${status.cls}`}>{status.label}</span>
                      {forceInfo && (
                        <span className={`aev-badge aev-badge--sub ${forceInfo.cls}`} title={force.message || forceInfo.hint}>
                          {forceInfo.label}{force.state !== 'done' ? ` → v${force.targetVersion}` : ''}
                        </span>
                      )}
                      {forceInfo && force.state === 'failed' && force.message && <small className="aev-err">{force.message}</small>}
                      {forceOpen && force.state !== 'failed' && quiet && (
                        <small className="aev-quiet">
                          Hasn&apos;t checked in since {formatDateTimeIndia(row.lastSeenAt)} — the extension is off, Chrome is
                          closed or they&apos;re signed out. It updates when it next comes online.
                        </small>
                      )}
                    </td>
                    <td>
                      {row.browser || '—'}
                      {row.platform && <small>{row.platform}</small>}
                    </td>
                    <td>{formatDateTimeIndia(row.lastSeenAt)}</td>
                    <td className="aev-actions">
                      {needsUpdate && !forceOpen && (
                        <button type="button" className="aev-btn" disabled={busy === row.installId}
                          onClick={() => void act(row.installId, () => extensionReleaseAPI.forceUpdate(row.installId),
                            quiet
                              ? `Update requested for ${row.userName || 'this browser'} — but it hasn't checked in since ${formatDateTimeIndia(row.lastSeenAt)}, so it starts when that browser is back online.`
                              : `Update requested for ${row.userName || 'this browser'} — it starts within a minute or two while they are signed in.`)}>
                          {busy === row.installId ? '…' : 'Force update'}
                        </button>
                      )}
                      {forceOpen && (
                        <button type="button" className="aev-btn aev-btn--quiet" disabled={busy === row.installId}
                          onClick={() => void act(row.installId, () => extensionReleaseAPI.cancelForceUpdate(row.installId), 'Forced update cancelled.')}>
                          {force.state === 'failed' ? 'Dismiss' : 'Cancel'}
                        </button>
                      )}
                      {force?.state === 'failed' && needsUpdate && (
                        <button type="button" className="aev-btn" disabled={busy === row.installId}
                          onClick={() => void act(row.installId, () => extensionReleaseAPI.forceUpdate(row.installId), 'Update requested again.')}>
                          Retry
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
};

export default AdminExtensionVersionsTab;
