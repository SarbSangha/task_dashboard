import { useEffect } from 'react';
import { createPortal } from 'react-dom';
import ToolLogo from '../../common/ToolLogo';
import { Icon, ICONS, Skel, fmtNum } from './shared';
import { shortDateTime, timeAgo } from './liveBalanceFormat';

const TICKET_LABELS = { hq_5s: 'Pro video · 5s', hq_10s: 'Pro video · 10s', std_5s: 'Standard video · 5s', std_10s: 'Standard video · 10s' };

const credits = (v) => (v == null ? '—' : fmtNum(v));
const shortDate = (iso) => (iso ? new Date(iso).toLocaleDateString('en-IN', { day: 'numeric', month: 'short' }) : '');

// The part of a balance that differs by tool: Kling's split, Freepik's plan.
function detail(b) {
  if (!b) return '';
  const parts = [];
  if (b.plan) parts.push(b.plan);
  for (const [label, value] of [['Membership', b.membership], ['Top-up', b.topup], ['Bonus', b.bonus]]) {
    if (value) parts.push(`${label} ${fmtNum(value)}`);
  }
  for (const t of b.tickets || []) parts.push(`${t.left} × ${TICKET_LABELS[t.type] || t.type}`);
  return parts.join(' · ') || '—';
}

function PeriodCell({ b }) {
  if (!b || b.periodTotal == null) return b ? '—' : '';
  const share = b.periodTotal > 0 ? Math.min(1, (b.periodSpent || 0) / b.periodTotal) : 0;
  return (
    <div className="zlb-period" title={`${fmtNum(b.periodSpent || 0)} of ${fmtNum(b.periodTotal)} credits used this period`}>
      <span>{fmtNum(b.periodSpent || 0)} / {fmtNum(b.periodTotal)}</span>
      <span className="zlb-bar" aria-hidden="true"><span style={{ width: `${share * 100}%` }} /></span>
    </div>
  );
}

function nextDate(b) {
  if (!b) return '';
  if (b.renewsAt) return `Renews ${shortDate(b.renewsAt)}`;
  if (b.soonestExpiryAt) return `${credits(b.soonestExpiryCredits)} expire ${shortDateTime(b.soonestExpiryAt)}`;
  return '—';
}

function ToolSection({ summary, rows }) {
  return (
    <section className="zkd-section">
      <header>
        <h4 className="zlb-tool-title">
          <ToolLogo name={summary.tool} size={18} />
          {summary.tool}
          <span className="zlb-tool-total">{credits(summary.totalCredits)} credits left</span>
        </h4>
        <span>
          {summary.accountsReported} of {summary.accounts} accounts reported
          {summary.lastSeenAt ? ` · updated ${timeAgo(summary.lastSeenAt)}` : ''}
        </span>
      </header>
      <table className="ztp-table">
        <thead>
          <tr>
            <th>Account</th>
            <th className="num">Credits left</th>
            <th>Plan / split</th>
            <th>This period</th>
            <th>Next</th>
            <th>Updated</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const b = row.balance;
            return (
              <tr key={row.accountId} className={!b || b.stale ? 'is-due' : undefined}>
                <td className="ztp-account" title={row.account}>{row.account}</td>
                <td className="num"><b>{b ? credits(b.total) : '—'}</b></td>
                <td className="zlb-detail" title={detail(b)}>{detail(b)}</td>
                <td><PeriodCell b={b} /></td>
                <td>{nextDate(b)}</td>
                <td title={b?.lastSeenAt ? shortDateTime(b.lastSeenAt) : undefined}>
                  {b ? timeAgo(b.lastSeenAt) : <span className="ztp-tag">not reported yet</span>}
                  {b?.stale && <span className="ztp-tag ztp-tag-due">stale</span>}
                  {b?.accountGuessed && (
                    <span className="ztp-tag" title="Matched to this account from the person's assignment, not their login">matched</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}

/**
 * Credits left on every account of the tools that report a balance (Kling,
 * Freepik, HeyGen,
 * ElevenLabs), as each tool itself last reported it - GET
 * /api/reports/credit/live-balances. One section per tool (credits of
 * different tools are never added together), one row per account.
 */
export default function LiveBalancesModal({ open, onClose, data, loading, error }) {
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => e.key === 'Escape' && onClose();
    document.addEventListener('keydown', onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.removeEventListener('keydown', onKey);
      document.body.style.overflow = prev;
    };
  }, [open, onClose]);

  if (!open) return null;
  const tools = data?.tools || [];
  const rows = data?.rows || [];

  return createPortal(
    <div className="zpm-overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="zpm ztp zkd" role="dialog" aria-modal="true" aria-labelledby="zlb-title">
        <header className="zpm-head">
          <div className="zpm-title">
            <span className="zpm-title-icon zkd-icon tone-cyan">
              <Icon d={ICONS.coin} size={20} />
            </span>
            <div>
              <h3 id="zlb-title">Credits left</h3>
              <p>Each tool's own balance, per account, as the tool last reported it</p>
            </div>
          </div>
          <button type="button" className="zrs-icon-btn" onClick={onClose} aria-label="Close">
            <Icon d={ICONS.close} />
          </button>
        </header>

        <section className="zpm-stats">
          {loading
            ? [0, 1].map((i) => <div key={i} className="zpm-stat"><span>&nbsp;</span><Skel w="70%" h={20} r={6} /></div>)
            : tools.map((t) => (
              <div key={t.tool} className="zpm-stat">
                <span>{t.tool}</span>
                <b>{credits(t.totalCredits)}</b>
                <small className="zkd-stat-note">
                  {t.accountsReported} of {t.accounts} accounts
                  {t.nextRenewal ? ` · renews ${shortDate(t.nextRenewal)}` : ''}
                  {t.freeTickets ? ` · ${t.freeTickets} free tickets` : ''}
                </small>
              </div>
            ))}
        </section>

        <p className="ztp-note">
          Updated whenever someone has the tool open (any page) in a browser with the RMW extension - no credit page
          needs opening. Kling and HeyGen are also re-read every few minutes while open and after each generation. Accounts not reported for a day are marked stale.
        </p>

        <div className="zkd-body">
          {error ? (
            <p className="ztp-empty">Could not load credit balances.</p>
          ) : loading ? (
            <div className="ztp-skel">{[0, 1, 2].map((i) => <Skel key={i} h={34} r={8} />)}</div>
          ) : !tools.length ? (
            <p className="ztp-empty">No active Kling, Freepik, HeyGen, ElevenLabs, Higgsfield or Flow accounts.</p>
          ) : (
            tools.map((t) => <ToolSection key={t.tool} summary={t} rows={rows.filter((r) => r.tool === t.tool)} />)
          )}
        </div>
      </div>
    </div>,
    document.body
  );
}
