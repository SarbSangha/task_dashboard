// Suno credits left -> backend "credits left" (backend routers/suno_balance_router.py,
// utils/suno_balance.py). Self-contained: its own onMessage listener answers
// only SUNO_SYNC_BALANCE (background-main.js ignores unknown types), and it
// uses background-main.js's getSettings / getActiveLaunch globals at call time.
// Same ticket resolution as the other tools' balance syncs.

async function handleSunoBalanceMessage(message, senderTabId = 0, openerTabId = 0) {
  const billing = message?.billing;
  if (!billing || typeof billing.total_credits_left !== 'number') {
    return { ok: false, error: 'Invalid billing payload' };
  }
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-R11-E-06 (round 11): the real sender tab first, like SEC-045
  const directLaunch = await getActiveLaunch(tabId, 'suno');
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, 'suno');
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/suno/balance`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: Number(message.credentialId || 0) || null,
      tool_slug: 'suno',
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: activeLaunch?.ticket || null,
      usage_ticket: activeLaunch?.usageTrackingTicket || null,
      billing,
      account_email: message.accountEmail || null,
      account_user_id: message.accountUserId || null,
    }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    return { ok: false, error: data?.detail || `Balance sync failed (${response.status})` };
  }
  return { ok: true, ...data };
}

if (chrome?.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (message?.type !== 'SUNO_SYNC_BALANCE') return false;
    handleSunoBalanceMessage(message, sender?.tab?.id || 0, sender?.tab?.openerTabId || 0)
      .then(sendResponse)
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  });
}
