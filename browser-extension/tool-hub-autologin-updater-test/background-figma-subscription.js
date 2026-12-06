// Figma subscription (plan, price, period, next renewal) -> backend Tool
// Renewals (backend routers/tool_subscription_router.py,
// utils/tool_subscription.py). Self-contained: its own onMessage listener
// answers only FIGMA_SYNC_SUBSCRIPTION (background-main.js ignores unknown
// types), and it uses background-main.js's getSettings / getActiveLaunch
// globals at call time. Same ticket resolution as the tools' balance syncs.

async function handleFigmaSubscriptionMessage(message, senderTabId = 0, openerTabId = 0) {
  if (!message?.planParentId || !message.upcoming) {
    return { ok: false, error: 'Invalid subscription payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'figma');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'figma');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/figma/subscription`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: Number(message.credentialId || 0) || null,
      tool_slug: 'figma',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      plan_parent_type: message.planParentType || 'team',
      plan_parent_id: message.planParentId,
      upcoming: message.upcoming,
      open_invoices: Array.isArray(message.openInvoices) ? message.openInvoices.slice(0, 50) : [],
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
    if (message?.type !== 'FIGMA_SYNC_SUBSCRIPTION') return false;
    handleFigmaSubscriptionMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
