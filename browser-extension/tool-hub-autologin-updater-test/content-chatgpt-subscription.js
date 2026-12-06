// ChatGPT subscription -> background -> backend (isolated world).
// Receives what content-chatgpt-subscription-network.js read from ChatGPT's
// own responses and sends it on as CHATGPT_SYNC_SUBSCRIPTION
// (background-chatgpt-subscription.js). accounts/check loads on every page, so
// an unchanged subscription is sent at most every 30 minutes.
(function installRmwChatGptSubscriptionRelay() {
  if (window !== window.top || window.__rmwChatGptSubscriptionRelay) return;
  window.__rmwChatGptSubscriptionRelay = true;

  const RESEND_UNCHANGED_MS = 30 * 60 * 1000;
  const last = {};   // workspace id -> { key, at }

  function launchedCredentialId() {
    try {
      // content-chatgpt.js's launch state, when this tab was opened from the dashboard.
      // eslint-disable-next-line no-undef
      return typeof CTX !== 'undefined' ? Number(CTX?.credential?.id || 0) || null : null;
    } catch {
      return null;
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-chatgpt-subscription' || data.type !== 'CHATGPT_SUBSCRIPTION') return;
    const p = data.payload || {};
    if (!p.accountId || (!p.entitlement && !p.subscription)) return;

    const key = JSON.stringify([p.planType, p.entitlement, p.subscription, p.latestInvoice]);
    const prev = last[p.accountId];
    if (prev && prev.key === key && Date.now() - prev.at < RESEND_UNCHANGED_MS) return;
    last[p.accountId] = { key, at: Date.now() };

    try {
      chrome.runtime.sendMessage({
        type: 'CHATGPT_SYNC_SUBSCRIPTION',
        credentialId: launchedCredentialId(),
        hostname: location.hostname,
        pageUrl: location.origin + location.pathname,
        accountId: p.accountId,
        planType: p.planType || null,
        entitlement: p.entitlement || {},
        subscription: p.subscription || {},
        latestInvoice: p.latestInvoice || null,
        fieldNames: p.fieldNames || [],
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          delete last[p.accountId];                        // try again next time the page loads it
          console.warn('[RMW ChatGPT] subscription sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW ChatGPT] subscription synced', {
          changed: result.changed, applied: result.applied, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  });
})();
