import { useEffect } from 'react';
import { createPortal } from 'react-dom';
import ToolLogo from '../../common/ToolLogo';
import { Icon, ICONS, Skel, fmtINR, fmtNum, shortDate } from './shared';

const SOURCE_LABELS = {
  purchase: 'Purchase date',
  history: 'Earlier purchase (edit history)',
  auto_renewal: 'Auto-renewal',
  scheduled: 'Renewal date',
};

const fullDate = (iso) => {
  const d = new Date(`${iso}T00:00:00`);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short', year: 'numeric' });
};

/**
 * "Tool purchases": every payment for a tool account made in the selected
 * period, on the day it was paid, plus renewals still due in it. Total spent
 * spreads plan fees over the period instead; this is the cash view.
 */
export default function ToolPurchasesModal({ open, onClose, data, loading, error, period, companyWide }) {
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
  const items = data?.items || [];

  return createPortal(
    <div className="zpm-overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="zpm ztp" role="dialog" aria-modal="true" aria-labelledby="ztp-title">
        <header className="zpm-head">
          <div className="zpm-title">
            <span className="zpm-title-icon ztp-title-icon">
              <Icon d={ICONS.briefcase} size={20} />
            </span>
            <div>
              <h3 id="ztp-title">Tool purchases</h3>
              <p>
                What was paid for tool accounts{period?.label ? ` · ${period.label}` : ''}, on the day it was paid
              </p>
            </div>
          </div>
          <button type="button" className="zrs-icon-btn" onClick={onClose} aria-label="Close">
            <Icon d={ICONS.close} />
          </button>
        </header>

        <section className="zpm-stats">
          {[
            ['Paid in period', loading ? null : fmtINR(data?.paidRupees || 0)],
            ['Purchases', loading ? null : fmtNum(data?.paidCount || 0)],
            ['Tools', loading ? null : fmtNum((data?.tools || []).length)],
            ['Still due in period', loading ? null : fmtINR(data?.dueRupees || 0)],
          ].map(([label, val]) => (
            <div key={label} className="zpm-stat">
              <span>{label}</span>
              {val == null ? <Skel w="70%" h={20} r={6} /> : <b>{val}</b>}
            </div>
          ))}
        </section>

        <p className="ztp-note">
          Uses each account&apos;s cost in IT Tools (per month, quarter or year for a plan, per pack for credits)
          on its purchase and renewal dates.
          {companyWide ? ' Company-wide: purchases are not split by person, department or client.' : ''}
        </p>

        <div className="ztp-body">
          {error ? (
            <p className="ztp-empty">Could not load tool purchases.</p>
          ) : loading ? (
            <div className="ztp-skel">
              {[0, 1, 2, 3].map((i) => <Skel key={i} h={34} r={8} />)}
            </div>
          ) : !items.length ? (
            <p className="ztp-empty">No tool purchases or renewals in this period.</p>
          ) : (
            <table className="ztp-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Tool</th>
                  <th>Account</th>
                  <th>Plan</th>
                  <th>Recorded as</th>
                  <th className="num">Amount</th>
                </tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={`${item.accountId}-${item.date}`} className={item.status === 'due' ? 'is-due' : undefined}>
                    <td title={fullDate(item.date)}>{shortDate(item.date)}</td>
                    <td>
                      <span className="ztp-tool">
                        <ToolLogo name={item.tool} size={16} />
                        {item.tool}
                      </span>
                    </td>
                    <td className="ztp-account" title={item.account}>
                      {item.account}
                      {!item.isActive && <span className="ztp-tag">inactive</span>}
                    </td>
                    <td>{item.planLabel}</td>
                    <td>
                      {SOURCE_LABELS[item.source] || item.source}
                      {item.status === 'due' && <span className="ztp-tag ztp-tag-due">due</span>}
                    </td>
                    <td className="num">{fmtINR(item.amountRupees)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>
    </div>,
    document.body
  );
}
