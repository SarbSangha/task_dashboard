import { useMemo } from 'react';
import { countActiveFilters, DEFAULT_FILTERS, filterOptionsWithCounts } from './toolRenewFilters';

const formatRupees = (value) => `₹${Math.round(value).toLocaleString('en-IN')}`;

/**
 * Tool Renew filter bar: one select per filter (each option counted against
 * what the other filters leave), plus a summary of what is shown. Sticks to
 * the top of the panel while the table scrolls.
 */
export default function ToolRenewFilterBar({ rows, filters, onChange, shown, total, monthlyCost, attention }) {
  const defs = useMemo(() => filterOptionsWithCounts(rows, filters), [rows, filters]);
  const active = countActiveFilters(filters);

  return (
    <div className="art-toolbar" role="region" aria-label="Tool account filters">
      <div className="art-toolbar-grid">
        {defs.map((def) => {
          const value = filters[def.key] || 'all';
          return (
            <label key={def.key} className={`art-select-field${value !== 'all' ? ' is-set' : ''}`}>
              <span>{def.label}</span>
              <select
                className="art-select"
                value={value}
                onChange={(e) => onChange({ ...filters, [def.key]: e.target.value })}
                aria-label={def.label}
              >
                <option value="all">{`${def.allLabel} (${def.total})`}</option>
                {def.options.map((opt) => (
                  <option key={opt.value} value={opt.value} disabled={opt.count === 0 && value !== opt.value}>
                    {`${opt.label} (${opt.count})`}
                  </option>
                ))}
              </select>
            </label>
          );
        })}
      </div>
      <div className="art-toolbar-summary">
        <span>
          Showing <b>{shown}</b> of {total} accounts
          {attention ? <> · <b className="art-attention">{attention}</b> need attention</> : null}
          {monthlyCost > 0 ? <> · plans ≈ <b>{formatRupees(monthlyCost)}</b> / month</> : null}
        </span>
        {active > 0 && (
          <button type="button" className="art-clear" onClick={() => onChange({ ...DEFAULT_FILTERS })}>
            Clear {active} filter{active === 1 ? '' : 's'}
          </button>
        )}
      </div>
    </div>
  );
}
