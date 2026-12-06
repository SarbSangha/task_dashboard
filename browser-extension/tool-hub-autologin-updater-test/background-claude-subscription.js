// Claude subscription (plan, price, period, next charge) -> backend Tool
// Renewals (backend routers/tool_subscription_router.py,
// utils/tool_subscription.py). Self-contained: its own onMessage listener
// answers only CLAUDE_SYNC_SUBSCRIPTION (background-main.js ignores unknown
// types), and it uses background-main.js's getSettings / getActiveLaunch
// globals at call time. Same ticket resolution as the tools' balance syncs.

async function handleClaudeSubscriptionMessage(message, senderTabId = 0, openerTabId = 0) {
  const subscription = message?.subscription;
  if (!subscription || typeof subscription !== 'object' || Array.isArray(subscription)) {
    return { ok: false, error: 'Invalid subscription payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'claude');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'claude');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/claude/subscription`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: Number(message.credentialId || 0) || null,
      tool_slug: 'claude',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      subscription,
      field_names: Array.isArray(message.fieldNames) ? message.fieldNames.slice(0, 200) : [],
      organization_id: message.organizationId || null,
      plan_name: message.planName || null,
      account_email: message.accountEmail || null,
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
    if (message?.type !== 'CLAUDE_SYNC_SUBSCRIPTION') return false;
    handleClaudeSubscriptionMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
