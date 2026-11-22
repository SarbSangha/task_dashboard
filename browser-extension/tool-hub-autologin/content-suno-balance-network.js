// Suno credits left -> dashboard (MAIN world, document_start).
// Suno's web app loads its billing info on every page:
//   GET https://suno.com/a/api/billing/info/        (seen live 2026-11-19)
//   GET https://studio-api-prod.suno.com/api/billing/info/   (older host, still matched)
// This watches the page's OWN response - it never calls Suno itself - keeps
// only the credit fields, adds which Suno login is signed in (from the
// page's Bearer token claims: email + Suno user id, nothing else), and hands
// it to content-suno-balance.js. Backend: routers/suno_balance_router.py.
(function installRmwSunoBalanceWatcher() {
  if (window !== window.top || window.__rmwSunoBalanceWatcher) return;
  window.__rmwSunoBalanceWatcher = true;

  const SOURCE = 'rmw-suno-balance';
  const BILLING_PATH_RE = /\/api\/billing\/info\/?$/i;
  const FIELDS = [
    'is_active', 'is_past_due', 'is_paused', 'is_gifted', 'subscription_type', 'plan',
    'total_credits_left', 'monthly_limit', 'monthly_usage', 'credits', 'visuals_credits_left',
    'download_usage', 'renews_on', 'renewal_date', 'period', 'current_period_end', 'cancel_on',
  ];

  function isBillingUrl(url) {
    try {
      const parsed = new URL(url, location.href);
      const host = parsed.hostname.toLowerCase();
      return (host === 'suno.com' || host.endsWith('.suno.com')) && BILLING_PATH_RE.test(parsed.pathname);
    } catch {
      return false;
    }
  }

  function headerValue(headers, name) {
    try {
      if (!headers) return '';
      if (typeof headers.get === 'function') return headers.get(name) || '';
      if (Array.isArray(headers)) {
        const hit = headers.find((pair) => `${pair?.[0] || ''}`.toLowerCase() === name);
        return hit ? `${hit[1] || ''}` : '';
      }
      const key = Object.keys(headers).find((k) => k.toLowerCase() === name);
      return key ? `${headers[key] || ''}` : '';
    } catch {
      return '';
    }
  }

  // Only the two claims needed to tell company accounts apart.
  function accountFromToken(authorization) {
    let token = `${authorization || ''}`.replace(/^Bearer\s+/i, '').trim();
    if (!token) {
      const cookie = document.cookie.split(';').map((c) => c.trim()).find((c) => c.startsWith('__session='));
      token = cookie ? cookie.slice('__session='.length) : '';
    }
    try {
      const part = token.split('.')[1] || '';
      const claims = JSON.parse(atob(part.replace(/-/g, '+').replace(/_/g, '/')));
      const email = `${claims['suno.com/claims/email'] || claims.email || ''}`.trim();
      const userId = `${claims['suno.com/claims/user_id'] || claims.sub || ''}`.trim();
      return { email: email.slice(0, 320) || null, userId: userId.slice(0, 80) || null };
    } catch {
      return { email: null, userId: null };
    }
  }

  function relay(json, authorization) {
    if (!json || typeof json !== 'object' || typeof json.total_credits_left !== 'number') return;
    const billing = {};
    for (const key of FIELDS) if (key in json) billing[key] = json[key];
    const account = accountFromToken(authorization);
    window.postMessage({
      source: SOURCE,
      type: 'SUNO_BILLING_INFO',
      payload: { billing, accountEmail: account.email, accountUserId: account.userId, capturedAt: Date.now() },
    }, location.origin);
  }

  const rawFetch = window.fetch;
  if (typeof rawFetch === 'function') {
    window.fetch = function rmwSunoBalanceFetch(input, init) {
      const promise = rawFetch.apply(this, arguments);
      try {
        const url = typeof input === 'string' ? input : (input && input.url) || `${input || ''}`;
        if (isBillingUrl(url)) {
          const authorization = headerValue(init && init.headers, 'authorization')
            || headerValue(input && input.headers, 'authorization');
          promise.then((response) => {
            if (response && response.ok) response.clone().json().then((json) => relay(json, authorization)).catch(() => {});
          }).catch(() => {});
        }
      } catch {}
      return promise;
    };
  }

  const XHR = window.XMLHttpRequest;
  if (typeof XHR === 'function') {
    const rawOpen = XHR.prototype.open;
    const rawSetHeader = XHR.prototype.setRequestHeader;
    const rawSend = XHR.prototype.send;
    XHR.prototype.open = function rmwSunoBalanceOpen(method, url, ...rest) {
      this.__rmwSunoBalanceUrl = isBillingUrl(url) ? `${url}` : '';
      return rawOpen.call(this, method, url, ...rest);
    };
    XHR.prototype.setRequestHeader = function rmwSunoBalanceHeader(name, value) {
      if (this.__rmwSunoBalanceUrl && `${name}`.toLowerCase() === 'authorization') this.__rmwSunoBalanceAuth = value;
      return rawSetHeader.call(this, name, value);
    };
    XHR.prototype.send = function rmwSunoBalanceSend(...args) {
      if (this.__rmwSunoBalanceUrl) {
        this.addEventListener('loadend', function () {
          try {
            if (this.status < 200 || this.status >= 300) return;
            const json = this.responseType === 'json' ? this.response
              : (this.responseType === '' || this.responseType === 'text') ? JSON.parse(this.responseText) : null;
            relay(json, this.__rmwSunoBalanceAuth);
          } catch {}
        });
      }
      return rawSend.apply(this, args);
    };
  }
})();
