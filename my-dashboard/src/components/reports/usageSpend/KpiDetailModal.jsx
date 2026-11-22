import { useEffect, useMemo } from 'react';
import { createPortal } from 'react-dom';
import ToolLogo from '../../common/ToolLogo';
import { Icon, ICONS, Skel, fmtINR, fmtNum, shortDate } from './shared';
import FeeModeToggle from './FeeModeToggle';
import { feeModeInfo } from './feeMode';

/**
 * The details behind a Usage & Spend KPI card ("Total spent", "Average
 * spend", "Outputs generated"), from the live-sheet payload the page already
 * holds. Rows that name a tool, department or day filter the report to it.
 */

const VIEWS = {
  spend: { title: 'Total spent', icon: ICONS.rupee, tone: 'green', sub: 'Where the money went' },
  average: { title: 'Average spend', icon: ICONS.bars, tone: 'violet', sub: 'Spend and output, averaged' },
  outputs: { title: 'Outputs generated', icon: ICONS.doc, tone: 'amber', sub: 'What was generated, and with which tool' },
};

const pct = (part, whole) => (whole > 0 ? `${((part / whole) * 100).toFixed(1)}%` : '—');

function Stats({ items, loading }) {
  return (
    <section className="zpm-stats">
      {items.map(([label, value, note]) => (
        <div key={label} className="zpm-stat">
          <span>{label}</span>
          {loading ? <Skel w="70%" h={20} r={6} /> : <b>{value}</b>}
          {!loading && note ? <small className="zkd-stat-note">{note}</small> : null}
        </div>
      ))}
    </section>
  );
}

// columns: [{ key, label, num?, render(row) }]; onRow(row) makes rows clickable.
function Table({ title, hint, columns, rows, onRow, rowTitle, highlight, empty = 'Nothing in this period.' }) {
  return (
    <section className="zkd-section">
      <header>
        <h4>{title}</h4>
        {hint ? <span>{hint}</span> : null}
      </header>
      {!rows.length ? (
        <p className="ztp-empty">{empty}</p>
      ) : (
        <table className="ztp-table">
          <thead>
            <tr>
              {columns.map((c) => (
                <th key={c.key} className={c.num ? 'num' : undefined}>{c.label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, i) => {
              const clickable = onRow && (!row.noDrill);
              return (
                <tr
                  key={row.key ?? i}
                  className={`${clickable ? 'zkd-click' : ''}${highlight?.(row) ? ' zkd-top' : ''}`}
                  onClick={clickable ? () => onRow(row) : undefined}
                  title={clickable ? rowTitle : undefined}
                >
                  {columns.map((c) => (
                    <td key={c.key} className={c.num ? 'num' : undefined}>{c.render(row)}</td>
                  ))}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}

const toolCell = (row) => (
  <span className="ztp-tool">
    <ToolLogo name={row.tool} size={16} />
    {row.tool}
  </span>
);

function SpendView({ kpis, sheets, loading, drill, feeMode, onFeeModeChange }) {
  const total = Number(kpis.totalSpendRupees || 0);
  const usage = Number(kpis.payPerUseRupees || 0);
  const plans = Number(kpis.subscriptionRupees || 0);
  const other = Math.max(total - usage - plans, 0);
  const prev = Number(kpis.prevTotalSpendRupees || 0);
  const tools = useMemo(
    () =>
      (sheets.tools || [])
        .filter((t) => Number(t.totalSpendRupees) > 0 || Number(t.generations) > 0)
        .map((t) => ({ ...t, key: t.tool, noDrill: !Number(t.generations) }))
        .sort((a, b) => Number(b.totalSpendRupees) - Number(a.totalSpendRupees)),
    [sheets.tools]
  );
  const depts = useMemo(
    () =>
      (sheets.departments || [])
        .filter((d) => Number(d.spendRupees) > 0)
        .map((d) => ({ ...d, key: d.department }))
        .sort((a, b) => Number(b.spendRupees) - Number(a.spendRupees)),
    [sheets.departments]
  );
  const mode = feeModeInfo(feeMode || kpis.feeMode);
  const undated = kpis.feeMode === 'paid' ? kpis.undatedPlanAccounts || [] : [];
  return (
    <>
      {onFeeModeChange ? (
        <div className="zkd-fee-bar">
          <small>{mode.hint}</small>
          <FeeModeToggle mode={mode.key} onChange={onFeeModeChange} />
        </div>
      ) : null}
      {!loading && undated.length ? (
        <p className="zkd-fee-note">
          No purchase or renewal date in Tool Renewals for {undated.map((a) => a.account || a.tool).join(', ')}, so
          {undated.length === 1 ? ' its fee is' : ' their fees are'} spread over the period. Add the dates to count
          {undated.length === 1 ? ' it' : ' them'} on the day paid.
        </p>
      ) : null}
      <Stats
        loading={loading}
        items={[
          ['Total spent', fmtINR(total)],
          ['Credits used', fmtINR(usage), `${pct(usage, total)} · pay-per-use`],
          ['Tool plans', fmtINR(plans), `${pct(plans, total)} · ${mode.short}`],
          ...(other >= 1 ? [['Other paid tools', fmtINR(other), 'usage not tracked']] : []),
          ['Unused plan fees', fmtINR(kpis.unusedSubscriptionRupees || 0), 'paid, no output'],
          ['Previous period', fmtINR(prev), kpis.spendChangeText || undefined],
        ]}
      />
      {!loading && (
        <div className="zkd-body">
          <Table
            title="By tool"
            hint="Usage cost + plan fee share + unused fee = total"
            rows={tools}
            onRow={(t) => drill({ tool: t.tool })}
            rowTitle="Filter the report to this tool"
            columns={[
              { key: 'tool', label: 'Tool', render: toolCell },
              { key: 'out', label: 'Outputs', num: true, render: (t) => fmtNum(t.generations) },
              { key: 'cr', label: 'Credits', num: true, render: (t) => fmtNum(t.credits) },
              { key: 'use', label: 'Usage cost', num: true, render: (t) => fmtINR(t.itemSpendRupees) },
              { key: 'fee', label: 'Plan fee', num: true, render: (t) => fmtINR(t.subscriptionFeeRupees) },
              { key: 'unused', label: 'Unused', num: true, render: (t) => fmtINR(t.unusedFeeRupees) },
              { key: 'total', label: 'Total', num: true, render: (t) => <b>{fmtINR(t.totalSpendRupees)}</b> },
              { key: 'share', label: 'Share', num: true, render: (t) => `${fmtNum(t.sharePct)}%` },
            ]}
          />
          <Table
            title="By department"
            hint="Usage cost of each department's outputs"
            rows={depts}
            onRow={(d) => drill({ department: d.department })}
            rowTitle="Filter the report to this department"
            columns={[
              { key: 'dept', label: 'Department', render: (d) => d.department },
              { key: 'people', label: 'People', num: true, render: (d) => fmtNum(d.users) },
              { key: 'out', label: 'Outputs', num: true, render: (d) => fmtNum(d.generations) },
              { key: 'top', label: 'Top tool', render: (d) => d.topTool || '—' },
              { key: 'spend', label: 'Spent', num: true, render: (d) => <b>{fmtINR(d.spendRupees)}</b> },
              { key: 'share', label: 'Share', num: true, render: (d) => `${fmtNum(d.sharePct)}%` },
            ]}
          />
        </div>
      )}
    </>
  );
}

function AverageView({ kpis, avgs, period, sheets, loading, drill }) {
  const days = useMemo(
    () =>
      (sheets.daily || [])
        .map((d) => ({ ...d, key: d.date }))
        .sort((a, b) => (a.date < b.date ? 1 : -1)),
    [sheets.daily]
  );
  const months = useMemo(() => (sheets.monthly || []).map((m) => ({ ...m, key: m.month })), [sheets.monthly]);
  const topDay = useMemo(
    () => days.reduce((best, d) => (Number(d.spendRupees) > Number(best?.spendRupees || 0) ? d : best), null),
    [days]
  );
  return (
    <>
      <Stats
        loading={loading}
        items={[
          ['Per day', fmtINR(avgs.spendPerDay), `${fmtNum(period.days)} calendar days`],
          ['Per active day', fmtINR(avgs.spendPerActiveDay), `${fmtNum(kpis.activeDays)} days with output`],
          ['Per month', fmtINR(avgs.spendPerMonth)],
          ['Per person', fmtINR(avgs.spendPerUser), `${fmtNum(kpis.activeUsers)} people`],
          ['Per output', fmtINR(avgs.spendPerOutput)],
          ['Credits per output', fmtNum(avgs.creditsPerOutput), `${fmtNum(avgs.creditsPerDay)} credits / day`],
        ]}
      />
      {!loading && (
        <div className="zkd-body">
          <p className="ztp-note zkd-inline-note">
            Output: {fmtNum(avgs.generationsPerDay)} / day · {fmtNum(avgs.generationsPerActiveDay)} / active day ·{' '}
            {fmtNum(avgs.generationsPerMonth)} / month · {fmtNum(avgs.generationsPerUser)} / person
            {topDay ? ` · highest spend: ${shortDate(topDay.date)} (${fmtINR(topDay.spendRupees)})` : ''}
          </p>
          {months.length > 1 && (
            <Table
              title="Month by month"
              rows={months}
              columns={[
                { key: 'm', label: 'Month', render: (m) => m.monthLabel || m.month },
                { key: 'days', label: 'Active days', num: true, render: (m) => fmtNum(m.activeDays) },
                { key: 'people', label: 'People', num: true, render: (m) => fmtNum(m.activeUsers) },
                { key: 'out', label: 'Outputs', num: true, render: (m) => fmtNum(m.generations) },
                { key: 'spend', label: 'Spent', num: true, render: (m) => <b>{fmtINR(m.spendRupees)}</b> },
                { key: 'pad', label: 'Per active day', num: true, render: (m) => fmtINR(m.avgSpendPerActiveDay) },
                { key: 'po', label: 'Per output', num: true, render: (m) => fmtINR(m.avgSpendPerOutput) },
              ]}
            />
          )}
          <Table
            title="Day by day"
            hint="Days with activity, newest first"
            rows={days}
            onRow={(d) => drill({ date: d.date })}
            rowTitle="Filter the report to this day"
            highlight={(d) => topDay && d.date === topDay.date}
            columns={[
              { key: 'date', label: 'Day', render: (d) => shortDate(d.date) },
              { key: 'people', label: 'People', num: true, render: (d) => fmtNum(d.activeUsers) },
              { key: 'out', label: 'Outputs', num: true, render: (d) => fmtNum(d.generations) },
              { key: 'cr', label: 'Credits', num: true, render: (d) => fmtNum(d.credits) },
              { key: 'spend', label: 'Spent', num: true, render: (d) => <b>{fmtINR(d.spendRupees)}</b> },
              { key: 'po', label: 'Per output', num: true, render: (d) => fmtINR(d.avgSpendPerOutput) },
              { key: 'top', label: 'Top tool', render: (d) => d.topTool || '—' },
            ]}
          />
        </div>
      )}
    </>
  );
}

function OutputsView({ kpis, avgs, sheets, loading, drill, onCompare }) {
  const total = Number(kpis.totalGenerations || 0);
  const tools = useMemo(
    () =>
      (sheets.tools || [])
        .filter((t) => Number(t.generations) > 0)
        .map((t) => ({ ...t, key: t.tool }))
        .sort((a, b) => Number(b.generations) - Number(a.generations)),
    [sheets.tools]
  );
  const categories = useMemo(() => {
    const byCat = new Map();
    tools.forEach((t) => {
      const cat = t.outputCategory || 'AI Output';
      const cur = byCat.get(cat) || { key: cat, category: cat, generations: 0, credits: 0, tools: [] };
      cur.generations += Number(t.generations) || 0;
      cur.credits += Number(t.credits) || 0;
      cur.tools.push(t.tool);
      byCat.set(cat, cur);
    });
    return [...byCat.values()].sort((a, b) => b.generations - a.generations);
  }, [tools]);
  return (
    <>
      <Stats
        loading={loading}
        items={[
          ['Charged outputs', fmtNum(total)],
          ['Pending', fmtNum(kpis.pendingGenerations), 'not charged yet'],
          ['Failed', fmtNum(kpis.failedGenerations), 'not charged'],
          ['Credits', fmtNum(kpis.totalCredits), `${fmtNum(avgs.creditsPerOutput)} per output`],
          ['Per day', fmtNum(avgs.generationsPerDay), `${fmtNum(avgs.generationsPerActiveDay)} per active day`],
          ['Cost per output', fmtINR(avgs.spendPerOutput)],
        ]}
      />
      {!loading && (
        <div className="zkd-body">
          <div className="zkd-actions">
            <button type="button" className="zrs-btn" onClick={onCompare}>
              <Icon d={ICONS.compare} size={15} /> Compare generations
            </button>
          </div>
          <Table
            title="By tool"
            rows={tools}
            onRow={(t) => drill({ tool: t.tool })}
            rowTitle="Filter the report to this tool"
            columns={[
              { key: 'tool', label: 'Tool', render: toolCell },
              { key: 'cat', label: 'Makes', render: (t) => t.outputCategory || '—' },
              { key: 'out', label: 'Outputs', num: true, render: (t) => <b>{fmtNum(t.generations)}</b> },
              { key: 'share', label: 'Share', num: true, render: (t) => pct(Number(t.generations), total) },
              { key: 'people', label: 'People', num: true, render: (t) => fmtNum(t.users) },
              { key: 'cr', label: 'Credits', num: true, render: (t) => fmtNum(t.credits) },
              { key: 'po', label: 'Cost / output', num: true, render: (t) => fmtINR(t.avgSpendPerOutput) },
              { key: 'top', label: 'Top person', render: (t) => t.topUser || '—' },
            ]}
          />
          <Table
            title="By output type"
            rows={categories}
            columns={[
              { key: 'cat', label: 'Output type', render: (c) => c.category },
              { key: 'out', label: 'Outputs', num: true, render: (c) => <b>{fmtNum(c.generations)}</b> },
              { key: 'share', label: 'Share', num: true, render: (c) => pct(c.generations, total) },
              { key: 'cr', label: 'Credits', num: true, render: (c) => fmtNum(c.credits) },
              { key: 'tools', label: 'Tools', render: (c) => c.tools.join(', ') },
            ]}
          />
        </div>
      )}
    </>
  );
}

export default function KpiDetailModal({
  kind, onClose, kpis, avgs, period, sheets, loading, onDrill, onCompare, feeMode, onFeeModeChange,
}) {
  const open = Boolean(kind && VIEWS[kind]);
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
  const view = VIEWS[kind];
  const drill = (next) => {
    onClose();
    onDrill(next);
  };
  const props = { kpis: kpis || {}, avgs: avgs || {}, period: period || {}, sheets: sheets || {}, loading, drill };

  return createPortal(
    <div className="zpm-overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="zpm ztp zkd" role="dialog" aria-modal="true" aria-labelledby="zkd-title">
        <header className="zpm-head">
          <div className="zpm-title">
            <span className={`zpm-title-icon zkd-icon tone-${view.tone}`}>
              <Icon d={view.icon} size={20} />
            </span>
            <div>
              <h3 id="zkd-title">{view.title}</h3>
              <p>
                {view.sub}
                {period?.label ? ` · ${period.label}` : ''}
              </p>
            </div>
          </div>
          <button type="button" className="zrs-icon-btn" onClick={onClose} aria-label="Close">
            <Icon d={ICONS.close} />
          </button>
        </header>
        {kind === 'spend' && <SpendView {...props} feeMode={feeMode} onFeeModeChange={onFeeModeChange} />}
        {kind === 'average' && <AverageView {...props} />}
        {kind === 'outputs' && (
          <OutputsView
            {...props}
            onCompare={() => {
              onClose();
              onCompare();
            }}
          />
        )}
      </div>
    </div>,
    document.body
  );
}
