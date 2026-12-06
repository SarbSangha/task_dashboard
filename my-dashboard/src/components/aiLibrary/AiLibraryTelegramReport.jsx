import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { telegramAlertsAPI } from '../../services/telegramAlertsAPI';
import { useDebouncedValue } from '../../hooks/useDebouncedValue';
import { apiErrorText } from './aiLibraryDownload';
import './AiLibraryTelegramReport.css';

/*
 * Admin-only: the AI Library uploads report the Telegram bot sends once a day -
 * when it goes, which period it covers, what it shows, who is expected to upload,
 * which clients count and which chats get it. Backend: /api/telegram-alerts/uploads-report
 * (services/telegram_alerts.py uploads_report_config / build_uploads_report).
 */

const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const INCLUDE_GROUPS = [
  {
    title: 'Summary',
    items: [{ key: 'totals', label: 'Totals line', hint: 'Files, size and number of uploaders' }],
  },
  {
    title: 'Who uploaded',
    items: [
      { key: 'people', label: 'List of people who uploaded' },
      { key: 'peopleFiles', label: 'Number of files', parent: 'people' },
      { key: 'peopleSize', label: 'Size', parent: 'people' },
      { key: 'peopleClients', label: 'Their clients', parent: 'people' },
      { key: 'fileNames', label: 'File names', parent: 'people' },
    ],
  },
  {
    title: 'By client',
    items: [
      { key: 'clients', label: 'List of clients' },
      { key: 'clientFiles', label: 'Number of files', parent: 'clients' },
      { key: 'clientSize', label: 'Size', parent: 'clients' },
      { key: 'clientPeople', label: 'Number of people', parent: 'clients' },
    ],
  },
  {
    title: 'Who did not upload',
    items: [{ key: 'missing', label: 'List of people who did not upload' }],
  },
];

const sameJson = (a, b) => JSON.stringify(a) === JSON.stringify(b);

function Checklist({ items, selected, onChange, render, empty, searchPlaceholder }) {
  const [q, setQ] = useState('');
  const shown = useMemo(() => {
    const term = q.trim().toLowerCase();
    return term ? items.filter((i) => `${i.label} ${i.sub || ''}`.toLowerCase().includes(term)) : items;
  }, [items, q]);
  const set = new Set(selected.map(String));
  const toggle = (id) => {
    const key = String(id);
    onChange(set.has(key) ? selected.filter((v) => String(v) !== key) : [...selected, id]);
  };
  if (!items.length) return <p className="ailtr-hint">{empty}</p>;
  return (
    <div className="ailtr-checklist">
      {items.length > 8 && (
        <input type="search" className="ailtr-input ailtr-search" placeholder={searchPlaceholder || 'Search…'}
          value={q} onChange={(e) => setQ(e.target.value)} />
      )}
      <div className="ailtr-checklist-actions">
        <button type="button" className="ailtr-link" onClick={() => onChange(Array.from(new Set([...selected, ...shown.map((i) => i.id)])))}>Select all{q ? ' shown' : ''}</button>
        <button type="button" className="ailtr-link" onClick={() => onChange(selected.filter((v) => !shown.some((i) => String(i.id) === String(v))))}>Clear{q ? ' shown' : ''}</button>
        <span className="ailtr-muted">{selected.length} selected</span>
      </div>
      <div className="ailtr-checklist-items">
        {shown.map((item) => (
          <label key={item.id} className="ailtr-check">
            <input type="checkbox" checked={set.has(String(item.id))} onChange={() => toggle(item.id)} />
            <span>{render ? render(item) : item.label}</span>
          </label>
        ))}
      </div>
    </div>
  );
}

export default function AiLibraryTelegramReport({ isOpen }) {
  const [data, setData] = useState(null);
  const [draft, setDraft] = useState(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [preview, setPreview] = useState(null);
  const [testChat, setTestChat] = useState('');
  const previewReq = useRef(0);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await telegramAlertsAPI.uploadsReport();
      setData(res);
      setDraft(res.config);
      setPreview({ text: res.preview, window: res.nowWindow });
      setError('');
    } catch (err) {
      setError(apiErrorText(err, 'Could not load the Telegram report settings.'));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { if (isOpen) load(); }, [isOpen, load]);

  const dirty = !!(data && draft && !sameJson(data.config, draft));
  const debouncedDraft = useDebouncedValue(draft, 500);

  // Live preview of the unsaved settings.
  useEffect(() => {
    if (!debouncedDraft || !data) return;
    if (sameJson(debouncedDraft, data.config) && preview?.text === data.preview) return;
    const id = ++previewReq.current;
    telegramAlertsAPI.previewUploadsReport(debouncedDraft)
      .then((res) => { if (previewReq.current === id) setPreview(res); })
      .catch(() => { /* the preview is a convenience; Save reports real errors */ });
  }, [debouncedDraft]); // eslint-disable-line react-hooks/exhaustive-deps

  const update = (patch) => { setDraft((d) => ({ ...d, ...patch })); setNotice(''); };
  const setInclude = (key, value) => update({ include: { ...draft.include, [key]: value } });

  const save = async () => {
    setBusy('save');
    try {
      const res = await telegramAlertsAPI.saveUploadsReport(draft);
      setData(res);
      setDraft(res.config);
      setNotice('Saved.');
      setError('');
    } catch (err) {
      setError(apiErrorText(err, 'Could not save the settings.'));
    } finally {
      setBusy('');
    }
  };

  const send = async () => {
    setBusy('send');
    try {
      const res = await telegramAlertsAPI.sendUploadsReport(testChat || null);
      const ok = (res?.sent || []).filter((e) => e.ok).length;
      const failed = (res?.sent || []).length - ok;
      setNotice(`Report sent to ${ok} chat${ok === 1 ? '' : 's'}${failed ? `, ${failed} failed` : ''}.`);
      if (res?.data) setData(res.data);
      setError('');
    } catch (err) {
      setError(apiErrorText(err, 'Could not send the report.'));
    } finally {
      setBusy('');
    }
  };

  if (!draft) {
    return (
      <section className="ailtr">
        {error ? <div className="ailtr-alert" role="alert">{error}</div> : <p className="ailtr-hint">{loading ? 'Loading…' : ''}</p>}
      </section>
    );
  }

  const accessPeople = data.users.filter((u) => u.hasAccess);
  const recipients = draft.recipients === 'selected'
    ? data.chats.filter((c) => draft.chatIds.map(String).includes(String(c.chatId)))
    : data.chats.filter((c) => c.getsEverything);

  return (
    <section className="ailtr">
      <div className="ailtr-head">
        <div>
          <h3>Telegram report</h3>
          <p>
            A daily message from {data.botUsername ? `@${data.botUsername}` : 'the Telegram bot'}: who uploaded, how much, for which client, and who did not.
            {data.lastSentDate ? ` Last sent ${data.lastSentDate}.` : ''}
          </p>
        </div>
        <div className="ailtr-head-actions">
          <button type="button" className="ail-secondary-btn" onClick={() => setDraft(data.config)} disabled={!dirty || !!busy}>Undo changes</button>
          <button type="button" className="ailtr-primary" onClick={save} disabled={!dirty || !!busy}>{busy === 'save' ? 'Saving…' : 'Save'}</button>
        </div>
      </div>

      {!data.botReady && (
        <div className="ailtr-alert ailtr-alert--warn">
          The Telegram bot is not connected or alerts are off. Set it up in Admin Queue → Tool Renewals → Telegram alerts.
        </div>
      )}
      {error && <div className="ailtr-alert" role="alert">{error}</div>}
      {notice && <div className="ailtr-notice" role="status">{notice}</div>}

      <div className="ailtr-grid">
        <div className="ailtr-col">
          <div className="ailtr-card">
            <h4>When</h4>
            <label className="ailtr-switch">
              <input type="checkbox" checked={draft.enabled} onChange={(e) => update({ enabled: e.target.checked })} />
              <span>{draft.enabled ? 'Send the report every day it is scheduled' : 'Report is off'}</span>
            </label>
            <div className="ailtr-row">
              <label className="ailtr-field">
                <span>Send at (IST)</span>
                <input type="time" className="ailtr-input" value={draft.time} disabled={!draft.enabled}
                  onChange={(e) => update({ time: e.target.value || draft.time })} />
              </label>
            </div>
            <div className="ailtr-field">
              <span>On these days</span>
              <div className="ailtr-chips">
                {WEEKDAYS.map((label, day) => {
                  const on = draft.days.includes(day);
                  return (
                    <button key={label} type="button" className={`aila-chip${on ? ' is-on' : ''}`} disabled={!draft.enabled}
                      onClick={() => update({ days: on ? draft.days.filter((d) => d !== day) : [...draft.days, day].sort() })}>
                      {label}
                    </button>
                  );
                })}
              </div>
              <div className="ailtr-checklist-actions">
                <button type="button" className="ailtr-link" onClick={() => update({ days: [0, 1, 2, 3, 4] })}>Mon–Fri</button>
                <button type="button" className="ailtr-link" onClick={() => update({ days: [0, 1, 2, 3, 4, 5] })}>Mon–Sat</button>
                <button type="button" className="ailtr-link" onClick={() => update({ days: [0, 1, 2, 3, 4, 5, 6] })}>Every day</button>
              </div>
            </div>
          </div>

          <div className="ailtr-card">
            <h4>Report covers</h4>
            <div className="ailtr-row">
              <label className="ailtr-field">
                <span>Period</span>
                <select className="ailtr-input" value={draft.period} onChange={(e) => update({ period: e.target.value })}>
                  {data.periods.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
                </select>
              </label>
              {draft.period === 'window' && (
                <label className="ailtr-field">
                  <span>From (IST)</span>
                  <input type="time" className="ailtr-input" value={draft.windowFrom}
                    onChange={(e) => update({ windowFrom: e.target.value || draft.windowFrom })} />
                </label>
              )}
            </div>
            <p className="ailtr-hint">
              {draft.period === 'window' && `Uploads from ${draft.windowFrom} until the report is sent (${draft.time}).`}
              {draft.period === 'today' && 'Everything uploaded since midnight, up to the moment the report is sent.'}
              {draft.period === 'yesterday' && 'The whole previous day. Useful for a morning report.'}
              {draft.period === 'since_last' && 'Everything since the previous scheduled report was sent.'}
              {draft.period === 'this_week' && 'From Monday 00:00 until the report is sent.'}
              {draft.period === 'last_7_days' && 'The last 7 days including today.'}
              {draft.period === 'this_month' && 'From the 1st of the month until the report is sent.'}
              {draft.period === 'last_30_days' && 'The last 30 days including today.'}
              {preview?.window?.label ? ` Right now that would be: ${preview.window.label}.` : ''}
            </p>
          </div>

          <div className="ailtr-card">
            <h4>What it shows</h4>
            <label className="ailtr-field">
              <span>Title</span>
              <input type="text" className="ailtr-input" maxLength={80} value={draft.title}
                onChange={(e) => update({ title: e.target.value })} />
            </label>
            {INCLUDE_GROUPS.map((group) => (
              <div key={group.title} className="ailtr-include-group">
                <strong>{group.title}</strong>
                {group.items.map((item) => (
                  <label key={item.key} className={`ailtr-check${item.parent ? ' is-sub' : ''}`}>
                    <input type="checkbox" checked={!!draft.include[item.key]}
                      disabled={item.parent ? !draft.include[item.parent] : false}
                      onChange={(e) => setInclude(item.key, e.target.checked)} />
                    <span>{item.label}{item.hint ? <small> — {item.hint}</small> : null}</span>
                  </label>
                ))}
                {group.title === 'Who uploaded' && draft.include.fileNames && draft.include.people && (
                  <label className="ailtr-field ailtr-field--inline is-sub">
                    <span>Up to</span>
                    <input type="number" className="ailtr-input ailtr-input--num" min={1} max={50} value={draft.maxFileNames}
                      onChange={(e) => update({ maxFileNames: Math.max(1, Math.min(50, Number(e.target.value) || 1)) })} />
                    <span>file names per person</span>
                  </label>
                )}
              </div>
            ))}
          </div>
        </div>

        <div className="ailtr-col">
          <div className="ailtr-card">
            <h4>Who should upload</h4>
            <p className="ailtr-hint">These people appear under “Did not upload” when they uploaded nothing in the period.</p>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.expected === 'access'} onChange={() => update({ expected: 'access' })} />
              <span>Everyone with AI Library access ({accessPeople.length}) <small>— from Admin Queue → Section Access; admins are listed only when they upload</small></span>
            </label>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.expected === 'selected'} onChange={() => update({ expected: 'selected' })} />
              <span>Only the people I pick</span>
            </label>
            {draft.expected === 'selected' && (
              <Checklist
                items={data.users.map((u) => ({ id: u.id, label: u.name, sub: u.email, hasAccess: u.hasAccess, isAdmin: u.isAdmin }))}
                selected={draft.userIds}
                onChange={(userIds) => update({ userIds })}
                searchPlaceholder="Search people…"
                empty="No active users."
                render={(u) => (
                  <>
                    {u.label}
                    {u.isAdmin && <em className="ailtr-tag">admin</em>}
                    {!u.hasAccess && !u.isAdmin && <em className="ailtr-tag ailtr-tag--warn">no AI Library access</em>}
                  </>
                )}
              />
            )}
          </div>

          <div className="ailtr-card">
            <h4>Clients</h4>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.clients === 'all'} onChange={() => update({ clients: 'all' })} />
              <span>All clients</span>
            </label>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.clients === 'selected'} onChange={() => update({ clients: 'selected' })} />
              <span>Only uploads for these clients</span>
            </label>
            {draft.clients === 'selected' && (
              <Checklist
                items={data.clients.map((c) => ({ id: c.id, label: c.name, active: c.active }))}
                selected={draft.clientIds}
                onChange={(clientIds) => update({ clientIds })}
                searchPlaceholder="Search clients…"
                empty="No clients yet."
                render={(c) => <>{c.label}{!c.active && <em className="ailtr-tag">inactive</em>}</>}
              />
            )}
          </div>

          <div className="ailtr-card">
            <h4>Send to</h4>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.recipients === 'everything'} onChange={() => update({ recipients: 'everything' })} />
              <span>Groups and people that get every Telegram alert</span>
            </label>
            <label className="ailtr-radio">
              <input type="radio" checked={draft.recipients === 'selected'} onChange={() => update({ recipients: 'selected' })} />
              <span>Only the chats I pick</span>
            </label>
            {draft.recipients === 'selected' && (
              <Checklist
                items={data.chats.map((c) => ({ id: c.chatId, label: c.label, kind: c.kind }))}
                selected={draft.chatIds}
                onChange={(chatIds) => update({ chatIds })}
                empty="No group or person is linked to the bot yet. Add the bot to a Telegram group, then add the group in Telegram alerts → Recipients."
                render={(c) => <>{c.label}<em className="ailtr-tag">{c.kind === 'group' ? 'group' : 'person'}</em></>}
              />
            )}
            <p className="ailtr-hint">
              {recipients.length
                ? `Goes to: ${recipients.map((c) => c.label).join(', ')}.`
                : 'No chat gets this report yet.'}
            </p>
          </div>

          <div className="ailtr-card">
            <h4>Preview</h4>
            <p className="ailtr-hint">How the message looks right now{dirty ? ' with your unsaved changes' : ''}.</p>
            <pre className="ailtr-preview">{preview?.text || '…'}</pre>
            <div className="ailtr-row ailtr-send">
              <select className="ailtr-input" value={testChat} onChange={(e) => setTestChat(e.target.value)}>
                <option value="">Send to the report&apos;s recipients</option>
                {data.chats.map((c) => <option key={c.chatId} value={c.chatId}>Only to {c.label} (test)</option>)}
              </select>
              <button type="button" className="ailtr-primary" onClick={send}
                disabled={!!busy || dirty || !data.botReady} title={dirty ? 'Save your changes first' : undefined}>
                {busy === 'send' ? 'Sending…' : 'Send now'}
              </button>
            </div>
            <p className="ailtr-hint">Sending now uses the saved settings. It does not replace the scheduled report.</p>
          </div>
        </div>
      </div>
    </section>
  );
}
