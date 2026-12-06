import { weekdaysText } from './telegramOptions';
import './TelegramAlerts.css';

/**
 * The strip at the top of Tool Renewals: is Telegram alerting on, who gets
 * it, when, and whether the last check worked. Opens the settings dialog.
 */
export default function TelegramAlertsBar({ data, error, notice, onOpen, onDismissNotice }) {
  if (!data) {
    return error ? (
      <div className="tga-bar tga-bar--warn">
        <span className="tga-bar-icon" aria-hidden="true">✈</span>
        <div className="tga-bar-text"><strong>Telegram alerts</strong><small>{error}</small></div>
      </div>
    ) : null;
  }

  const groups = data.groups.filter((g) => g.enabled && !g.removed).length;
  const people = data.people.filter((p) => p.enabled && p.linked && p.isActive).length;
  const waiting = data.people.filter((p) => p.enabled && !p.linked).length;
  const receivers = groups + people;

  let tone = 'off';
  let state = 'Not set up';
  let detail = 'Get renewal and credit alerts in a Telegram group or a personal chat.';
  if (data.configured && !data.verified) {
    tone = 'warn';
    state = 'Connecting';
    detail = 'Token saved. Telegram is slow for this bot right now; RMW eye finishes connecting by itself in the background.';
  } else if (data.configured && !data.enabled) {
    state = 'Off';
    detail = `@${data.botUsername} connected · ${receivers ? `${receivers} receiver${receivers === 1 ? '' : 's'} ready` : 'no receivers yet'}`;
  } else if (data.configured && data.enabled) {
    tone = receivers ? 'on' : 'warn';
    state = 'On';
    const parts = [];
    parts.push(receivers
      ? [groups && `${groups} group${groups === 1 ? '' : 's'}`, people && `${people} ${people === 1 ? 'person' : 'people'}`].filter(Boolean).join(' · ')
      : 'No one receives them yet');
    if (data.digestEnabled) parts.push(`digest ${data.digestTime} IST, ${weekdaysText(data.digestDays)}`);
    if (data.instantAlerts) parts.push(`instant alerts ${data.instantFrom}–${data.instantUntil}`);
    if (data.mutedAccounts.length) parts.push(`${data.mutedAccounts.length} muted`);
    detail = parts.join(' · ');
  }
  if (data.lastError) tone = 'warn';

  return (
    <div className={`tga-bar tga-bar--${tone}`}>
      <span className="tga-bar-icon" aria-hidden="true">✈</span>
      <div className="tga-bar-text">
        <strong>
          Telegram alerts <span className={`tga-pill tga-pill--${tone}`}>{state}</span>
        </strong>
        <small>{detail}</small>
        {waiting > 0 && data.enabled && (
          <small className="tga-bar-hint">{waiting} {waiting === 1 ? 'person hasn’t' : 'people haven’t'} pressed Start yet</small>
        )}
        {data.lastError && <small className="tga-bar-error">Last check failed: {data.lastError}</small>}
        {notice && (
          <small className="tga-bar-notice" role="status">
            {notice}{' '}
            <button type="button" className="tga-linkbtn" onClick={onDismissNotice} aria-label="Dismiss">✕</button>
          </small>
        )}
      </div>
      <div className="tga-bar-actions">
        {data.configured && (
          <button type="button" className="tga-btn" onClick={() => onOpen('preview')}>Preview</button>
        )}
        <button type="button" className="tga-btn tga-btn--primary" onClick={() => onOpen(data.configured ? 'overview' : 'connection')}>
          {data.configured ? 'Settings' : 'Set up'}
        </button>
      </div>
    </div>
  );
}
