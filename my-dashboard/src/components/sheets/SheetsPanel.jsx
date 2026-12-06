import { safeHref } from '../../utils/safeUrl';
import { useCallback, useEffect, useState } from 'react';
import WindowControls from '../common/WindowControls';
import { useMinimizedWindowStack } from '../../hooks/useMinimizedWindowStack';
import { isMobileViewport } from '../../utils/isMobileViewport';
import { sheetsAPI } from '../../services/sheets';
import SheetSetup from './SheetSetup';
import SheetDashboard from './SheetDashboard';
import RankingDashboard from './RankingDashboard';
import KeywordDetail from './KeywordDetail';
import RequestDetail from './RequestDetail';
import { formatWhen } from '../../utils/sheetFormat';
import '../reports/TaskReportPanel.css';
import '../reports/SheetActivityPanel.css';
import './SheetsPanel.css';

/**
 * Sheets -> Sheets: registered Google Sheets and the content requests in
 * them (user input vs Claude's response). Backend: routers/sheets_router.py.
 * The section needs the "Sheets" Section Access grant; which sheets show and
 * what each person may do with them (Open / Open in Google Sheets / Settings)
 * is set per sheet in Admin Queue -> Sheet Access. Adding a sheet needs the
 * "Add Sheets" grant. The server enforces all of it; this only hides buttons.
 */
const perms = (s) => s?.permissions || {};

// "8m ago" on the card; the exact time stays in the tooltip.
const sinceLabel = (iso) => {
  const t = Date.parse(iso || '');
  if (!Number.isFinite(t)) return formatWhen(iso);
  const minutes = Math.max(0, Math.round((Date.now() - t) / 60000));
  if (minutes < 1) return 'Just now';
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  return days < 30 ? `${days}d ago` : formatWhen(iso);
};
export default function SheetsPanel({ isOpen, onClose, onMinimizedChange, onActivate }) {
  const [isMinimized, setIsMinimized] = useState(false);
  const [isMaximized, setIsMaximized] = useState(isMobileViewport);
  const minimizedWindowStyle = useMinimizedWindowStack('sheets-panel', isOpen && isMinimized);

  const [sheets, setSheets] = useState([]);
  const [isAdmin, setIsAdmin] = useState(false);
  const [canAdd, setCanAdd] = useState(false);
  const [view, setView] = useState({ mode: 'list' });
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const loadSheets = useCallback(async () => {
    setLoading(true);
    try {
      const d = await sheetsAPI.list();
      setSheets(d.sheets || []);
      setIsAdmin(Boolean(d.isAdmin));
      setCanAdd(Boolean(d.canAdd));
      setError('');
    } catch (err) {
      setError(err?.response?.data?.detail || 'Could not load sheets.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { if (isOpen) loadSheets(); }, [isOpen, loadSheets]);

  useEffect(() => { onMinimizedChange?.(isOpen && isMinimized); }, [isMinimized, isOpen, onMinimizedChange]);
  useEffect(() => {
    if (!isOpen) { setIsMinimized(false); setIsMaximized(false); setView({ mode: 'list' }); }
    else setIsMaximized(isMobileViewport());
  }, [isOpen]);

  const handleToggleMinimize = () => {
    if (isMinimized) { onActivate?.(); setIsMinimized(false); return; }
    setIsMinimized(true);
  };
  const handleToggleMaximize = () => {
    if (isMinimized) { onActivate?.(); setIsMinimized(false); return; }
    setIsMaximized((p) => !p);
  };

  if (!isOpen) return null;

  const current = sheets.find((s) => s.id === view.sheetId);

  let body;
  if (view.mode === 'add' && canAdd) {
    body = <SheetSetup isAdmin={isAdmin} onCancel={() => setView({ mode: 'list' })}
      onSaved={async (s) => { await loadSheets(); setView({ mode: 'sheet', sheetId: s.id }); }} />;
  } else if (view.mode === 'settings' && current && perms(current).settings) {
    body = <SheetSetup sheet={current} isAdmin={isAdmin} onCancel={() => setView({ mode: 'sheet', sheetId: current.id })}
      onSaved={async () => { await loadSheets(); setView({ mode: 'sheet', sheetId: current.id }); }}
      onDeleted={async () => { await loadSheets(); setView({ mode: 'list' }); }} />;
  } else if (view.mode === 'keyword' && current && perms(current).open) {
    body = <KeywordDetail sheetId={current.id} keywordId={view.keywordId} onBack={() => setView({ mode: 'sheet', sheetId: current.id })} />;
  } else if (view.mode === 'sheet' && current && perms(current).open && current.sheetType === 'keyword_ranking') {
    body = <RankingDashboard sheet={current} active={!isMinimized}
      onSettings={() => setView({ mode: 'settings', sheetId: current.id })}
      onOpenKeyword={(keywordId) => setView({ mode: 'keyword', sheetId: current.id, keywordId })} />;
  } else if (view.mode === 'request' && current && perms(current).open) {
    body = <RequestDetail sheetId={current.id} requestId={view.requestId} onBack={() => setView({ mode: 'sheet', sheetId: current.id })} />;
  } else if (view.mode === 'sheet' && current && perms(current).open) {
    body = <SheetDashboard sheet={current} active={!isMinimized}
      onSettings={() => setView({ mode: 'settings', sheetId: current.id })}
      onOpenRequest={(requestId) => setView({ mode: 'request', sheetId: current.id, requestId })} />;
  } else {
    body = (
      <>
        <div className="shs-list-head">
          <p className="trp-hint">
            Registered Google Sheets. Content sheets show each request: what a person entered and what Claude sent
            back. Keyword ranking sheets show each keyword's position and AI Overview history, and who added it.
          </p>
          {canAdd && <button type="button" className="trp-generate-btn" onClick={() => setView({ mode: 'add' })}>Add a sheet</button>}
        </div>
        {error && <div className="trp-error" role="alert">{error}</div>}
        {!loading && sheets.length === 0 && (
          <div className="trp-empty">{canAdd ? 'No sheets yet. Add one with its Google Sheets link.' : 'No sheets have been shared with you yet. Ask an admin.'}</div>
        )}
        <div className="shl-grid">
          {sheets.map((s) => {
            const isRanking = s.sheetType === 'keyword_ranking';
            const trackedTabs = (s.tabs || []).filter((t) => t.tracked).map((t) => t.name);
            const shownTabs = trackedTabs.slice(0, 4);
            const hasError = Boolean(s.lastPollError);
            const p = perms(s);
            return (
              <article key={s.id} className={`shl-card${isRanking ? ' is-ranking' : ''}${s.isActive ? '' : ' is-paused'}`}>
                <header className="shl-head">
                  <span className="shl-icon" aria-hidden="true">
                    {isRanking ? (
                      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 20V10M10 20V4M16 20v-7M22 20H2" /></svg>
                    ) : (
                      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="4" y="3" width="16" height="18" rx="2" /><path d="M4 9h16M4 15h16M10 3v18" /></svg>
                    )}
                  </span>
                  <span className="shl-titles">
                    <h3 title={s.name}>{s.name}</h3>
                    <span className="shl-meta">
                      <span className="shl-type">{isRanking ? 'Keyword ranking' : 'Content workflow'}</span>
                      <span className={`shl-state${s.isActive ? (hasError ? ' is-error' : '') : ' is-paused'}`}>
                        <span className="shl-state-dot" aria-hidden="true" />
                        {!s.isActive ? 'Paused' : hasError ? 'Read failed' : 'Live'}
                      </span>
                    </span>
                  </span>
                </header>

                <div className="shl-tabs" title={trackedTabs.join(' · ')}>
                  {shownTabs.length ? shownTabs.map((name) => <span key={name} className="shl-tab">{name}</span>) : (
                    <span className="shl-tab is-empty">No tabs tracked</span>
                  )}
                  {trackedTabs.length > shownTabs.length && (
                    <span className="shl-tab is-more">+{trackedTabs.length - shownTabs.length}</span>
                  )}
                </div>

                <dl className="shl-stats">
                  <div>
                    <dt>{isRanking ? 'Sites' : 'Requests'}</dt>
                    <dd>{isRanking ? trackedTabs.length : (s.requestCount ?? 0)}</dd>
                  </div>
                  <div>
                    <dt>Last read</dt>
                    <dd title={s.lastPolledAt ? formatWhen(s.lastPolledAt) : undefined}>
                      {s.lastPolledAt ? sinceLabel(s.lastPolledAt) : 'Never'}
                    </dd>
                  </div>
                </dl>

                {hasError && <p className="shl-error" title={s.lastPollError}>{s.lastPollError}</p>}

                <footer className="shl-actions">
                  {p.open && (
                    <button type="button" className="shl-btn is-primary" onClick={() => setView({ mode: 'sheet', sheetId: s.id })}>
                      Open
                    </button>
                  )}
                  {p.openInGoogle && s.openUrl && (
                    <a className="shl-btn" href={safeHref(s.openUrl)} target="_blank" rel="noopener noreferrer" title="Open in Google Sheets">
                      Google Sheets
                      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M14 4h6v6M10 14L20 4M20 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h5" /></svg>
                    </a>
                  )}
                  {p.settings && (
                    <button
                      type="button"
                      className="shl-btn is-icon"
                      onClick={() => setView({ mode: 'settings', sheetId: s.id })}
                      title="Sheet settings"
                      aria-label={`Settings for ${s.name}`}
                    >
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z" /></svg>
                    </button>
                  )}
                  {!p.open && !p.openInGoogle && !p.settings && (
                    <span className="shl-none">No actions allowed on this sheet. Ask an admin.</span>
                  )}
                </footer>
              </article>
            );
          })}
        </div>
      </>
    );
  }

  return (
    <>
      <div className={`trp-overlay ${isMinimized ? 'disabled' : ''}`} onClick={!isMinimized ? onClose : undefined} />
      <div
        className={`trp-panel shs-panel ${isMinimized ? 'minimized' : ''} ${isMaximized ? 'maximized' : ''}`}
        style={minimizedWindowStyle || undefined}
        onClick={isMinimized ? handleToggleMinimize : undefined}
        role="dialog"
        aria-modal="true"
        aria-label="Sheets"
      >
        <div className="trp-header">
          <div className="trp-brand">
            <span className="trp-brand-mark" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <rect x="4" y="2" width="16" height="20" rx="2" /><line x1="8" y1="7" x2="16" y2="7" /><line x1="8" y1="12" x2="16" y2="12" /><line x1="8" y1="17" x2="12" y2="17" />
              </svg>
            </span>
            <h2 className="trp-title">
              {view.mode !== 'list'
                ? <button type="button" className="shs-crumb" onClick={() => setView({ mode: 'list' })}>Sheets</button>
                : 'Sheets'}
              {current && view.mode !== 'list' && <span className="shs-muted"> / {current.name}</span>}
            </h2>
          </div>
          <div className="trp-header-spacer" />
          <WindowControls isMinimized={isMinimized} isMaximized={isMaximized}
            onMinimize={handleToggleMinimize} onMaximize={handleToggleMaximize} onClose={onClose} />
        </div>
        {!isMinimized && <div className="trp-body">{body}</div>}
      </div>
    </>
  );
}
