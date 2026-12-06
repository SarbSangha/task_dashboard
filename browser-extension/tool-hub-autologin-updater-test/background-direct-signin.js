// Direct sign-in exceptions (admin-controlled, per user + per tool).
//
// Normally a tool tab only gets credentials when it was opened from the
// dashboard's Launch button. An admin can grant a specific user a "direct
// sign-in" exception for a specific assigned tool (dashboard -> Tools ->
// Direct sign-in). For such a user, when a tool page has NO dashboard launch,
// background-main.js's TOOL_HUB_GET_LAUNCH_STATE handler calls
// tryDirectSigninLaunchForTab() below as its very last fallback.
//
// This asks the backend (/api/it-tools/direct-signin/extension/*), which only
// answers for users holding an active grant, and installs the result as an
// ordinary root launch for the tab - the same record activatePendingLaunchForTab
// builds for a dashboard launch. Everything downstream (credential fill,
// fresh-session prep, session clearing on close, usage/generation capture via
// the usage-tracking ticket) therefore runs unchanged.
//
// Loaded by background.js in its own try/catch after background-main.js, and
// only declares functions/constants at top level, so a problem here can never
// stop the rest of the extension from loading. All helpers it calls
// (getSettings, setActiveLaunch, ...) are background-main.js globals.

const DIRECT_SIGNIN_NEGATIVE_CACHE_MS = 60 * 1000;
const DIRECT_SIGNIN_EXTRA_TOOL_HOSTS = {
  // Not in TOOL_SESSION_DOMAINS; ChatGPT's own login lives on auth.openai.com.
  chatgpt: ['chatgpt.com', 'chat.openai.com', 'auth.openai.com'],
};
// toolSlug -> timestamp until which "no grant" is remembered, so users without
// an exception don't hit the backend on every tool page load.
const directSigninDeniedUntil = new Map();
// tabId -> in-flight promise, so the several scripts on one page that all ask
// for launch state at once don't mint several launches.
const directSigninInFlight = new Map();
// toolSlug -> the latest queued request for that tool (see tryDirectSigninLaunchForTab).
const directSigninToolQueue = new Map();

function directSigninHostMatchesTool(toolSlug, hostname) {
  const host = normalizeHostname(hostname);
  if (!host) return false;
  const slug = normalizeToolSlug(toolSlug);
  const domains = [
    ...getToolSessionDomains(slug),
    ...(DIRECT_SIGNIN_EXTRA_TOOL_HOSTS[slug] || []),
  ]
    .map((domain) => normalizeHostname(`${domain || ''}`.replace(/^\./, '')))
    .filter(Boolean);
  // Only the tool's own site - never accounts.google.com / Microsoft login
  // pages, which run under an opener-inherited launch instead.
  return domains.some((domain) => host === domain || host.endsWith(`.${domain}`));
}

async function directSigninRequest(path, body) {
  const settings = await getSettings();
  if (!settings.sessionToken) return null;
  const response = await fetchWithRetry(`${settings.apiBase}/api/it-tools/direct-signin/extension/${path}`, {
    method: 'POST',
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      'X-Session-Id': settings.sessionToken,
    },
    body: JSON.stringify(body),
  }, { attempts: 2, baseDelayMs: 400 });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data?.success) return null;
  return data;
}

// A live launch for the same tool in another tab (dashboard or direct) - reused
// for a second directly-opened tab so it shares the signed-in session instead
// of wiping it with a fresh launch.
async function findSiblingLaunchForDirectSignin(tabId, toolSlug) {
  const slug = normalizeToolSlug(toolSlug);
  const launchMap = await getActiveLaunchMap();
  const now = Date.now();
  const candidates = Object.entries(launchMap)
    .filter(([key, item]) => (
      key !== `${tabId}`
      && item?.ticket
      && normalizeToolSlug(item.toolSlug) === slug
      && Number(item.expiresAt || 0) > now
    ))
    .sort(([, a], [, b]) => Number(b.activatedAt || 0) - Number(a.activatedAt || 0));

  for (const [key, launch] of candidates) {
    if (await isTabStillOnTool(Number(key), slug)) {
      return launch;
    }
  }
  return null;
}

async function isTabStillOnTool(tabId, toolSlug) {
  if (!tabId || !chrome?.tabs?.get) return false;
  try {
    const tab = await chrome.tabs.get(tabId);
    return Boolean(tab?.url && directSigninHostMatchesTool(toolSlug, hostnameFromPageUrl(tab.url)));
  } catch {
    return false;
  }
}

async function runDirectSigninLaunch(tabId, toolSlug, hostname, pageUrl) {
  const slug = normalizeToolSlug(toolSlug);
  const resolvedHostname = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);
  const body = {
    tool_slug: toBackendToolSlug(slug),
    hostname: resolvedHostname,
    page_url: `${pageUrl || ''}`.slice(0, 2000),
  };

  // Second tab while the tool is already open elsewhere: confirm the grant is
  // still active, then share that tab's launch (non-root, like opener
  // inheritance) rather than starting - and clearing - a fresh session.
  const sibling = await findSiblingLaunchForDirectSignin(tabId, slug);
  if (sibling) {
    const check = await directSigninRequest('check', body);
    if (!check?.allowed) return null;
    await setActiveLaunch(tabId, { ...sibling, isRootLaunch: false });
    return (await getActiveLaunch(tabId, slug)) || sibling;
  }

  const data = await directSigninRequest('launch', body);
  if (!data?.extensionTicket) return null;

  const launch = {
    toolSlug: slug,
    hostname: resolvedHostname,
    ticket: `${data.extensionTicket}`.trim(),
    expiresAt: ticketExpiryToLocalMs(data.extensionTicketExpiresAt, data.serverTime),
    usageTrackingTicket: `${data.usageTrackingTicket || ''}`.trim(),
    usageTrackingTicketExpiresAt: ticketExpiryToLocalMs(data.usageTrackingTicketExpiresAt, data.serverTime),
    isRootLaunch: true,
    launchSource: 'direct_signin',
  };
  // The tool is already signed in in this browser with this same login (no
  // wipe since our last sign-in) - e.g. a tab whose launch lapsed, or one
  // the tool opened itself with no opener link (Figma Make): keep that live
  // session. Marking the launch prepared skips the content script's
  // "fresh session" wipe, which signed out every open tab of the tool.
  // A different login, or a session we didn't sign in, still starts fresh.
  if (await ownedToolSessionMatches(slug, data.credentialId)) {
    launch.freshSessionPreparedAt = Date.now();
    await setActiveLaunch(tabId, launch);
    await markRootSessionTab(tabId, launch.toolSlug);
    return (await getActiveLaunch(tabId, slug)) || launch;
  }
  // Same steps, same order, as activatePendingLaunchForTab (a dashboard launch).
  await clearGoogleSessionForFreshLaunch(launch.toolSlug);
  await setActiveLaunch(tabId, launch);
  await markRootSessionTab(tabId, launch.toolSlug);
  return (await getActiveLaunch(tabId, slug)) || launch;
}

async function tryDirectSigninLaunchForTab(tabId, toolSlug, hostname, pageUrl) {
  const slug = normalizeToolSlug(toolSlug);
  if (!tabId || !slug) return null;
  const pageHost = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);
  if (!directSigninHostMatchesTool(slug, pageHost)) return null;
  if (Number(directSigninDeniedUntil.get(slug) || 0) > Date.now()) return null;

  const key = `${tabId}`;
  if (directSigninInFlight.has(key)) return directSigninInFlight.get(key);

  // One tool at a time: when several tabs of the same tool load together
  // (browser restore, opening many links), the first decides. The rest then
  // see its outcome - the cached "no grant", or the launch it created (shared
  // as a sibling) - instead of each asking the backend, and, for a granted
  // user, instead of each minting a fresh launch that clears the session the
  // others just signed into.
  const previous = directSigninToolQueue.get(slug) || Promise.resolve();
  const promise = previous
    .then(async () => {
      if (Number(directSigninDeniedUntil.get(slug) || 0) > Date.now()) return null;
      const existing = await getActiveLaunch(tabId, slug);
      if (existing?.ticket) return existing;
      return runDirectSigninLaunch(tabId, slug, hostname, pageUrl);
    })
    .catch((error) => {
      console.debug('[RMW Tool Hub Auto Login] Direct sign-in check failed (non-fatal)', slug, error?.message);
      return null;
    })
    .then((launch) => {
      if (!launch?.ticket) {
        directSigninDeniedUntil.set(slug, Date.now() + DIRECT_SIGNIN_NEGATIVE_CACHE_MS);
      } else {
        directSigninDeniedUntil.delete(slug);
      }
      return launch;
    })
    .finally(() => {
      directSigninInFlight.delete(key);
      if (directSigninToolQueue.get(slug) === promise) directSigninToolQueue.delete(slug);
    });
  directSigninInFlight.set(key, promise);
  directSigninToolQueue.set(slug, promise);
  return promise;
}
