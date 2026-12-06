import { useCallback, useEffect, useRef, useState } from 'react';
import { aiLibraryAPI } from '../../services/aiLibrary';
import { useDebouncedValue } from '../../hooks/useDebouncedValue';
import { formatDateTimeIndia } from '../../utils/dateTime';
import { formatShortDateTime } from '../../utils/taskPresentation';
import { apiErrorText } from './aiLibraryDownload';

/*
 * Admin-only record of AI Library access: who shared or un-shared which file
 * or folder with whom, and who downloaded or viewed which file. Names are
 * stored as they were at the time. Backend: GET /api/ai-library/activity.
 */

const PAGE_SIZE = 50;
const ACTIONS = [
  { value: 'share_file', label: 'Shared a file', short: 'Shared file', tone: 'share' },
  { value: 'share_folder', label: 'Shared a folder', short: 'Shared folder', tone: 'share' },
  { value: 'unshare_file', label: 'Stopped sharing a file', short: 'Un-shared file', tone: 'unshare' },
  { value: 'unshare_folder', label: 'Stopped sharing a folder', short: 'Un-shared folder', tone: 'unshare' },
  { value: 'download', label: 'Downloaded', short: 'Downloaded', tone: 'download' },
  { value: 'preview', label: 'Viewed', short: 'Viewed', tone: 'view' },
];
const ACTION_BY_VALUE = Object.fromEntries(ACTIONS.map((a) => [a.value, a]));

export default function AiLibraryActivity({ isOpen, refreshKey }) {
  const [action, setAction] = useState('');
  const [userId, setUserId] = useState('');
  const [search, setSearch] = useState('');
  const q = useDebouncedValue(search, 350);
  const [page, setPage] = useState(1);
  const [data, setData] = useState({ items: [], total: 0, counts: {}, people: [] });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const requestRef = useRef(0);

  const load = useCallback(async () => {
    const id = ++requestRef.current;
    setLoading(true);
    try {
      const res = await aiLibraryAPI.activity({ action, userId, q, page, pageSize: PAGE_SIZE });
      if (requestRef.current !== id) return;
      setData({ items: res.items || [], total: res.total || 0, counts: res.counts || {}, people: res.people || [] });
      setError('');
    } catch (err) {
      if (requestRef.current === id) setError(apiErrorText(err, 'Could not load the activity record.'));
    } finally {
      if (requestRef.current === id) setLoading(false);
    }
  }, [action, userId, q, page]);

  useEffect(() => { if (isOpen) load(); }, [isOpen, load, refreshKey]);
  useEffect(() => { setPage(1); }, [action, userId, q]);

  const totalPages = Math.max(1, Math.ceil(data.total / PAGE_SIZE));
  const totalAll = Object.values(data.counts).reduce((sum, n) => sum + n, 0);

  return (
    <section className="aila">
      <div className="aila-head">
        <div>
          <h3>Activity</h3>
          <p>Who shared what with whom, and who downloaded or viewed which file. Only admins see this.</p>
        </div>
        <button type="button" className="ailfm-refresh" onClick={load} disabled={loading} aria-label="Refresh" title="Refresh">
          <span className={loading ? 'is-spinning' : ''}>↻</span>
        </button>
      </div>

      <div className="aila-chips" role="group" aria-label="Filter by action">
        <button type="button" className={`aila-chip${!action ? ' is-on' : ''}`} onClick={() => setAction('')}>
          All <em>{totalAll.toLocaleString()}</em>
        </button>
        {ACTIONS.map((a) => (
          <button key={a.value} type="button" className={`aila-chip aila-chip--${a.tone}${action === a.value ? ' is-on' : ''}`}
            onClick={() => setAction(action === a.value ? '' : a.value)}>
            {a.short} <em>{(data.counts[a.value] || 0).toLocaleString()}</em>
          </button>
        ))}
      </div>

      <div className="aila-filters">
        <select className="aila-select" value={userId} onChange={(e) => setUserId(e.target.value)} aria-label="Person">
          <option value="">Everyone</option>
          {data.people.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <input type="search" className="ailfm-search aila-search" placeholder="Search file, folder or person…"
          value={search} onChange={(e) => setSearch(e.target.value)} aria-label="Search activity" />
      </div>

      {error && <div className="ail-alert" role="alert">{error}</div>}

      {!data.items.length ? (
        <div className="ailfm-empty">
          <strong>{loading ? 'Loading…' : action || userId || q ? 'Nothing matches these filters' : 'No activity yet'}</strong>
          {!loading && !action && !userId && !q && <span>Shares, downloads and previews will be listed here as they happen.</span>}
        </div>
      ) : (
        <div className="ail-table-wrap">
          <table className="ail-table aila-table">
            <thead>
              <tr><th>When</th><th>Who</th><th>Action</th><th>File or folder</th><th>With</th></tr>
            </thead>
            <tbody>
              {data.items.map((row) => {
                const meta = ACTION_BY_VALUE[row.action] || { label: row.action, tone: 'view' };
                const isFolder = row.action.endsWith('_folder');
                return (
                  <tr key={row.id}>
                    <td title={formatDateTimeIndia(row.at)}>{formatShortDateTime(row.at)}</td>
                    <td><strong>{row.actor?.name || 'Unknown'}</strong></td>
                    <td><span className={`aila-pill aila-pill--${meta.tone}`}>{meta.label}</span></td>
                    <td className="aila-what">
                      {isFolder ? (
                        <><span className="aila-what-name">📁 {(row.folderPath || '').split(' / ').pop()}</span><small>{row.folderPath}</small></>
                      ) : (
                        <>
                          <span className="aila-what-name" title={row.fileName}>{row.fileName || 'Deleted file'}</span>
                          <small>{[row.ownerName && `uploaded by ${row.ownerName}`, row.folderPath].filter(Boolean).join(' · ')}</small>
                        </>
                      )}
                    </td>
                    <td>{row.target?.name || <span className="aila-muted">—</span>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {data.total > PAGE_SIZE && (
        <div className="ail-pager">
          <button type="button" className="ail-secondary-btn" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>Previous</button>
          <span>Page {page} of {totalPages} · {data.total.toLocaleString()} entries</span>
          <button type="button" className="ail-secondary-btn" disabled={page >= totalPages} onClick={() => setPage((p) => p + 1)}>Next</button>
        </div>
      )}
    </section>
  );
}
