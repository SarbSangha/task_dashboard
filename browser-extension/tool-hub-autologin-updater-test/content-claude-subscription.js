// Claude subscription -> background -> backend (isolated world).
// Receives what content-claude-subscription-network.js read from Claude's own
// subscription_details response and sends it on as CLAUDE_SYNC_SUBSCRIPTION
// (background-claude-subscription.js). An unchanged subscription is sent at
// most every 30 minutes (it only refreshes "last seen" on the server).
(function installRmwClaudeSubscriptionRelay() {
  if (window !== window.top || window.__rmwClaudeSubscriptionRelay) return;
  window.__rmwClaudeSubscriptionRelay = true;

  const RESEND_UNCHANGED_MS = 30 * 60 * 1000;
  let last = { key: '', at: 0 };

  function launchedCredentialId() {
    try {
      // content-claude.js's launch state, when this tab was opened from the dashboard.
      // eslint-disable-next-line no-undef
      return typeof STATE !== 'undefined' ? Number(STATE?.credential?.id || 0) || null : null;
    } catch {
      return null;
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-claude-subscription' || data.type !== 'CLAUDE_SUBSCRIPTION') return;
    const payload = data.payload || {};
    if (!payload.subscription || typeof payload.subscription !== 'object') return;

    const key = JSON.stringify([payload.organizationId, payload.accountEmail, payload.planName, payload.subscription]);
    if (key === last.key && Date.now() - last.at < RESEND_UNCHANGED_MS) return;
    last = { key, at: Date.now() };

    try {
      chrome.runtime.sendMessage({
        type: 'CLAUDE_SYNC_SUBSCRIPTION',
        credentialId: launchedCredentialId(),
        hostname: location.hostname,
        pageUrl: location.origin + location.pathname,   // never the #settings/... fragment or query
        subscription: payload.subscription,
        fieldNames: payload.fieldNames || [],
        organizationId: payload.organizationId || null,
        planName: payload.planName || null,
        accountEmail: payload.accountEmail || null,
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          last = { key: '', at: 0 };                       // try again next time the page loads it
          console.warn('[RMW Claude] subscription sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Claude] subscription synced', {
          changed: result.changed, applied: result.applied, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  });
})();
