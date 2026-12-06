import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import DeveloperConsole from './DeveloperConsole';
import JsonViewer from './JsonViewer';
import {
  copyTextToClipboard,
  formatAbsoluteTime,
  formatCount,
  formatRelativeTime,
  getConversationHealthMeta,
} from './chatgptCaptureUtils';
import './ConversationInsightsPanel.css';

import { safeHref } from '../../../../../../utils/safeUrl';
/**
 * Right-hand column of ChatGptConversationDetailDrawer: everything about the
 * conversation that isn't the transcript itself.
 *
 * Replaces the old flat "label / value" list with a scannable layout:
 *   1. Summary card  - capture status, owner, model, one-click actions
 *   2. Coverage      - responses captured vs prompts sent (spots gaps fast)
 *   3. Stat tiles    - prompts / responses / images / files
 *   4. Timeline      - started, last activity, how long it ran
 *   5. Identifiers   - conversation id + link, copyable
 *   6. Collapsibles  - Developer Console, raw record (mounted on first open)
 *
 * Styling uses only the dashboard's theme tokens (emerald primary, amber
 * accent, feedback colours) so it follows light/dark mode automatically.
 */

const CHATGPT_URL_RE = /^https:\/\/(chatgpt\.com|chat\.openai\.com)\//i;

function Icon({ name, size = 16 }) {
  const common = {
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.8,
    strokeLinecap: 'round',
    strokeLinejoin: 'round',
    'aria-hidden': true,
    focusable: 'false',
  };
  switch (name) {
    case 'prompt':
      return <svg {...common}><path d="M21 15a2 2 0 0 1-2 2H8l-4 4V5a2 2 0 0 1 2-2h13a2 2 0 0 1 2 2z" /></svg>;
    case 'response':
      return <svg {...common}><path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9z" /><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z" /></svg>;
    case 'image':
      return <svg {...common}><rect x="3" y="3" width="18" height="18" rx="3" /><circle cx="8.5" cy="8.5" r="1.6" /><path d="M21 15l-5-5L5 21" /></svg>;
    case 'file':
      return <svg {...common}><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" /></svg>;
    case 'external':
      return <svg {...common}><path d="M14 4h6v6" /><path d="M10 14L20 4" /><path d="M20 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1h5" /></svg>;
    case 'link':
      return <svg {...common}><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7" /><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7" /></svg>;
    case 'copy':
      return <svg {...common}><rect x="9" y="9" width="12" height="12" rx="2" /><path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1" /></svg>;
    case 'check':
      return <svg {...common}><path d="M5 12.5l4.5 4.5L19 7.5" /></svg>;
    case 'chevron':
      return <svg {...common}><path d="M6 9l6 6 6-6" /></svg>;
    case 'terminal':
      return <svg {...common}><rect x="3" y="4" width="18" height="16" rx="2" /><path d="M7 9l3 3-3 3" /><path d="M13 15h4" /></svg>;
    case 'braces':
      return <svg {...common}><path d="M8 3H7a2 2 0 0 0-2 2v4a2 2 0 0 1-2 2 2 2 0 0 1 2 2v4a2 2 0 0 0 2 2h1" /><path d="M16 3h1a2 2 0 0 1 2 2v4a2 2 0 0 0 2 2 2 2 0 0 0-2 2v4a2 2 0 0 1-2 2h-1" /></svg>;
    case 'cpu':
      return <svg {...common}><rect x="6" y="6" width="12" height="12" rx="2" /><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4" /></svg>;
    default:
      return null;
  }
}

function initialsOf(name) {
  const parts = `${name || ''}`.trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return '?';
  return (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
}

function formatSpan(fromIso, toIso) {
  const from = Date.parse(fromIso || '');
  const to = Date.parse(toIso || '');
  if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) return null;
  const minutes = Math.round((to - from) / 60000);
  if (minutes < 1) return 'under a minute';
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ${minutes % 60}m`;
  const days = Math.floor(hours / 24);
  return `${days}d ${hours % 24}h`;
}

// The real link lives on the capture events (conversation_opened/created),
// including project / custom-GPT paths like /g/g-p-.../c/<id> - a bare
// /c/<id> link 404s for those. Fall back to /c/<id> only when no event has it.
function resolveConversationUrl(events, conversationId) {
  for (let i = (events || []).length - 1; i >= 0; i -= 1) {
    const url = events[i]?.payload?.url;
    if (typeof url === 'string' && CHATGPT_URL_RE.test(url) && (!conversationId || url.includes(conversationId))) {
      return url;
    }
  }
  return conversationId ? `https://chatgpt.com/c/${conversationId}` : null;
}

function useCopyFeedback() {
  const [copiedKey, setCopiedKey] = useState(null);
  const timerRef = useRef(null);
  useEffect(() => () => window.clearTimeout(timerRef.current), []);
  const copy = async (key, value) => {
    if (!value) return;
    const ok = await copyTextToClipboard(String(value));
    if (!ok) return;
    setCopiedKey(key);
    window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopiedKey(null), 1500);
  };
  return { copiedKey, copy };
}

// The panel is sticky inside the drawer's scroll area; cap its height to
// that area's visible height (minus its padding) so the panel scrolls on its
// own instead of being cut off at the bottom. The drawer lives inside the
// Workspace modal, so the window height alone doesn't say how tall that is.
function useFitToScrollParent(ref, remountKey) {
  useLayoutEffect(() => {
    const panel = ref.current;
    if (!panel) return undefined;
    let parent = panel.parentElement;
    while (parent && parent !== document.body) {
      const { overflowY } = window.getComputedStyle(parent);
      if (overflowY === 'auto' || overflowY === 'scroll') break;
      parent = parent.parentElement;
    }
    if (!parent || parent === document.body) return undefined;
    const apply = () => {
      const style = window.getComputedStyle(parent);
      const available = parent.clientHeight - parseFloat(style.paddingTop || '0') - parseFloat(style.paddingBottom || '0');
      if (available > 200) panel.style.setProperty('--cip-max-height', `${Math.floor(available)}px`);
    };
    apply();
    const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(apply) : null;
    observer?.observe(parent);
    window.addEventListener('resize', apply);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', apply);
    };
  }, [ref, remountKey]);
}

function Section({ title, icon, meta, defaultOpen = false, children }) {
  const [open, setOpen] = useState(defaultOpen);
  // Mount the (potentially heavy) body only once it has been opened.
  const [everOpened, setEverOpened] = useState(defaultOpen);
  const toggle = () => {
    setOpen((prev) => {
      if (!prev) setEverOpened(true);
      return !prev;
    });
  };
  return (
    <div className={`cip-section${open ? ' is-open' : ''}`}>
      <button type="button" className="cip-section-toggle" onClick={toggle} aria-expanded={open}>
        <span className="cip-section-icon"><Icon name={icon} /></span>
        <span className="cip-section-title">{title}</span>
        {meta != null && <span className="cip-section-meta">{meta}</span>}
        <span className="cip-section-chevron"><Icon name="chevron" size={14} /></span>
      </button>
      <div className="cip-section-body" hidden={!open}>{everOpened ? children : null}</div>
    </div>
  );
}

export default function ConversationInsightsPanel({ conversationId, header, detail, events, media, loading }) {
  const { copiedKey, copy } = useCopyFeedback();
  const panelRef = useRef(null);
  const showSkeleton = Boolean(loading && !header);
  useFitToScrollParent(panelRef, showSkeleton);

  const healthMeta = header ? getConversationHealthMeta(header.captureHealth) : null;
  const tone = healthMeta?.tone || 'muted';
  const conversationUrl = useMemo(() => resolveConversationUrl(events, conversationId), [events, conversationId]);

  const prompts = Number(header?.promptsCount ?? 0);
  const responses = Number(header?.responsesCount ?? 0);
  const coverage = prompts > 0 ? Math.min(100, Math.round((responses / prompts) * 100)) : null;
  const missing = Math.max(0, prompts - responses);
  const coverageTone = coverage === null ? 'muted' : coverage >= 100 ? 'success' : coverage >= 60 ? 'warning' : 'error';
  const span = formatSpan(header?.createdAt, header?.lastActivityAt);

  const stats = [
    { key: 'prompts', label: 'Prompts', icon: 'prompt', value: prompts },
    { key: 'responses', label: 'Responses', icon: 'response', value: responses },
    { key: 'images', label: 'Images', icon: 'image', value: header?.imagesCount ?? 0 },
    { key: 'files', label: 'Files', icon: 'file', value: header?.filesCount ?? 0 },
  ];

  if (showSkeleton) {
    return (
      <aside ref={panelRef} className="cip-panel" aria-label="Conversation details" aria-busy="true">
        <div className="cip-card cip-skeleton" style={{ height: 168 }} />
        <div className="cip-card cip-skeleton" style={{ height: 72 }} />
        <div className="cip-stats">
          {stats.map((stat) => <div key={stat.key} className="cip-stat cip-skeleton" />)}
        </div>
        <div className="cip-card cip-skeleton" style={{ height: 120 }} />
      </aside>
    );
  }

  return (
    <aside ref={panelRef} className="cip-panel" aria-label="Conversation details">
      {/* 1. Summary */}
      <section className="cip-card cip-hero">
        <div className="cip-hero-top">
          <span className={`cip-status tone-${tone}`}>
            <span className="cip-status-dot" aria-hidden="true" />
            {healthMeta?.label || 'Unknown'}
          </span>
          {header?.model && (
            <span className="cip-model" title="Model">
              <Icon name="cpu" size={13} />
              {header.model}
            </span>
          )}
        </div>

        <div className="cip-owner">
          <span className="cip-avatar" aria-hidden="true">{initialsOf(header?.ownerName)}</span>
          <span className="cip-owner-text">
            <span className="cip-eyebrow">Owner</span>
            <span className="cip-owner-name">{header?.ownerName || 'Unattributed'}</span>
          </span>
        </div>

        <div className="cip-actions">
          {conversationUrl && (
            <a className="cip-btn cip-btn-primary" href={safeHref(conversationUrl)} target="_blank" rel="noreferrer noopener">
              <Icon name="external" size={15} />
              Open in ChatGPT
            </a>
          )}
          <button
            type="button"
            className="cip-btn cip-btn-icon"
            onClick={() => copy('url', conversationUrl)}
            disabled={!conversationUrl}
            title="Copy conversation link"
            aria-label="Copy conversation link"
          >
            <Icon name={copiedKey === 'url' ? 'check' : 'link'} size={15} />
          </button>
          <button
            type="button"
            className="cip-btn cip-btn-icon"
            onClick={() => copy('id', conversationId)}
            disabled={!conversationId}
            title="Copy conversation ID"
            aria-label="Copy conversation ID"
          >
            <Icon name={copiedKey === 'id' ? 'check' : 'copy'} size={15} />
          </button>
        </div>
        <span className="cip-sr-only" aria-live="polite">
          {copiedKey === 'url' ? 'Conversation link copied' : copiedKey === 'id' ? 'Conversation ID copied' : ''}
        </span>
      </section>

      {/* 2. Coverage */}
      {coverage !== null && (
        <section className={`cip-card cip-coverage tone-${coverageTone}`}>
          <div className="cip-coverage-head">
            <span className="cip-eyebrow">Capture coverage</span>
            <span className="cip-coverage-value">{coverage}%</span>
          </div>
          <div
            className="cip-meter"
            role="meter"
            aria-label="Responses captured per prompt"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={coverage}
          >
            <span className="cip-meter-fill" style={{ width: `${coverage}%` }} />
          </div>
          <p className="cip-coverage-note">
            {missing > 0
              ? `${missing} ${missing === 1 ? 'response' : 'responses'} not captured yet`
              : `All ${formatCount(responses)} ${responses === 1 ? 'response' : 'responses'} captured`}
          </p>
        </section>
      )}

      {/* 3. Stats */}
      <div className="cip-stats">
        {stats.map((stat) => (
          <div key={stat.key} className={`cip-stat${Number(stat.value) > 0 ? '' : ' is-empty'}`}>
            <span className="cip-stat-icon"><Icon name={stat.icon} size={15} /></span>
            <span className="cip-stat-value">{formatCount(stat.value)}</span>
            <span className="cip-stat-label">{stat.label}</span>
          </div>
        ))}
      </div>

      {/* 4. Timeline */}
      <section className="cip-card">
        <div className="cip-card-head">
          <span className="cip-eyebrow">Activity</span>
          {span && <span className="cip-pill">Active {span}</span>}
        </div>
        <ol className="cip-timeline">
          <li>
            <span className="cip-timeline-dot" aria-hidden="true" />
            <span className="cip-timeline-label">First seen</span>
            <span className="cip-timeline-value" title={header?.createdAt ? formatAbsoluteTime(header.createdAt) : undefined}>
              {header?.createdAt ? formatRelativeTime(header.createdAt) : '—'}
            </span>
            {header?.createdAt && <span className="cip-timeline-sub">{formatAbsoluteTime(header.createdAt)}</span>}
          </li>
          <li>
            <span className="cip-timeline-dot is-latest" aria-hidden="true" />
            <span className="cip-timeline-label">Last activity</span>
            <span className="cip-timeline-value" title={header?.lastActivityAt ? formatAbsoluteTime(header.lastActivityAt) : undefined}>
              {header?.lastActivityAt ? formatRelativeTime(header.lastActivityAt) : '—'}
            </span>
            {header?.lastActivityAt && <span className="cip-timeline-sub">{formatAbsoluteTime(header.lastActivityAt)}</span>}
          </li>
        </ol>
        <div className="cip-footnote">{formatCount(header?.eventCount ?? 0)} capture events recorded</div>
      </section>

      {/* 5. Identifiers */}
      <section className="cip-card">
        <span className="cip-eyebrow">Conversation ID</span>
        <button
          type="button"
          className="cip-id"
          onClick={() => copy('id', conversationId)}
          disabled={!conversationId}
          title="Click to copy"
        >
          <code>{conversationId || '—'}</code>
          <span className="cip-id-action">
            <Icon name={copiedKey === 'id' ? 'check' : 'copy'} size={14} />
            {copiedKey === 'id' ? 'Copied' : 'Copy'}
          </span>
        </button>
        {conversationUrl && (
          <a className="cip-url" href={safeHref(conversationUrl)} target="_blank" rel="noreferrer noopener" title={conversationUrl}>
            {conversationUrl.replace(/^https:\/\//, '')}
          </a>
        )}
      </section>

      {/* 6. Developer tools */}
      <div className="cip-sections">
        <Section title="Developer Console" icon="terminal" meta={`${formatCount((events || []).length)} events`}>
          <DeveloperConsole
            events={events}
            media={media}
            detail={detail}
            loading={loading && !(events || []).length}
            error=""
          />
        </Section>
        {header && (
          <Section title="Raw conversation record" icon="braces" meta="JSON">
            <JsonViewer data={header} label="Conversation record" />
          </Section>
        )}
      </div>
    </aside>
  );
}
