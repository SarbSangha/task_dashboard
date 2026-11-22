import { useCallback, useEffect, useMemo, useState } from 'react';
import { directSigninAPI } from '../../../../services/directSigninAPI';
import './DirectSigninPanel.css';

// Admin: Tools -> Direct sign-in.
// Lets specific users sign in to a specific assigned tool WITHOUT launching it
// from the dashboard (typed URL, bookmark, new tab). The extension then fills
// credentials exactly as for a dashboard launch, and usage capture runs as usual.

const EMPTY_FORM = { toolId: '', userId: '', expiresOn: '', note: '' };

function errorMessage(error, fallback) {
  const detail = error?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  return error?.message || fallback;
}

function statusOf(grant) {
  if (!grant.enabled) return { key: 'disabled', label: 'Disabled' };
  if (!grant.active) return { key: 'expired', label: 'Expired' };
  return { key: 'active', label: 'Active' };
}

function formatDate(value) {
  if (!value) return 'Until revoked';
  const [year, month, day] = value.split('-').map(Number);
  return new Date(year, month - 1, day).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
}

export default function DirectSigninPanel() {
  const [tools, setTools] = useState([]);
  const [grants, setGrants] = useState([]);
  const [form, setForm] = useState(EMPTY_FORM);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await directSigninAPI.list();
      setTools(data.tools || []);
      setGrants(data.grants || []);
      setError('');
    } catch (err) {
      setError(errorMessage(err, 'Could not load direct sign-in exceptions.'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const selectedTool = useMemo(
    () => tools.find((tool) => `${tool.id}` === `${form.toolId}`) || null,
    [tools, form.toolId]
  );
  const grantedUserIds = useMemo(
    () => new Set(grants.filter((g) => `${g.toolId}` === `${form.toolId}`).map((g) => `${g.userId}`)),
    [grants, form.toolId]
  );

  const run = async (action, successText) => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await action();
      setNotice(successText);
      await load();
      return true;
    } catch (err) {
      setError(errorMessage(err, 'Something went wrong.'));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const handleGrant = async (event) => {
    event.preventDefault();
    if (!form.toolId || !form.userId) return;
    const user = selectedTool?.assignedUsers.find((u) => `${u.id}` === `${form.userId}`);
    const ok = await run(
      () => directSigninAPI.save({ ...form, enabled: true }),
      `${user?.name || 'User'} can now sign in to ${selectedTool?.name || 'the tool'} directly.`
    );
    if (ok) setForm((prev) => ({ ...EMPTY_FORM, toolId: prev.toolId }));
  };

  const toggleGrant = (grant) => run(
    () => directSigninAPI.save({
      toolId: grant.toolId,
      userId: grant.userId,
      enabled: !grant.enabled,
      expiresOn: grant.expiresOn,
      note: grant.note,
    }),
    grant.enabled ? `Disabled for ${grant.userName}.` : `Re-enabled for ${grant.userName}.`
  );

  const revokeGrant = (grant) => run(
    () => directSigninAPI.revoke(grant.id),
    `Removed ${grant.userName}'s direct sign-in for ${grant.toolName}.`
  );

  const activeCount = grants.filter((g) => g.active).length;

  return (
    <section className="direct-signin">
      {error && <div className="tool-alert error">{error}</div>}
      {notice && <div className="tool-alert success">{notice}</div>}

      <div className="direct-signin-grid">
        <form className="it-admin-card" onSubmit={handleGrant} autoComplete="off">
          <div className="it-admin-card-header">
            <div>
              <h2>Allow direct sign-in</h2>
              <p className="it-card-copy">
                Normally the extension only fills credentials when a tool is launched from the dashboard.
                Pick a user and an assigned tool to let them sign in by opening the tool directly.
              </p>
            </div>
            <span>Exception</span>
          </div>

          <label className="direct-signin-field">
            <span>Tool</span>
            <select
              value={form.toolId}
              onChange={(e) => setForm({ ...EMPTY_FORM, toolId: e.target.value })}
              disabled={busy || loading}
              required
            >
              <option value="">Choose tool</option>
              {tools.map((tool) => (
                <option key={tool.id} value={tool.id}>{tool.name}</option>
              ))}
            </select>
          </label>

          <label className="direct-signin-field">
            <span>User</span>
            <select
              value={form.userId}
              onChange={(e) => setForm({ ...form, userId: e.target.value })}
              disabled={busy || !selectedTool}
              required
            >
              <option value="">
                {!selectedTool
                  ? 'Choose a tool first'
                  : selectedTool.assignedUsers.length ? 'Choose user' : 'No users assigned to this tool'}
              </option>
              {(selectedTool?.assignedUsers || []).map((user) => (
                <option key={user.id} value={user.id} disabled={grantedUserIds.has(`${user.id}`)}>
                  {user.name}{user.email ? ` (${user.email})` : ''}
                  {grantedUserIds.has(`${user.id}`) ? ' - already has an exception' : ''}
                  {!user.isActive ? ' - disabled account' : ''}
                </option>
              ))}
            </select>
          </label>

          <div className="direct-signin-row">
            <label className="direct-signin-field">
              <span>Valid until <small>(optional)</small></span>
              <input
                type="date"
                value={form.expiresOn}
                onChange={(e) => setForm({ ...form, expiresOn: e.target.value })}
                disabled={busy}
              />
            </label>
            <label className="direct-signin-field">
              <span>Reason <small>(optional)</small></span>
              <input
                type="text"
                maxLength={500}
                placeholder="e.g. working from home this week"
                value={form.note}
                onChange={(e) => setForm({ ...form, note: e.target.value })}
                disabled={busy}
              />
            </label>
          </div>

          <p className="direct-signin-hint">
            Only users already assigned to the tool can be given an exception. Leave “Valid until” empty to keep it until you remove it.
          </p>

          <div className="it-admin-actions">
            <button className="it-primary-btn" type="submit" disabled={busy || !form.toolId || !form.userId}>
              {busy ? 'Working...' : 'Allow direct sign-in'}
            </button>
          </div>
        </form>

        <div className="it-admin-card direct-signin-list">
          <div className="it-admin-card-header">
            <div>
              <h2>Exceptions</h2>
              <p className="it-card-copy">Every direct sign-in is recorded in launch history as a normal launch.</p>
            </div>
            <span>{activeCount} active</span>
          </div>

          {loading ? (
            <p className="direct-signin-empty">Loading...</p>
          ) : !grants.length ? (
            <p className="direct-signin-empty">No exceptions yet. Everyone must launch tools from the dashboard.</p>
          ) : (
            <div className="direct-signin-table-wrap">
              <table className="direct-signin-table">
                <thead>
                  <tr>
                    <th scope="col">User</th>
                    <th scope="col">Tool</th>
                    <th scope="col">Valid until</th>
                    <th scope="col">Status</th>
                    <th scope="col"><span className="direct-signin-sr">Actions</span></th>
                  </tr>
                </thead>
                <tbody>
                  {grants.map((grant) => {
                    const status = statusOf(grant);
                    return (
                      <tr key={grant.id}>
                        <td>
                          <strong>{grant.userName || `User #${grant.userId}`}</strong>
                          {grant.note && <small>{grant.note}</small>}
                        </td>
                        <td>{grant.toolName || `Tool #${grant.toolId}`}</td>
                        <td>{formatDate(grant.expiresOn)}</td>
                        <td><span className={`direct-signin-status is-${status.key}`}>{status.label}</span></td>
                        <td className="direct-signin-actions">
                          <button type="button" className="it-secondary-btn" onClick={() => toggleGrant(grant)} disabled={busy}>
                            {grant.enabled ? 'Disable' : 'Enable'}
                          </button>
                          <button type="button" className="it-danger-btn" onClick={() => revokeGrant(grant)} disabled={busy}>
                            Remove
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
