import { useCallback, useEffect, useMemo, useState } from 'react';
import { aiLibraryAPI } from '../../services/aiLibrary';
import { formatDateTimeIndia } from '../../utils/dateTime';
import { formatShortDateTime } from '../../utils/taskPresentation';
import Menu from '../ui/Menu';
import { formatBytes } from './aiLibraryFormat';
import { apiErrorText, downloadUpload } from './aiLibraryDownload';
import AiLibraryPreview from './AiLibraryPreview';
import AiLibraryShareDialog from './AiLibraryShareDialog';
import { safeHref } from '../../utils/safeUrl';

/*
 * AI Library file manager: uploaded files as folders, like on a PC - the same
 * folders they sit in on Drive (AI Library / date / person / client / type).
 * scope="mine": your uploads (everyone's for an admin) - share files or whole
 *   folders, download, preview.
 * scope="shared": just what other people shared with you (files, and files
 *   inside folders they shared), grouped by who shared it.
 * Backend: GET /api/ai-library/files.
 */

const VIEW_KEY = 'rmw_ai_library_fm_view';
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const PATH_SEP = ' / ';

const KIND_ICONS = {
  video: <><rect x="3" y="5" width="14" height="14" rx="2" /><path d="m17 10 4-2v8l-4-2" /></>,
  image: <><rect x="3" y="4" width="18" height="16" rx="2" /><circle cx="9" cy="10" r="2" /><path d="m21 16-5-5L5 20" /></>,
  audio: <><path d="M9 18V5l12-2v13" /><circle cx="6" cy="18" r="3" /><circle cx="18" cy="16" r="3" /></>,
  document: <><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z" /><path d="M14 3v5h5M9 13h6M9 17h6" /></>,
  archive: <><rect x="3" y="4" width="18" height="5" rx="1" /><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4" /></>,
  other: <><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z" /><path d="M14 3v5h5" /></>,
};
const KIND_LABELS = { video: 'Video', image: 'Image', audio: 'Audio', document: 'Document', archive: 'Archive', other: 'File' };

function Icon({ kind, size = 18 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {KIND_ICONS[kind] || KIND_ICONS.other}
    </svg>
  );
}

function FolderIcon({ open = false, shared = false, size = 18 }) {
  return (
    <span className="ailfm-folder-icon" style={{ width: size, height: size }} aria-hidden="true">
      <svg width={size} height={size} viewBox="0 0 24 24">
        <path d="M3 6.5A1.5 1.5 0 0 1 4.5 5h4.6l2 2h8.4A1.5 1.5 0 0 1 21 8.5V18a1.5 1.5 0 0 1-1.5 1.5h-15A1.5 1.5 0 0 1 3 18Z"
          fill={open ? 'var(--ailfm-folder-open)' : 'var(--ailfm-folder)'} />
      </svg>
      {shared && <span className="ailfm-folder-shared">👥</span>}
    </span>
  );
}

// Folder segments for a file. The Drive root ("AI Library") is the tree's
// root; shared files are grouped under who shared them.
function segmentsFor(file, scope) {
  const parts = `${file.folderPath || ''}`.split(PATH_SEP).map((s) => s.trim()).filter(Boolean);
  const rest = parts.slice(1);
  return scope === 'shared' ? [`From ${file.sharedBy?.name || 'someone'}`, ...rest] : rest;
}

function makeNode(name, path) {
  return { name, path, children: new Map(), files: [], count: 0, size: 0, latest: '' };
}

function buildTree(files, scope) {
  // The real root name comes from the files (the Drive root can be renamed).
  const rootName = scope === 'shared'
    ? 'Shared with me'
    : (`${files[0]?.folderPath || ''}`.split(PATH_SEP)[0] || '').trim() || 'AI Library';
  const root = makeNode(rootName, '');
  for (const file of files) {
    const when = file.sharedAt || file.completedAt || file.createdAt || '';
    let node = root;
    const bump = (n) => { n.count += 1; n.size += Number(file.sizeBytes || 0); if (when > n.latest) n.latest = when; };
    bump(node);
    for (const seg of segmentsFor(file, scope)) {
      const path = node.path ? `${node.path}/${seg}` : seg;
      if (!node.children.has(seg)) node.children.set(seg, makeNode(seg, path));
      node = node.children.get(seg);
      bump(node);
    }
    node.files.push(file);
  }
  return root;
}

function sortedChildren(node) {
  const list = [...node.children.values()];
  const allDates = list.length && list.every((c) => DATE_RE.test(c.name));
  return list.sort((a, b) => (allDates ? b.name.localeCompare(a.name) : a.name.localeCompare(b.name)));
}

function findNode(root, path) {
  if (!path) return root;
  let node = root;
  for (const seg of path.split('/')) {
    node = node.children.get(seg);
    if (!node) return root;
  }
  return node;
}

function allFilesUnder(node) {
  const out = [...node.files];
  node.children.forEach((child) => out.push(...allFilesUnder(child)));
  return out;
}

// The menu opens in a portal, but React still bubbles its clicks and keys up
// the component tree - keep them from also opening the tile/row underneath.
const stop = (event) => event.stopPropagation();
const menuSlot = (menu) => <span className="ailfm-menu-slot" onClick={stop} onKeyDown={stop}>{menu}</span>;

function TreeItem({ node, depth, current, expanded, onToggle, onOpen, sharedCount }) {
  const children = sortedChildren(node);
  const isOpen = expanded.has(node.path) || node.path === '';
  const isCurrent = current === node.path;
  const shared = sharedCount(node.path);
  return (
    <li>
      <div className={`ailfm-tree-row${isCurrent ? ' is-current' : ''}`} style={{ paddingLeft: 4 + depth * 14 }}>
        {children.length ? (
          <button type="button" className="ailfm-caret" aria-label={isOpen ? `Collapse ${node.name}` : `Expand ${node.name}`}
            aria-expanded={isOpen} onClick={() => onToggle(node.path)}>
            <span className={isOpen ? 'is-open' : ''}>▸</span>
          </button>
        ) : <span className="ailfm-caret ailfm-caret--empty" />}
        <button type="button" className="ailfm-tree-label" onClick={() => onOpen(node.path)} title={node.name}
          aria-current={isCurrent ? 'true' : undefined}>
          <FolderIcon open={isCurrent} shared={shared > 0} size={16} />
          <span>{node.name}</span>
          <em>{node.count}</em>
        </button>
      </div>
      {isOpen && children.length > 0 && (
        <ul>
          {children.map((child) => (
            <TreeItem key={child.path} node={child} depth={depth + 1} current={current}
              expanded={expanded} onToggle={onToggle} onOpen={onOpen} sharedCount={sharedCount} />
          ))}
        </ul>
      )}
    </li>
  );
}

export default function AiLibraryFileManager({ isOpen, refreshKey, canManage, scope = 'mine', onSharedSeen }) {
  const [files, setFiles] = useState([]);
  const [folderShares, setFolderShares] = useState({});   // full folder path -> people count
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState('');
  const [toast, setToast] = useState(null);                 // { tone, text }
  const [current, setCurrent] = useState('');
  const [expanded, setExpanded] = useState(() => new Set());
  const [search, setSearch] = useState('');
  const [view, setView] = useState(() => { try { return window.localStorage.getItem(VIEW_KEY) || 'grid'; } catch { return 'grid'; } });
  const [previewId, setPreviewId] = useState(null);
  const [shareTarget, setShareTarget] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await aiLibraryAPI.files(scope);
      setFiles(res.items || []);
      setFolderShares(Object.fromEntries((res.folderShares || []).map((f) => [f.path, f.count])));
      setTruncated(Boolean(res.truncated));
      setError('');
      if (scope === 'shared') onSharedSeen?.(res.items || []);
    } catch (err) {
      setError(apiErrorText(err, 'Could not load files. Try Refresh in a moment; if it keeps happening, tell an admin.'));
    } finally {
      setLoading(false);
      setLoaded(true);
    }
  }, [scope]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => { if (isOpen) load(); }, [isOpen, load, refreshKey]);
  useEffect(() => { try { window.localStorage.setItem(VIEW_KEY, view); } catch { /* ignore */ } }, [view]);
  useEffect(() => {
    if (!toast) return undefined;
    const timer = window.setTimeout(() => setToast(null), 4000);
    return () => window.clearTimeout(timer);
  }, [toast]);

  const tree = useMemo(() => buildTree(files, scope), [files, scope]);
  const node = findNode(tree, current);
  const fullPath = (path) => (path ? [tree.name, ...path.split('/')].join(PATH_SEP) : tree.name);
  const sharedCount = (path) => (scope === 'mine' && path ? folderShares[fullPath(path)] || 0 : 0);

  const openFolder = (path) => {
    setCurrent(path);
    setSearch('');
    if (!path) return;
    setExpanded((prev) => {
      const next = new Set(prev);
      const parts = path.split('/');
      parts.forEach((_, i) => next.add(parts.slice(0, i + 1).join('/')));
      return next;
    });
  };
  const toggle = (path) => setExpanded((prev) => {
    const next = new Set(prev);
    if (next.has(path)) next.delete(path); else next.add(path);
    return next;
  });

  const q = search.trim().toLowerCase();
  const folders = q ? [] : sortedChildren(node);
  const listedFiles = useMemo(() => {
    const list = q ? allFilesUnder(node).filter((f) => f.fileName.toLowerCase().includes(q)) : node.files;
    return [...list].sort((a, b) => (b.sharedAt || b.completedAt || b.createdAt || '').localeCompare(a.sharedAt || a.completedAt || a.createdAt || ''));
  }, [node, q]);

  const crumbs = [{ name: tree.name, path: '' }];
  if (current) {
    const parts = current.split('/');
    parts.forEach((part, i) => crumbs.push({ name: part, path: parts.slice(0, i + 1).join('/') }));
  }

  const download = async (file) => {
    try {
      await downloadUpload(file.id);
      setToast({ tone: 'ok', text: `Downloading ${file.fileName}…` });
    } catch (err) {
      setToast({ tone: 'error', text: apiErrorText(err, 'Could not start the download. Try again in a moment.') });
    }
  };

  const shareFolder = (path) => setShareTarget({ type: 'folder', path: fullPath(path), name: path.split('/').pop(), treePath: path });
  const onShareSaved = (target, shares) => {
    if (target.type === 'folder') {
      setFolderShares((prev) => {
        const next = { ...prev };
        if (shares.length) next[target.path] = shares.length; else delete next[target.path];
        return next;
      });
    } else {
      setFiles((prev) => prev.map((f) => (f.id === target.id ? { ...f, shareCount: shares.length } : f)));
    }
    setToast({
      tone: 'ok',
      text: shares.length
        ? `${target.name} is shared with ${shares.length} ${shares.length === 1 ? 'person' : 'people'}.`
        : `${target.name} is no longer shared.`,
    });
  };

  const fileWhen = (f) => f.sharedAt || f.completedAt || f.createdAt;
  const whoText = (f) => (scope === 'shared'
    ? `from ${f.sharedBy?.name || 'someone'}${f.sharedVia?.type === 'folder' ? ` · in “${f.sharedVia.folder}”` : ''}`
    : canManage ? f.userName : f.clientName);

  const fileMenu = (f) => menuSlot((
    <Menu
      align="end"
      menuLabel={`Actions for ${f.fileName}`}
      items={[
        ...(f.previewKind ? [{ key: 'preview', label: 'Preview', icon: '👁', onSelect: () => setPreviewId(f.id) }] : []),
        { key: 'download', label: 'Download', icon: '⬇', onSelect: () => download(f) },
        ...(f.canShare ? [{ key: 'share', label: f.shareCount ? `Sharing (${f.shareCount})…` : 'Share…', icon: '👥', onSelect: () => setShareTarget({ type: 'file', id: f.id, name: f.fileName }) }] : []),
        ...(f.driveLink ? [{ type: 'separator' }, { key: 'drive', label: 'Open in Drive', icon: '↗', onSelect: () => { const target = safeHref(f.driveLink); if (target) window.open(target, '_blank', 'noopener'); } }] : []),
      ]}
      renderTrigger={(props) => (
        <button {...props} type="button" className="ailfm-more" aria-label={`Actions for ${f.fileName}`}>⋮</button>
      )}
    />
  ));

  const folderMenu = (f) => menuSlot((
    <Menu
      align="end"
      menuLabel={`Actions for folder ${f.name}`}
      items={[
        { key: 'open', label: 'Open', icon: '📂', onSelect: () => openFolder(f.path) },
        ...(scope === 'mine' ? [{ key: 'share', label: sharedCount(f.path) ? `Sharing (${sharedCount(f.path)})…` : 'Share folder…', icon: '👥', onSelect: () => shareFolder(f.path) }] : []),
      ]}
      renderTrigger={(props) => (
        <button {...props} type="button" className="ailfm-more" aria-label={`Actions for folder ${f.name}`}>⋮</button>
      )}
    />
  ));

  const empty = scope === 'shared'
    ? { title: 'Nothing shared with you yet', text: 'When someone shares a file or a folder with you, it shows up here.' }
    : { title: 'No files yet', text: 'Upload files above and they appear here, sorted into folders by date, person, client and type.' };

  const currentShared = sharedCount(current);

  return (
    <section className="ailfm">
      <div className="ailfm-toolbar">
        <nav className="ailfm-crumbs" aria-label="Folder path">
          {crumbs.map((c, i) => (
            <span key={c.path || 'root'} className="ailfm-crumb">
              {i > 0 && <span className="ailfm-crumb-sep" aria-hidden="true">›</span>}
              <button type="button" onClick={() => openFolder(c.path)} disabled={c.path === current}
                aria-current={c.path === current ? 'page' : undefined}>{c.name}</button>
            </span>
          ))}
        </nav>
        {scope === 'mine' && current && (
          <button type="button" className={`ailfm-share-folder${currentShared ? ' is-shared' : ''}`} onClick={() => shareFolder(current)}
            title="Share everything in this folder, including files added later">
            👥 {currentShared ? `Shared · ${currentShared}` : 'Share folder'}
          </button>
        )}
        <input type="search" className="ailfm-search" placeholder={`Search in ${node.name}…`} value={search}
          onChange={(e) => setSearch(e.target.value)} aria-label="Search files in this folder" />
        <div className="ailfm-view" role="group" aria-label="View">
          <button type="button" className={view === 'grid' ? 'is-on' : ''} aria-pressed={view === 'grid'} onClick={() => setView('grid')} title="Large icons">▦</button>
          <button type="button" className={view === 'list' ? 'is-on' : ''} aria-pressed={view === 'list'} onClick={() => setView('list')} title="Details">☰</button>
        </div>
        <button type="button" className="ailfm-refresh" onClick={load} disabled={loading} aria-label="Refresh" title="Refresh">
          <span className={loading ? 'is-spinning' : ''}>↻</span>
        </button>
      </div>

      {error && <div className="ail-alert" role="alert">{error}</div>}
      {toast && <div className={`ailfm-toast ailfm-toast--${toast.tone}`} role="status">{toast.text}</div>}
      {truncated && <div className="ailfm-note">Showing the newest 5,000 files. Use Upload history to search older ones.</div>}

      <div className="ailfm-body">
        <aside className="ailfm-tree" aria-label="Folders">
          <ul>
            <TreeItem node={tree} depth={0} current={current} expanded={expanded} onToggle={toggle}
              onOpen={openFolder} sharedCount={sharedCount} />
          </ul>
        </aside>

        <div className="ailfm-main">
          <div className="ailfm-summary">
            <span>
              {q ? `${listedFiles.length} result${listedFiles.length === 1 ? '' : 's'} for “${search.trim()}” in ${node.name}`
                : `${folders.length ? `${folders.length} folder${folders.length === 1 ? '' : 's'} · ` : ''}${node.count} file${node.count === 1 ? '' : 's'} · ${formatBytes(node.size)}`}
            </span>
            {currentShared > 0 && <span className="ailfm-chip">👥 This folder is shared with {currentShared} {currentShared === 1 ? 'person' : 'people'}</span>}
          </div>

          {!loaded && loading ? (
            <div className="ailfm-skeleton" aria-label="Loading">{Array.from({ length: 8 }, (_, i) => <span key={i} />)}</div>
          ) : !files.length ? (
            <div className="ailfm-empty">
              <FolderIcon size={44} />
              <strong>{empty.title}</strong>
              <span>{empty.text}</span>
            </div>
          ) : !folders.length && !listedFiles.length ? (
            <div className="ailfm-empty">
              <strong>{q ? 'No files match' : 'This folder is empty'}</strong>
              {q && <button type="button" className="ail-secondary-btn" onClick={() => setSearch('')}>Clear search</button>}
            </div>
          ) : view === 'grid' ? (
            <div className="ailfm-grid">
              {folders.map((f) => (
                <div key={f.path} className="ailfm-tile ailfm-tile--folder" role="button" tabIndex={0}
                  onClick={() => openFolder(f.path)} onKeyDown={(e) => { if (e.key === 'Enter') openFolder(f.path); }}
                  title={`${f.name} — ${f.count} files`}>
                  <div className="ailfm-tile-menu">{folderMenu(f)}</div>
                  <FolderIcon size={46} shared={sharedCount(f.path) > 0} />
                  <span className="ailfm-tile-name">{f.name}</span>
                  <span className="ailfm-tile-meta">{f.count} file{f.count === 1 ? '' : 's'} · {formatBytes(f.size)}</span>
                </div>
              ))}
              {listedFiles.map((f) => (
                <div key={f.id} className={`ailfm-tile ailfm-tile--file${f.previewKind ? ' is-previewable' : ''}`}
                  role="button" tabIndex={0}
                  onClick={() => (f.previewKind ? setPreviewId(f.id) : download(f))}
                  onKeyDown={(e) => { if (e.key === 'Enter') (f.previewKind ? setPreviewId(f.id) : download(f)); }}
                  title={`${f.fileName}\n${formatDateTimeIndia(fileWhen(f))}\n${f.previewKind ? 'Click to preview' : 'Click to download'}`}>
                  <div className="ailfm-tile-menu">{fileMenu(f)}</div>
                  <span className={`ailfm-file-icon ail-file-icon--${f.fileKind || 'other'}`}>
                    <Icon kind={f.fileKind} size={24} />
                    <em>{KIND_LABELS[f.fileKind] || 'File'}</em>
                  </span>
                  <span className="ailfm-tile-name">{f.fileName}</span>
                  <span className="ailfm-tile-meta">{formatBytes(f.sizeBytes)} · {formatShortDateTime(fileWhen(f))}</span>
                  {whoText(f) && <span className="ailfm-tile-meta">{whoText(f)}</span>}
                  {f.shareCount > 0 && <span className="ailfm-badge">👥 {f.shareCount}</span>}
                  {q && <span className="ailfm-tile-path">{segmentsFor(f, scope).join(' › ')}</span>}
                </div>
              ))}
            </div>
          ) : (
            <div className="ailfm-list" role="table" aria-label="Files">
              <div className="ailfm-row ailfm-row--head" role="row">
                <span role="columnheader">Name</span>
                <span role="columnheader">{scope === 'shared' ? 'Shared by' : canManage ? 'Uploaded by' : 'Client'}</span>
                <span role="columnheader" className="ailfm-row-size">Size</span>
                <span role="columnheader">{scope === 'shared' ? 'Shared' : 'Uploaded'}</span>
                <span role="columnheader" aria-label="Actions" />
              </div>
              {folders.map((f) => (
                <div key={f.path} className="ailfm-row ailfm-row--folder" role="row" tabIndex={0}
                  onClick={() => openFolder(f.path)} onKeyDown={(e) => { if (e.key === 'Enter') openFolder(f.path); }}>
                  <span className="ailfm-row-name"><FolderIcon size={20} shared={sharedCount(f.path) > 0} /><span>{f.name}</span></span>
                  <span className="ailfm-row-meta">{f.count} file{f.count === 1 ? '' : 's'}</span>
                  <span className="ailfm-row-size">{formatBytes(f.size)}</span>
                  <span className="ailfm-row-date">{formatShortDateTime(f.latest)}</span>
                  <span className="ailfm-row-actions">{folderMenu(f)}</span>
                </div>
              ))}
              {listedFiles.map((f) => (
                <div key={f.id} className="ailfm-row is-file" role="row" tabIndex={0}
                  onClick={() => (f.previewKind ? setPreviewId(f.id) : download(f))}
                  onKeyDown={(e) => { if (e.key === 'Enter') (f.previewKind ? setPreviewId(f.id) : download(f)); }}>
                  <span className="ailfm-row-name">
                    <span className={`ailfm-file-icon ailfm-file-icon--sm ail-file-icon--${f.fileKind || 'other'}`}><Icon kind={f.fileKind} size={15} /></span>
                    <span title={f.fileName}>
                      {f.fileName}
                      {q && <small>{segmentsFor(f, scope).join(' › ')}</small>}
                    </span>
                    {f.shareCount > 0 && <span className="ailfm-badge ailfm-badge--inline" title={`Shared with ${f.shareCount}`}>👥 {f.shareCount}</span>}
                  </span>
                  <span className="ailfm-row-meta" title={whoText(f) || ''}>{whoText(f) || '—'}</span>
                  <span className="ailfm-row-size">{formatBytes(f.sizeBytes)}</span>
                  <span className="ailfm-row-date" title={formatDateTimeIndia(fileWhen(f))}>{formatShortDateTime(fileWhen(f))}</span>
                  <span className="ailfm-row-actions" onClick={(e) => e.stopPropagation()}>
                    {f.previewKind && <button type="button" className="ailfm-act" onClick={() => setPreviewId(f.id)}>Preview</button>}
                    <button type="button" className="ailfm-act ailfm-act--quiet" onClick={() => download(f)} aria-label={`Download ${f.fileName}`} title="Download">⬇</button>
                    {fileMenu(f)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {previewId && (
        <AiLibraryPreview items={listedFiles} startId={previewId} canManage={canManage || scope === 'shared'}
          onDownload={download} onClose={() => setPreviewId(null)} />
      )}
      {shareTarget && (
        <AiLibraryShareDialog target={shareTarget} onClose={() => setShareTarget(null)}
          onSaved={(shares) => onShareSaved(shareTarget, shares)} />
      )}
    </section>
  );
}
