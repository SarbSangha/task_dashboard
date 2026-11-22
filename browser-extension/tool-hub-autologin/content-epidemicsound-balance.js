// Epidemic Sound credits left -> background -> backend (isolated world).
// Receives what content-epidemicsound-balance-network.js read from Epidemic
// Sound's own credits response and sends it on as EPIDEMIC_SOUND_SYNC_BALANCE
// (background-epidemicsound-balance.js). The page loads credits on every
// page, so an unchanged balance is sent at most every 10 minutes (it only
// refreshes "last seen" on the server).
(function installRmwEpidemicBalanceRelay() {
  if (window !== window.top || window.__rmwEpidemicBalanceRelay) return;
  window.__rmwEpidemicBalanceRelay = true;

  const RESEND_UNCHANGED_MS = 10 * 60 * 1000;
  let last = { key: '', at: 0 };

  function launchedCredentialId() {
    try {
      // content-epidemicsound.js's launch state, when this tab was opened from the dashboard.
      // eslint-disable-next-line no-undef
      return typeof STATE !== 'undefined' ? Number(STATE?.credential?.id || 0) || null : null;
    } catch {
      return null;
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== location.origin) return;
    const data = event.data;
    if (!data || data.source !== 'rmw-epidemicsound-balance' || data.type !== 'EPIDEMIC_SOUND_CREDITS') return;
    const payload = data.payload || {};
    if (!payload.credits || typeof payload.credits.remaining !== 'number') return;

    const key = JSON.stringify([payload.accountEmail, payload.planName, payload.credits]);
    if (key === last.key && Date.now() - last.at < RESEND_UNCHANGED_MS) return;
    last = { key, at: Date.now() };

    try {
      chrome.runtime.sendMessage({
        type: 'EPIDEMIC_SOUND_SYNC_BALANCE',
        credentialId: launchedCredentialId(),
        hostname: location.hostname,
        pageUrl: location.href,
        credits: payload.credits,
        planName: payload.planName || null,
        accountEmail: payload.accountEmail || null,
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          last = { key: '', at: 0 };                       // try again on the next page load
          console.warn('[RMW Epidemic Sound] credit balance sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Epidemic Sound] credit balance synced', {
          remaining: payload.credits.remaining, changed: result.changed, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  });
})();
