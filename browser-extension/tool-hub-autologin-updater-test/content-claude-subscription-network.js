// Claude subscription (plan, price, billing period, next charge) -> dashboard
// Tool Renewals (MAIN world, document_start).
// When someone opens Claude's Settings -> Billing, the page itself loads
//   GET /api/organizations/{uuid}/subscription_details   (seen live 2026-11-25)
// and, on every page, the signed-in account and its organizations (plan
// capabilities such as claude_pro / claude_max / raven = Team).
// This watches the page's OWN responses - it never calls Claude itself -
// keeps only plan/price/date fields (nothing about cards or payment methods),
// the signed-in login and the plan, and hands them to
// content-claude-subscription.js. Backend: routers/tool_subscription_router.py.
(function installRmwClaudeSubscriptionWatcher() {
  if (window !== window.top || window.__rmwClaudeSubscriptionWatcher) return;
  window.__rmwClaudeSubscriptionWatcher = true;

  const SOURCE = 'rmw-claude-subscription';
  const SUBSCRIPTION_PATH_RE = /^\/api\/organizations\/([0-9a-f-]{20,})\/subscription_details\/?$/i;
  const ACCOUNT_PATH_RE = /^\/api\/(account|bootstrap|organizations)(\/|$)/i;
  // Only these kinds of fields leave the page...
  const KEEP_KEY_RE = /(interval|currency|charge|plan|status|amount|price|total|seat|quantity|tier|product|cancel|ending|renew|trial|period|pause|discount|schedule)/i;
  // ...and never anything about how it's paid or who pays.
  const DROP_KEY_RE = /(card|payment|brand|last4|last_4|exp_|expir|address|email|name|url|invoice|token|secret|tax|customer|billing_details|phone)/i;
  const INFO_WAIT_MS = 4000;

  let account = { email: null, plans: {} };   // plans: organization uuid -> "Pro" / "Max" / "Team"
  let accountSeen = false;

  function planFromCapabilities(capabilities) {
    const caps = new Set((Array.isArray(capabilities) ? capabilities : []).map((c) => `${c}`.toLowerCase()));
    if (caps.has('claude_max')) return 'Max';
    if (caps.has('raven')) return 'Team';
    if (caps.has('claude_pro')) return 'Pro';
    return null;
  }

  // Any { uuid, capabilities } organization and the account's email_address,
  // wherever they sit in an account / bootstrap / organizations response.
  function noteAccount(json) {
    const seen = new Set();
    const visit = (node, depth) => {
      if (!node || typeof node !== 'object' || depth > 6 || seen.has(node)) return;
      seen.add(node);
      if (Array.isArray(node)) { node.slice(0, 50).forEach((item) => visit(item, depth + 1)); return; }
      if (typeof node.uuid === 'string' && Array.isArray(node.capabilities)) {
        const plan = planFromCapabilities(node.capabilities);
        if (plan) account.plans[node.uuid] = plan;
      }
      if (!account.email && typeof node.email_address === 'string' && node.email_address.includes('@')) {
        account.email = node.email_address.slice(0, 320);
      }
      Object.values(node).forEach((value) => visit(value, depth + 1));
    };
    visit(json, 0);
    accountSeen = true;
  }

  function keepFields(json) {
    const kept = {};
    for (const [key, value] of Object.entries(json || {})) {
      if (!KEEP_KEY_RE.test(key) || DROP_KEY_RE.test(key)) continue;
      if (value === null || ['string', 'number', 'boolean'].includes(typeof value)) {
        kept[key] = typeof value === 'string' ? value.slice(0, 120) : value;
      } else if (value && typeof value === 'object' && !Array.isArray(value)) {
        // e.g. price: { amount, currency } - one level, same rules
        const inner = {};
        for (const [k, v] of Object.entries(value)) {
          if (DROP_KEY_RE.test(k)) continue;
          if (v === null || ['string', 'number', 'boolean'].includes(typeof v)) inner[k] = typeof v === 'string' ? v.slice(0, 120) : v;
        }
        if (Object.keys(inner).length) kept[key] = inner;
      }
    }
    return kept;
  }

  function relaySubscription(organizationId, json) {
    if (!json || typeof json !== 'object' || Array.isArray(json)) return;
    const subscription = keepFields(json);
    if (!Object.keys(subscription).length) return;
    const fieldNames = Object.keys(json).slice(0, 200);   // names only, for keeping the parser current
    const send = () => window.postMessage({
      source: SOURCE,
      type: 'CLAUDE_SUBSCRIPTION',
      payload: {
        subscription,
        fieldNames,
        organizationId,
        planName: account.plans[organizationId] || null,
        accountEmail: account.email,
        capturedAt: Date.now(),
      },
    }, location.origin);
    if (accountSeen) send();
    else window.setTimeout(send, INFO_WAIT_MS);     // the account response usually lands first
  }

  function kindOf(url) {
    try {
      const parsed = new URL(url, location.href);
      if (parsed.origin !== location.origin) return null;
      const match = parsed.pathname.match(SUBSCRIPTION_PATH_RE);
      if (match) return { kind: 'subscription', organizationId: match[1] };
      if (ACCOUNT_PATH_RE.test(parsed.pathname) && !/\/(chat_conversations|projects|files|artifacts)/i.test(parsed.pathname)) {
        return { kind: 'account' };
      }
    } catch {}
    return null;
  }

  function handle(target, json) {
    if (target.kind === 'subscription') relaySubscription(target.organizationId, json);
    else noteAccount(json);
  }

  const rawFetch = window.fetch;
  if (typeof rawFetch === 'function') {
    window.fetch = function rmwClaudeSubscriptionFetch(input) {
      const promise = rawFetch.apply(this, arguments);
      try {
        const target = kindOf(typeof input === 'string' ? input : (input && input.url) || `${input || ''}`);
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
  if (typeof XHR === 'function') {
    const rawOpen = XHR.prototype.open;
    const rawSend = XHR.prototype.send;
    XHR.prototype.open = function rmwClaudeSubscriptionOpen(method, url, ...rest) {
      this.__rmwClaudeSubscriptionTarget = kindOf(url);
      return rawOpen.call(this, method, url, ...rest);
    };
    XHR.prototype.send = function rmwClaudeSubscriptionSend(...args) {
      const target = this.__rmwClaudeSubscriptionTarget;
      if (target) {
        this.addEventListener('loadend', function () {
          try {
            if (this.status < 200 || this.status >= 300) return;
            const json = this.responseType === 'json' ? this.response
              : (this.responseType === '' || this.responseType === 'text') ? JSON.parse(this.responseText) : null;
            handle(target, json);
          } catch {}
        });
      }
      return rawSend.apply(this, args);
    };
  }
})();
