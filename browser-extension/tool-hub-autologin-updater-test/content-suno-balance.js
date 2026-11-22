// Suno credits left -> background -> backend (isolated world).
// Receives what content-suno-balance-network.js read from Suno's own billing
// response and sends it on as SUNO_SYNC_BALANCE (background-suno-balance.js).
// Suno reloads billing info on every page, so an unchanged balance is sent
// at most every 10 minutes (it only refreshes "last seen" on the server).
(function installRmwSunoBalanceRelay() {
  if (window !== window.top || window.__rmwSunoBalanceRelay) return;
  window.__rmwSunoBalanceRelay = true;

  const RESEND_UNCHANGED_MS = 10 * 60 * 1000;
  let last = { key: '', at: 0 };

  function launchedCredentialId() {
    try {
      // content-suno.js's launch state, when this tab was opened from the dashboard.
      // eslint-disable-next-line no-undef
      return typeof STATE !== 'undefined' ? Number(STATE?.credential?.id || 0) || null : null;
    } catch {
      return null;
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-suno-balance' || data.type !== 'SUNO_BILLING_INFO') return;
    const payload = data.payload || {};
    if (!payload.billing || typeof payload.billing.total_credits_left !== 'number') return;

    const key = JSON.stringify([payload.accountUserId, payload.billing]);
    if (key === last.key && Date.now() - last.at < RESEND_UNCHANGED_MS) return;
    last = { key, at: Date.now() };

    try {
      chrome.runtime.sendMessage({
        type: 'SUNO_SYNC_BALANCE',
        credentialId: launchedCredentialId(),
        hostname: location.hostname,
        pageUrl: location.href,
        billing: payload.billing,
        accountEmail: payload.accountEmail || null,
        accountUserId: payload.accountUserId || null,
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          last = { key: '', at: 0 };                       // try again on the next page load
          console.warn('[RMW Suno] credit balance sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Suno] credit balance synced', {
          total: payload.billing.total_credits_left, changed: result.changed, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  });
})();
