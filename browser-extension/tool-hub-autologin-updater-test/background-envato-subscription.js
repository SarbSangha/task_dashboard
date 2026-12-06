// Envato subscription (plan, price, period, next renewal) -> backend Tool
// Renewals (backend routers/tool_subscription_router.py,
// utils/tool_subscription.py). Self-contained: its own onMessage listener
// answers only ENVATO_SYNC_SUBSCRIPTION (background-main.js ignores unknown
// types), and it uses background-main.js's getSettings / getActiveLaunch
// globals at call time. The account page opens in the tab launched for
// app.envato.com (or a tab opened from it), so that launch decides the account.

async function handleEnvatoSubscriptionMessage(message, senderTabId = 0, openerTabId = 0) {
  if (!message?.renewalText) {
    return { ok: false, error: 'Invalid subscription payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'envato');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'envato');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/envato/subscription`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: null,   // the backend matches the account from this person's launch
      tool_slug: 'envato',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      plan_name: message.planName || null,
      renewal_text: `${message.renewalText}`.slice(0, 500),
      field_names: Array.isArray(message.fieldNames) ? message.fieldNames.slice(0, 200) : [],
    }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    return { ok: false, error: data?.detail || `Subscription sync failed (${response.status})` };
  }
  return { ok: true, ...data };
}

if (chrome?.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message?.type !== 'ENVATO_SYNC_SUBSCRIPTION') return false;
    handleEnvatoSubscriptionMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
