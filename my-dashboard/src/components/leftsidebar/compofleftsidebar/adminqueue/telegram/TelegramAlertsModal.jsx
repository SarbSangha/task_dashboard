import { useEffect, useMemo, useRef, useState } from 'react';
import { telegramAlertsAPI } from '../../../../../services/telegramAlertsAPI';
import { formatDateTimeIndia } from '../../../../../utils/dateTime';
import {
  ALERT_TYPES,
  AUTO_RENEW_OPTIONS,
  REMINDER_OPTIONS,
  SCOPE_OPTIONS,
  STALE_OPTIONS,
  TOPIC_OPTIONS,
  WEEKDAYS,
  dayLabel,
  draftFrom,
  errorText,
  weekdaysText,
} from './telegramOptions';
import ToolScopeEditor from './ToolScopeEditor';
import './TelegramAlerts.css';

/**
 * Tool Renewals -> Telegram alerts settings. Everything under Recipients,
 * Alert rules and Schedule is a draft until "Save changes"; connecting the
 * bot, test messages, unlinking and sending the digest act at once.
 */

const SECTIONS = [
  { id: 'overview', label: 'Overview', icon: '◎' },
  { id: 'connection', label: 'Bot connection', icon: '✈' },
  { id: 'recipients', label: 'Recipients', icon: '👥' },
  { id: 'rules', label: 'Alert rules', icon: '⚑' },
  { id: 'schedule', label: 'Schedule', icon: '⏰' },
  { id: 'preview', label: 'Preview & history', icon: '☰' },
];

const LOG_KIND = { digest: 'Digest', alert: 'Instant alert', manual: 'Sent from a row' };

function Switch({ checked, onChange, label, disabled }) {
  return (
    <label className={`tga-switch${disabled ? ' is-disabled' : ''}`}>
      <input type="checkbox" role="switch" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      <span className="tga-switch-track" aria-hidden="true"><span /></span>
      <span className="tga-switch-label">{label}</span>
    </label>
  );
}

function ChipToggle({ options, value, onChange, format = (v) => v, ariaLabel }) {
  const set = new Set(value);
  return (
    <div className="tga-chips" role="group" aria-label={ariaLabel}>
      {options.map((option) => {
        const on = set.has(option);
        return (
          <button
            key={option}
            type="button"
            aria-pressed={on}
            className={`tga-chip${on ? ' is-on' : ''}`}
            onClick={() => onChange(on ? value.filter((v) => v !== option) : [...value, option])}
          >
            {format(option)}
          </button>
        );
      })}
    </div>
  );
}

function Field({ label, hint, children }) {
  return (
    <div className="tga-field">
      <div className="tga-field-label">
        <span>{label}</span>
        {hint && <small>{hint}</small>}
      </div>
      <div className="tga-field-control">{children}</div>
    </div>
  );
}

export default function TelegramAlertsModal({ data, setData, accounts = [], initialSection = 'overview', onClose }) {
  const [section, setSection] = useState(initialSection);
  const [draft, setDraft] = useState(() => draftFrom(data, accounts));
  const baseline = useRef(JSON.stringify(draftFrom(data, accounts)));
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [tokenDraft, setTokenDraft] = useState('');
  const [editingToken, setEditingToken] = useState(!data.configured);
  const [newPersonId, setNewPersonId] = useState('');
  const [newPersonScope, setNewPersonScope] = useState('assigned');
  const [preview, setPreview] = useState(null);
  const [diagnosis, setDiagnosis] = useState(null);
  // Telegram's flood control: when it says "retry after N", lock the button
  // that hit it and count down instead of letting another click make it worse.
  const [retryUntil, setRetryUntil] = useState(0);
  const [clock, setClock] = useState(() => Date.now());
  const waitSeconds = Math.max(0, Math.ceil((retryUntil - clock) / 1000));
  const [retryConnect, setRetryConnect] = useState(false);  // Connect hit 429: try once more after the wait

  useEffect(() => {
    if (retryUntil <= Date.now()) return undefined;
    const timer = window.setInterval(() => {
      const now = Date.now();
      setClock(now);
      if (now >= retryUntil) {
        window.clearInterval(timer);
        setError((prev) => (prev.startsWith('Telegram is limiting') ? '' : prev));
      }
    }, 1000);
    return () => window.clearInterval(timer);
  }, [retryUntil]);

  const dirty = JSON.stringify(draft) !== baseline.current;

  // A fresh snapshot from an instant action replaces the draft only when
  // nothing is being edited.
  useEffect(() => {
    const next = JSON.stringify(draftFrom(data, accounts));
    if (JSON.stringify(draft) === baseline.current) {
      baseline.current = next;
      setDraft(draftFrom(data, accounts));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data]);

  const close = () => {
    if (dirty && !window.confirm('Discard the changes you haven’t saved?')) return;
    onClose();
  };

  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') close(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  const update = (changes) => setDraft((prev) => ({ ...prev, ...changes }));

  const act = async (key, fn, success) => {
    setBusy(key);
    setNotice('');
    setError('');
    try {
      const result = await fn();
      const snapshot = result && 'botUsername' in result ? result : result?.data;
      if (snapshot && 'botUsername' in snapshot) setData(snapshot);
      if (success) setNotice(typeof success === 'function' ? success(result) : success);
      return result || true;
    } catch (err) {
      if (err?.response?.status === 429) {
        const seconds = Number(err.response.headers?.['retry-after']) || 30;
        setRetryUntil(Date.now() + seconds * 1000);
        setClock(Date.now());
        if (key === 'token') setRetryConnect((already) => !already);  // only one automatic retry
      }
      setError(err?.code === 'ECONNABORTED'
        ? 'The server took too long to answer. Check that it can reach api.telegram.org, then try again.'
        : errorText(err, 'Something went wrong.'));
      return null;
    } finally {
      setBusy('');
    }
  };

  const save = async () => {
    const result = await act('save', () => telegramAlertsAPI.saveSettings(draft), 'Changes saved.');
    if (result) {
      baseline.current = JSON.stringify(draftFrom(result, accounts));
      setDraft(draftFrom(result, accounts));
    }
  };

  const discard = () => {
    baseline.current = JSON.stringify(draftFrom(data, accounts));
    setDraft(draftFrom(data, accounts));
    setNotice('');
  };

  const copyLink = async (url, name) => {
    try {
      await navigator.clipboard.writeText(url);
      setNotice(`Link for ${name} copied. Send it to them (WhatsApp, email…). Once they open it and press Start, they're linked.`);
    } catch {
      setNotice(`Send this link to ${name}: ${url}`);
    }
  };

  // ── derived ──
  const peopleById = useMemo(() => Object.fromEntries(data.people.map((p) => [p.userId, p])), [data.people]);
  const usersById = useMemo(() => Object.fromEntries(data.users.map((u) => [u.id, u])), [data.users]);
  const groupsById = useMemo(() => Object.fromEntries(data.groups.map((g) => [String(g.chatId), g])), [data.groups]);
  const draftGroupIds = new Set(draft.groups.map((g) => String(g.chatId)));
  const availableGroups = data.availableGroups.filter((g) => !draftGroupIds.has(String(g.chatId)));
  const addablePeople = data.users.filter((u) => !draft.people.some((p) => p.userId === u.id));
  const liveGroups = draft.groups.filter((g) => g.enabled && !groupsById[String(g.chatId)]?.removed).length;
  const livePeople = draft.people.filter((p) => p.enabled && peopleById[p.userId]?.linked).length;
  const receivers = liveGroups + livePeople;
  const accountName = (id) => {
    const row = accounts.find((a) => a.id === id);
    return row ? `${row.toolName} · ${row.account}` : `Account #${id}`;
  };
  const anyType = Object.values(draft.alertTypes).some(Boolean);

  const setGroup = (chatId, changes) => update({ groups: draft.groups.map((g) => (String(g.chatId) === String(chatId) ? { ...g, ...changes } : g)) });
  const setPerson = (userId, changes) => update({ people: draft.people.map((p) => (p.userId === userId ? { ...p, ...changes } : p)) });

  const connect = () => act('token', () => telegramAlertsAPI.connectBot(tokenDraft.trim()),
    (r) => (r?.pendingSeconds
      ? 'Token saved. Telegram is slow to answer for this bot right now, so RMW eye will finish connecting by itself '
        + 'in the background (it checks every 5 minutes and waits up to a minute each time). No need to stay on this page.'
      : `Connected to @${r?.data?.botUsername}. Next: choose who receives alerts.`))
    .then((ok) => { if (ok) { setTokenDraft(''); setEditingToken(false); setRetryConnect(false); } });

  useEffect(() => {
    if (retryConnect && waitSeconds === 0 && busy !== 'token' && tokenDraft.trim()) {
      setNotice('Trying again now that Telegram’s wait is over…');
      void connect();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [retryConnect, waitSeconds]);

  const runDiagnosis = async () => {
    setDiagnosis({ running: true });
    const result = await act('diagnose', () => telegramAlertsAPI.diagnose(tokenDraft.trim()));
    setDiagnosis(result && result !== true ? result : null);
    // Telegram asked to wait: lock the buttons for that long too.
    const wait = (result?.steps || []).map((st) => /Wait (\d+) seconds/.exec(st.detail || '')).find(Boolean);
    if (wait) {
      setRetryUntil(Date.now() + Number(wait[1]) * 1000);
      setClock(Date.now());
    }
  };

  const diagnosisBlock = diagnosis && (
    <div className="tga-diagnosis" aria-live="polite">
      {diagnosis.running ? (
        <p className="tga-muted">Checking this server&apos;s connection to Telegram (can take up to 40 s)…</p>
      ) : (
        <>
          <p className={diagnosis.ok ? 'tga-diag-ok' : 'tga-diag-bad'}>
            {!diagnosis.ok ? '✕ Found a problem:'
              : diagnosis.tokenChecked ? '✓ Everything works from this server.'
                : '✓ This server reaches Telegram. Paste your token and diagnose again to check it too.'}
          </p>
          <ol>
            {diagnosis.steps.map((s) => (
              <li key={s.step} className={s.ok === null ? 'is-skip' : s.ok ? 'is-ok' : 'is-bad'}>
                <span aria-hidden="true">{s.ok === null ? '–' : s.ok ? '✓' : '✕'}</span>
                <div><strong>{s.step}</strong><small>{s.detail}{s.seconds ? ` · ${s.seconds}s` : ''}</small></div>
              </li>
            ))}
          </ol>
        </>
      )}
    </div>
  );

  // ── sections ──
  const overview = (
    <>
      <h4 className="tga-h">Setup</h4>
      <ol className="tga-checklist">
        <li className={data.configured ? 'is-done' : ''}>
          <span className="tga-check-dot" aria-hidden="true">{data.configured ? '✓' : '1'}</span>
          <div>
            <strong>Connect a Telegram bot</strong>
            <small>{data.verified ? `Connected as @${data.botUsername}` : data.configured ? 'Token saved — waiting for Telegram to confirm the bot.' : 'Create one with @BotFather (2 minutes) and paste its token.'}</small>
          </div>
          <button type="button" className="tga-btn" onClick={() => setSection('connection')}>{data.configured ? 'Manage' : 'Connect'}</button>
        </li>
        <li className={receivers ? 'is-done' : ''}>
          <span className="tga-check-dot" aria-hidden="true">{receivers ? '✓' : '2'}</span>
          <div>
            <strong>Choose who receives alerts</strong>
            <small>
              {receivers
                ? `${liveGroups} group${liveGroups === 1 ? '' : 's'} · ${livePeople} ${livePeople === 1 ? 'person' : 'people'} linked`
                : 'Add the bot to a Telegram group, or send people their personal link.'}
            </small>
          </div>
          <button type="button" className="tga-btn" disabled={!data.verified} onClick={() => setSection('recipients')}>Recipients</button>
        </li>
        <li className="is-done">
          <span className="tga-check-dot" aria-hidden="true">✓</span>
          <div>
            <strong>Rules and schedule</strong>
            <small>
              {draft.digestEnabled ? `Digest ${draft.digestTime} IST, ${weekdaysText(draft.digestDays)}` : 'No daily digest'}
              {' · '}
              {draft.instantAlerts ? `instant alerts ${draft.instantFrom}–${draft.instantUntil}` : 'no instant alerts'}
              {' · '}credits low at {draft.lowCreditPercent}%
            </small>
          </div>
          <button type="button" className="tga-btn" onClick={() => setSection('rules')}>Adjust</button>
        </li>
        <li className={draft.enabled ? 'is-done' : ''}>
          <span className="tga-check-dot" aria-hidden="true">{draft.enabled ? '✓' : '4'}</span>
          <div>
            <strong>Turn alerts on</strong>
            <small>{draft.enabled ? 'Alerts are on.' : 'Nothing is sent until this is on.'}</small>
          </div>
          <Switch checked={draft.enabled} disabled={!data.configured} onChange={(v) => update({ enabled: v })} label={draft.enabled ? 'On' : 'Off'} />
        </li>
      </ol>
      <h4 className="tga-h">What gets sent</h4>
      <ul className="tga-explain">
        <li><strong>Daily digest</strong> — every account that needs attention: overdue, renewing soon (with the total cost), low on credits.</li>
        <li><strong>Instant alerts</strong> — when an account newly reaches a stage. Each stage is sent once; the digest covers the rest.</li>
        <li><strong>From a row</strong> — the ⋮ menu on any Tool Renewals row can send that account now, or mute it.</li>
      </ul>
      {data.lastRunAt && (
        <p className="tga-muted">
          Last check {formatDateTimeIndia(data.lastRunAt)} (every 5 minutes)
          {data.lastDigestDate ? ` · last digest ${data.lastDigestDate}` : ''}
        </p>
      )}
    </>
  );

  const connection = (
    <>
      <h4 className="tga-h">Bot connection</h4>
      {data.configured && !editingToken ? (
        <div className="tga-botcard">
          <span className="tga-bot-avatar" aria-hidden="true">✈</span>
          {data.verified ? (
            <div>
              <strong>{data.botName || 'Bot'}</strong>
              <a href={`https://t.me/${data.botUsername}`} target="_blank" rel="noreferrer">@{data.botUsername}</a>
            </div>
          ) : (
            <div>
              <strong>Token saved — waiting for Telegram</strong>
              <small className="tga-muted">
                Telegram is slow to answer for this bot right now, so its name isn&apos;t fetched yet. This finishes by
                itself in the background (checked every 5 minutes). Repeated clicks can make Telegram wait longer.
              </small>
            </div>
          )}
          {!data.verified && (
            <button type="button" className="tga-btn tga-btn--primary" disabled={busy === 'verify' || waitSeconds > 0}
              onClick={() => void act('verify', () => telegramAlertsAPI.verifyBot(), (snap) => `Connected to @${snap.botUsername}.`)}>
              {busy === 'verify' ? 'Checking (up to 40 s)…' : waitSeconds > 0 ? `Check again in ${waitSeconds}s` : 'Check now'}
            </button>
          )}
          <div className="tga-actions">
            <button type="button" className="tga-btn" disabled={busy === 'diagnose'} onClick={() => void runDiagnosis()}>
              {busy === 'diagnose' ? 'Diagnosing…' : 'Diagnose connection'}
            </button>
            <button type="button" className="tga-btn" onClick={() => setEditingToken(true)}>Change token</button>
            <button type="button" className="tga-btn tga-btn--danger" disabled={busy === 'disconnect'}
              onClick={() => {
                if (!window.confirm('Disconnect the bot? Alerts stop until a bot is connected again.')) return;
                void act('disconnect', () => telegramAlertsAPI.disconnectBot(), 'Bot disconnected. Alerts are off.')
                  .then((ok) => { if (ok) setEditingToken(true); });
              }}>
              Disconnect
            </button>
          </div>
        </div>
      ) : null}
      {data.configured && !editingToken && diagnosisBlock}
      {(!data.configured || editingToken) && (
        <form
          className="tga-stack"
          onSubmit={(e) => {
            e.preventDefault();
            if (!tokenDraft.trim() || busy === 'token' || waitSeconds > 0) return;
            setRetryConnect(false);
            void connect();
          }}
        >
          <ol className="tga-steps">
            <li>In Telegram, open <a href="https://t.me/BotFather" target="_blank" rel="noreferrer">@BotFather</a> and send <code>/newbot</code>.</li>
            <li>Give it a name (e.g. <em>RMW eye alerts</em>) and a username ending in <code>bot</code> (e.g. <em>rmweye_alerts_bot</em>).</li>
            <li>BotFather replies with a token like <code>123456789:AAH…</code>. Paste it below.</li>
          </ol>
          <div className="tga-inline">
            <input type="password" autoComplete="off" className="tga-input tga-input--grow" placeholder="Bot token"
              value={tokenDraft} onChange={(e) => setTokenDraft(e.target.value)} aria-label="Bot token" />
            <button type="submit" className="tga-btn tga-btn--primary" disabled={busy === 'token' || !tokenDraft.trim() || waitSeconds > 0}>
              {busy === 'token' ? 'Checking with Telegram…'
                : waitSeconds > 0 ? (retryConnect ? `Retrying in ${waitSeconds}s` : `Try again in ${waitSeconds}s`) : 'Connect'}
            </button>
            <button type="button" className="tga-btn" disabled={busy === 'diagnose' || waitSeconds > 0} onClick={() => void runDiagnosis()}
              title="Checks this server's connection to Telegram, and the token if you've pasted one. Saves nothing.">
              {busy === 'diagnose' ? 'Diagnosing…' : 'Diagnose connection'}
            </button>
            {data.configured && (
              <button type="button" className="tga-btn tga-btn--ghost" onClick={() => { setEditingToken(false); setTokenDraft(''); }}>Cancel</button>
            )}
          </div>
          {diagnosisBlock}
          <small className="tga-muted">Stored encrypted on the server and never shown again. Changing to a different bot means groups and people link again.</small>
        </form>
      )}
      <h4 className="tga-h">Good to know</h4>
      <ul className="tga-explain">
        <li>Telegram only lets a bot message someone after they press <em>Start</em> in its chat — that&apos;s what the personal links are for.</li>
        <li>In groups the bot only posts; it doesn&apos;t read your conversation.</li>
        <li>Keep the token private. If it leaks, send <code>/revoke</code> to @BotFather and connect the new token here.</li>
      </ul>
    </>
  );

  const recipients = (
    <>
      <div className="tga-h-row">
        <h4 className="tga-h">Groups</h4>
        <button type="button" className="tga-btn" disabled={busy === 'refresh' || waitSeconds > 0}
          onClick={() => void act('refresh', () => telegramAlertsAPI.refreshChats(),
            (r) => (r?.result?.updates ? 'Checked. New chats are listed below.' : 'Checked. Nothing new yet — Telegram can take a few seconds.'))}>
          {busy === 'refresh' ? 'Checking…' : '↻ Check for new chats'}
        </button>
      </div>
      <p className="tga-hint">
        In Telegram, open your group → <em>Add members</em> → search <strong>@{data.botUsername}</strong>. Then click <em>Check for new chats</em>.
      </p>
      {draft.groups.length > 0 && (
        <div className="tga-table-wrap">
          <table className="tga-table">
            <thead><tr><th>Group</th><th>Receives</th><th>On</th><th><span className="tga-sr">Actions</span></th></tr></thead>
            <tbody>
              {draft.groups.map((group) => {
                const saved = groupsById[String(group.chatId)];
                return (
                  <tr key={group.chatId}>
                    <td>
                      <strong>{group.title || group.chatId}</strong>
                      {saved?.removed && <small className="tga-warn-text">The bot was removed from this group — add it back.</small>}
                      {!saved && <small>Not saved yet</small>}
                    </td>
                    <td>
                      <select className="tga-input" value={group.topics} onChange={(e) => setGroup(group.chatId, { topics: e.target.value })} aria-label={`What ${group.title} receives`}>
                        {TOPIC_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                      </select>
                    </td>
                    <td><Switch checked={group.enabled} onChange={(v) => setGroup(group.chatId, { enabled: v })} label="" /></td>
                    <td className="tga-actions">
                      <button type="button" className="tga-btn" disabled={busy === `test-${group.chatId}` || saved?.removed}
                        onClick={() => void act(`test-${group.chatId}`, () => telegramAlertsAPI.sendTest(group.chatId), `Test message sent to ${group.title}.`)}>
                        Test
                      </button>
                      <button type="button" className="tga-btn tga-btn--ghost tga-btn--icon" title="Remove" aria-label={`Remove ${group.title}`}
                        onClick={() => update({ groups: draft.groups.filter((g) => g.chatId !== group.chatId) })}>
                        ✕
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {availableGroups.length > 0 && (
        <div className="tga-found">
          <small className="tga-muted">The bot is in these groups:</small>
          {availableGroups.map((chat) => (
            <div key={chat.chatId} className="tga-found-row">
              <span><strong>{chat.title || chat.chatId}</strong> <small className="tga-muted">{chat.type}</small></span>
              <button type="button" className="tga-btn tga-btn--primary"
                onClick={() => update({ groups: [...draft.groups, { chatId: chat.chatId, title: chat.title || '', enabled: true, topics: 'all' }] })}>
                + Send alerts here
              </button>
            </div>
          ))}
        </div>
      )}
      {!draft.groups.length && !availableGroups.length && <p className="tga-empty">No group yet.</p>}

      <h4 className="tga-h">People</h4>
      <p className="tga-hint">
        Add someone, save, then copy their personal link and send it to them. When they open it and press <em>Start</em>, they&apos;re linked.
        &ldquo;Their assigned accounts&rdquo; means the tool accounts they have a seat on.
      </p>
      <form
        className="tga-inline"
        onSubmit={(e) => {
          e.preventDefault();
          if (!newPersonId) return;
          update({ people: [...draft.people, { userId: Number(newPersonId), scope: newPersonScope, enabled: true, topics: 'all' }] });
          setNewPersonId('');
        }}
      >
        <select className="tga-input tga-input--grow" value={newPersonId} aria-label="Person"
          onChange={(e) => {
            setNewPersonId(e.target.value);
            setNewPersonScope(usersById[Number(e.target.value)]?.isAdmin ? 'all' : 'assigned');
          }}>
          <option value="">Choose a person…</option>
          {addablePeople.map((u) => <option key={u.id} value={u.id}>{u.name}{u.email ? ` (${u.email})` : ''}</option>)}
        </select>
        <select className="tga-input" value={newPersonScope} onChange={(e) => setNewPersonScope(e.target.value)} aria-label="Which accounts">
          {SCOPE_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
        <button type="submit" className="tga-btn tga-btn--primary" disabled={!newPersonId}>Add</button>
      </form>
      {draft.people.length > 0 ? (
        <div className="tga-table-wrap">
          <table className="tga-table">
            <thead><tr><th>Person</th><th>Telegram</th><th>Gets alerts for</th><th>On</th><th><span className="tga-sr">Actions</span></th></tr></thead>
            <tbody>
              {draft.people.map((person) => {
                const saved = peopleById[person.userId];
                const user = usersById[person.userId] || saved || {};
                return (
                  <tr key={person.userId}>
                    <td>
                      <strong>{user.name || `User #${person.userId}`}</strong>
                      <small>{user.email}</small>
                      {saved && !saved.isActive && <small className="tga-warn-text">Login disabled — nothing is sent</small>}
                    </td>
                    <td>
                      {saved?.linked ? (
                        <><span className="tga-pill tga-pill--on">Linked</span><small>{saved.telegramName}</small></>
                      ) : saved?.linkUrl ? (
                        <>
                          <span className="tga-pill tga-pill--warn">Waiting for Start</span>
                          <button type="button" className="tga-linkbtn" onClick={() => void copyLink(saved.linkUrl, user.name)}>Copy personal link</button>
                        </>
                      ) : (
                        <small>Save to get their link</small>
                      )}
                    </td>
                    <td>
                      <div className="tga-cell-stack">
                        <select className="tga-input" value={person.scope} onChange={(e) => setPerson(person.userId, { scope: e.target.value })} aria-label={`Accounts for ${user.name}`}>
                          {SCOPE_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                        </select>
                        <select className="tga-input" value={person.topics} onChange={(e) => setPerson(person.userId, { topics: e.target.value })} aria-label={`What ${user.name} receives`}>
                          {TOPIC_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                        </select>
                      </div>
                    </td>
                    <td><Switch checked={person.enabled} onChange={(v) => setPerson(person.userId, { enabled: v })} label="" /></td>
                    <td className="tga-actions">
                      {saved?.linked && (
                        <>
                          <button type="button" className="tga-btn" disabled={busy === `test-${saved.chatId}`}
                            onClick={() => void act(`test-${saved.chatId}`, () => telegramAlertsAPI.sendTest(saved.chatId), `Test message sent to ${user.name}.`)}>
                            Test
                          </button>
                          <button type="button" className="tga-btn tga-btn--ghost" disabled={busy === `unlink-${person.userId}`}
                            onClick={() => void act(`unlink-${person.userId}`, () => telegramAlertsAPI.unlinkPerson(person.userId), `${user.name} unlinked. They need their link again to get alerts.`)}>
                            Unlink
                          </button>
                        </>
                      )}
                      <button type="button" className="tga-btn tga-btn--ghost tga-btn--icon" title="Remove" aria-label={`Remove ${user.name}`}
                        onClick={() => update({ people: draft.people.filter((p) => p.userId !== person.userId) })}>
                        ✕
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="tga-empty">No one added yet.</p>
      )}
    </>
  );

  const rules = (
    <>
      <h4 className="tga-h">Which tools and accounts</h4>
      <ToolScopeEditor accounts={accounts} draft={draft} update={update} />

      <h4 className="tga-h">What to alert on</h4>
      <div className="tga-typelist">
        {ALERT_TYPES.map((type) => (
          <label key={type.key} className={`tga-type${draft.alertTypes[type.key] ? ' is-on' : ''}`}>
            <input type="checkbox" checked={draft.alertTypes[type.key]}
              onChange={(e) => update({ alertTypes: { ...draft.alertTypes, [type.key]: e.target.checked } })} />
            <span className={`tga-dot tga-dot--${type.tone}`} aria-hidden="true" />
            <span><strong>{type.label}</strong><small>{type.hint}</small></span>
          </label>
        ))}
      </div>
      {!anyType && <p className="tga-warn-text">Every alert type is off, so nothing will be sent.</p>}

      <h4 className="tga-h">Timing and thresholds</h4>
      <Field label="Manual renewal reminders" hint="Days before the renewal date. Each is sent once.">
        <ChipToggle options={REMINDER_OPTIONS} value={draft.reminderDays} format={dayLabel}
          onChange={(v) => update({ reminderDays: v })} ariaLabel="Reminder days" />
      </Field>
      <Field label="Auto-renew heads-up" hint="Days before an automatic charge.">
        <ChipToggle options={AUTO_RENEW_OPTIONS} value={draft.autoRenewDays} format={dayLabel}
          onChange={(v) => update({ autoRenewDays: v })} ariaLabel="Auto-renew heads-up days" />
      </Field>
      <Field label="Credits are low at" hint="Share of the period's credits still left.">
        <div className="tga-inline">
          <input type="range" min="1" max="50" value={Math.min(50, draft.lowCreditPercent)} className="tga-range"
            onChange={(e) => update({ lowCreditPercent: Number(e.target.value) })} aria-label="Low credit threshold" />
          <input type="number" min="1" max="90" className="tga-input tga-input--num" value={draft.lowCreditPercent}
            onChange={(e) => update({ lowCreditPercent: Math.max(1, Math.min(90, Number(e.target.value) || 1)) })} aria-label="Low credit percent" />
          <span className="tga-muted">% or less</span>
        </div>
      </Field>
      <Field label="Balance reported by the tool" hint="ElevenLabs, Kling, Freepik… report their own balance when someone uses them.">
        <select className="tga-input" value={draft.staleBalanceDays} onChange={(e) => update({ staleBalanceDays: Number(e.target.value) })} aria-label="Old balances">
          {STALE_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
        </select>
      </Field>
      <Field label="Show costs" hint="Plan prices (₹) in messages. Turn off for groups that shouldn't see spend.">
        <Switch checked={draft.showCost} onChange={(v) => update({ showCost: v })} label={draft.showCost ? 'Shown' : 'Hidden'} />
      </Field>

      <h4 className="tga-h">Muted accounts</h4>
      {data.mutedAccounts.length ? (
        <ul className="tga-muted-list">
          {data.mutedAccounts.map((id) => (
            <li key={id}>
              <span>🔕 {accountName(id)}</span>
              <button type="button" className="tga-btn tga-btn--ghost" disabled={busy === `unmute-${id}`}
                onClick={() => void act(`unmute-${id}`, async () => {
                  const r = await telegramAlertsAPI.muteAccount(id, false);
                  setData((prev) => ({ ...prev, mutedAccounts: r.mutedAccounts }));
                  return r;
                }, 'Alerts turned back on for that account.')}>
                Unmute
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="tga-hint">None. Mute an account from its ⋮ menu in Tool Renewals (e.g. one you&apos;re letting lapse).</p>
      )}
    </>
  );

  const schedule = (
    <>
      <h4 className="tga-h">Daily digest</h4>
      <Field label="Send a daily digest" hint="One summary of everything that needs attention.">
        <Switch checked={draft.digestEnabled} onChange={(v) => update({ digestEnabled: v })} label={draft.digestEnabled ? 'On' : 'Off'} />
      </Field>
      <Field label="Time" hint="India time (IST).">
        <input type="time" className="tga-input" value={draft.digestTime} disabled={!draft.digestEnabled}
          onChange={(e) => update({ digestTime: e.target.value || draft.digestTime })} aria-label="Digest time" />
      </Field>
      <Field label="Days" hint={`Sends ${weekdaysText(draft.digestDays)}.`}>
        <div className="tga-stack tga-stack--tight">
          <ChipToggle options={[0, 1, 2, 3, 4, 5, 6]} value={draft.digestDays} format={(d) => WEEKDAYS[d]}
            onChange={(v) => update({ digestDays: v })} ariaLabel="Digest days" />
          <div className="tga-inline">
            <button type="button" className="tga-linkbtn" onClick={() => update({ digestDays: [0, 1, 2, 3, 4, 5, 6] })}>Every day</button>
            <button type="button" className="tga-linkbtn" onClick={() => update({ digestDays: [0, 1, 2, 3, 4] })}>Weekdays</button>
            <button type="button" className="tga-linkbtn" onClick={() => update({ digestDays: [0, 1, 2, 3, 4, 5] })}>Mon–Sat</button>
          </div>
        </div>
      </Field>
      <Field label="When everything is fine" hint="Groups get an “All clear” message instead of nothing.">
        <Switch checked={draft.digestWhenClear} disabled={!draft.digestEnabled} onChange={(v) => update({ digestWhenClear: v })} label={draft.digestWhenClear ? 'Send “All clear”' : 'Skip'} />
      </Field>

      <h4 className="tga-h">Instant alerts</h4>
      <Field label="Send instant alerts" hint="When an account newly reaches a stage between digests.">
        <Switch checked={draft.instantAlerts} onChange={(v) => update({ instantAlerts: v })} label={draft.instantAlerts ? 'On' : 'Off'} />
      </Field>
      <Field label="Only between" hint="IST. Alerts outside these hours wait for the next window or digest.">
        <div className="tga-inline">
          <input type="time" className="tga-input" value={draft.instantFrom} disabled={!draft.instantAlerts}
            onChange={(e) => update({ instantFrom: e.target.value || draft.instantFrom })} aria-label="From" />
          <span className="tga-muted">and</span>
          <input type="time" className="tga-input" value={draft.instantUntil} disabled={!draft.instantAlerts}
            onChange={(e) => update({ instantUntil: e.target.value || draft.instantUntil })} aria-label="Until" />
          <button type="button" className="tga-linkbtn" disabled={!draft.instantAlerts}
            onClick={() => update({ instantFrom: '00:00', instantUntil: '00:00' })}>Any time</button>
        </div>
      </Field>
      <p className="tga-hint">On a digest day, instant alerts start only after that day&apos;s digest, so the morning never brings the same news twice.</p>

      <h4 className="tga-h">AI Library uploads report</h4>
      <p className="tga-hint">Set up in AI Library → Telegram report: what it shows, when it goes, which period it covers and who gets it.</p>
    </>
  );

  const previewSection = (
    <>
      <div className="tga-h-row">
        <h4 className="tga-h">Digest preview</h4>
        <div className="tga-actions">
          <button type="button" className="tga-btn" disabled={busy === 'preview'}
            onClick={() => void act('preview', () => telegramAlertsAPI.preview()).then((p) => { if (p && p !== true) setPreview(p); })}>
            {busy === 'preview' ? 'Loading…' : preview ? '↻ Refresh' : 'Show preview'}
          </button>
          <button type="button" className="tga-btn tga-btn--primary" disabled={busy === 'send' || !receivers || dirty || waitSeconds > 0}
            title={dirty ? 'Save your changes first' : receivers ? undefined : 'Link a group or a person first'}
            onClick={() => void act('send', () => telegramAlertsAPI.sendDigestNow(), (r) => {
              const ok = (r?.sent || []).filter((e) => e.ok).length;
              const failed = (r?.sent || []).length - ok;
              return `Digest sent to ${ok} chat${ok === 1 ? '' : 's'}${failed ? `, ${failed} failed (see history)` : ''}.`;
            })}>
            {busy === 'send' ? 'Sending…' : 'Send digest now'}
          </button>
        </div>
      </div>
      <p className="tga-hint">Uses the saved rules. Each person gets their own version, filtered to their accounts and topics.</p>
      {preview && (
        <>
          <small className="tga-muted">{preview.needAttention} of {preview.accountsChecked} accounts need attention. A group would get:</small>
          <div className="tga-phone">
            <div className="tga-bubble">{preview.text}</div>
          </div>
        </>
      )}
      <h4 className="tga-h">History</h4>
      {data.log.length ? (
        <div className="tga-table-wrap">
          <table className="tga-table">
            <thead><tr><th>When</th><th>What</th><th>To</th><th>Result</th></tr></thead>
            <tbody>
              {data.log.map((entry, i) => (
                <tr key={`${entry.at}-${i}`}>
                  <td>{formatDateTimeIndia(entry.at)}</td>
                  <td>{LOG_KIND[entry.kind] || entry.kind}</td>
                  <td>{entry.to}<small>{entry.toKind}</small></td>
                  <td>
                    {entry.ok ? <span className="tga-pill tga-pill--on">Sent</span>
                      : <><span className="tga-pill tga-pill--warn">Failed</span><small>{entry.error}</small></>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="tga-empty">Nothing sent yet.</p>
      )}
    </>
  );

  const body = { overview, connection, recipients, rules, schedule, preview: previewSection }[section];
  const needsBot = ['recipients', 'preview'].includes(section) && !data.verified;

  return (
    <>
      <div className="tga-overlay" onClick={close} />
      <div className="tga-modal" role="dialog" aria-modal="true" aria-labelledby="tga-title">
        <header className="tga-modal-head">
          <span className="tga-bot-avatar" aria-hidden="true">✈</span>
          <div className="tga-modal-title">
            <h3 id="tga-title">Telegram alerts</h3>
            <p>{data.verified ? `@${data.botUsername} · tool renewal & credit alerts` : data.configured ? 'Connecting to Telegram…' : 'Tool renewal & credit alerts on Telegram'}</p>
          </div>
          <Switch checked={draft.enabled} disabled={!data.configured} onChange={(v) => update({ enabled: v })} label={draft.enabled ? 'Alerts on' : 'Alerts off'} />
          <button type="button" className="tga-close" onClick={close} aria-label="Close">✕</button>
        </header>

        <div className="tga-modal-main">
          <nav className="tga-nav" aria-label="Telegram alert settings">
            {SECTIONS.map((s) => (
              <button key={s.id} type="button" className={`tga-nav-item${section === s.id ? ' is-active' : ''}`}
                aria-current={section === s.id ? 'page' : undefined} onClick={() => setSection(s.id)}>
                <span aria-hidden="true">{s.icon}</span>{s.label}
              </button>
            ))}
          </nav>
          <div className="tga-content">
            {error && <div className="tga-alert" role="alert">{error}</div>}
            {notice && <div className="tga-notice" role="status">{notice}</div>}
            {needsBot ? (
              <div className="tga-empty-state">
                <p>{data.configured ? 'Waiting for Telegram to confirm the bot. This finishes by itself in a few minutes.' : 'Connect a bot first.'}</p>
                <button type="button" className="tga-btn tga-btn--primary" onClick={() => setSection('connection')}>
                  {data.configured ? 'Bot connection' : 'Connect a bot'}
                </button>
              </div>
            ) : body}
          </div>
        </div>

        <footer className="tga-modal-foot">
          <span className={`tga-foot-status${dirty ? ' is-dirty' : ''}`}>
            {dirty ? '● Unsaved changes' : 'All changes saved'}
          </span>
          <div className="tga-actions">
            {dirty && <button type="button" className="tga-btn tga-btn--ghost" onClick={discard} disabled={busy === 'save'}>Discard</button>}
            <button type="button" className="tga-btn tga-btn--primary" onClick={() => void save()} disabled={!dirty || busy === 'save' || !data.configured}>
              {busy === 'save' ? 'Saving…' : 'Save changes'}
            </button>
          </div>
        </footer>
      </div>
    </>
  );
}
