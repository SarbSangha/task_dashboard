import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { aiLibraryAPI } from '../../services/aiLibrary';
import { apiErrorText } from './aiLibraryDownload';

/*
 * Share ONE file, or ONE folder, with chosen people.
 *   target = { type: 'file', id, name }
 *          | { type: 'folder', path, name }   (path = full folder path, "AI Library / 2026-10-23 / chahal")
 * A file: they see just that file under "Shared with me".
 * A folder: they see everything in it and below it, including files added
 * later. Only people with AI Library access are listed. Untick to stop
 * sharing. Every change is recorded for admins.
 */
export default function AiLibraryShareDialog({ target, onClose, onSaved }) {
  const isFolder = target.type === 'folder';
  const [targets, setTargets] = useState([]);
  const [selected, setSelected] = useState(() => new Set());
  const [initial, setInitial] = useState(() => new Set());
  const [folderInfo, setFolderInfo] = useState(null);   // { fileCount, everyonesFiles }
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const searchRef = useRef(null);

  useEffect(() => {
    let cancelled = false;
    const current = isFolder ? aiLibraryAPI.getFolderShares(target.path) : aiLibraryAPI.getShares(target.id);
    Promise.all([aiLibraryAPI.shareTargets(), current])
      .then(([t, s]) => {
        if (cancelled) return;
        const ids = new Set((s.shares || []).map((x) => x.userId));
        // Someone already shared with who has since lost AI Library access is
        // not in the target list - show them anyway, so they can be removed.
        const known = new Set((t.users || []).map((u) => u.id));
        const lostAccess = (s.shares || [])
          .filter((x) => !known.has(x.userId))
          .map((x) => ({ id: x.userId, name: x.name, email: x.email, department: null, noAccess: true }));
        setTargets([...(t.users || []), ...lostAccess]);
        setSelected(new Set(ids));
        setInitial(ids);
        if (isFolder) setFolderInfo({ fileCount: s.fileCount, everyonesFiles: s.everyonesFiles });
        setError('');
      })
      .catch((err) => { if (!cancelled) setError(apiErrorText(err, 'Could not load sharing. Try again in a moment.')); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [isFolder, target.id, target.path]);

  useEffect(() => { searchRef.current?.focus(); }, []);
  useEffect(() => {
    const onKey = (event) => { if (event.key === 'Escape' && !saving) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, saving]);

  const q = search.trim().toLowerCase();
  const shown = useMemo(() => {
    const list = q
      ? targets.filter((u) => `${u.name} ${u.email} ${u.department || ''}`.toLowerCase().includes(q))
      : targets;
    // People who already have access first, then A-Z.
    return [...list].sort((a, b) => Number(initial.has(b.id)) - Number(initial.has(a.id))
      || (a.name || '').localeCompare(b.name || ''));
  }, [targets, q, initial]);

  const added = [...selected].filter((id) => !initial.has(id)).length;
  const removed = [...initial].filter((id) => !selected.has(id)).length;
  const changed = added > 0 || removed > 0;
  const toggle = (id) => setSelected((prev) => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });

  const save = async () => {
    setSaving(true);
    setError('');
    try {
      const res = isFolder
        ? await aiLibraryAPI.setFolderShares(target.path, [...selected])
        : await aiLibraryAPI.setShares(target.id, [...selected]);
      onSaved?.(res.shares || []);
      onClose();
    } catch (err) {
      setError(apiErrorText(err, 'Could not save sharing. Try again in a moment.'));
    } finally {
      setSaving(false);
    }
  };

  const changeText = [added && `${added} to add`, removed && `${removed} to remove`].filter(Boolean).join(' · ');

  return createPortal(
    <div className="ailp-overlay" role="dialog" aria-modal="true" aria-label={`Share ${target.name}`}
      onMouseDown={(event) => { if (event.target === event.currentTarget && !saving) onClose(); }}>
      <div className="ails-modal">
        <header className="ails-head">
          <span className={`ails-head-icon${isFolder ? ' is-folder' : ''}`} aria-hidden="true">{isFolder ? '📁' : '📄'}</span>
          <div className="ails-head-text">
            <h3>{isFolder ? 'Share folder' : 'Share file'}</h3>
            <p title={isFolder ? target.path : target.name}>{isFolder ? target.path : target.name}</p>
          </div>
          <button type="button" className="ailp-btn" onClick={onClose} disabled={saving} aria-label="Close">✕</button>
        </header>
        <div className="ails-body">
          <div className="ails-hint">
            {isFolder ? (
              <>
                People you tick see <strong>everything in this folder</strong>
                {folderInfo ? ` (${folderInfo.fileCount} file${folderInfo.fileCount === 1 ? '' : 's'} now)` : ''}, including files
                added to it later, under <em>Shared with me</em>.
                {folderInfo && !folderInfo.everyonesFiles && <> Only <strong>your own</strong> files in it are shared.</>}
              </>
            ) : (
              <>People you tick see <strong>only this file</strong> under <em>Shared with me</em>, and can preview and download it.</>
            )}
            {' '}They never see your other uploads. Untick someone to stop sharing.
          </div>
          <input ref={searchRef} type="search" className="ails-search" placeholder="Search people by name, email or team…"
            value={search} onChange={(e) => setSearch(e.target.value)} aria-label="Search people" />
          {error && <div className="ails-error" role="alert">{error}</div>}
          {loading ? (
            <div className="ails-empty">Loading people…</div>
          ) : !targets.length ? (
            <div className="ails-empty">Nobody else has AI Library access yet. An admin can grant it in Admin Queue → Section Access.</div>
          ) : (
            <ul className="ails-list">
              {shown.map((user) => (
                <li key={user.id}>
                  <label className={`ails-person${selected.has(user.id) ? ' is-on' : ''}`}>
                    <input type="checkbox" checked={selected.has(user.id)} onChange={() => toggle(user.id)} />
                    <span className="ails-avatar" aria-hidden="true">{(user.name || '?').trim().slice(0, 1).toUpperCase()}</span>
                    <span className="ails-person-text">
                      <strong>{user.name}</strong>
                      <small>{[user.email, user.department].filter(Boolean).join(' · ')}</small>
                    </span>
                    {initial.has(user.id) && !selected.has(user.id) && <span className="ails-tag ails-tag--remove">Will lose access</span>}
                    {initial.has(user.id) && selected.has(user.id) && (user.noAccess
                      ? <span className="ails-tag ails-tag--remove" title="This person can no longer open AI Library - untick to tidy them away">No AI Library access</span>
                      : <span className="ails-tag">Has access</span>)}
                    {!initial.has(user.id) && selected.has(user.id) && <span className="ails-tag ails-tag--add">Will get access</span>}
                  </label>
                </li>
              ))}
              {!shown.length && <li className="ails-empty">No one matches “{search}”.</li>}
            </ul>
          )}
        </div>
        <footer className="ails-foot">
          <span className="ails-count">
            {changed ? changeText
              : selected.size ? `Shared with ${selected.size} ${selected.size === 1 ? 'person' : 'people'}` : 'Not shared yet'}
          </span>
          <div className="ails-foot-actions">
            <button type="button" className="ail-secondary-btn" onClick={onClose} disabled={saving}>Cancel</button>
            <button type="button" className="ails-save" onClick={save} disabled={saving || loading || !changed}>
              {saving ? 'Saving…' : 'Save'}
            </button>
          </div>
        </footer>
      </div>
    </div>,
    document.body,
  );
}
