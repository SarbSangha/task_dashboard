// ChatGPT subscription (plan, price, billing period, next renewal) -> dashboard
// Tool Renewals (MAIN world, document_start). Seen live 2026-11-25:
//   GET /backend-api/accounts/check/v4-2023-04-27   every page - per workspace
//       account.plan_type + entitlement {renews_at, cancels_at, billing_period,
//       billing_currency, has_active_subscription, ...}
//   GET /backend-api/subscriptions?account_id=...    Settings -> Billing
//   GET /backend-api/payments/transaction-history    Settings -> Billing: the
//       payments, newest first (amount in minor units: 169407 = ₹1,694.07)
// This watches the page's OWN responses - it never calls ChatGPT itself and
// never reads request headers or tokens - keeps only plan/price/date fields
// (no emails, names, card or invoice links), and hands them to
// content-chatgpt-subscription.js. Backend: routers/tool_subscription_router.py.
(function installRmwChatGptSubscriptionWatcher() {
  if (window !== window.top || window.__rmwChatGptSubscriptionWatcher) return;
  window.__rmwChatGptSubscriptionWatcher = true;

  const SOURCE = 'rmw-chatgpt-subscription';
  const ENTITLEMENT_KEYS = ['has_active_subscription', 'is_active_subscription_gratis', 'subscription_plan',
    'expires_at', 'renews_at', 'cancels_at', 'billing_period', 'billing_currency', 'is_delinquent'];
  const SUBSCRIPTION_KEYS = ['plan_type', 'is_active', 'active_start', 'active_until', 'billing_period', 'will_renew',
    'cancellation_outcome', 'billing_currency', 'is_delinquent', 'seats_entitled', 'seats_in_use'];
  const SEND_DELAY_MS = 1500;   // let the billing page's three responses arrive, then send once

  const byAccount = {};         // workspace id -> { planType, entitlement, subscription, latestInvoice, fieldNames }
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

  function queue(accountId) {
    if (!accountId) return;
    window.clearTimeout(timers[accountId]);
    timers[accountId] = window.setTimeout(() => {
      const state = byAccount[accountId];
      if (!state || (!state.entitlement && !state.subscription)) return;
      window.postMessage({ source: SOURCE, type: 'CHATGPT_SUBSCRIPTION', payload: { accountId, ...state, capturedAt: Date.now() } },
        location.origin);
    }, SEND_DELAY_MS);
  }

  function update(accountId, patch) {
    if (!accountId) return;
    const state = byAccount[accountId] || (byAccount[accountId] = { fieldNames: [] });
    Object.assign(state, patch);
    queue(accountId);
  }

  function noteAccountsCheck(json) {
    const accounts = json && typeof json.accounts === 'object' ? json.accounts : null;
    if (!accounts) return;
    for (const [key, entry] of Object.entries(accounts)) {
      const ent = entry && entry.entitlement;
      if (!ent || !ent.has_active_subscription) continue;     // only paid workspaces
      const accountId = `${(entry.account && entry.account.account_id) || key || ''}`.slice(0, 120);
      update(accountId, {
        planType: `${(entry.account && entry.account.plan_type) || ''}`.slice(0, 40) || null,
        entitlement: pick(ent, ENTITLEMENT_KEYS),
        fieldNames: Object.keys(ent).slice(0, 100),
      });
    }
  }

  function noteSubscription(accountId, json) {
    if (!json || typeof json !== 'object' || !accountId) return;
    const patch = { subscription: pick(json, SUBSCRIPTION_KEYS) };
    if (json.entitlement && typeof json.entitlement === 'object') patch.entitlement = pick(json.entitlement, ENTITLEMENT_KEYS);
    if (json.plan_type) patch.planType = `${json.plan_type}`.slice(0, 40);
    update(accountId, patch);
  }

  function noteTransactions(accountId, json) {
    const list = Array.isArray(json && json.transactions) ? json.transactions : [];
    const invoice = list.find((t) => t && t.product && t.product.type === 'subscription' && `${t.status}`.toLowerCase() === 'paid');
    if (!invoice || !accountId) return;
    update(accountId, {
      latestInvoice: {
        amount: typeof invoice.amount === 'number' ? invoice.amount : null,
        currency: `${invoice.currency || ''}`.slice(0, 8),
        status: 'paid',
        createdAt: `${invoice.created_at || ''}`.slice(0, 40),
      },
    });
  }

  function targetOf(url) {
    try {
      const parsed = new URL(url, location.href);
      if (parsed.origin !== location.origin) return null;
      const path = parsed.pathname;
      const accountId = (parsed.searchParams.get('account_id') || '').slice(0, 120);
      if (/^\/backend-api\/accounts\/check\//i.test(path)) return { kind: 'check' };
      if (/^\/backend-api\/subscriptions\/?$/i.test(path)) return { kind: 'subscription', accountId };
      if (/^\/backend-api\/payments\/transaction-history\/?$/i.test(path)) return { kind: 'transactions', accountId };
    } catch {}
    return null;
  }

  function handle(target, json) {
    if (target.kind === 'check') noteAccountsCheck(json);
    else if (target.kind === 'subscription') noteSubscription(target.accountId, json);
    else noteTransactions(target.accountId, json);
  }

  const rawFetch = window.fetch;
  if (typeof rawFetch === 'function') {
    window.fetch = function rmwChatGptSubscriptionFetch(input) {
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
})();
