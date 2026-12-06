import { useMemo, useState } from 'react';
import { inAlertScope } from './telegramOptions';

/**
 * Alert rules -> "Which tools and accounts". Per tool: on/off, and either
 * every account (including ones bought later) or only the accounts picked
 * here. Edits the draft's `tools` map ({toolId: {enabled, accounts}}).
 */
export default function ToolScopeEditor({ accounts, draft, update }) {
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState(() => new Set());

  const tools = useMemo(() => {
    const byId = new Map();
    for (const row of accounts) {
      const key = String(row.toolId);
      if (!byId.has(key)) byId.set(key, { toolId: key, name: row.toolName, rows: [] });
      byId.get(key).rows.push(row);
    }
    return [...byId.values()].sort((a, b) => (a.name || '').localeCompare(b.name || ''));
  }, [accounts]);

  const q = search.trim().toLowerCase();
  const shown = q
    ? tools.filter((t) => `${t.name} ${t.rows.map((r) => r.account).join(' ')}`.toLowerCase().includes(q))
    : tools;

  const ruleOf = (toolId) => draft.tools[toolId] || { enabled: draft.newToolsIncluded, accounts: 'all' };
  const setRule = (toolId, changes) => update({ tools: { ...draft.tools, [toolId]: { ...ruleOf(toolId), ...changes } } });
  const setAll = (enabled) => update({
    tools: Object.fromEntries(tools.map((t) => [t.toolId, { ...ruleOf(t.toolId), enabled }])),
  });
  const toggleOpen = (toolId) => setOpen((prev) => {
    const next = new Set(prev);
    if (next.has(toolId)) next.delete(toolId); else next.add(toolId);
    return next;
  });

  const scopeSettings = { tools: draft.tools, newToolsIncluded: draft.newToolsIncluded, assignedOnly: draft.assignedOnly };
  const included = accounts.filter((row) => inAlertScope(row, scopeSettings)).length;
  const toolsOn = tools.filter((t) => ruleOf(t.toolId).enabled).length;

  return (
    <div className="tga-scope">
      <div className="tga-scope-summary">
        <strong>{included} of {accounts.length} accounts</strong> get alerts · {toolsOn} of {tools.length} tools on
      </div>

      <label className="tga-scope-option">
        <input type="checkbox" checked={draft.assignedOnly} onChange={(e) => update({ assignedOnly: e.target.checked })} />
        <span>
          <strong>Only accounts with users assigned</strong>
          <small>Skip accounts nobody is using (no one assigned to them in Tool Renewals).</small>
        </span>
      </label>
      <label className="tga-scope-option">
        <input type="checkbox" checked={draft.newToolsIncluded} onChange={(e) => update({ newToolsIncluded: e.target.checked })} />
        <span>
          <strong>Include tools added later</strong>
          <small>Tools added to RMW eye after you save get alerts automatically.</small>
        </span>
      </label>

      <div className="tga-inline tga-scope-tools-head">
        <input type="search" className="tga-input tga-input--grow" placeholder="Search tools or accounts…"
          value={search} onChange={(e) => setSearch(e.target.value)} aria-label="Search tools or accounts" />
        <button type="button" className="tga-linkbtn" onClick={() => setAll(true)}>All tools on</button>
        <button type="button" className="tga-linkbtn" onClick={() => setAll(false)}>All tools off</button>
      </div>

      {!tools.length && <p className="tga-empty">No tool accounts in Tool Renewals yet.</p>}

      <ul className="tga-scope-list">
        {shown.map((tool) => {
          const rule = ruleOf(tool.toolId);
          const picked = Array.isArray(rule.accounts) ? rule.accounts : null;
          const count = tool.rows.filter((row) => inAlertScope(row, scopeSettings)).length;
          const expanded = open.has(tool.toolId) || (picked && q);
          return (
            <li key={tool.toolId} className={`tga-scope-tool${rule.enabled ? '' : ' is-off'}`}>
              <div className="tga-scope-tool-head">
                <label className="tga-check">
                  <input type="checkbox" checked={rule.enabled} onChange={(e) => setRule(tool.toolId, { enabled: e.target.checked })} />
                  <strong>{tool.name}</strong>
                </label>
                <span className="tga-muted">{rule.enabled ? `${count} of ${tool.rows.length}` : `${tool.rows.length}`} account{tool.rows.length === 1 ? '' : 's'}</span>
                <select className="tga-input" value={picked ? 'picked' : 'all'} disabled={!rule.enabled}
                  aria-label={`Which ${tool.name} accounts`}
                  onChange={(e) => {
                    setRule(tool.toolId, { accounts: e.target.value === 'all' ? 'all' : tool.rows.map((r) => r.id).sort((a, b) => a - b) });
                    if (e.target.value === 'picked') setOpen((prev) => new Set(prev).add(tool.toolId));
                  }}>
                  <option value="all">All accounts, incl. new ones</option>
                  <option value="picked">Only accounts I pick</option>
                </select>
                <button type="button" className="tga-linkbtn" aria-expanded={Boolean(expanded)} onClick={() => toggleOpen(tool.toolId)}>
                  {expanded ? 'Hide accounts' : 'Show accounts'}
                </button>
              </div>
              {expanded && (
                <ul className="tga-scope-accounts">
                  {tool.rows.map((row) => {
                    const checked = picked ? picked.includes(row.id) : true;
                    const skippedNoUsers = draft.assignedOnly && !row.assignedCount;
                    return (
                      <li key={row.id}>
                        <label className={`tga-check${!picked || !rule.enabled ? ' is-locked' : ''}`}>
                          <input type="checkbox" checked={rule.enabled && checked} disabled={!picked || !rule.enabled}
                            onChange={(e) => setRule(tool.toolId, {
                              accounts: e.target.checked
                                ? [...picked, row.id].sort((a, b) => a - b)
                                : picked.filter((id) => id !== row.id),
                            })} />
                          <span>{row.account}</span>
                        </label>
                        <span className={`tga-pill ${row.assignedCount ? 'tga-pill--on' : 'tga-pill--off'}`}>
                          {row.assignedCount ? `${row.assignedCount} user${row.assignedCount === 1 ? '' : 's'}` : 'no users'}
                        </span>
                        {skippedNoUsers && rule.enabled && checked && <small className="tga-muted">skipped: no users</small>}
                      </li>
                    );
                  })}
                  {!picked && rule.enabled && (
                    <li className="tga-muted">All of these, plus any {tool.name} account you add later. Choose “Only accounts I pick” to choose.</li>
                  )}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
