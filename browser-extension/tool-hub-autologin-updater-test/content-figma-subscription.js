// Figma subscription -> background -> backend (isolated world).
// Receives what content-figma-subscription-network.js read from Figma's own
// billing responses and sends it on as FIGMA_SYNC_SUBSCRIPTION
// (background-figma-subscription.js). An unchanged subscription is sent at
// most every 30 minutes.
(function installRmwFigmaSubscriptionRelay() {
  if (window !== window.top || window.__rmwFigmaSubscriptionRelay) return;
  window.__rmwFigmaSubscriptionRelay = true;

  const RESEND_UNCHANGED_MS = 30 * 60 * 1000;
  const last = {};   // "team:123" -> { key, at }

  function launchedCredentialId() {
    try {
      // content-figma.js's launch state, when this tab was opened from the dashboard.
      // eslint-disable-next-line no-undef
      return typeof STATE !== 'undefined' ? Number(STATE?.credential?.id || 0) || null : null;
    } catch {
      return null;
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-figma-subscription' || data.type !== 'FIGMA_SUBSCRIPTION') return;
    const p = data.payload || {};
    if (!p.parentId || !p.upcoming) return;

    const parent = `${p.parentType || 'team'}:${p.parentId}`;
    const key = JSON.stringify([p.upcoming, p.openInvoices]);
    const prev = last[parent];
    if (prev && prev.key === key && Date.now() - prev.at < RESEND_UNCHANGED_MS) return;
    last[parent] = { key, at: Date.now() };

    try {
      chrome.runtime.sendMessage({
        type: 'FIGMA_SYNC_SUBSCRIPTION',
        credentialId: launchedCredentialId(),
        hostname: location.hostname,
        pageUrl: location.origin + location.pathname,
        planParentType: p.parentType || 'team',
        planParentId: p.parentId,
        upcoming: p.upcoming,
        openInvoices: Array.isArray(p.openInvoices) ? p.openInvoices : [],
        fieldNames: p.fieldNames || [],
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          delete last[parent];                             // try again next time the page loads it
          console.warn('[RMW Figma] subscription sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Figma] subscription synced', {
          changed: result.changed, applied: result.applied, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  });
})();
