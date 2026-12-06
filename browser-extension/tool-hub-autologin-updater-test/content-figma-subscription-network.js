// Figma subscription (plan, price, billing period, next renewal) -> dashboard
// Tool Renewals (MAIN world, document_start). Seen live 2026-11-25, team
// Admin -> Billing:
//   GET /api/plans/team/{teamId}/invoices/upcoming   meta.invoices[0] = the next
//       renewal: {issued_at (charge date), billing_interval "month", total 5900
//       (cents), currency "usd", state "pending", subtype "subscription_renewed",
//       tier "pro", ...}
//   GET /api/plans/team/{teamId}/invoices/open       meta.invoices = unpaid invoices
//   (organizations: /api/plans/org/{orgId}/... - same shape)
// This watches the page's OWN responses (fetch and XHR) - it never calls Figma
// itself and never reads request headers or tokens - keeps only plan/price/date
// fields (no invoice links/ids, seat lists, names or card details), and hands
// them to content-figma-subscription.js. Backend: routers/tool_subscription_router.py.
(function installRmwFigmaSubscriptionWatcher() {
  if (window !== window.top || window.__rmwFigmaSubscriptionWatcher) return;
  window.__rmwFigmaSubscriptionWatcher = true;

  const SOURCE = 'rmw-figma-subscription';
  const UPCOMING_KEYS = ['issued_at', 'period_starts_at', 'period_ends_at', 'past_due_at', 'billing_interval',
    'total', 'subtotal', 'currency', 'state', 'subtype', 'tier', 'plan_parent_type'];
  const OPEN_KEYS = ['issued_at', 'past_due_at', 'state', 'total', 'currency', 'subtype'];
  const SEND_DELAY_MS = 1500;   // let upcoming + open arrive, then send once
  const PATH_RE = /^\/api\/plans\/(team|org)\/([A-Za-z0-9_-]{1,120})\/invoices\/(upcoming|open)\/?$/i;

  const byParent = {};          // "team:123" -> { parentType, parentId, upcoming, openInvoices, fieldNames }
  const timers = {};

  const pick = (source, keys) => {
    const out = {};
    if (!source || typeof source !== 'object') return out;
    for (const key of keys) {
      const value = source[key];
      if (value === null || ['string', 'number', 'boolean'].includes(typeof value)) {
        out[key] = typeof value === 'string' ? value.slice(0, 80) : value;
      }
    }
    return out;
  };

  const invoicesOf = (json) => {
    const meta = json && typeof json === 'object' ? (json.meta || json) : null;
    const list = meta && (Array.isArray(meta.invoices) ? meta.invoices : (Array.isArray(meta) ? meta : null));
    return (list || []).filter((item) => item && typeof item === 'object');
  };

  function queue(key) {
    window.clearTimeout(timers[key]);
    timers[key] = window.setTimeout(() => {
      const state = byParent[key];
      if (!state || !state.upcoming) return;    // the price/date come from the upcoming invoice
      window.postMessage({ source: SOURCE, type: 'FIGMA_SUBSCRIPTION', payload: { ...state, capturedAt: Date.now() } },
        location.origin);
    }, SEND_DELAY_MS);
  }

  function handle(target, json) {
    const key = `${target.parentType}:${target.parentId}`;
    const state = byParent[key] || (byParent[key] = {
      parentType: target.parentType, parentId: target.parentId, upcoming: null, openInvoices: [], fieldNames: [],
    });
    const invoices = invoicesOf(json);
    if (target.kind === 'upcoming') {
      const next = invoices.find((item) => /subscription/i.test(`${item.subtype || ''}`)) || invoices[0];
      if (!next) return;
      state.upcoming = pick(next, UPCOMING_KEYS);
      state.fieldNames = Object.keys(next).slice(0, 100);
    } else {
      state.openInvoices = invoices.slice(0, 20).map((item) => pick(item, OPEN_KEYS));
    }
    queue(key);
  }

  function targetOf(url) {
    try {
      const parsed = new URL(url, location.href);
      if (parsed.origin !== location.origin) return null;
      const match = PATH_RE.exec(parsed.pathname);
      if (!match) return null;
      return { parentType: match[1].toLowerCase(), parentId: match[2], kind: match[3].toLowerCase() };
    } catch {}
    return null;
  }

  const rawFetch = window.fetch;
  if (typeof rawFetch === 'function') {
    window.fetch = function rmwFigmaSubscriptionFetch(input) {
      const promise = rawFetch.apply(this, arguments);
      try {
        const target = targetOf(typeof input === 'string' ? input : (input && input.url) || `${input || ''}`);
        if (target) {
          promise.then((response) => {
            if (response && response.ok) response.clone().json().then((json) => handle(target, json)).catch(() => {});
          }).catch(() => {});
        }
      } catch {}
      return promise;
    };
  }

  const XHR = window.XMLHttpRequest;
  if (XHR && XHR.prototype) {
    const rawOpen = XHR.prototype.open;
    XHR.prototype.open = function rmwFigmaSubscriptionOpen(method, url) {
      try {
        const target = targetOf(`${url || ''}`);
        if (target) {
          this.addEventListener('load', () => {
            try {
              if (this.status < 200 || this.status >= 300) return;
              const body = this.responseType === 'json' ? this.response
                : JSON.parse(this.responseType === '' || this.responseType === 'text' ? this.responseText : 'null');
              if (body) handle(target, body);
            } catch {}
          });
        }
      } catch {}
      return rawOpen.apply(this, arguments);
    };
  }
})();
