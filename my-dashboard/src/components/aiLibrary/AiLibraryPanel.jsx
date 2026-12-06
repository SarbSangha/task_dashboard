import { safeHref } from '../../utils/safeUrl';
import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import WindowControls from '../common/WindowControls';
import { useCustomDialogs } from '../common/CustomDialogs';
import { useMinimizedWindowStack } from '../../hooks/useMinimizedWindowStack';
import { isMobileViewport } from '../../utils/isMobileViewport';
import { clientsAPI } from '../../services/api';
import { aiLibraryAPI } from '../../services/aiLibrary';
import { startDriveUpload, UploadCancelledError } from '../../utils/driveResumableUpload';
import { getFileRelativePath, openSystemFilePicker } from '../../utils/fileUploads';
import '../reports/TaskReportPanel.css';
import AiLibraryHistory from './AiLibraryHistory';
import AiLibraryFileManager from './AiLibraryFileManager';
import AiLibraryActivity from './AiLibraryActivity';
import AiLibraryTelegramReport from './AiLibraryTelegramReport';
import { formatBytes } from './aiLibraryFormat';
import './AiLibraryPanel.css';

// Round 11 (SEC-R11-F4-10): the only messages ?drive_error= can show.
const DRIVE_ERROR_MESSAGES = {
  cancelled: 'Google sign-in was cancelled.',
  no_code: 'Google did not return a sign-in code. Please try again.',
  expired: 'The sign-in took too long. Please try again.',
  invalid: 'Invalid sign-in request. Please start again from this page.',
  not_admin: 'Only an admin can connect Google Drive.',
  not_configured: 'Google Drive is not set up on the server yet.',
  unreachable: 'Could not reach Google Drive. Try again in a moment.',
  connect_failed: 'Google Drive could not be connected. Please try again.',
};

/**
 * AI Library: drop files or whole folders here and they land in the
 * connected Google Drive, under AI Library / <date> / <user> / <client> /
 * <kind> - the server sorts each file into Images, Videos, Music, Documents,
 * Archives or Other by its type, so a mixed folder arrives sorted.
 *
 * Each file goes browser -> Drive directly: the server only hands out a
 * one-time resumable upload URL (backend/routers/ai_library_router.py) and
 * verifies the result afterwards. Visibility is the "ai_library" Section
 * Access grant (Admin Queue -> Section Access); the endpoints enforce it
 * too. Only admins see the connect / disconnect controls.
 *
 * The queue lives in this component's state, which survives the panel being
 * closed or minimized (FunctionalMenu keeps it mounted), so uploads keep
 * going in the background. Reloading or leaving the page does stop them,
 * hence the beforeunload warning while any are active.
 */

const CONCURRENCY = 3;
const PROGRESS_PAINT_MS = 200;
const CLIENT_STORAGE_KEY = 'aiLibrary.lastClientId';
const ACTIVE = new Set(['starting', 'uploading', 'verifying']);

const STATUS_LABELS = {
  queued: 'Waiting',
  starting: 'Preparing',
  uploading: 'Uploading',
  verifying: 'Verifying',
  done: 'Uploaded',
  failed: 'Failed',
  cancelled: 'Cancelled',
  pending: 'Incomplete',
  complete: 'Uploaded',
};

const readError = (err, fallback) => {
  const detail = err?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  return err?.message || fallback;
};

// Which bottom view is open (Upload history / File manager / Shared with me),
// and when "Shared with me" was last looked at (for its "new" badge).
const VIEW_STORAGE_KEY = 'rmw_ai_library_view';
const SHARED_SEEN_STORAGE_KEY = 'rmw_ai_library_shared_seen';
const LIBRARY_VIEWS = [
  { id: 'history', label: 'Upload history' },
  { id: 'files', label: 'File manager' },
  { id: 'shared', label: 'Shared with me' },
  { id: 'activity', label: 'Activity', adminOnly: true },
  { id: 'telegram', label: 'Telegram report', adminOnly: true },
];
const readStorage = (key, fallback = '') => {
  try { return window.localStorage.getItem(key) || fallback; } catch { return fallback; }
};
const writeStorage = (key, value) => {
  try { window.localStorage.setItem(key, value); } catch { /* storage blocked: not remembered */ }
};

const readStoredClient = () => {
  try { return window.localStorage.getItem(CLIENT_STORAGE_KEY) || ''; } catch { return ''; }
};
const storeClient = (value) => {
  try { window.localStorage.setItem(CLIENT_STORAGE_KEY, value); } catch { /* storage blocked */ }
};

let _itemSeq = 0;

// Files the OS leaves in folders, never worth uploading.
const SYSTEM_FILE = /^(\.|thumbs\.db$|desktop\.ini$)/i;

// All entries of a dropped folder: readEntries hands them out in batches
// (about 100 at a time), so keep reading until it returns none.
const readAllEntries = (reader) => new Promise((resolve, reject) => {
  const all = [];
  const next = () => reader.readEntries((batch) => {
    if (!batch.length) resolve(all);
    else { all.push(...batch); next(); }
  }, reject);
  next();
});

// Every file under a dropped entry, with its path inside the drop.
const filesOfEntry = async (entry) => {
  if (entry.isFile) {
    if (SYSTEM_FILE.test(entry.name)) return [];
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    return [{ file, path: entry.fullPath.replace(/^\/+/, '') }];
  }
  if (entry.isDirectory) {
    const children = await readAllEntries(entry.createReader());
    return (await Promise.all(children.map(filesOfEntry))).flat();
  }
  return [];
};

export default function AiLibraryPanel({ isOpen, onClose, onMinimizedChange, onActivate }) {
  const [isMinimized, setIsMinimized] = useState(false);
  const [isMaximized, setIsMaximized] = useState(isMobileViewport);
  const minimizedWindowStyle = useMinimizedWindowStack('ai-library-panel', isOpen && isMinimized);
  const { showConfirm } = useCustomDialogs();
  const [searchParams, setSearchParams] = useSearchParams();

  const [status, setStatus] = useState(null);
  const [statusError, setStatusError] = useState('');
  const [notice, setNotice] = useState(null);           // { tone: 'success' | 'error', text }
  const [connectBusy, setConnectBusy] = useState(false);

  const [clients, setClients] = useState([]);
  const [clientId, setClientId] = useState(readStoredClient);

  const [items, setItems] = useState([]);
  const [dragActive, setDragActive] = useState(false);
  const controlsRef = useRef(new Map());   // item key -> { cancel, cancelled }
  const fileInputRef = useRef(null);
  const dragDepthRef = useRef(0);

  const [historyNonce, setHistoryNonce] = useState(0);
  const [libraryView, setLibraryView] = useState(() => {
    const stored = readStorage(VIEW_STORAGE_KEY, 'history');
    return LIBRARY_VIEWS.some((v) => v.id === stored) ? stored : 'history';
  });
  const [sharedNew, setSharedNew] = useState(0);

  const chooseView = (view) => { setLibraryView(view); writeStorage(VIEW_STORAGE_KEY, view); };
  // "New" = shared after the last time Shared with me was opened.
  const markSharedSeen = useCallback((sharedItems) => {
    const newest = sharedItems.reduce((max, item) => ((item.sharedAt || '') > max ? item.sharedAt : max), '');
    if (newest) writeStorage(SHARED_SEEN_STORAGE_KEY, newest);
    setSharedNew(0);
  }, []);
  useEffect(() => {
    if (!isOpen || libraryView === 'shared') return undefined;
    let cancelled = false;
    aiLibraryAPI.files('shared')
      .then((res) => {
        if (cancelled) return;
        const seen = readStorage(SHARED_SEEN_STORAGE_KEY);
        setSharedNew((res.items || []).filter((item) => (item.sharedAt || '') > seen).length);
      })
      .catch(() => {});   // the badge is a nicety; the tab itself still works
    return () => { cancelled = true; };
  }, [isOpen, libraryView, historyNonce]);

  const canManage = !!status?.canManage;
  const connected = !!status?.connected;
  const selectedClient = clients.find((c) => String(c.id) === String(clientId)) || null;
  const canDrop = connected && !!selectedClient;

  // ── Connection status ────────────────────────────────────────────────
  const loadStatus = useCallback(async () => {
    try {
      setStatus(await aiLibraryAPI.status());
      setStatusError('');
    } catch (err) {
      setStatusError(readError(err, 'Could not load the AI Library status.'));
    }
  }, []);

  useEffect(() => {
    if (!isOpen) return;
    loadStatus();
    clientsAPI.getClientsForTasks()
      .then((data) => setClients(data?.clients || []))
      .catch(() => setClients([]));
  }, [isOpen, loadStatus]);

  // Google sends the admin back to /dashboard/ai-library?drive=connected
  // (or ?drive_error=...). Show it once, then strip it from the URL.
  useEffect(() => {
    const ok = searchParams.get('drive');
    const failed = searchParams.get('drive_error');
    if (!ok && !failed) return;
    // Round 11 (SEC-R11-F4-10): the URL carries only a code; the sentence is always ours. Text
    // from the URL was shown as-is in this banner, so a crafted link could put any wording
    // (e.g. a fake "re-verify your password at ...") inside the app.
    setNotice(failed
      ? { tone: 'error', text: DRIVE_ERROR_MESSAGES[failed] || DRIVE_ERROR_MESSAGES.connect_failed }
      : { tone: 'success', text: 'Google Drive connected.' });
    const next = new URLSearchParams(searchParams);
    next.delete('drive');
    next.delete('drive_error');
    setSearchParams(next, { replace: true });
    loadStatus();
  }, [searchParams, setSearchParams, loadStatus]);

  // ── Upload queue ─────────────────────────────────────────────────────
  const patchItem = useCallback((key, patch) => {
    setItems((prev) => prev.map((item) => (item.key === key ? { ...item, ...patch } : item)));
  }, []);

  const runItem = useCallback(async (item) => {
    const control = { cancel: null, cancelled: false };
    controlsRef.current.set(item.key, control);
    let uploadId = item.uploadId || null;
    try {
      // Retrying an item whose bytes already reached Drive (only the
      // verify call failed) must not upload it a second time - that would
      // leave a duplicate file in the folder.
      let driveFileId = item.driveFileId || null;
      if (!(uploadId && driveFileId)) {
        patchItem(item.key, { status: 'starting', loaded: 0, error: '' });
        const session = await aiLibraryAPI.createUpload({
          fileName: item.file.name,
          sizeBytes: item.file.size,
          mimeType: item.file.type || undefined,
          clientId: item.clientId,
        });
        uploadId = session.upload.id;
        patchItem(item.key, { uploadId, folderPath: session.upload.folderPath });
        if (control.cancelled) throw new UploadCancelledError();

        // XHR progress fires many times a second per file; re-rendering the
        // whole panel (history table included) that often is wasted work.
        let lastPaint = 0;
        const upload = startDriveUpload({
          file: item.file,
          uploadUrl: session.uploadUrl,
          chunkSize: session.chunkSizeBytes || 8 * 1024 * 1024,
          onProgress: (loaded, total) => {
            const now = Date.now();
            if (now - lastPaint < PROGRESS_PAINT_MS && loaded < total) return;
            lastPaint = now;
            patchItem(item.key, { status: 'uploading', loaded });
          },
        });
        control.cancel = upload.cancel;
        const driveFile = await upload.promise;
        if (!driveFile?.id) throw new Error('Google Drive did not return the uploaded file.');
        driveFileId = driveFile.id;
        patchItem(item.key, { driveFileId });
      }

      patchItem(item.key, { status: 'verifying', loaded: item.file.size, error: '' });
      const done = await aiLibraryAPI.completeUpload(uploadId, driveFileId);
      patchItem(item.key, { status: 'done', driveLink: done.upload.driveLink });
      setHistoryNonce((n) => n + 1);
    } catch (err) {
      const cancelled = err instanceof UploadCancelledError || control.cancelled;
      const message = cancelled ? 'Cancelled' : readError(err, 'Upload failed.');
      patchItem(item.key, { status: cancelled ? 'cancelled' : 'failed', error: cancelled ? '' : message });
      if (uploadId) aiLibraryAPI.failUpload(uploadId, message).catch(() => {});
    } finally {
      controlsRef.current.delete(item.key);
    }
  }, [patchItem]);

  // Start queued files, CONCURRENCY at a time.
  useEffect(() => {
    const running = items.filter((i) => ACTIVE.has(i.status)).length;
    const next = items.filter((i) => i.status === 'queued').slice(0, Math.max(0, CONCURRENCY - running));
    if (!next.length) return;
    // Mark them first so this effect does not pick them up twice.
    setItems((prev) => prev.map((i) => (next.some((n) => n.key === i.key) ? { ...i, status: 'starting' } : i)));
    next.forEach((item) => { runItem(item); });
  }, [items, runItem]);

  // FunctionalMenu keeps this panel mounted while the dashboard is, so this
  // runs on logout: without it the XHRs keep streaming to Drive after the
  // session is gone.
  useEffect(() => {
    const controls = controlsRef.current;
    return () => {
      controls.forEach((control) => {
        control.cancelled = true;
        control.cancel?.();
      });
    };
  }, []);

  const hasActiveUploads = items.some((i) => i.status === 'queued' || ACTIVE.has(i.status));

  useEffect(() => {
    if (!hasActiveUploads) return undefined;
    const warn = (e) => { e.preventDefault(); e.returnValue = ''; };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [hasActiveUploads]);

  // sources: Files, or { file, path } for files read out of a dropped
  // folder. emptyFolders: dropped folders with no files to upload.
  const enqueue = (sources, emptyFolders = []) => {
    if (!selectedClient) return;
    const maxSize = status?.maxFileSizeBytes || Infinity;
    const added = Array.from(sources || [])
      .map((source) => (source instanceof File ? { file: source, path: getFileRelativePath(source) } : source))
      .filter(({ file }) => !SYSTEM_FILE.test(file.name))
      .map(({ file, path }) => {
        _itemSeq += 1;
        const tooBig = file.size > maxSize;
        return {
          key: `f${_itemSeq}`,
          file,
          path: path || file.name,
          clientId: selectedClient.id,
          clientName: selectedClient.name,
          status: tooBig ? 'failed' : 'queued',
          loaded: 0,
          error: tooBig ? `Larger than the ${formatBytes(maxSize)} limit.` : '',
          retryable: !tooBig,
        };
      });
    const empty = emptyFolders.map((name) => {
      _itemSeq += 1;
      return {
        key: `f${_itemSeq}`,
        file: { name, size: 0 },
        path: name,
        clientId: selectedClient.id,
        clientName: selectedClient.name,
        status: 'failed',
        loaded: 0,
        error: 'This folder has no files to upload.',
        isFolder: true,
        retryable: false,
      };
    });
    if (added.length || empty.length) setItems((prev) => [...added, ...empty, ...prev]);
  };

  const handleDrop = async (e) => {
    e.preventDefault();
    dragDepthRef.current = 0;
    setDragActive(false);
    if (!canDrop) return;
    // The drop's items are only readable during the event: take every entry
    // now, then walk the folders afterwards.
    const dropped = Array.from(e.dataTransfer.items || []).filter((item) => item.kind === 'file');
    const entries = typeof dropped[0]?.webkitGetAsEntry === 'function'
      ? dropped.map((item) => item.webkitGetAsEntry()).filter(Boolean)
      : [];
    if (!entries.length) {
      enqueue(e.dataTransfer.files);
      return;
    }
    const sources = [];
    const emptyFolders = [];
    try {
      for (const entry of entries) {
        const found = await filesOfEntry(entry);
        if (entry.isDirectory && !found.length) emptyFolders.push(entry.name);
        sources.push(...found);
      }
    } catch (err) {
      setNotice({ tone: 'error', text: readError(err, 'Could not read the dropped folder.') });
    }
    enqueue(sources, emptyFolders);
  };

  const chooseFolder = () => {
    if (!canDrop) return;
    openSystemFilePicker({ mode: 'folder', onSelect: (files) => enqueue(files) });
  };

  const handleDragEnter = (e) => {
    e.preventDefault();
    dragDepthRef.current += 1;
    setDragActive(true);
  };
  const handleDragLeave = (e) => {
    e.preventDefault();
    dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
    if (dragDepthRef.current === 0) setDragActive(false);
  };

  const cancelItem = (key) => {
    const control = controlsRef.current.get(key);
    if (control) {
      control.cancelled = true;
      control.cancel?.();
    } else {
      patchItem(key, { status: 'cancelled' });
    }
  };
  // An item that already reached Drive keeps its ids, so the retry only
  // re-runs the verification instead of uploading the bytes again.
  const retryItem = (key) => setItems((prev) => prev.map((item) => {
    if (item.key !== key) return item;
    return item.driveFileId
      ? { ...item, status: 'queued', error: '' }
      : { ...item, status: 'queued', loaded: 0, error: '', uploadId: null };
  }));
  const clearFinished = () => setItems((prev) => prev.filter((i) => i.status === 'queued' || ACTIVE.has(i.status)));

  // ── Connect / disconnect (admins) ────────────────────────────────────
  const connectDrive = async () => {
    if (hasActiveUploads) {
      const ok = await showConfirm('Uploads in progress will stop when you leave to sign in with Google. Continue?',
        { confirmText: 'Continue' });
      if (!ok) return;
    }
    setConnectBusy(true);
    try {
      const { url } = await aiLibraryAPI.connectUrl();
      const target = safeHref(url); // http(s) only (SEC-015)
      if (!target) throw new Error('Unexpected sign-in address');
      window.location.assign(target);
    } catch (err) {
      setNotice({ tone: 'error', text: readError(err, 'Could not start the Google sign-in.') });
      setConnectBusy(false);
    }
  };

  const disconnectDrive = async () => {
    const ok = await showConfirm(
      'Disconnect Google Drive? Uploads stop working until an admin connects it again. Files already in Drive stay there.',
      { confirmText: 'Disconnect' },
    );
    if (!ok) return;
    setConnectBusy(true);
    try {
      const next = await aiLibraryAPI.disconnect();
      setStatus((prev) => ({ ...prev, ...next }));
      setNotice({ tone: 'success', text: 'Google Drive disconnected.' });
    } catch (err) {
      setNotice({ tone: 'error', text: readError(err, 'Could not disconnect Google Drive.') });
    } finally {
      setConnectBusy(false);
    }
  };

  // ── Window chrome ────────────────────────────────────────────────────
  useEffect(() => {
    onMinimizedChange?.(isOpen && isMinimized);
  }, [isMinimized, isOpen, onMinimizedChange]);

  useEffect(() => {
    if (!isOpen) {
      setIsMinimized(false);
      setIsMaximized(false);
    } else {
      setIsMaximized(isMobileViewport());
    }
  }, [isOpen]);

  const handleToggleMinimize = () => {
    if (isMinimized) { onActivate?.(); setIsMinimized(false); return; }
    setIsMinimized(true);
  };
  const handleToggleMaximize = () => {
    if (isMinimized) { onActivate?.(); setIsMinimized(false); return; }
    setIsMaximized((prev) => !prev);
  };

  if (!isOpen) return null;

  const hasFinished = items.some((i) => !(i.status === 'queued' || ACTIVE.has(i.status)));
  const activeCount = items.filter((i) => i.status === 'queued' || ACTIVE.has(i.status)).length;

  return (
    <>
      <div className={`trp-overlay ${isMinimized ? 'disabled' : ''}`} onClick={!isMinimized ? onClose : undefined} />
      <div
        className={`trp-panel ail-panel ${isMinimized ? 'minimized' : ''} ${isMaximized ? 'maximized' : ''}`}
        style={minimizedWindowStyle || undefined}
        onClick={isMinimized ? handleToggleMinimize : undefined}
        role="dialog"
        aria-modal="true"
        aria-label="AI Library"
      >
        <div className="trp-header">
          <div className="trp-brand">
            <span className="trp-brand-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M7 18a4.5 4.5 0 0 1-.6-8.96A6 6 0 0 1 18 8.5a4 4 0 0 1-.5 9.5" />
                <polyline points="9 14 12 11 15 14" /><line x1="12" y1="11" x2="12" y2="20" />
              </svg>
            </span>
            <h2 className="trp-title">AI Library</h2>
            {isMinimized && activeCount > 0 && <span className="ail-mini-count">{activeCount} uploading</span>}
          </div>
          <div className="trp-header-spacer" />
          <WindowControls
            isMinimized={isMinimized}
            isMaximized={isMaximized}
            onMinimize={handleToggleMinimize}
            onMaximize={handleToggleMaximize}
            onClose={onClose}
          />
        </div>

        {!isMinimized && (
          <div className="trp-body">
            {notice && (
              <div className={`ail-notice ail-notice--${notice.tone}`} role="status">
                <span>{notice.text}</span>
                <button type="button" className="ail-link-btn" onClick={() => setNotice(null)} aria-label="Dismiss">×</button>
              </div>
            )}
            {statusError && <div className="trp-error" role="alert">{statusError}</div>}

            {/* ── Connection ── */}
            {status && (
              <div className={`ail-connection${connected ? ' ail-connection--on' : ''}`}>
                <span className={`ail-dot${connected ? ' ail-dot--on' : ''}`} aria-hidden="true" />
                <div className="ail-connection-text">
                  {connected ? (
                    <>
                      <strong>Connected to Google Drive</strong>
                      <span>
                        Files go to {status.accountEmail || 'the connected account'}
                        {status.rootFolderLink && (
                          <> · <a href={safeHref(status.rootFolderLink)} target="_blank" rel="noreferrer">Open “{status.rootFolderName}” folder</a></>
                        )}
                      </span>
                    </>
                  ) : !status.configured ? (
                    <>
                      <strong>Google Drive is not set up on the server</strong>
                      <span>{canManage
                        ? 'Add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET to backend/.env and restart the backend.'
                        : 'Ask an administrator to set up the AI Library.'}</span>
                    </>
                  ) : (
                    <>
                      <strong>Google Drive is not connected</strong>
                      <span>{canManage
                        ? 'Connect the Google account whose Drive should hold the AI Library.'
                        : 'Ask an administrator to connect Google Drive.'}</span>
                    </>
                  )}
                </div>
                {canManage && status.configured && (
                  connected ? (
                    <button type="button" className="ail-secondary-btn" onClick={disconnectDrive} disabled={connectBusy}>
                      Disconnect
                    </button>
                  ) : (
                    <button type="button" className="trp-generate-btn" onClick={connectDrive} disabled={connectBusy}>
                      {connectBusy ? 'Opening Google…' : 'Connect Google Drive'}
                    </button>
                  )
                )}
              </div>
            )}

            {/* ── Upload ── */}
            <section className="ail-upload">
              <div className="trp-filters ail-upload-controls">
                <label className="trp-field ail-client-field">
                  <span>Client</span>
                  <select
                    value={clientId}
                    onChange={(e) => { setClientId(e.target.value); storeClient(e.target.value); }}
                    disabled={!connected}
                  >
                    <option value="">Select a client…</option>
                    {clients.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                  </select>
                </label>
                {selectedClient && (
                  <span className="ail-destination" title="Where these files will be saved">
                    Saves to <code>{status?.rootFolderName || 'AI Library'} / today / you / {selectedClient.name} / Images · Videos · Music · …</code>
                  </span>
                )}
              </div>

              <div
                className={`ail-dropzone${dragActive && canDrop ? ' ail-dropzone--active' : ''}${canDrop ? '' : ' ail-dropzone--disabled'}`}
                onDragEnter={handleDragEnter}
                onDragOver={(e) => { e.preventDefault(); e.dataTransfer.dropEffect = canDrop ? 'copy' : 'none'; }}
                onDragLeave={handleDragLeave}
                onDrop={handleDrop}
                onClick={() => canDrop && fileInputRef.current?.click()}
                onKeyDown={(e) => { if (canDrop && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); fileInputRef.current?.click(); } }}
                role="button"
                tabIndex={canDrop ? 0 : -1}
                aria-disabled={!canDrop}
                aria-label="Drop files or folders here, or press to choose files"
              >
                <svg className="ail-dropzone-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M7 18a4.5 4.5 0 0 1-.6-8.96A6 6 0 0 1 18 8.5a4 4 0 0 1-.5 9.5" />
                  <polyline points="9 14 12 11 15 14" /><line x1="12" y1="11" x2="12" y2="20" />
                </svg>
                {!connected ? (
                  <p>Uploads are available once Google Drive is connected.</p>
                ) : !selectedClient ? (
                  <p>Select a client first, then drop files here.</p>
                ) : (
                  <>
                    <p><strong>Drop files or folders here</strong> or click to choose files</p>
                    <span className="ail-hint">
                      Sorted by type into Images, Videos, Music, … · up to {formatBytes(status?.maxFileSizeBytes)} per
                      file · sent straight to Google Drive
                    </span>
                  </>
                )}
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  hidden
                  onChange={(e) => { enqueue(e.target.files); e.target.value = ''; }}
                />
              </div>
              <div className="ail-pickers">
                <button type="button" className="ail-secondary-btn" onClick={() => fileInputRef.current?.click()}
                        disabled={!canDrop}>
                  Choose files
                </button>
                <button type="button" className="ail-secondary-btn" onClick={chooseFolder} disabled={!canDrop}>
                  Choose folder
                </button>
              </div>

              {items.length > 0 && (
                <div className="ail-queue">
                  <div className="ail-queue-head">
                    <h3>This session</h3>
                    {hasFinished && <button type="button" className="ail-link-btn" onClick={clearFinished}>Clear finished</button>}
                  </div>
                  <ul>
                    {items.map((item) => {
                      const pct = item.file.size ? Math.round((item.loaded / item.file.size) * 100) : (item.status === 'done' ? 100 : 0);
                      const active = item.status === 'queued' || ACTIVE.has(item.status);
                      return (
                        <li key={item.key} className={`ail-item ail-item--${item.status}`}>
                          <div className="ail-item-main">
                            <span className="ail-item-name" title={item.path}>{item.path}</span>
                            <span className="ail-item-meta">
                              {item.isFolder ? 'Folder' : formatBytes(item.file.size)} · {item.clientName}
                              {item.folderPath && ` / ${item.folderPath.split(' / ').pop()}`}
                            </span>
                          </div>
                          <div className="ail-progress" aria-hidden={item.status !== 'uploading'}>
                            <span style={{ width: `${pct}%` }} />
                          </div>
                          <span className="ail-item-status">
                            {item.status === 'uploading' ? `${pct}%` : STATUS_LABELS[item.status]}
                          </span>
                          <span className="ail-item-actions">
                            {active && <button type="button" className="ail-link-btn" onClick={() => cancelItem(item.key)}>Cancel</button>}
                            {(item.status === 'failed' || item.status === 'cancelled') && item.retryable && (
                              <button type="button" className="ail-link-btn" onClick={() => retryItem(item.key)}>Retry</button>
                            )}
                            {item.status === 'done' && item.driveLink && (
                              <a href={safeHref(item.driveLink)} target="_blank" rel="noreferrer">Open</a>
                            )}
                          </span>
                          {item.error && <span className="ail-item-error">{item.error}</span>}
                        </li>
                      );
                    })}
                  </ul>
                </div>
              )}
            </section>

            {/* ── History / File manager / Shared with me ── */}
            <div className="ail-views">
              <div className="ail-view-tabs" role="tablist" aria-label="AI Library views">
                {LIBRARY_VIEWS.filter((v) => !v.adminOnly || canManage).map((v) => (
                  <button key={v.id} type="button" role="tab" aria-selected={libraryView === v.id}
                    className={`ail-view-tab${libraryView === v.id ? ' is-active' : ''}`} onClick={() => chooseView(v.id)}>
                    {v.label}
                    {v.id === 'shared' && sharedNew > 0 && libraryView !== 'shared' && (
                      <span className="ail-view-badge" title={`${sharedNew} new`}>{sharedNew}</span>
                    )}
                  </button>
                ))}
              </div>
              {libraryView === 'history' && <AiLibraryHistory isOpen={isOpen} refreshKey={historyNonce} canManage={canManage} />}
              {libraryView === 'files' && (
                <AiLibraryFileManager isOpen={isOpen} refreshKey={historyNonce} canManage={canManage} scope="mine" />
              )}
              {libraryView === 'activity' && canManage && <AiLibraryActivity isOpen={isOpen} refreshKey={historyNonce} />}
              {libraryView === 'telegram' && canManage && <AiLibraryTelegramReport isOpen={isOpen} />}
              {(libraryView === 'activity' || libraryView === 'telegram') && !canManage && status && (
                <AiLibraryHistory isOpen={isOpen} refreshKey={historyNonce} canManage={canManage} />
              )}
              {libraryView === 'shared' && (
                <AiLibraryFileManager isOpen={isOpen} refreshKey={historyNonce} canManage={canManage} scope="shared"
                  onSharedSeen={markSharedSeen} />
              )}
            </div>
          </div>
        )}
      </div>
    </>
  );
}
