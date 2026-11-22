// Epidemic Sound credits left -> dashboard (MAIN world, document_start).
// Epidemic Sound's web app loads, on every page:
//   GET /json/workspace/credits/info   the "Credits - Balance" menu (seen live 2026-11-19)
//   GET /session/user/                 the signed-in login and its workspaces (plan)
// This watches the page's OWN responses - it never calls Epidemic Sound
// itself - keeps only the credit fields, the login and the workspace's plan
// name, and hands them to content-epidemicsound-balance.js.
// Backend: routers/epidemicsound_balance_router.py.
(function installRmwEpidemicBalanceWatcher() {
  if (window !== window.top || window.__rmwEpidemicBalanceWatcher) return;
  window.__rmwEpidemicBalanceWatcher = true;

  const SOURCE = 'rmw-epidemicsound-balance';
  const CREDITS_PATH_RE = /\/json\/workspace\/credits\/info\/?$/i;
  const SESSION_PATH_RE = /\/session\/user\/?$/i;
  const FIELDS = ['workspace_id', 'total', 'used', 'remaining', 'renewal_policy', 'renews_at',
    'renewable_total', 'renewable_used', 'otc_total', 'otc_used'];
  const SESSION_WAIT_MS = 4000;

  let account = { email: null, plans: {} };   // plans: workspace id -> plan name
  let sessionSeen = false;

  function kindOf(url) {
    try {
      const parsed = new URL(url, location.href);
      const host = parsed.hostname.toLowerCase();
      if (host !== 'epidemicsound.com' && !host.endsWith('.epidemicsound.com')) return '';
      if (CREDITS_PATH_RE.test(parsed.pathname)) return 'credits';
      if (SESSION_PATH_RE.test(parsed.pathname)) return 'session';
    } catch {}
    return '';
  }

  function noteSession(json) {
    const user = json?.sessionData?.user;
    if (!user || user.isAnonymous) return;
    const name = `${user.userName || ''}`.trim();
    const plans = {};
    for (const ws of Array.isArray(user.workspaces) ? user.workspaces : []) {
      if (ws?.id) plans[ws.id] = `${ws.productName || ws.productCode || ws.entitlementProductCode || ''}`.slice(0, 80) || null;
    }
    account = { email: name.includes('@') ? name.slice(0, 320) : null, plans };
    sessionSeen = true;
  }

  function relayCredits(json) {
    if (!json || typeof json !== 'object' || typeof json.remaining !== 'number') return;
    const credits = {};
    for (const key of FIELDS) if (key in json) credits[key] = json[key];
    const send = () => window.postMessage({
      source: SOURCE,
      type: 'EPIDEMIC_SOUND_CREDITS',
      payload: {
        credits,
        accountEmail: account.email,
        planName: account.plans[credits.workspace_id] || null,
        capturedAt: Date.now(),
      },
    }, location.origin);
    if (sessionSeen) send();
    else window.setTimeout(send, SESSION_WAIT_MS);     // the session response usually lands first
  }

  function handle(kind, json) {
    if (kind === 'session') noteSession(json);
    else if (kind === 'credits') relayCredits(json);
  }

  const rawFetch = window.fetch;
  if (typeof rawFetch === 'function') {
    window.fetch = function rmwEpidemicBalanceFetch(input) {
      const promise = rawFetch.apply(this, arguments);
      try {
        const kind = kindOf(typeof input === 'string' ? input : (input && input.url) || `${input || ''}`);
        if (kind) {
          promise.then((response) => {
            if (response && response.ok) response.clone().json().then((json) => handle(kind, json)).catch(() => {});
          }).catch(() => {});
        }
      } catch {}
      return promise;
    };
  }

  const XHR = window.XMLHttpRequest;
  if (typeof XHR === 'function') {
    const rawOpen = XHR.prototype.open;
    const rawSend = XHR.prototype.send;
    XHR.prototype.open = function rmwEpidemicBalanceOpen(method, url, ...rest) {
      this.__rmwEpidemicBalanceKind = kindOf(url);
      return rawOpen.call(this, method, url, ...rest);
    };
    XHR.prototype.send = function rmwEpidemicBalanceSend(...args) {
      const kind = this.__rmwEpidemicBalanceKind;
      if (kind) {
        this.addEventListener('loadend', function () {
          try {
            if (this.status < 200 || this.status >= 300) return;
            const json = this.responseType === 'json' ? this.response
              : (this.responseType === '' || this.responseType === 'text') ? JSON.parse(this.responseText) : null;
            handle(kind, json);
          } catch {}
        });
      }
      return rawSend.apply(this, args);
    };
  }
})();
