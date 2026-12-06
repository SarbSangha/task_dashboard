// Splice subscription (plan, price, period, status) -> backend Tool Renewals
// (backend routers/tool_subscription_router.py, utils/tool_subscription.py).
// Self-contained: its own onMessage listener answers only
// SPLICE_SYNC_SUBSCRIPTION (background-main.js ignores unknown types), and it
// uses background-main.js's getSettings / getActiveLaunch globals at call time.
// The backend matches the account from this person's Splice launch.

async function handleSpliceSubscriptionMessage(message, senderTabId = 0, openerTabId = 0) {
  if (!Array.isArray(message?.cards) || !message.cards.length) {
    return { ok: false, error: 'Invalid subscription payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'splice');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'splice');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const pick = (card) => ({
    name: `${card?.name || ''}`.slice(0, 80),
    status: `${card?.status || ''}`.slice(0, 40),
    price: `${card?.price || ''}`.slice(0, 40),
    info: `${card?.info || ''}`.slice(0, 160),
  });
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/splice/subscription`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: null,
      tool_slug: 'splice',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      cards: message.cards.slice(0, 10).map(pick),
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
    if (message?.type !== 'SPLICE_SYNC_SUBSCRIPTION') return false;
    handleSpliceSubscriptionMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
