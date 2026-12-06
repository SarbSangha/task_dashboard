// ChatGPT subscription (plan, price, period, next renewal) -> backend Tool
// Renewals (backend routers/tool_subscription_router.py,
// utils/tool_subscription.py). Self-contained: its own onMessage listener
// answers only CHATGPT_SYNC_SUBSCRIPTION (background-main.js ignores unknown
// types), and it uses background-main.js's getSettings / getActiveLaunch
// globals at call time. Same ticket resolution as the tools' balance syncs.

async function handleChatGptSubscriptionMessage(message, senderTabId = 0, openerTabId = 0) {
  if (!message?.accountId || (!message.entitlement && !message.subscription)) {
    return { ok: false, error: 'Invalid subscription payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'chatgpt');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'chatgpt');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/chatgpt/subscription`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: Number(message.credentialId || 0) || null,
      tool_slug: 'chatgpt',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      account_id: message.accountId,
      plan_type: message.planType || null,
      entitlement: message.entitlement || {},
      subscription: message.subscription || {},
      latest_invoice: message.latestInvoice || null,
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
    if (message?.type !== 'CHATGPT_SYNC_SUBSCRIPTION') return false;
    handleChatGptSubscriptionMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
