import { safeHref } from '../../utils/safeUrl';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { aiLibraryAPI } from '../../services/aiLibrary';
import { API_URL } from '../../services/api';
import { formatDateTimeIndia } from '../../utils/dateTime';
import { formatBytes } from './aiLibraryFormat';
import { apiErrorText, downloadUpload } from './aiLibraryDownload';

/*
 * AI Library preview: view an uploaded image, video, audio, PDF or text file
 * inside the dashboard. The backend streams it from Drive through a
 * short-lived signed link (GET /api/ai-library/uploads/{id}/preview-link),
 * so it works for people without access to the Drive folder. ←/→ move
 * between the previewable files on the current page; Esc closes.
 */

const KIND_LABELS = { image: 'Image', video: 'Video', audio: 'Audio', pdf: 'PDF', text: 'Text' };

function TextPreview({ src, limitBytes, sizeBytes }) {
  const [state, setState] = useState({ loading: true, text: '', error: '' });
  useEffect(() => {
    let cancelled = false;
    setState({ loading: true, text: '', error: '' });
    fetch(src)
      .then((res) => (res.ok ? res.text() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((text) => { if (!cancelled) setState({ loading: false, text, error: '' }); })
      .catch(() => { if (!cancelled) setState({ loading: false, text: '', error: 'Could not load this file.' }); });
    return () => { cancelled = true; };
  }, [src]);
  if (state.loading) return <div className="ailp-status">Loading…</div>;
  if (state.error) return <div className="ailp-status ailp-status--error">{state.error}</div>;
  return (
    <div className="ailp-text-wrap">
      {limitBytes && sizeBytes > limitBytes && (
        <div className="ailp-note">Showing the first {formatBytes(limitBytes)} of {formatBytes(sizeBytes)}. Open in Drive for the whole file.</div>
      )}
      <pre className="ailp-text">{state.text}</pre>
    </div>
  );
}

const LINK_REFRESH_MS = 50 * 60 * 1000;   // server links last 60 minutes

export default function AiLibraryPreview({ items, startId, canManage, onClose, onDownload }) {
  const previewable = useMemo(() => items.filter((row) => row.previewKind), [items]);
  // Round 11 (BUG-R11-F4-11): the viewer remembers WHICH file is open (its id), not a position.
  // The list behind it reloads after every finished upload (newest first), and a remembered
  // index then pointed at the neighbour - the viewer silently switched files (a video
  // restarted). A file that leaves the list keeps showing until the user moves on.
  const [currentId, setCurrentId] = useState(
    () => (previewable.some((row) => row.id === startId) ? startId : previewable[0]?.id),
  );
  const [lastSeen, setLastSeen] = useState({ row: null, index: 0 });
  const foundIndex = previewable.findIndex((row) => row.id === currentId);
  useEffect(() => {
    if (foundIndex >= 0) setLastSeen({ row: previewable[foundIndex], index: foundIndex });
  }, [foundIndex, previewable]);
  const index = foundIndex >= 0 ? foundIndex : Math.min(lastSeen.index, Math.max(previewable.length - 1, 0));
  const [links, setLinks] = useState({});      // upload id -> { url, kind, textLimitBytes } | { error }
  const [mediaError, setMediaError] = useState(false);
  const [downloadNote, setDownloadNote] = useState('');
  const closeRef = useRef(null);
  const row = foundIndex >= 0 ? previewable[foundIndex] : (lastSeen.row?.id === currentId ? lastSeen.row : null);
  const link = row ? links[row.id] : null;

  // Fetch the signed link for the current file. Links last an hour on the
  // server, so one older than LINK_REFRESH_MS is fetched again (a viewer left
  // open, or coming back to a file seen long ago), and a failed load retries
  // once with a fresh link before showing the error.
  const retriedRef = useRef(new Set());
  useEffect(() => {
    if (!row) return;
    const existing = links[row.id];
    if (existing && (existing.error || Date.now() - existing.at < LINK_REFRESH_MS)) return;
    let cancelled = false;
    aiLibraryAPI.previewLink(row.id)
      .then((data) => {
        if (!cancelled) setLinks((prev) => ({ ...prev, [row.id]: { ...data, url: `${API_URL}${data.url}`, at: Date.now() } }));
      })
      .catch((err) => {
        if (!cancelled) {
          setLinks((prev) => ({ ...prev, [row.id]: { error: err?.response?.data?.detail || 'Could not open the preview.' } }));
        }
      });
    return () => { cancelled = true; };
  }, [row, links]);

  useEffect(() => { setMediaError(false); setDownloadNote(''); }, [currentId]);

  const onMediaError = () => {
    if (row && !retriedRef.current.has(row.id)) {
      // Most often an expired link: drop it so the effect above fetches a fresh one.
      retriedRef.current.add(row.id);
      setLinks((prev) => { const next = { ...prev }; delete next[row.id]; return next; });
      return;
    }
    setMediaError(true);
  };

  const go = useCallback((step) => {
    setCurrentId((prevId) => {
      const at = previewable.findIndex((r) => r.id === prevId);
      const base = at >= 0 ? at : lastSeen.index;
      const next = Math.min(previewable.length - 1, Math.max(0, base + step));
      return previewable[next]?.id ?? prevId;
    });
  }, [previewable, lastSeen.index]);

  useEffect(() => {
    const onKey = (event) => {
      if (event.key === 'Escape') onClose();
      else if (event.key === 'ArrowLeft' && !['VIDEO', 'AUDIO'].includes(document.activeElement?.tagName)) go(-1);
      else if (event.key === 'ArrowRight' && !['VIDEO', 'AUDIO'].includes(document.activeElement?.tagName)) go(1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [go, onClose]);

  useEffect(() => { closeRef.current?.focus(); }, []);

  if (!row) return null;

  const download = async () => {
    if (onDownload) { onDownload(row); return; }
    try {
      await downloadUpload(row.id);
      setDownloadNote('Download started');
    } catch (err) {
      setDownloadNote(apiErrorText(err, 'Could not start the download'));
    }
  };

  const meta = [
    row.clientName,
    canManage ? row.userName : null,
    formatBytes(row.sizeBytes),
    formatDateTimeIndia(row.completedAt || row.createdAt),
  ].filter(Boolean).join(' · ');

  const failed = (
    <div className="ailp-status ailp-status--error">
      This file couldn&apos;t be shown in the browser.
      {' '}Use <strong>Download</strong> above to save it instead.
    </div>
  );

  let body;
  if (!link) body = <div className="ailp-status">Loading preview…</div>;
  else if (link.error) body = <div className="ailp-status ailp-status--error">{link.error}</div>;
  else if (mediaError) body = failed;
  else if (link.kind === 'image') {
    body = <img key={link.url} className="ailp-image" src={link.url} alt={row.fileName} onError={onMediaError} />;
  } else if (link.kind === 'video') {
    body = <video key={link.url} className="ailp-video" src={link.url} controls autoPlay playsInline preload="metadata" onError={onMediaError} />;
  } else if (link.kind === 'audio') {
    body = (
      <div className="ailp-audio">
        <div className="ailp-audio-art" aria-hidden="true">♪</div>
        <div className="ailp-audio-name">{row.fileName}</div>
        <audio key={link.url} src={link.url} controls autoPlay preload="metadata" onError={onMediaError} />
      </div>
    );
  } else if (link.kind === 'pdf') {
    body = <iframe key={link.url} className="ailp-pdf" src={safeHref(link.url)} title={row.fileName} />;
  } else {
    body = <TextPreview src={link.url} limitBytes={link.textLimitBytes} sizeBytes={row.sizeBytes} />;
  }

  return createPortal(
    <div className="ailp-overlay" role="dialog" aria-modal="true" aria-label={`Preview ${row.fileName}`}
      onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <div className="ailp-modal">
        <header className="ailp-head">
          <div className="ailp-title">
            <div className="ailp-name" title={row.fileName}>{row.fileName}</div>
            <div className="ailp-meta">
              <span className="ailp-kind">{KIND_LABELS[row.previewKind]}</span>
              {meta}
            </div>
          </div>
          <div className="ailp-actions">
            {previewable.length > 1 && (
              <div className="ailp-nav">
                <button type="button" className="ailp-btn" onClick={() => go(-1)} disabled={index === 0} aria-label="Previous file">‹</button>
                <span className="ailp-count">{index + 1} / {previewable.length}</span>
                <button type="button" className="ailp-btn" onClick={() => go(1)} disabled={index === previewable.length - 1} aria-label="Next file">›</button>
              </div>
            )}
            {downloadNote && <span className="ailp-note-inline" role="status">{downloadNote}</span>}
            <button type="button" className="ailp-btn ailp-btn--text" onClick={download} title="Download this file">⬇ Download</button>
            {row.driveLink && (
              <a className="ailp-btn ailp-btn--text ailp-btn--quiet" href={safeHref(row.driveLink)} target="_blank" rel="noreferrer">Open in Drive</a>
            )}
            <button type="button" className="ailp-btn" onClick={onClose} ref={closeRef} aria-label="Close preview">✕</button>
          </div>
        </header>
        <div className={`ailp-body ailp-body--${link?.kind || 'loading'}`}>{body}</div>
      </div>
    </div>,
    document.body,
  );
}
