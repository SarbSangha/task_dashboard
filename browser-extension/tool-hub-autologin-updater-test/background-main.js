const DEFAULT_API_BASE = 'https://dashboard.ritzmediaworld.in';
const ACTIVE_TAB_LAUNCHES_STORAGE_KEY = 'activeExtensionTabLaunches';
// Tracks, independently of activeExtensionTabLaunches above, which tab was
// THE dashboard-launched tab for a CLEAR_SESSION_ON_CLOSE_TOOLS tool - see
// markRootSessionTab's comment for why this has to live separately from the
// ticket-based launch map.
const ROOT_SESSION_TABS_STORAGE_KEY = 'rmw_root_session_tabs_v1';
const PASSWORD_SAVING_STATE_STORAGE_KEY = 'passwordSavingSuppressionState';
const USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY = 'pendingUsageEventReports';
const USAGE_EVENT_RETRY_ALARM = 'retryPendingUsageEvents';
const USAGE_EVENT_RETRY_QUEUE_LIMIT = 200;
const USAGE_EVENT_RETRY_MAX_ATTEMPTS = 8;
const USAGE_EVENT_RETRY_BATCH_LIMIT = 20;
// Exact dashboard / API hosts only (see content-dashboard.js). A hosting
// suffix like *.onrender.com or *.workers.dev must never be trusted: anyone
// can create a free page there and point the extension, with the user's real
// session token, at their own server.
const DASHBOARD_HOSTS = new Set([
  'dashboard.ritzmediaworld.in',
  'dashboard.ritzmediaworld.com',
  'task-dashboard-fg5d.onrender.com',
  'task-dashboard-1-um9m.onrender.com',
  'localhost',
  '127.0.0.1',
]);
// Local development hosts (this computer only) are the only ones allowed over
// plain http. The office LAN IP 192.168.1.15 is no longer trusted (SEC-004).
const DASHBOARD_LOCAL_HOSTS = new Set(['localhost', '127.0.0.1']);
// Round 11 (SEC-R11-E-03): a local dashboard is trusted only on its own ports - the Vite dev
// server (5173), Vite preview (4173) and the backend serving the built dashboard (8000). Any
// other local web app (another project's dev server, a tool, a malicious dev dependency) on
// localhost could otherwise point the extension at its own API server with its own token.
const DASHBOARD_LOCAL_PORTS = new Set(['5173', '4173', '8000']);
const FLOW_HOME_URL = 'https://labs.google/fx';
const FLOW_DIRECT_ROUTE_URL = 'https://labs.google/fx/tools/flow';
const CREDENTIAL_CONTINUATION_LIMIT = 6;
// Reported bug: a DIRECT_TICKET_ONLY_TOOLS user (Claude) would finish their
// email verification and get bounced straight back to the login page,
// storage wiped, as if signing in had cleared their own cookies. Root cause:
// markAuthTransition() (called right before content-claude.js navigates to
// the fetched magic-link URL) already recorded authTransitionAt, but nothing
// ever consulted it - getActiveLaunchMap()'s pruning below only looked at
// the ticket's own 20min expiresAt. Waiting for/fetching the actual
// verification email can itself eat deep into that 20min budget on a slow
// mail delivery, so the ticket could expire moments into (or during) the
// final redirect back to the authenticated workspace. These tools have no
// continuation-launch fallback by design (that's the whole point of
// "direct ticket only"), so the very next launch-state check right after
// verification found nothing, was treated as an unauthorized manual visit,
// and enforceDashboardOnlyAccess() wiped everything. This grants a fresh,
// generous grace window from the moment of that final hand-off - separate
// from and not a general extension of the original ticket clock - so the
// last leg of a real in-flight verification survives even if the earlier
// email wait nearly used up the ticket's normal lifetime.
const AUTH_TRANSITION_GRACE_MS = 10 * 60 * 1000;
// Strict dashboard-only: these tools only auto-fill when opened with a direct
// per-tab launch ticket from the dashboard. Pending-launch activation, opener
// inheritance and recent-launch reuse are all refused, so a manual/direct visit
// (typed URL, bookmark, or navigating to the login page) can never auto-fill.
const DIRECT_TICKET_ONLY_TOOLS = new Set([
  'behance', 'claude', 'genspark', 'pinterest', 'suno', 'epidemic-sound', 'splice', 'enhancor',
  'canva', 'chatgpt', 'elevenlabs', 'envato', 'flow', 'freepik', 'grammarly', 'heygen',
  'higgsfield', 'kling', 'kling-ai', 'klingai', 'semrush', 'figma',
]);
// Tools whose session is wiped when the launched tab closes, so a shared
// dashboard login does not linger. Google-login tools launch in incognito and
// clear automatically; the email/password tools below launch in a normal
// window where cookies would otherwise persist and leak the shared session.
const CLEAR_SESSION_ON_CLOSE_TOOLS = new Set([
  'behance', 'claude', 'chatgpt', 'freepik', 'genspark', 'pinterest', 'flow',
  'envato', 'grammarly', 'higgsfield', 'figma',
  // Reported live: signing into Suno with account X, then ElevenLabs, signed
  // ElevenLabs into X too - sometimes without even showing Google's account
  // chooser. Root cause: every one of these launches in a fresh Incognito
  // window, but MULTIPLE Incognito windows opened while at least one is
  // already open share the SAME cookie jar (a Chrome behavior, not something
  // this extension controls) - so Google's OWN session for the first tool
  // was still "live" when the second tool's OAuth popup opened, and Google
  // silently reused it. flow/genspark/behance/pinterest were already covered
  // here (see their entries in TOOL_OPTIONAL_SESSION_DOMAINS and the
  // includeGoogle check below) for the identical reason - these five share
  // the same architecture (Google-capable credential + incognito launch) and
  // were simply missed.
  'suno', 'elevenlabs', 'kling', 'kling-ai', 'klingai', 'heygen', 'epidemic-sound', 'splice',
]);
const TOOL_SESSION_DOMAINS = {
  behance: [
    'behance.net',
    'www.behance.net',
    'adobe.com',
    'www.adobe.com',
    'account.adobe.com',
    'auth.services.adobe.com',
    'adobeid-na1.services.adobe.com',
    'ims-na1.adobelogin.com',
  ],
  canva: ['canva.com', 'www.canva.com'],
  claude: ['claude.ai', 'www.claude.ai'],
  enhancor: ['enhancor.ai', 'www.enhancor.ai', 'app.enhancor.ai'],
  envato: ['envato.com', 'www.envato.com', 'app.envato.com', 'elements.envato.com', 'market.envato.com'],
  freepik: ['freepik.com', 'www.freepik.com', 'magnific.com', 'www.magnific.com'],
  // 2026-09-07: Google Flow moved off labs.google/fx/tools/flow onto its own
  // flow.google.com domain - the launch URL still routes through labs.google
  // (see normalizeFlowLaunchUrl/FLOW_DIRECT_ROUTE_URL below, which Google's
  // own redirect then hands off to flow.google.com), but the actual tool UI
  // - and every generate request content-flow-network.js needs to gate -
  // lives at flow.google.com. Without this, the tab is not recognized as
  // "still on the tool" the moment that redirect lands, and (flow being in
  // DIRECT_TICKET_ONLY_TOOLS/CLEAR_SESSION_ON_CLOSE_TOOLS) its launch ticket
  // / session gets treated as abandoned - reported by Sarbjeet 2026-09-07 as
  // "no client popup on generate", root-caused to this domain never having
  // been added anywhere in this extension.
  flow: ['labs.google', 'flow.google.com'],
  genspark: ['genspark.ai', 'www.genspark.ai', 'login.genspark.ai'],
  grammarly: ['grammarly.com', 'www.grammarly.com', 'app.grammarly.com', 'coda.grammarly.com'],
  higgsfield: ['higgsfield.ai', 'app.higgsfield.ai', 'beta.higgsfield.ai'],
  heygen: ['heygen.com', 'auth.heygen.com', 'app.heygen.com'],
  elevenlabs: ['elevenlabs.io', 'www.elevenlabs.io', 'app.elevenlabs.io'],
  kling: ['kling.ai', 'www.kling.ai', 'klingai.com', 'www.klingai.com', 'app.klingai.com'],
  'kling-ai': ['kling.ai', 'www.kling.ai', 'klingai.com', 'www.klingai.com', 'app.klingai.com'],
  klingai: ['kling.ai', 'www.kling.ai', 'klingai.com', 'www.klingai.com', 'app.klingai.com'],
  pinterest: ['pinterest.com', 'www.pinterest.com', 'in.pinterest.com'],
  suno: ['suno.com', 'www.suno.com', 'studio-api.prod.suno.com'],
  'epidemic-sound': ['epidemicsound.com', 'www.epidemicsound.com', 'login.epidemicsound.com'],
  splice: ['splice.com', 'www.splice.com', 'auth.splice.com'],
  semrush: ['semrush.com', 'www.semrush.com'],
  figma: ['figma.com', 'www.figma.com'],
};
const TOOL_OPTIONAL_SESSION_DOMAINS = {
  behance: ['accounts.google.com', 'google.com', '.google.com'],
  flow: ['accounts.google.com', 'google.com', '.google.com'],
  genspark: ['accounts.google.com', 'google.com', '.google.com'],
  pinterest: ['accounts.google.com', 'google.com', '.google.com'],
  // See CLEAR_SESSION_ON_CLOSE_TOOLS's comment - same shared-Incognito-cookie
  // -jar leak, same fix.
  suno: ['accounts.google.com', 'google.com', '.google.com'],
  elevenlabs: ['accounts.google.com', 'google.com', '.google.com'],
  kling: ['accounts.google.com', 'google.com', '.google.com'],
  'kling-ai': ['accounts.google.com', 'google.com', '.google.com'],
  klingai: ['accounts.google.com', 'google.com', '.google.com'],
  heygen: ['accounts.google.com', 'google.com', '.google.com'],
  'epidemic-sound': ['accounts.google.com', 'google.com', '.google.com'],
  splice: ['accounts.google.com', 'google.com', '.google.com'],
};
const TOOL_LOGIN_CONTINUATION_HOSTS = {
  behance: [
    'behance.net',
    'www.behance.net',
    'auth.services.adobe.com',
    'adobeid-na1.services.adobe.com',
    'ims-na1.adobelogin.com',
    'accounts.google.com',
  ],
  canva: [
    'canva.com',
    'www.canva.com',
  ],
  chatgpt: [
    'chatgpt.com',
    'chat.openai.com',
    'auth.openai.com',
    'accounts.google.com',
    'login.microsoftonline.com',
    'login.live.com',
    'login.microsoft.com',
  ],
  claude: [
    'claude.ai',
    'www.claude.ai',
    // Added for Google-login support: without this, the Google popup's own
    // credential fetch inherits the opener claude.ai tab's launch record
    // (directCredentialIssuedAt included - see fetchCredential()'s opener-
    // inheritance block) already marked "credential issued" from that first
    // tab's own successful fetch moments earlier, and isLoginContinuationPage()
    // rejected accounts.google.com as a valid continuation host for claude
    // (unlike behance/chatgpt/enhancor above, which already list it) - so
    // continuationAllowed was always false and the popup's very first
    // credential request threw "Open this tool from the dashboard first."
    // before ever reaching Google's own account chooser/password steps.
    'accounts.google.com',
  ],
  enhancor: [
    'enhancor.ai',
    'www.enhancor.ai',
    'app.enhancor.ai',
    'accounts.google.com',
  ],
  envato: [
    'envato.com',
    'elements.envato.com',
    'market.envato.com',
  ],
  freepik: [
    'freepik.com',
    'www.freepik.com',
    'magnific.com',
    'www.magnific.com',
    'accounts.google.com',
  ],
  genspark: [
    'genspark.ai',
    'www.genspark.ai',
    'login.genspark.ai',
    'accounts.google.com',
  ],
  grammarly: [
    'grammarly.com',
    'www.grammarly.com',
    'app.grammarly.com',
    'coda.grammarly.com',
  ],
  higgsfield: [
    'higgsfield.ai',
    'app.higgsfield.ai',
    'beta.higgsfield.ai',
  ],
  heygen: [
    'heygen.com',
    'auth.heygen.com',
    'app.heygen.com',
    'accounts.google.com',
  ],
  elevenlabs: [
    'elevenlabs.io',
    'www.elevenlabs.io',
    'app.elevenlabs.io',
    'accounts.google.com',
  ],
  flow: [
    'labs.google',
    'flow.google.com', // see TOOL_SESSION_DOMAINS.flow's comment above
    'accounts.google.com',
  ],
  kling: [
    'kling.ai',
    'www.kling.ai',
    'klingai.com',
    'www.klingai.com',
    'app.klingai.com',
    'accounts.google.com',
  ],
  'kling-ai': [
    'kling.ai',
    'www.kling.ai',
    'klingai.com',
    'www.klingai.com',
    'app.klingai.com',
    'accounts.google.com',
  ],
  klingai: [
    'kling.ai',
    'www.kling.ai',
    'klingai.com',
    'www.klingai.com',
    'app.klingai.com',
    'accounts.google.com',
  ],
  pinterest: [
    'pinterest.com',
    'www.pinterest.com',
    'in.pinterest.com',
    'accounts.google.com',
  ],
  suno: [
    'suno.com',
    'www.suno.com',
    'studio-api.prod.suno.com',
    'accounts.google.com',
  ],
  'epidemic-sound': [
    'epidemicsound.com',
    'www.epidemicsound.com',
    'login.epidemicsound.com',
    'accounts.google.com',
  ],
  splice: [
    'splice.com',
    'www.splice.com',
    'auth.splice.com',
    'accounts.google.com',
  ],
  semrush: [
    'semrush.com',
    'www.semrush.com',
    'accounts.google.com',
  ],
  figma: [
    'figma.com',
    'www.figma.com',
    'accounts.google.com',
  ],
};

function decodeExtensionTicketPayload(ticket) {
  const rawTicket = `${ticket || ''}`.trim();
  if (!rawTicket) return null;

  const [body] = rawTicket.split('.', 1);
  if (!body) return null;

  try {
    const normalized = body.replace(/-/g, '+').replace(/_/g, '/');
    const padded = normalized + '='.repeat((4 - (normalized.length % 4)) % 4);
    const decoded = atob(padded);
    const payload = JSON.parse(decoded);
    return payload && typeof payload === 'object' ? payload : null;
  } catch {
    return null;
  }
}

function ignoreChromePromise(result) {
  if (result && typeof result.catch === 'function') {
    result.catch(() => {});
  }
}

function runSafeStartupTask(task) {
  try {
    const result = task?.();
    if (result && typeof result.catch === 'function') {
      result.catch(() => {});
    }
  } catch {
    // Keep service-worker registration alive even if a startup API is unavailable.
  }
}

// exp/iat are server-clock seconds. When the ticket carries iat, measure its
// lifetime on THIS PC's clock instead - a PC whose clock/timezone is off would
// otherwise reject every fresh ticket ("Not authorized yet"). The backend still
// enforces exp against its own clock on every credential request.
function ticketExpiryToLocalMs(expSec, iatSec) {
  const exp = Number(expSec || 0);
  const iat = Number(iatSec || 0);
  if (exp > 0 && iat > 0 && exp > iat) {
    return Date.now() + (exp - iat) * 1000;
  }
  return exp * 1000;
}

function buildLaunchFromExtensionTicket(toolSlug, hostname, extensionTicket) {
  const payload = decodeExtensionTicketPayload(extensionTicket);
  const expiresAt = ticketExpiryToLocalMs(payload?.exp, payload?.iat);
  if (!payload || payload.kind !== 'extension_autofill' || !Number.isFinite(expiresAt) || expiresAt <= Date.now()) {
    return null;
  }

  return {
    toolSlug,
    hostname,
    ticket: `${extensionTicket}`.trim(),
    expiresAt,
  };
}

function normalizeFlowLaunchUrl(value) {
  const raw = `${value || ''}`.trim();
  if (!raw) return FLOW_DIRECT_ROUTE_URL;

  try {
    const url = new URL(raw);
    if (normalizeToolSlug(url.searchParams.get('rmw_tool_slug')) !== 'flow') {
      url.searchParams.set('rmw_tool_slug', 'flow');
    }
    if (url.origin === 'https://labs.google' && /^\/fx\/?$/.test(url.pathname)) {
      url.pathname = '/fx/tools/flow';
    }
    if (url.origin === 'https://labs.google' && url.href === FLOW_HOME_URL) {
      return FLOW_DIRECT_ROUTE_URL;
    }
    return url.toString();
  } catch {
    return FLOW_DIRECT_ROUTE_URL;
  }
}

function normalizeToolSlug(value) {
  const normalized = `${value || ''}`.trim().toLowerCase();
  if (normalized === 'chat-gpt') return 'chatgpt';
  if (['enhencor', 'enhencer', 'enhancer'].includes(normalized)) return 'enhancor';
  if (['eleven-labs', 'eleven-lab'].includes(normalized)) return 'elevenlabs';
  if (normalized === 'pintrest') return 'pinterest';
  return normalized;
}

// normalizeToolSlug() deliberately leaves "kling-ai"/"klingai" alone (see
// getActiveKlingLaunch's comment below) because every launch/tab-matching
// call in this file keys off the extension's own "kling-ai" identity. The
// backend's ITPortalTool row for this tool is canonically slugged "kling"
// though, and /api/it-tools/extension/{credential,otp,auth-link} compare
// the tool_slug we send against that row's canonical slug with a strict
// string match - sending "kling-ai" there never matches "kling" and made
// every Kling Google sign-in 404 with "No matching tool found for this
// page". This translates ONLY the outgoing API field, right where each
// request body is built, so tab/launch matching above it is untouched.
function toBackendToolSlug(toolSlug) {
  const normalized = normalizeToolSlug(toolSlug);
  if (normalized === 'kling-ai' || normalized === 'klingai') return 'kling';
  return normalized;
}

function normalizeHostname(value) {
  const raw = `${value || ''}`.trim().toLowerCase();
  if (!raw) return '';

  try {
    const url = raw.includes('://') ? new URL(raw) : new URL(`https://${raw}`);
    return `${url.hostname || ''}`.replace(/^www\./, '');
  } catch {
    return raw.replace(/^www\./, '').split('/')[0];
  }
}

// '' unless the value is an allow-listed dashboard/API origin, so a page can
// never point the extension (and the session token) at another server.
function normalizeApiBase(value) {
  const raw = `${value || ''}`.trim();
  if (!raw) return '';

  try {
    const url = new URL(raw);
    if (!isAllowedApiBase(url.origin)) return '';
    return `${url.origin}`.replace(/\/+$/, '');
  } catch {
    return '';
  }
}

function toCookieUrl(value) {
  const raw = `${value || ''}`.trim();
  if (!raw) return '';

  try {
    const url = new URL(raw);
    if (!/^https?:$/i.test(url.protocol)) {
      return '';
    }
    return `${url.origin}/`;
  } catch {
    return '';
  }
}

// The session cookie is read ONLY for the (allow-listed) server the token will
// be sent to. Reading it for other hosts (the page URL, DEFAULT_API_BASE) is
// what let a look-alike page receive the real dashboard session.
function buildAuthCookieCandidateUrls(apiBase, _dashboardUrl) {
  const seen = new Set();
  const urls = [];

  [apiBase].filter((value) => isAllowedApiBase(value)).forEach((value) => {
    const nextUrl = toCookieUrl(value);
    if (!nextUrl || seen.has(nextUrl)) {
      return;
    }
    seen.add(nextUrl);
    urls.push(nextUrl);
  });

  return urls;
}

async function readSessionTokenFromCookies(apiBase, dashboardUrl) {
  const candidateUrls = buildAuthCookieCandidateUrls(apiBase, dashboardUrl);

  for (const url of candidateUrls) {
    try {
      const cookie = await chrome.cookies.get({
        url,
        name: 'session_id',
      });
      const value = `${cookie?.value || ''}`.trim();
      if (value) {
        return value;
      }
    } catch {
      // Ignore cookie lookup failures and continue through other candidate origins.
    }
  }

  return '';
}

async function syncAuthContext(message = {}) {
  const apiBase = normalizeApiBase(message.apiBase) || DEFAULT_API_BASE;
  const dashboardUrl = `${message.dashboardUrl || ''}`.trim();
  let sessionToken = `${message.sessionToken || ''}`.trim();

  if (!sessionToken) {
    sessionToken = await readSessionTokenFromCookies(apiBase, dashboardUrl);
  }

  const stored = await chrome.storage.local.get(['apiBase', 'sessionToken', 'sessionTokenSyncedAt', 'sessionTokenByApiBase']);
  const storedApiBase = `${stored.apiBase || ''}`.trim();

  // Remember each server's own token, so events already queued for one
  // server can still be uploaded there after the user switches to another
  // (see background-claude-capture.js's per-event apiBase).
  const tokensByApiBase = { ...(stored.sessionTokenByApiBase || {}) };
  if ((tokensByApiBase[apiBase] || '') !== sessionToken) {
    if (sessionToken) tokensByApiBase[apiBase] = sessionToken;
    else delete tokensByApiBase[apiBase];
    await chrome.storage.local.set({ sessionTokenByApiBase: tokensByApiBase });
  }

  // Only the dashboard tab the user is actually on may change the server -
  // see content-dashboard.js's isActiveDashboardTab. undefined (an older
  // content script) keeps the previous always-switch behaviour.
  if (message.allowApiBaseSwitch === false && storedApiBase && storedApiBase !== apiBase) {
    return {
      apiBase: storedApiBase,
      sessionToken: `${stored.sessionToken || ''}`.trim(),
      ignored: 'inactive_tab_for_other_server',
    };
  }

  const nextValues = {};
  const removeKeys = [];

  if (`${stored.apiBase || ''}`.trim() !== apiBase) {
    nextValues.apiBase = apiBase;
  }

  if (sessionToken) {
    if (`${stored.sessionToken || ''}`.trim() !== sessionToken) {
      nextValues.sessionToken = sessionToken;
    }
    // PERF-005 (round 10): the dashboard syncs every few seconds; refresh the "last
    // confirmed" stamp at most once a minute (or when the token changes) instead of
    // writing chrome.storage on every tick.
    if (nextValues.sessionToken || Date.now() - Number(stored.sessionTokenSyncedAt || 0) >= 60 * 1000) {
      nextValues.sessionTokenSyncedAt = Date.now();
    }
  } else if (`${stored.sessionToken || ''}`.trim()) {
    removeKeys.push('sessionToken');
    removeKeys.push('sessionTokenSyncedAt');
  }

  if (removeKeys.length > 0) {
    await chrome.storage.local.remove(removeKeys);
  }

  if (Object.keys(nextValues).length > 0) {
    await chrome.storage.local.set(nextValues);
  }

  return {
    apiBase,
    sessionToken,
  };
}

function hostnameFromPageUrl(value) {
  const raw = `${value || ''}`.trim();
  if (!raw) return '';

  try {
    return normalizeHostname(new URL(raw).hostname);
  } catch {
    return '';
  }
}

function isAllowedDashboardUrl(value) {
  try {
    const url = new URL(`${value || ''}`);
    const hostname = `${url.hostname || ''}`.toLowerCase();
    if (!DASHBOARD_HOSTS.has(hostname)) return false;
    if (DASHBOARD_LOCAL_HOSTS.has(hostname)) {
      return (url.protocol === 'http:' || url.protocol === 'https:') && DASHBOARD_LOCAL_PORTS.has(url.port);
    }
    return url.protocol === 'https:';
  } catch {
    return false;
  }
}

// The API server follows the same exact-host rule as the dashboard page.
function isAllowedApiBase(value) {
  return isAllowedDashboardUrl(value);
}

// One-time clean-up: an older build accepted any *.onrender.com /
// *.workers.dev page, so a stored apiBase may point at a stranger's server.
// Reset it and drop the token that may have been sent there (the user's
// dashboard tab re-syncs a fresh one within seconds).
async function sanitizeStoredApiBase() {
  const stored = await chrome.storage.local.get(['apiBase', 'sessionTokenByApiBase']);
  const storedApiBase = `${stored.apiBase || ''}`.trim();
  if (storedApiBase && !isAllowedApiBase(storedApiBase)) {
    await chrome.storage.local.set({ apiBase: DEFAULT_API_BASE });
    await chrome.storage.local.remove(['sessionToken', 'sessionTokenSyncedAt']);
  }
  const byBase = stored.sessionTokenByApiBase || {};
  const kept = Object.fromEntries(Object.entries(byBase).filter(([base]) => isAllowedApiBase(base)));
  if (Object.keys(kept).length !== Object.keys(byBase).length) {
    await chrome.storage.local.set({ sessionTokenByApiBase: kept });
  }
}
runSafeStartupTask(sanitizeStoredApiBase);

function isLoginContinuationPage(toolSlug, pageUrl, hostname) {
  const allowedHosts = TOOL_LOGIN_CONTINUATION_HOSTS[normalizeToolSlug(toolSlug)] || [];
  if (!allowedHosts.length) return false;

  const pageHost = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);
  return Boolean(pageHost && allowedHosts.includes(pageHost));
}

function isRecentContinuationReuseAllowed(toolSlug, pageUrl, hostname) {
  if (!isLoginContinuationPage(toolSlug, pageUrl, hostname)) {
    return false;
  }

  const normalizedToolSlug = normalizeToolSlug(toolSlug);
  const pageHost = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);

  if (['enhancor', 'freepik'].includes(normalizedToolSlug)) {
    return false;
  }

  if (['elevenlabs', 'genspark', 'flow', 'kling', 'kling-ai', 'klingai'].includes(normalizedToolSlug)) {
    return pageHost === 'accounts.google.com';
  }

  if (normalizedToolSlug === 'epidemic-sound') {
    // Epidemic Sound hands off from the marketing site to a separate login
    // origin (login.epidemicsound.com) before Google, so allow the launch to be
    // re-bound on that origin and on accounts.google.com.
    return pageHost === 'login.epidemicsound.com' || pageHost === 'accounts.google.com';
  }

  if (normalizedToolSlug === 'splice') {
    // Splice uses a separate Auth0 login origin (auth.splice.com) before Google.
    return pageHost === 'auth.splice.com' || pageHost === 'accounts.google.com';
  }

  if (normalizedToolSlug === 'grammarly') {
    // isLoginContinuationPage() above already confirmed pageHost is one of
    // TOOL_LOGIN_CONTINUATION_HOSTS.grammarly (app/coda/www/grammarly.com).
    return true;
  }

  if (normalizedToolSlug !== 'chatgpt') {
    return false;
  }

  return [
    'auth.openai.com',
    'accounts.google.com',
    'login.microsoftonline.com',
    'login.live.com',
    'login.microsoft.com',
  ].includes(pageHost);
}

function resolvePendingLaunchKey(launches, toolSlug, hostname) {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  if (normalizedSlug && launches[normalizedSlug]?.ticket) {
    return normalizedSlug;
  }

  const normalizedHostname = normalizeHostname(hostname);
  if (!normalizedHostname) {
    return '';
  }

  return Object.keys(launches).find((key) => normalizeHostname(launches[key]?.hostname) === normalizedHostname) || '';
}

// Round 11 (BUG-R11-E-06): the launch records (activeExtensionTabLaunches,
// rmw_root_session_tabs_v1, pendingExtensionLaunches) are whole-map read-modify-writes. With
// no lock two launches at once, or an OAuth popup inheriting a launch while its opener updated
// it, silently erased each other's records. Every writer now runs in this one chain; the
// readers only read. The dashboard page's pending-launch save moved here too
// (TOOL_HUB_SAVE_PENDING_LAUNCH) so no other context writes these keys.
let launchStorageChain = Promise.resolve();

function withLaunchStorageLock(task) {
  const run = launchStorageChain.then(() => task());
  launchStorageChain = run.then(() => undefined, () => undefined);
  return run;
}

const MAX_PENDING_LAUNCH_USES = 3;

async function savePendingLaunch(detail) {
  return withLaunchStorageLock(async () => {
    const toolSlug = normalizeToolSlug(detail?.toolSlug);
    const ticket = `${detail?.ticket || ''}`.trim();
    const expiresAt = Number(detail?.expiresAt || 0);
    const hostname = normalizeHostname(detail?.launchUrl || detail?.hostname);
    if (!toolSlug || !ticket || !expiresAt) return false;
    const stored = await chrome.storage.local.get(['pendingExtensionLaunches']);
    const launches = { ...(stored.pendingExtensionLaunches || {}) };
    const now = Date.now();
    Object.keys(launches).forEach((key) => {
      const item = launches[key];
      if (!item || Number(item.expiresAt || 0) <= now) delete launches[key];
    });
    launches[toolSlug] = {
      ticket,
      expiresAt,
      hostname,
      usageTrackingTicket: `${detail?.usageTrackingTicket || ''}`.trim(),
      usageTrackingTicketExpiresAt: Number(detail?.usageTrackingTicketExpiresAt || 0),
      remainingUses: MAX_PENDING_LAUNCH_USES,
      savedAt: now,
    };
    await chrome.storage.local.set({ pendingExtensionLaunches: launches });
    return true;
  });
}

async function consumePendingLaunch(...args) {
  return withLaunchStorageLock(() => consumePendingLaunchUnlocked(...args));
}

async function consumePendingLaunchUnlocked(toolSlug, hostname) {
  if (!normalizeToolSlug(toolSlug) && !normalizeHostname(hostname)) {
    throw new Error('Launch this tool from the dashboard first.');
  }

  const stored = await chrome.storage.local.get(['pendingExtensionLaunches']);
  const launches = { ...(stored.pendingExtensionLaunches || {}) };
  const now = Date.now();
  let changed = false;

  Object.keys(launches).forEach((key) => {
    const item = launches[key];
    if (!item || Number(item.expiresAt || 0) <= now || Number(item.remainingUses || 0) <= 0) {
      delete launches[key];
      changed = true;
    }
  });

  const launchKey = resolvePendingLaunchKey(launches, toolSlug, hostname);
  const launch = launches[launchKey];
  if (!launch?.ticket) {
    if (changed) {
      await chrome.storage.local.set({ pendingExtensionLaunches: launches });
    }
    throw new Error('Launch this tool from the dashboard first.');
  }

  launch.remainingUses = Math.max(0, Number(launch.remainingUses || 0) - 1);
  if (launch.remainingUses <= 0) {
    delete launches[launchKey];
  } else {
    launches[launchKey] = launch;
  }

  await chrome.storage.local.set({ pendingExtensionLaunches: launches });
  return launch.ticket;
}

async function getPendingLaunch(toolSlug, hostname) {
  const stored = await chrome.storage.local.get(['pendingExtensionLaunches']);
  const launches = { ...(stored.pendingExtensionLaunches || {}) };
  const now = Date.now();
  let changed = false;

  Object.keys(launches).forEach((key) => {
    const item = launches[key];
    if (!item || Number(item.expiresAt || 0) <= now || Number(item.remainingUses || 0) <= 0) {
      delete launches[key];
      changed = true;
    }
  });

  void changed;   // round 11 (BUG-R11-E-06): pruned in memory only, see getActiveLaunchMap
  const launchKey = resolvePendingLaunchKey(launches, toolSlug, hostname);
  return launches[launchKey] || null;
}

async function getActiveLaunchMap() {
  const stored = await chrome.storage.local.get([ACTIVE_TAB_LAUNCHES_STORAGE_KEY]);
  const launchMap = { ...(stored[ACTIVE_TAB_LAUNCHES_STORAGE_KEY] || {}) };
  const now = Date.now();
  let changed = false;

  // `ticket` (the short-lived, 20min extension_autofill ticket) and
  // `usageTrackingTicket` (24h) expire independently - see
  // handleKlingFetchMyActiveTasksMessage/handleKlingFetchActiveClientsMessage
  // above, which already explicitly accept usageTrackingTicket alone as
  // sufficient, and get_my_active_tasks_for_generation (tasks_router.py)
  // which already resolves the actor from usage_ticket alone server-side.
  // The bug this fixes (reported 2026-08-05): this function used to delete
  // the WHOLE record - both tickets - the moment the record's single
  // `expiresAt` (always the shorter 20min ticket's expiry, see
  // setActiveLaunch) passed, silently discarding the still-valid 24h
  // usageTrackingTicket right along with it. That's why Kling's task/client
  // picker started failing with "Launch Kling from the dashboard..." only
  // ~20 minutes after launch, well before the 24h ticket it actually needs
  // for that specific check had expired. Each ticket is now cleared on its
  // own expiry, and the whole record is only dropped once neither survives.
  Object.keys(launchMap).forEach((key) => {
    const item = launchMap[key];
    if (!item) {
      delete launchMap[key];
      changed = true;
      return;
    }
    if (item.ticket && Number(item.expiresAt || 0) <= now) {
      item.ticket = '';
      item.expiresAt = 0;
      changed = true;
    }
    if (item.usageTrackingTicket && Number(item.usageTrackingTicketExpiresAt || 0) <= now) {
      item.usageTrackingTicket = '';
      item.usageTrackingTicketExpiresAt = 0;
      changed = true;
    }
    if (!item.ticket && !item.usageTrackingTicket) {
      delete launchMap[key];
      changed = true;
    }
  });

  // Round 11 (BUG-R11-E-06): pruned in memory only - writing it back here raced every locked
  // writer; the next write (under withLaunchStorageLock) stores the pruned map.
  void changed;
  return launchMap;
}

async function getStoredActiveLaunchMap() {
  const stored = await chrome.storage.local.get([ACTIVE_TAB_LAUNCHES_STORAGE_KEY]);
  return { ...(stored[ACTIVE_TAB_LAUNCHES_STORAGE_KEY] || {}) };
}

async function getActiveLaunch(tabId, toolSlug) {
  if (!tabId) return null;
  const launchMap = await getActiveLaunchMap();
  const item = launchMap[`${tabId}`];
  if (!item) return null;
  if (toolSlug && normalizeToolSlug(item.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return null;
  }
  return item;
}

// A DIRECT_TICKET_ONLY_TOOLS tab's authorization lives entirely on its
// stored launch record's expiresAt, which - with no renewal - is hard-tied
// to the original 20-minute dashboard-issued ticket (see setActiveLaunch).
// Most tools' content scripts run once per whole session and never re-check
// TOOL_HUB_GET_LAUNCH_STATE after the first page load, so this ceiling is
// mostly invisible. Multi-page tools that cause a REAL page reload on normal
// navigation (Semrush switching sections, Figma's post-login redirect into
// /files/...) re-check it on every such reload - so a tab that has been
// continuously, legitimately signed in for longer than 20 minutes fails the
// check and gets treated as an unauthorized visit: enforceDashboardOnlyAccess
// wipes the session and bounces the tab back to the login page mid-use.
// content-semrush.js/content-figma.js call this periodically (well inside
// the 20-minute window) once signed in, so the record never actually lapses
// while the tab stays open. This only EXTENDS a launch that already has a
// valid ticket when called - it can't grant access to a tab that was never
// legitimately launched, so the "must come from a real dashboard launch"
// guarantee for a brand new tab is unchanged.
//
// Four days, not a few hours: the renewals stop whenever the computer sleeps
// or the extension updates itself (chrome.runtime.reload cuts the open tabs'
// content scripts off), and a pass that lapsed during such a gap wiped the
// session on the next real page load - reported 2026-11-24 as Figma signing
// out after working for a couple of days. The record still ends when the tab
// closes (cleanupToolSessionForClosedTab), so this only covers a tab that is
// still open.
const SIGNED_IN_LAUNCH_EXTENSION_MS = 4 * 24 * 60 * 60 * 1000; // 4 days

async function extendActiveLaunch(...args) {
  return withLaunchStorageLock(() => extendActiveLaunchUnlocked(...args));
}

async function extendActiveLaunchUnlocked(tabId, toolSlug) {
  if (!tabId) return false;
  const launchMap = await getActiveLaunchMap();
  const item = launchMap[`${tabId}`];
  if (!item || !item.ticket) return false;
  if (toolSlug && normalizeToolSlug(item.toolSlug) !== normalizeToolSlug(toolSlug)) return false;

  item.expiresAt = Date.now() + SIGNED_IN_LAUNCH_EXTENSION_MS;
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  return true;
}

async function getRecentContinuationLaunch(toolSlug, hostname, pageUrl) {
  if (!isRecentContinuationReuseAllowed(toolSlug, pageUrl, hostname)) {
    return null;
  }

  const normalizedToolSlug = normalizeToolSlug(toolSlug);
  const pageHost = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);
  if (['kling', 'kling-ai', 'klingai'].includes(normalizedToolSlug) && pageHost !== 'accounts.google.com') {
    return null;
  }

  const now = Date.now();
  const launchMap = await getActiveLaunchMap();
  const matches = Object.values(launchMap)
    .filter((item) => item
      && normalizeToolSlug(item.toolSlug) === normalizeToolSlug(toolSlug)
      && `${item.ticket || ''}`.trim()
      && Number(item.expiresAt || 0) > now
    )
    .sort((left, right) => Number(right.activatedAt || 0) - Number(left.activatedAt || 0));

  if (!matches.length) {
    return null;
  }

  const freshest = matches[0];
  const freshestAgeMs = now - Number(freshest.activatedAt || 0);
  if (freshestAgeMs > 15 * 60 * 1000) {
    return null;
  }

  return freshest;
}

// Round 11 (SEC-R11-E-02): which pages may use a tool's launch. Any tab opened from a launched
// tool tab used to inherit the launch - so a crafted Google OAuth link clicked inside the tool
// (an attacker's app named like the tool, redirect_uri on the attacker's site) got the company
// Google account filled in and the consent clicked. Hosts are parsed and matched exactly.
function toolOwnHosts(toolSlug) {
  const slug = normalizeToolSlug(toolSlug);
  return Array.from(new Set([...(TOOL_SESSION_DOMAINS[slug] || []), ...(TOOL_LOGIN_CONTINUATION_HOSTS[slug] || [])]
    .map((host) => `${host || ''}`.trim().toLowerCase().replace(/^\./, ''))
    .filter((host) => host && host !== 'accounts.google.com')));
}

function hostBelongsToTool(host, toolSlug) {
  const value = `${host || ''}`.toLowerCase();
  return Boolean(value) && toolOwnHosts(toolSlug).some((own) => value === own || value.endsWith(`.${own}`));
}

function signInTargetHost(value) {
  const text = `${value || ''}`.trim();
  if (!text) return '';
  const relay = /^storagerelay:\/\/https?\/([^/?#]+)/i.exec(text);   // Google Identity Services popups
  if (relay) return relay[1].toLowerCase();
  try {
    const url = new URL(text);
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.hostname.toLowerCase() : '';
  } catch {
    return '';
  }
}

// 'tool' (a sign-in back to this tool), 'other' (a sign-in for someone else) or 'unknown'
// (a Google step that names no target, e.g. a password challenge) for an accounts.google.com page.
function googleSignInVerdict(toolSlug, pageUrl, depth = 0) {
  let url;
  try { url = new URL(`${pageUrl || ''}`); } catch { return 'unknown'; }
  let sawTool = false;
  let sawOther = false;
  for (const name of ['redirect_uri', 'continue', 'origin', 'app_domain']) {
    for (const value of url.searchParams.getAll(name)) {
      const host = signInTargetHost(value);
      if (!host) continue;
      if (host === 'accounts.google.com') {
        if (depth < 4) {
          const nested = googleSignInVerdict(toolSlug, value, depth + 1);
          if (nested === 'tool') sawTool = true;
          if (nested === 'other') sawOther = true;
        }
      } else if (hostBelongsToTool(host, toolSlug)) {
        sawTool = true;
      } else {
        sawOther = true;
      }
    }
  }
  if (sawOther) return 'other';
  return sawTool ? 'tool' : 'unknown';
}

function isForeignGoogleSignIn(toolSlug, pageUrl) {
  return hostnameFromPageUrl(pageUrl) === 'accounts.google.com' && googleSignInVerdict(toolSlug, pageUrl) === 'other';
}

// May a tab opened by a launched tool tab take over that launch?
function openerInheritanceAllowed(toolSlug, pageUrl) {
  const host = hostnameFromPageUrl(pageUrl);
  if (!host) return false;
  if (host === 'accounts.google.com') return googleSignInVerdict(toolSlug, pageUrl) !== 'other';
  return hostBelongsToTool(host, toolSlug);
}

async function getAuthorizedLaunchForTabs(primaryTabId, fallbackTabId, toolSlug, hostname = '', pageUrl = '') {
  // Round 11 (SEC-R11-E-02): never for a Google sign-in that leads to someone else's site.
  if (isForeignGoogleSignIn(toolSlug, pageUrl)) return null;
  const mayInherit = openerInheritanceAllowed(toolSlug, pageUrl);
  if (DIRECT_TICKET_ONLY_TOOLS.has(normalizeToolSlug(toolSlug))) {
    const directLaunch = await getActiveLaunch(primaryTabId, toolSlug);
    if (directLaunch?.ticket) {
      return directLaunch;
    }
    // Google/OAuth often opens in a separate popup or tab. Inherit the direct
    // launch from the opener tab (which must itself hold a real dashboard
    // launch) and bind it to this tab. This does NOT reopen the manual-visit
    // gap: a directly/manually opened tab has no launch to inherit, and
    // pending-launch activation + recent-launch reuse remain refused.
    if (mayInherit && fallbackTabId && fallbackTabId !== primaryTabId) {
      const inheritedDirectLaunch = await getActiveLaunch(fallbackTabId, toolSlug);
      if (inheritedDirectLaunch?.ticket) {
        if (primaryTabId) {
          await setActiveLaunch(primaryTabId, { ...inheritedDirectLaunch, isRootLaunch: false });
        }
        return inheritedDirectLaunch;
      }
    }
    return null;
  }

  const primaryLaunch = await getActiveLaunch(primaryTabId, toolSlug);
  if (primaryLaunch?.ticket) {
    return primaryLaunch;
  }

  if (mayInherit && fallbackTabId && fallbackTabId !== primaryTabId) {
    const fallbackLaunch = await getActiveLaunch(fallbackTabId, toolSlug);
    if (fallbackLaunch?.ticket) {
      if (primaryTabId) {
        await setActiveLaunch(primaryTabId, { ...fallbackLaunch, isRootLaunch: false });
      }
      return fallbackLaunch;
    }
  }

  const continuationLaunch = await getRecentContinuationLaunch(toolSlug, hostname, pageUrl);
  if (continuationLaunch?.ticket && primaryTabId) {
    await setActiveLaunch(primaryTabId, { ...continuationLaunch, isRootLaunch: false });
  }
  return continuationLaunch;
}

async function activatePendingLaunchForTab(tabId, toolSlug, hostname, pageUrl) {
  if (!tabId) return null;
  const normalizedToolSlug = normalizeToolSlug(toolSlug);
  if (normalizedToolSlug === 'chatgpt' || DIRECT_TICKET_ONLY_TOOLS.has(normalizedToolSlug)) {
    return null;
  }

  const resolvedHostname = hostnameFromPageUrl(pageUrl) || normalizeHostname(hostname);
  const storedLaunch = await getPendingLaunch(toolSlug, resolvedHostname);
  if (!storedLaunch?.ticket) {
    return null;
  }

  await consumePendingLaunch(toolSlug, resolvedHostname);
  const launch = {
    toolSlug: normalizeToolSlug(toolSlug) || normalizeToolSlug(storedLaunch.toolSlug),
    hostname: resolvedHostname || normalizeHostname(storedLaunch.hostname),
    ticket: `${storedLaunch.ticket}`.trim(),
    expiresAt: Number(storedLaunch.expiresAt || 0),
    usageTrackingTicket: `${storedLaunch.usageTrackingTicket || ''}`.trim(),
    usageTrackingTicketExpiresAt: Number(storedLaunch.usageTrackingTicketExpiresAt || 0),
    isRootLaunch: true,
  };
  await clearGoogleSessionForFreshLaunch(launch.toolSlug);
  await setActiveLaunch(tabId, launch);
  await markRootSessionTab(tabId, launch.toolSlug);
  // Stored record carries activatedAt - see activateLaunchForTab.
  return (await getActiveLaunch(tabId, toolSlug)) || launch;
}

async function setActiveLaunch(...args) {
  return withLaunchStorageLock(() => setActiveLaunchUnlocked(...args));
}

async function setActiveLaunchUnlocked(tabId, launch) {
  if (!tabId || !launch?.ticket || !launch?.expiresAt) return;
  const launchMap = await getActiveLaunchMap();
  const existingLaunch = launchMap[`${tabId}`] || {};
  const normalizedToolSlug = normalizeToolSlug(launch.toolSlug);
  const nextTicket = `${launch.ticket}`.trim();
  const sameTicket = `${existingLaunch.ticket || ''}`.trim() === nextTicket;
  launchMap[`${tabId}`] = {
    toolSlug: normalizedToolSlug,
    ticket: nextTicket,
    expiresAt: Number(launch.expiresAt || 0),
    hostname: normalizeHostname(launch.hostname),
    usageTrackingTicket: `${launch.usageTrackingTicket || existingLaunch.usageTrackingTicket || ''}`.trim(),
    usageTrackingTicketExpiresAt: Number(
      launch.usageTrackingTicketExpiresAt
      || existingLaunch.usageTrackingTicketExpiresAt
      || 0
    ),
    returnUrl: `${launch.returnUrl || (sameTicket ? existingLaunch.returnUrl : '') || ''}`.trim(),
    activatedAt: Date.now(),
    // Prefer continuity fields carried on the incoming `launch` object itself first
    // (e.g. when getAuthorizedLaunchForTabs() copies an opener/continuation tab's
    // already-prepared record onto a brand new tab id — that new tab has no
    // `existingLaunch`, so relying on `sameTicket` alone would wrongly reset
    // freshSessionPreparedAt to 0 and force a repeat "fresh session" login on
    // every new tab, e.g. clicking "New doc"). Genuinely new launches built from
    // a pending-launch ticket don't set these fields, so they still default to 0.
    freshSessionPreparedAt: Number(
      launch.freshSessionPreparedAt || (sameTicket ? existingLaunch.freshSessionPreparedAt : 0) || 0
    ),
    authTransitionAt: Number(
      launch.authTransitionAt || (sameTicket ? existingLaunch.authTransitionAt : 0) || 0
    ),
    directCredentialIssuedAt: Number(
      launch.directCredentialIssuedAt || (sameTicket ? existingLaunch.directCredentialIssuedAt : 0) || 0
    ),
    inheritedCredentialIssuedAt: Number(
      launch.inheritedCredentialIssuedAt || (sameTicket ? existingLaunch.inheritedCredentialIssuedAt : 0) || 0
    ),
    credentialContinuationCount: Number(
      launch.credentialContinuationCount || (sameTicket ? existingLaunch.credentialContinuationCount : 0) || 0
    ),
    clearSessionOnClose: Boolean(
      normalizedToolSlug === 'genspark'
      || normalizedToolSlug === 'claude'
      || normalizedToolSlug === 'behance'
      || normalizedToolSlug === 'freepik'
      || normalizedToolSlug === 'pinterest'
      || launch.clearSessionOnClose
      || (sameTicket && existingLaunch.clearSessionOnClose)
    ),
    clearGoogleOnClose: Boolean(
      normalizedToolSlug === 'genspark'
      || normalizedToolSlug === 'behance'
      || normalizedToolSlug === 'pinterest'
      || launch.clearGoogleOnClose
      || (sameTicket && existingLaunch.clearGoogleOnClose)
    ),
    // True only for the one tab the dashboard itself opened with a fresh
    // ticket (activateLaunchForTab/activatePendingLaunchForTab) - every
    // caller that copies a launch onto ANOTHER tab (opener inheritance for a
    // Google/OAuth popup, an artifact standalone view, a recent-continuation
    // reuse) explicitly passes `isRootLaunch: false` alongside the rest of
    // the copied fields, specifically so that tab is never mistaken for the
    // root. See cleanupToolSessionForClosedTab: closing the root tab must
    // always end the session, even while an inherited tab elsewhere is still
    // legitimately using it - closing anything else must not.
    isRootLaunch: Boolean(launch.isRootLaunch),
  };
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
}

async function clearActiveLaunch(...args) {
  return withLaunchStorageLock(() => clearActiveLaunchUnlocked(...args));
}

async function clearActiveLaunchUnlocked(tabId, toolSlug = '') {
  if (!tabId) return;
  const launchMap = await getActiveLaunchMap();
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return;
  if (toolSlug && normalizeToolSlug(current.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return;
  }
  delete launchMap[key];
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
}

// Removes every tab's launch record for a given ticket, not just one tab's -
// used when the underlying session itself is being wiped (see
// cleanupToolSessionForClosedTab's isRootLaunch branch). Leaving another
// tab's inherited record in place after its cookies are gone would let that
// tab's content script find it "still authorized" on its next reload and
// automatically sign back in with the stored credential, silently undoing
// the wipe the root tab's closure was supposed to cause.
async function clearLaunchesByTicket(...args) {
  return withLaunchStorageLock(() => clearLaunchesByTicketUnlocked(...args));
}

async function clearLaunchesByTicketUnlocked(ticket, toolSlug) {
  const trimmedTicket = `${ticket || ''}`.trim();
  if (!trimmedTicket) return;
  const normalizedSlug = normalizeToolSlug(toolSlug);
  const launchMap = await getActiveLaunchMap();
  let changed = false;
  for (const [key, item] of Object.entries(launchMap)) {
    if (
      normalizeToolSlug(item?.toolSlug) === normalizedSlug
      && `${item?.ticket || ''}`.trim() === trimmedTicket
    ) {
      delete launchMap[key];
      changed = true;
    }
  }
  if (changed) {
    await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  }
}

// Reported bug: closing the Claude tab opened from the dashboard did not
// clear the session - Claude was still reachable by opening claude.ai
// directly afterward. Root cause: content-claude.js's own success handler
// calls revokeActiveLaunch() ~8s after detecting a signed-in workspace (see
// REVOKE_LAUNCH_GRACE_MS there), which deletes this tab's entry from
// activeExtensionTabLaunches entirely - long before the user actually closes
// the tab. By the time chrome.tabs.onRemoved fires, cleanupToolSessionForClosedTab
// finds no record at all for that tab id and does nothing, so the
// isRootLaunch check added there never gets a chance to run. This tracks the
// same "was this the dashboard-launched tab" fact in a SEPARATE map that
// nothing else ever revokes early - only cleanupToolSessionForClosedTab
// itself consumes (and removes) an entry, once the tab actually closes.
async function getRootSessionTabsMap() {
  const stored = await chrome.storage.local.get([ROOT_SESSION_TABS_STORAGE_KEY]);
  return stored[ROOT_SESSION_TABS_STORAGE_KEY] || {};
}

async function markRootSessionTab(...args) {
  return withLaunchStorageLock(() => markRootSessionTabUnlocked(...args));
}

async function markRootSessionTabUnlocked(tabId, toolSlug) {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  if (!tabId || !CLEAR_SESSION_ON_CLOSE_TOOLS.has(normalizedSlug)) return;
  const map = await getRootSessionTabsMap();
  map[`${tabId}`] = normalizedSlug;
  await chrome.storage.local.set({ [ROOT_SESSION_TABS_STORAGE_KEY]: map });
}

// Any open tab (other than excludeTabId) currently on one of the tool's own
// session domains. tabs.query's url filter only needs the host permissions
// this extension already holds for these domains, not the "tabs" permission.
async function hasOtherOpenToolTabs(toolSlug, excludeTabId = 0) {
  const origins = domainsToOrigins(getToolSessionDomains(toolSlug)).filter((origin) => origin.startsWith('https://'));
  if (!origins.length || !chrome?.tabs?.query) return false;
  const tabs = await chrome.tabs.query({ url: origins.map((origin) => `${origin}/*`) }).catch(() => []);
  return tabs.some((tab) => tab?.id && tab.id !== excludeTabId);
}

// Reported bug: with Claude opened from the dashboard more than once,
// closing ONE of those tabs logged the others out - each dashboard launch
// is its own root tab, and the root-close wipe below ran regardless. The
// session now ends when the LAST dashboard-launched tab for the tool
// closes. Stale entries (tabs already gone, e.g. after a browser crash)
// are pruned here so they can't block a wipe forever.
async function hasOtherOpenRootTab(...args) {
  return withLaunchStorageLock(() => hasOtherOpenRootTabUnlocked(...args));
}

async function hasOtherOpenRootTabUnlocked(toolSlug, excludeTabId) {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  const map = await getRootSessionTabsMap();
  let found = false;
  let pruned = false;
  for (const [key, slug] of Object.entries(map)) {
    if (key === `${excludeTabId}` || normalizeToolSlug(slug) !== normalizedSlug) continue;
    const tab = await chrome.tabs.get(Number(key)).catch(() => null);
    if (tab) {
      found = true;
    } else {
      delete map[key];
      pruned = true;
    }
  }
  if (pruned) {
    await chrome.storage.local.set({ [ROOT_SESSION_TABS_STORAGE_KEY]: map });
  }
  return found;
}

async function consumeRootSessionTab(...args) {
  return withLaunchStorageLock(() => consumeRootSessionTabUnlocked(...args));
}

async function consumeRootSessionTabUnlocked(tabId) {
  const map = await getRootSessionTabsMap();
  const key = `${tabId}`;
  const toolSlug = map[key] || '';
  if (toolSlug) {
    delete map[key];
    await chrome.storage.local.set({ [ROOT_SESSION_TABS_STORAGE_KEY]: map });
  }
  return toolSlug;
}

async function revokeActiveLaunch(tabId, toolSlug = '') {
  await clearActiveLaunch(tabId, toolSlug);
  return true;
}

async function markFreshSessionPrepared(...args) {
  return withLaunchStorageLock(() => markFreshSessionPreparedUnlocked(...args));
}

async function markFreshSessionPreparedUnlocked(tabId, toolSlug = '', returnUrl = '') {
  if (!tabId) return false;
  const launchMap = await getActiveLaunchMap();
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return false;
  if (toolSlug && normalizeToolSlug(current.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return false;
  }

  current.freshSessionPreparedAt = Date.now();
  if (returnUrl) {
    current.returnUrl = `${returnUrl}`.trim();
  }
  launchMap[key] = current;
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  return true;
}

async function consumeReturnUrl(...args) {
  return withLaunchStorageLock(() => consumeReturnUrlUnlocked(...args));
}

async function consumeReturnUrlUnlocked(tabId, toolSlug = '') {
  if (!tabId) return '';
  const launchMap = await getActiveLaunchMap();
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return '';
  if (toolSlug && normalizeToolSlug(current.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return '';
  }

  const returnUrl = `${current.returnUrl || ''}`.trim();
  if (!returnUrl) return '';

  delete current.returnUrl;
  launchMap[key] = current;
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  return returnUrl;
}

async function markAuthTransition(...args) {
  return withLaunchStorageLock(() => markAuthTransitionUnlocked(...args));
}

async function markAuthTransitionUnlocked(tabId, toolSlug = '') {
  if (!tabId) return false;
  // Reads chrome.storage directly rather than going through
  // getActiveLaunchMap() - that helper prunes any ticket already past its
  // expiresAt (and, for a DIRECT_TICKET_ONLY_TOOLS record with no
  // usageTrackingTicket, like Claude's, deletes the whole entry once the
  // ticket's gone) as a side effect of being READ. Waiting for/fetching the
  // real verification email (the step immediately before this call - see
  // requestAuthLink() in content-claude.js) can itself eat deep into the
  // ticket's 20min budget on a slow mail delivery, so by the time this
  // fires the ticket can already look expired. Going through the pruning
  // helper here would wipe (or fully delete) the record in that exact
  // moment, before authTransitionAt is even set - silently defeating the
  // whole point of this call. Reading raw storage instead means a
  // technically-expired-but-not-yet-pruned record can still be found and
  // revived.
  const stored = await chrome.storage.local.get([ACTIVE_TAB_LAUNCHES_STORAGE_KEY]);
  const launchMap = { ...(stored[ACTIVE_TAB_LAUNCHES_STORAGE_KEY] || {}) };
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return false;
  if (toolSlug && normalizeToolSlug(current.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return false;
  }

  const now = Date.now();
  current.authTransitionAt = now;
  // The actual fix: push the ticket's own clock out by a fresh grace
  // window from THIS moment - the final leg (Claude's own server-side
  // verification + redirect back to the authenticated workspace) is
  // normally a few seconds, decoupled here from whatever the original
  // ticket clock was doing during the earlier, more variable email wait.
  if (current.ticket) {
    current.expiresAt = Math.max(Number(current.expiresAt || 0), now + AUTH_TRANSITION_GRACE_MS);
  }
  launchMap[key] = current;
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  return true;
}

async function markCredentialIssued(...args) {
  return withLaunchStorageLock(() => markCredentialIssuedUnlocked(...args));
}

async function markCredentialIssuedUnlocked(tabId, mode = 'direct', isContinuation = false) {
  if (!tabId) return;
  const launchMap = await getActiveLaunchMap();
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return;

  if (mode === 'inherited') {
    current.inheritedCredentialIssuedAt = Date.now();
  } else {
    current.directCredentialIssuedAt = Date.now();
  }

  if (isContinuation) {
    current.credentialContinuationCount = Number(current.credentialContinuationCount || 0) + 1;
  }

  launchMap[key] = current;
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
}

async function markSessionCleanupOnClose(...args) {
  return withLaunchStorageLock(() => markSessionCleanupOnCloseUnlocked(...args));
}

async function markSessionCleanupOnCloseUnlocked(tabId, toolSlug = '', options = {}) {
  if (!tabId) return false;
  const launchMap = await getActiveLaunchMap();
  const key = `${tabId}`;
  const current = launchMap[key];
  if (!current) return false;
  if (toolSlug && normalizeToolSlug(current.toolSlug) !== normalizeToolSlug(toolSlug)) {
    return false;
  }

  const ticket = `${current.ticket || ''}`.trim();
  Object.keys(launchMap).forEach((launchKey) => {
    const item = launchMap[launchKey];
    if (!item) return;
    if (normalizeToolSlug(item.toolSlug) !== normalizeToolSlug(current.toolSlug)) return;
    if (ticket && `${item.ticket || ''}`.trim() !== ticket) return;

    item.clearSessionOnClose = true;
    item.clearGoogleOnClose = Boolean(options.includeGoogle);
    launchMap[launchKey] = item;
  });
  await chrome.storage.local.set({ [ACTIVE_TAB_LAUNCHES_STORAGE_KEY]: launchMap });
  return true;
}

async function verifyExtensionTicketWithBackend(extensionTicket, toolSlug) {
  try {
    const settings = await getSettings();
    if (!settings?.apiBase) return { ok: false, error: 'Dashboard address not set - launch the tool from the dashboard.' };
    const headers = { 'Content-Type': 'application/json' };
    if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;
    const response = await fetchWithRetry(`${settings.apiBase}/api/it-tools/extension/ticket/verify`, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: JSON.stringify({ extension_ticket: `${extensionTicket || ''}`.trim(), tool_slug: toBackendToolSlug(toolSlug) }),
    }, { attempts: 2, baseDelayMs: 400 });
    const data = await response.json().catch(() => ({}));
    if (response.ok && data?.valid === true) return { ok: true };
    if (response.status === 410) {
      return { ok: false, error: "Launch ticket expired - launch the tool again from the dashboard." };
    }
    return { ok: false, error: 'Open this tool from the dashboard first.' };
  } catch {
    return { ok: false, error: "Couldn't confirm this launch with the dashboard - check the connection and launch again." };
  }
}

async function activateLaunchForTab(tabId, toolSlug, hostname, extensionTicket) {
  if (!tabId || !extensionTicket) {
    throw new Error('Dashboard launch ticket required.');
  }

  const activeLaunch = await getActiveLaunch(tabId, toolSlug);
  if (activeLaunch?.ticket === `${extensionTicket}`.trim()) {
    return activeLaunch;
  }

  const storedLaunch = await getPendingLaunch(toolSlug, hostname);
  if (storedLaunch?.ticket && `${storedLaunch.ticket}`.trim() === `${extensionTicket}`.trim()) {
    await consumePendingLaunch(toolSlug, hostname);
    const launch = {
      toolSlug,
      hostname,
      ticket: extensionTicket,
      expiresAt: Number(storedLaunch.expiresAt || 0),
      usageTrackingTicket: `${storedLaunch.usageTrackingTicket || ''}`.trim(),
      usageTrackingTicketExpiresAt: Number(storedLaunch.usageTrackingTicketExpiresAt || 0),
      isRootLaunch: true,
    };
    await clearGoogleSessionForFreshLaunch(launch.toolSlug);
    await setActiveLaunch(tabId, launch);
    await markRootSessionTab(tabId, launch.toolSlug);
    return (await getActiveLaunch(tabId, toolSlug)) || launch;
  }

  const directTicketLaunch = buildLaunchFromExtensionTicket(toolSlug, hostname, extensionTicket);
  if (!directTicketLaunch) {
    const payload = decodeExtensionTicketPayload(extensionTicket);
    if (payload?.kind === 'extension_autofill' && Number(payload.exp || 0) * 1000 <= Date.now()) {
      throw new Error("Launch ticket looks expired - check this PC's date, time and time zone, then launch again from the dashboard.");
    }
    throw new Error('Open this tool from the dashboard first.');
  }
  directTicketLaunch.isRootLaunch = true;

  // Round 11 (SEC-R11-E-01): a ticket found in a tool URL is only DECODED here - its signature
  // can't be checked in the extension, so any website could link to e.g.
  // pinterest.com/?rmw_extension_ticket=<forged> and trigger the session wipe below. The
  // backend now confirms the signature, expiry, kind and tool first; nothing is wiped or
  // activated otherwise (fail closed).
  const verified = await verifyExtensionTicketWithBackend(extensionTicket, toolSlug);
  if (!verified.ok) {
    throw new Error(verified.error || 'Open this tool from the dashboard first.');
  }

  await clearGoogleSessionForFreshLaunch(directTicketLaunch.toolSlug);
  await setActiveLaunch(tabId, directTicketLaunch);
  await markRootSessionTab(tabId, directTicketLaunch.toolSlug);
  // Return the STORED record, not the object passed in: only the stored one
  // carries activatedAt (setActiveLaunch stamps it). Returning the input made
  // TOOL_HUB_ACTIVATE_LAUNCH answer activatedAt: 0 on the very first page, so
  // ensureFreshLaunchSession was skipped there and never recorded the launch.
  // The first page load AFTER the user's manual login (e.g. semrush.com/home/)
  // then got the real activatedAt from TOOL_HUB_GET_LAUNCH_STATE, took it for a
  // brand-new launch, wiped the just-created session and bounced back to
  // /login/ - forcing a second login every time (reported 2026-10-07).
  return (await getActiveLaunch(tabId, toolSlug)) || directTicketLaunch;
}

function getToolSessionDomains(toolSlug, options = {}) {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  const domains = [...(TOOL_SESSION_DOMAINS[normalizedSlug] || [])];
  if (options.includeGoogle) {
    domains.push(...(TOOL_OPTIONAL_SESSION_DOMAINS[normalizedSlug] || []));
  }
  return Array.from(new Set(domains.filter(Boolean)));
}

function domainsToOrigins(domains) {
  return Array.from(new Set(
    domains
      .map((domain) => `${domain || ''}`.trim().replace(/^\./, ''))
      .filter(Boolean)
      .flatMap((domain) => [`https://${domain}`, `http://${domain}`])
  ));
}

function removeBrowsingData(options, dataTypes) {
  return new Promise((resolve) => {
    if (!chrome.browsingData?.remove) {
      resolve(false);
      return;
    }

    chrome.browsingData.remove(options, dataTypes, () => {
      resolve(!chrome.runtime.lastError);
    });
  });
}

// Which saved login (credential id) the tool's session in this browser was
// signed in with, per tool, since the last wipe: set when the credential is
// handed to a tool tab (fetchCredential), cleared by every clearToolSession.
// A later direct sign-in launch for the SAME login reuses that live session
// instead of wiping it (background-direct-signin.js) - the wipe used to sign
// out every open tab of the tool (reported 2026-11-24: Figma Make tab).
const OWNED_TOOL_SESSIONS_STORAGE_KEY = 'rmw_owned_tool_sessions';

async function rememberOwnedToolSession(toolSlug, credentialId) {
  const slug = normalizeToolSlug(toolSlug);
  if (!slug || !credentialId) return;
  try {
    const stored = await chrome.storage.local.get([OWNED_TOOL_SESSIONS_STORAGE_KEY]);
    const owned = { ...(stored[OWNED_TOOL_SESSIONS_STORAGE_KEY] || {}) };
    owned[slug] = { credentialId: Number(credentialId), at: Date.now() };
    await chrome.storage.local.set({ [OWNED_TOOL_SESSIONS_STORAGE_KEY]: owned });
  } catch {}
}

async function forgetOwnedToolSession(toolSlug) {
  const slug = normalizeToolSlug(toolSlug);
  try {
    const stored = await chrome.storage.local.get([OWNED_TOOL_SESSIONS_STORAGE_KEY]);
    const owned = { ...(stored[OWNED_TOOL_SESSIONS_STORAGE_KEY] || {}) };
    if (!(slug in owned)) return;
    delete owned[slug];
    await chrome.storage.local.set({ [OWNED_TOOL_SESSIONS_STORAGE_KEY]: owned });
  } catch {}
}

async function ownedToolSessionMatches(toolSlug, credentialId) {
  if (!credentialId) return false;
  try {
    const stored = await chrome.storage.local.get([OWNED_TOOL_SESSIONS_STORAGE_KEY]);
    const entry = (stored[OWNED_TOOL_SESSIONS_STORAGE_KEY] || {})[normalizeToolSlug(toolSlug)];
    return Boolean(entry && Number(entry.credentialId) === Number(credentialId));
  } catch {
    return false;
  }
}

// Every session wipe, newest last, so an unexpected sign-out can be traced to
// its cause: in the service worker console run
//   chrome.storage.local.get('rmw_session_wipe_log').then(console.log)
const SESSION_WIPE_LOG_STORAGE_KEY = 'rmw_session_wipe_log';
const SESSION_WIPE_LOG_LIMIT = 100;

async function recordSessionWipe(entry) {
  try {
    const stored = await chrome.storage.local.get([SESSION_WIPE_LOG_STORAGE_KEY]);
    const log = Array.isArray(stored[SESSION_WIPE_LOG_STORAGE_KEY]) ? stored[SESSION_WIPE_LOG_STORAGE_KEY] : [];
    log.push({ at: new Date().toISOString(), ...entry });
    await chrome.storage.local.set({ [SESSION_WIPE_LOG_STORAGE_KEY]: log.slice(-SESSION_WIPE_LOG_LIMIT) });
  } catch {}
}

// Path only: query strings and hashes can carry launch tickets.
function pathOfUrl(url) {
  try {
    const parsed = new URL(url);
    return `${parsed.host}${parsed.pathname}`;
  } catch {
    return '';
  }
}

// Launch timeline: what a tool tab did and when, for "why is this launch
// slow" questions. Content scripts send TOOL_HUB_LAUNCH_TIMELINE steps; read
// it in the service worker console with
//   chrome.storage.local.get('rmw_launch_timeline').then(console.log)
const LAUNCH_TIMELINE_STORAGE_KEY = 'rmw_launch_timeline';
const LAUNCH_TIMELINE_LIMIT = 300;
let launchTimelineChain = Promise.resolve();

function recordLaunchTimeline(entry) {
  launchTimelineChain = launchTimelineChain.then(async () => {
    const stored = await chrome.storage.local.get([LAUNCH_TIMELINE_STORAGE_KEY]);
    const log = Array.isArray(stored[LAUNCH_TIMELINE_STORAGE_KEY]) ? stored[LAUNCH_TIMELINE_STORAGE_KEY] : [];
    log.push(entry);
    await chrome.storage.local.set({ [LAUNCH_TIMELINE_STORAGE_KEY]: log.slice(-LAUNCH_TIMELINE_LIMIT) });
  }).catch(() => {});
  return launchTimelineChain;
}

async function clearToolSession(toolSlug, options = {}) {
  const startedAt = Date.now();
  const baseDomains = getToolSessionDomains(toolSlug, { includeGoogle: false });
  const domains = getToolSessionDomains(toolSlug, options);
  let removed = 0;

  // Clear from every cookie store (default AND incognito). Tools launched in
  // incognito keep their session in a separate store, so clearing only the
  // default store would leave the shared login usable in the incognito session.
  let storeIds = [undefined];
  try {
    const cookieStores = await chrome.cookies.getAllCookieStores();
    if (Array.isArray(cookieStores) && cookieStores.length) {
      storeIds = cookieStores.map((store) => store.id);
    }
  } catch {}
  const storesResolvedAt = Date.now();

  // Look up every store x domain combination concurrently, then remove every
  // found cookie concurrently, rather than awaiting each lookup/removal one at
  // a time. With multiple cookie stores and several tool domains this loop can
  // cover dozens of cookies; serializing each round trip to the cookies API
  // added up to several real seconds of wait before the fresh-session redirect
  // could fire, which showed up as the tool tab looking stuck/slow to load.
  const cookieLists = await Promise.all(
    storeIds.flatMap((storeId) => domains.map((domain) => {
      const query = storeId ? { domain, storeId } : { domain };
      return chrome.cookies.getAll(query).catch(() => []);
    }))
  );

  const removalResults = await Promise.all(
    cookieLists.flat().map((cookie) => {
      const host = `${cookie.domain || ''}`.replace(/^\./, '');
      if (!host) return null;
      const url = `${cookie.secure ? 'https' : 'http'}://${host}${cookie.path || '/'}`;
      return chrome.cookies.remove({
        url,
        name: cookie.name,
        storeId: cookie.storeId,
      }).catch(() => null);
    })
  );
  removed = removalResults.filter(Boolean).length;
  const cookiesClearedAt = Date.now();
  // The session is gone, so no login owns it any more.
  await forgetOwnedToolSession(toolSlug);

  const siteDataCleared = await removeBrowsingData(
    { origins: domainsToOrigins(baseDomains) },
    {
      cacheStorage: true,
      fileSystems: true,
      indexedDB: true,
      localStorage: true,
      serviceWorkers: true,
      webSQL: true,
    }
  );

  const finishedAt = Date.now();
  console.log('[RMW clearToolSession] timing', {
    toolSlug,
    cookiesRemoved: removed,
    storeCount: storeIds.length,
    domainCount: domains.length,
    getCookieStoresMs: storesResolvedAt - startedAt,
    cookieClearMs: cookiesClearedAt - storesResolvedAt,
    browsingDataClearMs: finishedAt - cookiesClearedAt,
    totalMs: finishedAt - startedAt,
  });
  recordLaunchTimeline({
    at: new Date(finishedAt).toISOString(),
    tool: normalizeToolSlug(toolSlug),
    step: `background: cleared session (${options.reason || 'unspecified'}) in ${finishedAt - startedAt}ms`,
  });
  await recordSessionWipe({
    tool: normalizeToolSlug(toolSlug),
    reason: options.reason || 'unspecified',
    includeGoogle: Boolean(options.includeGoogle),
    cookiesRemoved: removed,
    tabId: options.tabId || undefined,
    page: options.page || undefined,
  });

  return { removed, siteDataCleared };
}

// Reported live: signing into Suno (account X), then - WITHOUT closing that
// tab - launching ElevenLabs, silently signed ElevenLabs into X too, with no
// chooser or sign-in screen at all. Root cause: multiple tools launch into a
// fresh Incognito window each, but every Incognito window opened while at
// least one is already open shares the SAME cookie jar (a Chrome behavior,
// not something this extension controls). With Suno's tab still open, its
// Google session was still live in that shared jar, so when ElevenLabs's
// "Continue with Google" fired, Google did a fully silent server-side
// re-authentication - no interactive accounts.google.com page ever renders
// in that case, so there is no page left for content-google.js to act on;
// by the time any of our automation could run, the OAuth round trip had
// already completed with the wrong account. Clearing a tool's Google session
// reactively when ITS tab closes (see cleanupToolSessionForClosedTab) does
// nothing for this - Suno's tab was never closed. The only way to prevent
// the silent reuse is to make sure the shared jar has no live Google session
// left BEFORE the next tool's launch can reach its own "Continue with
// Google" step, so this runs synchronously as part of activating every fresh
// root launch (see markRootSessionTab's call sites) - the content script
// only proceeds once TOOL_HUB_ACTIVATE_LAUNCH's response comes back, so this
// is guaranteed to finish before any click can happen.
async function clearGoogleSessionForFreshLaunch(toolSlug) {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  if (!(TOOL_OPTIONAL_SESSION_DOMAINS[normalizedSlug] || []).length) return;
  try {
    await clearToolSession(normalizedSlug, { includeGoogle: true, reason: 'fresh_launch_google_clear' });
  } catch (error) {
    console.debug('[RMW Tool Hub Auto Login] Pre-launch Google session clear failed (non-fatal)', normalizedSlug, error?.message);
  }
}

function getPasswordSavingEnabledDetails() {
  return new Promise((resolve, reject) => {
    if (!chrome.privacy?.services?.passwordSavingEnabled) {
      reject(new Error('Chrome password-saving control is unavailable.'));
      return;
    }

    chrome.privacy.services.passwordSavingEnabled.get({}, (details) => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      resolve(details || {});
    });
  });
}

function setPasswordSavingEnabled(value) {
  return new Promise((resolve, reject) => {
    if (!chrome.privacy?.services?.passwordSavingEnabled) {
      reject(new Error('Chrome password-saving control is unavailable.'));
      return;
    }

    chrome.privacy.services.passwordSavingEnabled.set({ value }, () => {
      if (chrome.runtime.lastError) {
        reject(new Error(chrome.runtime.lastError.message));
        return;
      }
      resolve();
    });
  });
}

async function getPasswordSavingSuppressionState() {
  const stored = await chrome.storage.local.get([PASSWORD_SAVING_STATE_STORAGE_KEY]);
  const state = stored[PASSWORD_SAVING_STATE_STORAGE_KEY] || {};
  return {
    tabIds: Array.isArray(state.tabIds) ? state.tabIds.map((tabId) => Number(tabId)).filter((tabId) => Number.isFinite(tabId) && tabId > 0) : [],
    previousValue: typeof state.previousValue === 'boolean' ? state.previousValue : true,
  };
}

async function savePasswordSavingSuppressionState(state) {
  await chrome.storage.local.set({
    [PASSWORD_SAVING_STATE_STORAGE_KEY]: {
      tabIds: Array.from(new Set((state.tabIds || []).map((tabId) => Number(tabId)).filter((tabId) => Number.isFinite(tabId) && tabId > 0))),
      previousValue: typeof state.previousValue === 'boolean' ? state.previousValue : true,
    },
  });
}

async function setPasswordSavingSuppressedForTab(tabId, suppressed, isIncognito = false) {
  if (!tabId) {
    throw new Error('Active tab required.');
  }

  // Incognito never persists saved passwords, so there is nothing to suppress
  // and Chrome doesn't let the extension flip the (regular-profile) setting for
  // an incognito tab. Report success so the auto-login proceeds to fill.
  if (isIncognito) {
    return { suppressed: Boolean(suppressed), incognito: true };
  }

  let state = await getPasswordSavingSuppressionState();
  const activeTabIds = new Set(state.tabIds);

  if (suppressed) {
    if (activeTabIds.has(tabId)) {
      return { suppressed: true };
    }

    if (!activeTabIds.size) {
      const details = await getPasswordSavingEnabledDetails();
      const levelOfControl = `${details.levelOfControl || ''}`.trim();
      if (!['controllable_by_this_extension', 'controlled_by_this_extension'].includes(levelOfControl)) {
        throw new Error('Chrome does not allow this extension to control the password-save prompt.');
      }

      state.previousValue = Boolean(details.value);
      await setPasswordSavingEnabled(false);
    }

    activeTabIds.add(tabId);
    state.tabIds = Array.from(activeTabIds);
    await savePasswordSavingSuppressionState(state);
    return { suppressed: true };
  }

  if (!activeTabIds.has(tabId)) {
    return { suppressed: false };
  }

  activeTabIds.delete(tabId);
  state.tabIds = Array.from(activeTabIds);

  if (!activeTabIds.size) {
    await setPasswordSavingEnabled(Boolean(state.previousValue));
  }

  await savePasswordSavingSuppressionState(state);
  return { suppressed: false };
}

function getIncognitoWindowToolName(toolSlug, toolName = '') {
  const explicitToolName = `${toolName || ''}`.trim();
  if (explicitToolName) return explicitToolName;
  const normalizedSlug = normalizeToolSlug(toolSlug);
  if (normalizedSlug === 'behance') return 'Behance';
  if (normalizedSlug === 'canva') return 'Canva';
  if (normalizedSlug === 'chatgpt') return 'ChatGPT';
  if (normalizedSlug === 'flow') return 'Flow';
  if (normalizedSlug === 'enhancor') return 'Enhancor';
  if (normalizedSlug === 'freepik') return 'Freepik';
  if (normalizedSlug === 'elevenlabs') return 'ElevenLabs';
  if (normalizedSlug === 'pinterest') return 'Pinterest';
  if (normalizedSlug === 'figma') return 'Figma';
  return 'this tool';
}

function appendExtensionLaunchParamsToUrl(launchUrl, toolSlug, extensionTicket = '', usageTrackingTicket = '') {
  const rawUrl = `${launchUrl || ''}`.trim();
  if (!rawUrl) return '';

  const normalizedSlug = normalizeToolSlug(toolSlug);
  const ticket = `${extensionTicket || ''}`.trim();
  const usageTicket = `${usageTrackingTicket || ''}`.trim();
  if (!normalizedSlug && !ticket && !usageTicket) return rawUrl;

  try {
    const url = new URL(rawUrl);
    // Round 11 (SEC-R11-F2-04): and never in the query, whatever the caller passed in.
    url.searchParams.delete('rmw_extension_ticket');
    url.searchParams.delete('rmw_usage_ticket');
    // SEC-057 (round 10): launch tickets only in the #fragment below - a query string
    // is sent to (and logged by) the third-party tool's servers; the fragment never is.
    // Every content script reads the fragment. The tool slug (not secret) stays in the query.
    if (normalizedSlug && !url.searchParams.get('rmw_tool_slug')) {
      url.searchParams.set('rmw_tool_slug', normalizedSlug);
    }

    const hashParams = new URLSearchParams((url.hash || '').replace(/^#/, ''));
    if (ticket && !hashParams.get('rmw_extension_ticket')) {
      hashParams.set('rmw_extension_ticket', ticket);
    }
    if (usageTicket && !hashParams.get('rmw_usage_ticket')) {
      hashParams.set('rmw_usage_ticket', usageTicket);
    }
    if (normalizedSlug && !hashParams.get('rmw_tool_slug')) {
      hashParams.set('rmw_tool_slug', normalizedSlug);
    }
    url.hash = hashParams.toString();
    return url.toString();
  } catch {
    return rawUrl;
  }
}

function getIncognitoLaunchUrl(toolSlug, launchUrl, extensionTicket = '', usageTrackingTicket = '') {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  const ticketedUrl = appendExtensionLaunchParamsToUrl(launchUrl, normalizedSlug, extensionTicket, usageTrackingTicket);
  if (normalizedSlug === 'flow') {
    return normalizeFlowLaunchUrl(ticketedUrl);
  }
  return ticketedUrl;
}

async function openToolIncognitoWindow(toolSlug, launchUrl, toolName = '', extensionTicket = '', usageTrackingTicket = '') {
  const normalizedSlug = normalizeToolSlug(toolSlug);
  const resolvedToolName = getIncognitoWindowToolName(normalizedSlug, toolName);
  const url = getIncognitoLaunchUrl(normalizedSlug, launchUrl, extensionTicket, usageTrackingTicket);
  if (!url) {
    throw new Error(`${resolvedToolName} launch URL is missing.`);
  }
  // Round 11 (SEC-R11-E-03): only the tool's own site - a dashboard page could open an
  // incognito window (with the launch tickets attached) at any URL.
  let target = null;
  try { target = new URL(url); } catch { target = null; }
  const knownHosts = toolOwnHosts(normalizedSlug).length > 0;   // a tool with no host list: https only
  if (!target || target.protocol !== 'https:' || (knownHosts && !hostBelongsToTool(target.hostname, normalizedSlug))) {
    throw new Error(`${resolvedToolName} launch URL is not on ${resolvedToolName}'s own site.`);
  }

  const incognitoAllowed = await chrome.extension.isAllowedIncognitoAccess();
  if (!incognitoAllowed) {
    throw new Error(`Enable "Allow in Incognito" for this extension, then launch ${resolvedToolName} again.`);
  }

  const createdWindow = await chrome.windows.create({
    url,
    incognito: true,
    focused: true,
  });

  return {
    windowId: Number(createdWindow?.id || 0),
    incognito: Boolean(createdWindow?.incognito),
  };
}

async function releaseSingleSeatToolSession(toolSlug, extensionTicket) {
  // Fire-and-forget: frees a single-seat tool's lock (e.g. Semrush) so the
  // next user isn't blocked by a session that has actually already ended.
  // The backend no-ops harmlessly if the tool isn't single-seat or this
  // ticket doesn't hold the lock, so it's safe to call unconditionally on
  // every tracked-tool tab close rather than hardcoding which tools care.
  try {
    const settings = await getSettings();
    const headers = { 'Content-Type': 'application/json' };
    if (settings.sessionToken) {
      headers['X-Session-Id'] = settings.sessionToken;
    }
    await fetchWithRetry(`${settings.apiBase}/api/it-tools/extension/session/release`, {
      method: 'POST',
      credentials: 'include',
      headers,
      body: JSON.stringify({
        tool_slug: toolSlug,
        extension_ticket: extensionTicket || null,
      }),
    }, { attempts: 2, baseDelayMs: 300 });
  } catch (error) {
    console.debug('[RMW Tool Hub Auto Login] Single-seat release failed (non-fatal)', toolSlug, error?.message);
  }
}

async function cleanupToolSessionForClosedTab(tabId) {
  if (!tabId) return;

  // Read (and remove) the root-session marker FIRST, before the ticket-based
  // launch map lookup below - see markRootSessionTab's comment. This is the
  // one signal guaranteed to still exist even after content-claude.js's own
  // post-signin revoke has already deleted the tab's entry from
  // activeExtensionTabLaunches, which happens well before the tab actually
  // closes on any normal-length session.
  const rootToolSlug = await consumeRootSessionTab(tabId);

  const launchMap = await getStoredActiveLaunchMap();
  const closedLaunch = launchMap[`${tabId}`];
  const normalizedSlug = normalizeToolSlug(closedLaunch?.toolSlug) || rootToolSlug;
  const isRootTab = Boolean(rootToolSlug) || Boolean(closedLaunch?.isRootLaunch);

  if (!closedLaunch && !isRootTab) {
    return;
  }

  const closedTicket = `${closedLaunch?.ticket || ''}`.trim();
  const hasOtherToolTabs = Boolean(closedTicket) && Object.entries(launchMap).some(([key, item]) => {
    if (key === `${tabId}`) return false;
    if (normalizeToolSlug(item?.toolSlug) !== normalizedSlug) return false;
    return `${item?.ticket || ''}`.trim() === closedTicket;
  });

  const shouldClearSessionOnClose = CLEAR_SESSION_ON_CLOSE_TOOLS.has(normalizedSlug)
    || Boolean(closedLaunch?.clearSessionOnClose);
  // The tab the dashboard itself opened (isRootTab) ending the session is the
  // one signal that must always be honored, even while some other tab - an
  // artifact standalone view, a shared link opened alongside it, a
  // Google/OAuth popup - inherited the same ticket and is still sitting
  // open. Reported live: closing the dashboard-launched Claude tab left
  // Claude still reachable from one of those other tabs (and, separately,
  // directly on claude.ai with no dashboard involved at all) because
  // hasOtherToolTabs (tracking-based) found it and skipped the wipe. Any
  // OTHER tab closing still defers to hasOtherToolTabs as before - it must
  // not kill the session while the actual root tab is still open.
  // ...but a root tab closing while ANOTHER root tab for the same tool is
  // still open (the tool was launched from the dashboard more than once)
  // must not end the session that other launch is using - see
  // hasOtherOpenRootTab's comment.
  const otherRootTabOpen = isRootTab && await hasOtherOpenRootTab(normalizedSlug, tabId);
  if (shouldClearSessionOnClose && !otherRootTabOpen && (isRootTab || !hasOtherToolTabs)) {
    const cleanupResult = await clearToolSession(normalizedSlug, {
      reason: isRootTab ? 'dashboard_launched_tab_closed' : 'last_launched_tab_closed',
      tabId,
      includeGoogle: normalizedSlug === 'flow'
        || normalizedSlug === 'genspark'
        || normalizedSlug === 'behance'
        || normalizedSlug === 'pinterest'
        || normalizedSlug === 'suno'
        || normalizedSlug === 'elevenlabs'
        || normalizedSlug === 'kling'
        || normalizedSlug === 'kling-ai'
        || normalizedSlug === 'klingai'
        || normalizedSlug === 'heygen'
        || normalizedSlug === 'epidemic-sound'
        || normalizedSlug === 'splice'
        || Boolean(closedLaunch?.clearGoogleOnClose),
    });
    // Cookies for this ticket are gone - make sure no OTHER tab's own launch
    // record can outlive them (see clearLaunchesByTicket's comment).
    if (closedTicket) {
      await clearLaunchesByTicket(closedTicket, normalizedSlug);
    }
    console.debug('[RMW Tool Hub Auto Login] Cleared closed-tab session', {
      toolSlug: normalizedSlug,
      tabId,
      ...cleanupResult,
    });
  }

  if (!hasOtherToolTabs) {
    runSafeStartupTask(() => releaseSingleSeatToolSession(normalizedSlug, closedTicket));
  }

  if (closedLaunch) {
    await clearActiveLaunch(tabId);
  }
}

async function getSettings() {
  const stored = await chrome.storage.local.get(['apiBase', 'sessionToken']);
  if (stored.apiBase && !isAllowedApiBase(stored.apiBase)) {
    // Never send the token to a non-allow-listed server (see sanitizeStoredApiBase).
    await sanitizeStoredApiBase();
    stored.apiBase = DEFAULT_API_BASE;
    stored.sessionToken = '';
  }
  const apiBase = (stored.apiBase || DEFAULT_API_BASE).replace(/\/+$/, '');
  let sessionToken = (stored.sessionToken || '').trim();

  if (!sessionToken) {
    sessionToken = await readSessionTokenFromCookies(apiBase, apiBase);
    if (sessionToken) {
      await chrome.storage.local.set({
        sessionToken,
        sessionTokenSyncedAt: Date.now(),
      });
    }
  }

  return {
    apiBase,
    sessionToken,
  };
}

function formatApiErrorDetail(detail, fallback = 'Request failed') {
  if (Array.isArray(detail)) {
    const message = detail
      .map((item) => {
        if (!item || typeof item !== 'object') return `${item || ''}`.trim();
        const loc = Array.isArray(item.loc) ? item.loc.join('.') : item.loc;
        const msg = item.msg || item.message || item.type || '';
        return [loc, msg].filter(Boolean).join(': ');
      })
      .filter(Boolean)
      .join('; ');
    return message || fallback;
  }

  if (detail && typeof detail === 'object') {
    return detail.message || detail.msg || JSON.stringify(detail);
  }

  return `${detail || fallback}`;
}

function backgroundDelay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// The credential endpoint is called synchronously from the content script,
// which itself has a limited retry budget waiting on this one response (see
// content-epidemicsound.js's requestCredential). A single transient blip here
// - a cold backend, a dropped connection, a momentary 502/503/429 - used to
// burn one of those content-script attempts for nothing. Retry transient
// failures here so the content script only ever sees a real, final outcome.
// Auth/validation failures (4xx other than 429) are not transient and are
// returned immediately without retrying.
const RETRYABLE_HTTP_STATUSES = new Set([429, 502, 503, 504]);

async function fetchWithRetry(url, options, { attempts = 3, baseDelayMs = 400 } = {}) {
  let lastError = null;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      const response = await fetch(url, options);
      if (response.ok || !RETRYABLE_HTTP_STATUSES.has(response.status) || attempt === attempts) {
        return response;
      }
      lastError = new Error(`Transient HTTP ${response.status}`);
    } catch (error) {
      lastError = error;
      if (attempt === attempts) throw error;
    }
    await backgroundDelay(baseDelayMs * Math.pow(2, attempt - 1));
  }
  throw lastError || new Error('Request failed');
}

async function fetchCredential(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const normalizedToolSlug = normalizeToolSlug(message.toolSlug);
  const providedExtensionTicket = `${message.extensionTicket || ''}`.trim();
  // Round 11 (SEC-R11-E-02): no company credential for a Google sign-in that leads elsewhere.
  if (isForeignGoogleSignIn(message.toolSlug, message.pageUrl)) {
    throw new Error('This Google sign-in is not for the launched tool - credential not filled.');
  }
  const mayInheritOpener = openerInheritanceAllowed(message.toolSlug, message.pageUrl);
  let directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const requiresDirectTicket = DIRECT_TICKET_ONLY_TOOLS.has(normalizedToolSlug);
  // Direct-ticket tools whose Google/OAuth step opened in a popup or new tab:
  // inherit the direct launch from the opener tab (which holds the real
  // dashboard launch) and bind it to this tab so it counts as a direct launch.
  if (requiresDirectTicket && !directLaunch?.ticket && mayInheritOpener && openerTabId && openerTabId !== tabId) {
    const openerLaunch = await getActiveLaunch(openerTabId, message.toolSlug);
    if (openerLaunch?.ticket) {
      if (tabId) {
        await setActiveLaunch(tabId, { ...openerLaunch, isRootLaunch: false });
      }
      directLaunch = openerLaunch;
    }
  }
  const inheritedLaunch = directLaunch?.ticket || requiresDirectTicket || !mayInheritOpener
    ? null
    : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const launchMode = directLaunch?.ticket ? 'direct' : 'inherited';
  const extensionTicket = `${providedExtensionTicket || activeLaunch?.ticket || ''}`.trim();

  if (!extensionTicket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  if (requiresDirectTicket && !directLaunch?.ticket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  if (requiresDirectTicket && providedExtensionTicket && providedExtensionTicket !== `${directLaunch?.ticket || ''}`.trim()) {
    throw new Error('Open this tool from the dashboard first.');
  }

  const isContinuation = isLoginContinuationPage(message.toolSlug, message.pageUrl, message.hostname);
  const continuationAllowed = isContinuation
    && Number(activeLaunch?.credentialContinuationCount || 0) < CREDENTIAL_CONTINUATION_LIMIT;

  if (launchMode === 'direct' && Number(activeLaunch?.directCredentialIssuedAt || 0) > 0 && !continuationAllowed) {
    throw new Error('Open this tool from the dashboard first.');
  }

  if (launchMode === 'inherited' && Number(activeLaunch?.inheritedCredentialIssuedAt || 0) > 0 && !continuationAllowed) {
    throw new Error('Open this tool from the dashboard first.');
  }

  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetchWithRetry(`${settings.apiBase}/api/it-tools/extension/credential`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: extensionTicket || null,
      otp_not_before_epoch_ms: Number.isFinite(Number(message.otpNotBeforeMs)) ? Number(message.otpNotBeforeMs) : undefined,
    }),
  }, { attempts: 3, baseDelayMs: 400 });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    const parts = [
      formatApiErrorDetail(data.detail || data.message, `Credential request failed (${response.status})`),
      `api=${settings.apiBase}`,
      `sessionHeader=${settings.sessionToken ? 'yes' : 'no'}`,
      `http=${response.status}`,
    ];
    throw new Error(parts.join(' | '));
  }

  if (launchMode === 'direct' && tabId) {
    await markCredentialIssued(tabId, 'direct', isContinuation);
  } else if (launchMode === 'inherited' && openerTabId) {
    await markCredentialIssued(openerTabId, 'inherited', isContinuation);
  }

  const credential = data?.data?.credential || {};
  // This tab is about to sign in with this login: from here on the tool's
  // session in this browser belongs to it (until the next wipe).
  await rememberOwnedToolSession(normalizedToolSlug, credential.id);
  const loginMethod = `${credential.loginMethod || credential.login_method || ''}`.trim().toLowerCase();
  if (normalizedToolSlug === 'genspark' && loginMethod === 'google') {
    await markSessionCleanupOnClose(
      launchMode === 'direct' ? tabId : openerTabId,
      'genspark',
      { includeGoogle: true }
    );
  }

  return data;
}

// Single-seat lock heartbeat. content-semrush.js's own 30s status poll
// already doubles as the backend's lock heartbeat, but Chrome throttles a
// hidden tab's timers down to once a minute, which forced the backend's
// heartbeat timeout up to several minutes - i.e. after someone quit the whole
// browser with Semrush open, the next user waited that long for the lock.
// chrome.alarms are not tab-throttled, so this keeps the heartbeat steady at
// 30s while any Semrush tab is open, letting the backend use a much shorter
// timeout (SINGLE_SEAT_HEARTBEAT_TIMEOUT_SEC). The alarm only ever runs while
// such a tab exists: the tab's first status poll arms it, and it clears
// itself once no tab is left - and it dies with the browser, which is the
// point.
const SINGLE_SEAT_HEARTBEAT_ALARM = 'singleSeatToolHeartbeat';
const SINGLE_SEAT_HEARTBEAT_TAB_PATTERNS = {
  semrush: ['https://semrush.com/*', 'https://*.semrush.com/*'],
};

async function armSingleSeatHeartbeat() {
  const existing = await chrome.alarms.get(SINGLE_SEAT_HEARTBEAT_ALARM);
  if (!existing) {
    await chrome.alarms.create(SINGLE_SEAT_HEARTBEAT_ALARM, { periodInMinutes: 0.5 });
  }
}

async function runSingleSeatHeartbeat() {
  let anyOpen = false;
  for (const [toolSlug, patterns] of Object.entries(SINGLE_SEAT_HEARTBEAT_TAB_PATTERNS)) {
    const tabs = await chrome.tabs.query({ url: patterns });
    if (!tabs.length) continue;
    anyOpen = true;
    // Response ignored on purpose: acting on a lost lock (banner + close) is
    // the tab's own job - this is purely the liveness signal.
    await checkSingleSeatSessionStatus({ toolSlug }).catch(() => {});
  }
  if (!anyOpen) {
    await chrome.alarms.clear(SINGLE_SEAT_HEARTBEAT_ALARM);
  }
  await ensureSingleSeatPresence();
}

// Presence socket: the fast path for freeing a single-seat lock when the
// whole browser is quit. The backend (single_seat_presence_ws) frees the lock
// a few seconds after this socket drops, and quitting Chrome always drops it
// - unlike the tab-close release fetch, which never gets sent then. One
// socket per tool, open only while one of that tool's tabs is. Pinging well
// inside 30s also keeps this MV3 service worker alive (Chrome 116+), so the
// socket isn't cut by an idle shutdown; if the worker restarts anyway, the
// top-level ensureSingleSeatPresence() call below reconnects it before the
// backend's grace period runs out.
const SINGLE_SEAT_PRESENCE_PING_MS = 20000;
const SINGLE_SEAT_PRESENCE_RECONNECT_MS = 3000;
const singleSeatPresenceSockets = new Map();

async function getOpenSingleSeatToolSlugs() {
  const slugs = [];
  for (const [toolSlug, patterns] of Object.entries(SINGLE_SEAT_HEARTBEAT_TAB_PATTERNS)) {
    const tabs = await chrome.tabs.query({ url: patterns });
    if (tabs.length) slugs.push(toolSlug);
  }
  return slugs;
}

function closeSingleSeatPresence(toolSlug) {
  const entry = singleSeatPresenceSockets.get(toolSlug);
  if (!entry) return;
  singleSeatPresenceSockets.delete(toolSlug);
  clearInterval(entry.pingTimer);
  try {
    entry.socket.close(1000);
  } catch {
    // already closed
  }
}

async function openSingleSeatPresence(toolSlug) {
  const settings = await getSettings();
  if (!settings.sessionToken) {
    console.warn('[RMW Tool Hub Auto Login] Single-seat presence socket skipped: no dashboard session token - open the dashboard once so the extension can sync it.', toolSlug);
    return;
  }
  // Re-checked after the await: two callers racing here must not open two.
  if (singleSeatPresenceSockets.has(toolSlug)) return;

  const wsBase = settings.apiBase.replace(/^http/i, 'ws');
  const url = `${wsBase}/api/it-tools/extension/session/presence?tool_slug=${encodeURIComponent(toolSlug)}`;
  const socket = new WebSocket(url, ['rmw-session', `rmw-token.${settings.sessionToken}`]);
  const entry = { socket, pingTimer: null, opened: false };
  singleSeatPresenceSockets.set(toolSlug, entry);

  socket.addEventListener('open', () => {
    entry.opened = true;
    console.debug('[RMW Tool Hub Auto Login] Single-seat presence socket open', toolSlug, url);
    entry.pingTimer = setInterval(() => {
      if (socket.readyState === WebSocket.OPEN) socket.send('ping');
    }, SINGLE_SEAT_PRESENCE_PING_MS);
  });
  socket.addEventListener('close', (event) => {
    console.debug('[RMW Tool Hub Auto Login] Single-seat presence socket closed', toolSlug, event?.code);
    clearInterval(entry.pingTimer);
    if (singleSeatPresenceSockets.get(toolSlug) !== entry) return; // closed on purpose
    singleSeatPresenceSockets.delete(toolSlug);
    // Fast reconnect only for a socket that was actually up (network blip,
    // server restart). One that was refused outright (signed-out dashboard
    // session) is retried by the 30s heartbeat alarm instead of hammering.
    if (entry.opened) {
      setTimeout(() => runSafeStartupTask(ensureSingleSeatPresence), SINGLE_SEAT_PRESENCE_RECONNECT_MS);
    }
  });
}

async function ensureSingleSeatPresence() {
  const openSlugs = new Set(await getOpenSingleSeatToolSlugs());
  for (const toolSlug of [...singleSeatPresenceSockets.keys()]) {
    if (!openSlugs.has(toolSlug)) closeSingleSeatPresence(toolSlug);
  }
  for (const toolSlug of openSlugs) {
    if (!singleSeatPresenceSockets.has(toolSlug)) {
      await openSingleSeatPresence(toolSlug);
    }
  }
}

runSafeStartupTask(ensureSingleSeatPresence);

async function checkSingleSeatSessionStatus(message) {
  // Polled by content-semrush.js after a successful sign-in so a tab that
  // lost its single-seat lock (admin "Force release", or the stale-lock
  // safety net) finds out and can warn the person still sitting on it -
  // there's no way for the extension to reach into another user's browser
  // and close their tab directly, this is the next best thing.
  //
  // extensionTicket is passed when the caller has one, but is NOT required -
  // a ticket only ever exists on a tab that started at /login/, so a tab
  // that was already signed in (bookmarked past login, or one that predates
  // this polling code entirely) would never have one even after a refresh.
  // The backend falls back to this same X-Session-Id header every other
  // /extension/* call already sends, which every tab has regardless.
  const extensionTicket = `${message.extensionTicket || ''}`.trim();
  const settings = await getSettings();
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetchWithRetry(`${settings.apiBase}/api/it-tools/extension/session/status`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: message.toolSlug,
      extension_ticket: extensionTicket || null,
    }),
  }, { attempts: 2, baseDelayMs: 300 });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    // Best-effort check - a transient failure should not itself read as
    // "you've been signed out".
    return { stillHolding: true };
  }
  return { stillHolding: data.stillHolding !== false };
}

async function fetchOtp(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const extensionTicket = `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim();

  if (!extensionTicket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/otp`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: extensionTicket || null,
      otp_not_before_epoch_ms: Number.isFinite(Number(message.otpNotBeforeMs)) ? Number(message.otpNotBeforeMs) : undefined,
      otp_after_uid: message.otpAfterUid ? `${message.otpAfterUid}` : undefined,
    }),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success || !data.otp) {
    const parts = [
      data.detail || data.message || `OTP request failed (${response.status})`,
      `api=${settings.apiBase}`,
      `sessionHeader=${settings.sessionToken ? 'yes' : 'no'}`,
      `http=${response.status}`,
    ];
    throw new Error(parts.join(' | '));
  }

  return data.otp;
}

async function fetchOtpBaseline(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const extensionTicket = `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim();

  if (!extensionTicket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/otp-baseline`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: extensionTicket || null,
    }),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    throw new Error(data.detail || data.message || `OTP baseline request failed (${response.status})`);
  }

  return data.latestUid || '';
}

async function fetchAuthLink(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const extensionTicket = `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim();

  if (!extensionTicket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/auth-link`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: extensionTicket || null,
    }),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success || !data.authLink) {
    const parts = [
      data.detail || data.message || `Auth link request failed (${response.status})`,
      `api=${settings.apiBase}`,
      `sessionHeader=${settings.sessionToken ? 'yes' : 'no'}`,
      `http=${response.status}`,
    ];
    throw new Error(parts.join(' | '));
  }

  return data.authLink;
}

function buildApiErrorMessage(data, response, fallbackLabel, settings) {
  const parts = [
    data.detail || data.message || `${fallbackLabel} (${response.status})`,
    `api=${settings.apiBase}`,
    `sessionHeader=${settings.sessionToken ? 'yes' : 'no'}`,
    `http=${response.status}`,
  ];
  return parts.join(' | ');
}

async function postTotpRequest(settings, payload) {
  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/totp`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify(payload),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success || !data.otp) {
    throw new Error(buildApiErrorMessage(data, response, 'TOTP request failed', settings));
  }

  return {
    otp: `${data.otp}`.trim(),
    expiresInSec: Number(data.expiresInSec || 0),
  };
}

async function postCredentialRequest(settings, payload) {
  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/credential`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify(payload),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    throw new Error(buildApiErrorMessage(data, response, 'Credential request failed', settings));
  }

  return data;
}

async function postUsageEvent(settings, payload) {
  const headers = {
    'Content-Type': 'application/json',
  };

  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/usage-event`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify(payload),
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    const error = new Error(buildApiErrorMessage(data, response, 'Usage event request failed', settings));
    error.status = response.status;
    throw error;
  }

  return data;
}

async function uploadCapturedMedia(message) {
  const settings = await getSettings();
  const dataUrl = `${message.dataUrl || ''}`;
  const filename = `${message.filename || 'kling-mediasource.mp4'}`.trim() || 'kling-mediasource.mp4';
  const relativePath = `${message.relativePath || 'tool-captures/kling'}`.trim();
  const contentType = `${message.contentType || 'video/mp4'}`.trim() || 'video/mp4';
  if (!dataUrl.startsWith('data:')) {
    throw new Error('Captured media payload is missing file data.');
  }

  const blob = await fetch(dataUrl).then((response) => response.blob());
  if (!blob?.size) {
    throw new Error('Captured media file is empty.');
  }

  const formData = new FormData();
  formData.append('files', blob, filename);
  if (relativePath) {
    formData.append('relative_paths', relativePath);
  }

  const headers = {};
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/upload`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: formData,
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    const error = new Error(buildApiErrorMessage(data, response, 'Captured media upload failed', settings));
    error.status = response.status;
    throw error;
  }

  const uploaded = Array.isArray(data.data) ? data.data[0] : null;
  if (!uploaded?.url && !uploaded?.path) {
    throw new Error('Captured media upload did not return a permanent URL.');
  }

  const apiBase = `${settings.apiBase || ''}`.replace(/\/+$/, '');
  const openParams = new URLSearchParams();
  if (uploaded.path) {
    openParams.set('path', uploaded.path);
  } else if (uploaded.url) {
    openParams.set('url', uploaded.url);
  }

  const downloadParams = new URLSearchParams(openParams);
  downloadParams.set('filename', uploaded.originalName || uploaded.filename || filename);

  const openUrl = apiBase && openParams.toString()
    ? `${apiBase}/api/files/open?${openParams.toString()}`
    : '';
  const downloadUrl = apiBase && downloadParams.toString()
    ? `${apiBase}/api/files/download?${downloadParams.toString()}`
    : '';
  const storageUrl = `${uploaded.url || ''}`;

  return {
    ...uploaded,
    rawUrl: storageUrl,
    storageUrl,
    openUrl,
    downloadUrl,
    // MediaSource uploads are private R2 objects. Use the app endpoint so the
    // dashboard opens a fresh signed URL instead of storing an expiring blob or
    // an unsigned R2 endpoint that fails with Authorization XML.
    url: openUrl || storageUrl,
    permanentUrl: openUrl || storageUrl,
  };
}

function isAllowedGoogleOauthRecoveryUrl(value = '') {
  try {
    const url = new URL(`${value || ''}`);
    return url.protocol === 'https:'
      && url.hostname === 'accounts.google.com'
      && (
        /oauth|signin|identifier|servicelogin/i.test(url.pathname)
        || /client_id|redirect_uri|oauth/i.test(url.search)
      );
  } catch {
    return false;
  }
}

function isKlingTabUrl(value = '') {
  const hostname = normalizeHostname(value || '');
  return /(^|\.)kling\.ai$|(^|\.)klingai\.com$/.test(hostname);
}

function isElevenLabsTabUrl(value = '') {
  const hostname = normalizeHostname(value || '');
  return /(^|\.)elevenlabs\.io$/.test(hostname);
}

async function allowGooglePopupsForPrimaryPatterns(primaryPatterns, probeUrl, toolLabel) {
  if (!chrome?.contentSettings?.popups?.set) {
    throw new Error('Chrome popup content setting API is unavailable.');
  }

  const secondaryPatterns = [
    undefined,
    '<all_urls>',
    'https://accounts.google.com/*',
    'https://[*.]google.com/*',
    'https://*.google.com/*',
  ];
  const scopes = ['regular', 'incognito_session_only'];
  const applied = [];
  const errors = [];

  for (const primaryPattern of primaryPatterns) {
    for (const secondaryPattern of secondaryPatterns) {
      for (const scope of scopes) {
        const details = {
          primaryPattern,
          setting: 'allow',
          scope,
        };
        if (secondaryPattern) details.secondaryPattern = secondaryPattern;
        try {
          await chrome.contentSettings.popups.set(details);
          applied.push(`${primaryPattern}${secondaryPattern ? ` -> ${secondaryPattern}` : ''}:${scope}`);
        } catch (error) {
          errors.push({
            primaryPattern,
            secondaryPattern: secondaryPattern || '',
            scope,
            error: `${error?.message || error || ''}`.slice(0, 240),
          });
        }
      }
    }
  }

  if (!applied.length) {
    throw new Error(errors[0]?.error || `Chrome rejected all ${toolLabel} popup content settings.`);
  }

  const probes = [];
  if (chrome?.contentSettings?.popups?.get) {
    for (const incognito of [false, true]) {
      try {
        const result = await chrome.contentSettings.popups.get({
          primaryUrl: probeUrl,
          secondaryUrl: 'https://accounts.google.com/',
          incognito,
        });
        probes.push({ incognito, setting: result?.setting || '', source: result?.source || '' });
      } catch (error) {
        probes.push({ incognito, error: `${error?.message || error || ''}`.slice(0, 240) });
      }
    }
  }

  return { applied, errors: errors.slice(0, 12), probes };
}

async function allowKlingGooglePopups() {
  return allowGooglePopupsForPrimaryPatterns(
    [
      'https://kling.ai/*',
      'https://[*.]kling.ai/*',
      'https://*.kling.ai/*',
      'https://klingai.com/*',
      'https://[*.]klingai.com/*',
      'https://*.klingai.com/*',
    ],
    'https://kling.ai/app',
    'Kling'
  );
}

async function allowElevenLabsGooglePopups() {
  return allowGooglePopupsForPrimaryPatterns(
    [
      'https://elevenlabs.io/*',
      'https://[*.]elevenlabs.io/*',
      'https://*.elevenlabs.io/*',
    ],
    'https://elevenlabs.io/app/sign-in',
    'ElevenLabs'
  );
}

const googleOauthRecoveryWindows = new Map();

function buildGoogleOauthRecoveryKey(url, senderTab = null) {
  return [
    Number(senderTab?.windowId || 0) || 'window',
    Number(senderTab?.id || 0) || 'tab',
    `${url || ''}`.slice(0, 1000),
  ].join('|');
}

async function openRecoveredGoogleOauthPopup(url, senderTab = null) {
  if (!isAllowedGoogleOauthRecoveryUrl(url)) {
    throw new Error('Blocked non-Google OAuth recovery URL.');
  }
  const now = Date.now();
  const recoveryKey = buildGoogleOauthRecoveryKey(url, senderTab);
  const existing = googleOauthRecoveryWindows.get(recoveryKey);
  if (existing?.windowId && now - Number(existing.openedAt || 0) < 60000) {
    try {
      const existingWindow = await chrome.windows.get(existing.windowId, { populate: true });
      const existingTab = Array.isArray(existingWindow?.tabs) ? existingWindow.tabs[0] : null;
      if (existingTab?.id) {
        await chrome.tabs.update(existingTab.id, { active: true });
        await chrome.windows.update(existingWindow.id, { focused: true });
        return {
          tabId: Number(existingTab.id || 0) || null,
          windowId: Number(existingWindow.id || 0) || null,
          incognito: Boolean(existingTab.incognito),
          popup: true,
          reused: true,
        };
      }
    } catch {
      googleOauthRecoveryWindows.delete(recoveryKey);
    }
  }
  try {
    const createdWindow = await chrome.windows.create({
      url,
      type: 'popup',
      focused: true,
      incognito: Boolean(senderTab?.incognito),
    });
    const popupTabId = Array.isArray(createdWindow?.tabs) ? Number(createdWindow.tabs[0]?.id || 0) || null : null;
    if (popupTabId && senderTab?.id) {
      const openerLaunch = await getActiveLaunch(senderTab.id, 'kling-ai')
        || await getActiveLaunch(senderTab.id, 'kling')
        || await getActiveLaunch(senderTab.id, 'elevenlabs');
      if (openerLaunch?.ticket) {
        await setActiveLaunch(popupTabId, { ...openerLaunch, isRootLaunch: false });
      }
    }
    googleOauthRecoveryWindows.set(recoveryKey, {
      tabId: popupTabId,
      windowId: Number(createdWindow?.id || 0) || null,
      openedAt: now,
    });
    return {
      tabId: popupTabId,
      windowId: Number(createdWindow?.id || 0) || null,
      incognito: Boolean(createdWindow?.incognito),
      popup: true,
    };
  } catch (error) {
    const createParams = {
      url,
      active: true,
    };
    if (senderTab?.windowId != null) {
      createParams.windowId = senderTab.windowId;
    }
    if (senderTab?.id != null) {
      createParams.openerTabId = senderTab.id;
    }
    const createdTab = await chrome.tabs.create(createParams);
    if (createdTab?.id && senderTab?.id) {
      const openerLaunch = await getActiveLaunch(senderTab.id, 'kling-ai')
        || await getActiveLaunch(senderTab.id, 'kling');
      if (openerLaunch?.ticket) {
        await setActiveLaunch(createdTab.id, { ...openerLaunch, isRootLaunch: false });
      }
    }
    googleOauthRecoveryWindows.set(recoveryKey, {
      tabId: Number(createdTab?.id || 0) || null,
      windowId: Number(createdTab?.windowId || senderTab?.windowId || 0) || null,
      openedAt: now,
    });
    return {
      tabId: Number(createdTab?.id || 0) || null,
      windowId: Number(createdTab?.windowId || senderTab?.windowId || 0) || null,
      incognito: Boolean(createdTab?.incognito || senderTab?.incognito),
      fallback: true,
      firstError: `${error?.message || error || ''}`.slice(0, 500),
    };
  } finally {
    for (const [key, entry] of googleOauthRecoveryWindows.entries()) {
      if (now - Number(entry?.openedAt || 0) > 5 * 60 * 1000) {
        googleOauthRecoveryWindows.delete(key);
      }
    }
  }
}

function buildUsageEventPayload(message, activeLaunch) {
  return {
    event_id: message.eventId,
    credential_id: message.credentialId,
    tool_slug: toBackendToolSlug(message.toolSlug),
    hostname: message.hostname,
    page_url: message.pageUrl,
    event_date: message.eventDate,
    extension_ticket: `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim() || null,
    usage_ticket: `${message.usageTicket || activeLaunch?.usageTrackingTicket || ''}`.trim() || null,
    event_type: message.eventType,
    status: message.status,
    model_label: message.modelLabel,
    duration_label: message.durationLabel,
    resolution_label: message.resolutionLabel,
    prompt_text: message.promptText,
    expected_credits: message.expectedCredits,
    credits_before: message.creditsBefore,
    credits_after: message.creditsAfter,
    credits_burned: message.creditsBurned,
    external_event_id: message.externalEventId,
    generation_id: message.generationId,
    request_id: message.requestId,
    fingerprint: message.fingerprint,
    source: message.source,
    schema_version: message.schemaVersion,
    confidence: message.confidence,
    task_id: message.taskId ?? null,
    client_id: message.clientId ?? null,
    metadata: message.metadata || {},
  };
}

function usageRetryKey(payload) {
  return [
    payload.tool_slug,
    payload.credential_id,
    payload.generation_id,
    payload.request_id,
    payload.external_event_id,
    payload.fingerprint,
    payload.status,
    payload.credits_burned,
  ].filter((value) => value !== undefined && value !== null && `${value}`.trim() !== '').join('|');
}

function isRetryableUsageEventError(error) {
  const status = Number(error?.status || 0);
  if (!status) return true;
  return status === 408 || status === 429 || status >= 500;
}

function getUsageRetryDelayMs(attempts) {
  const baseMs = 30 * 1000;
  const exponent = Math.max(0, Math.min(Number(attempts || 0), 6));
  return Math.min(baseMs * (2 ** exponent), 30 * 60 * 1000);
}

async function readUsageRetryQueue() {
  const stored = await chrome.storage.local.get([USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY]);
  const queue = stored[USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY];
  return Array.isArray(queue) ? queue.filter((item) => item && typeof item === 'object') : [];
}

async function writeUsageRetryQueue(queue) {
  const trimmed = queue.slice(-USAGE_EVENT_RETRY_QUEUE_LIMIT);
  await chrome.storage.local.set({ [USAGE_EVENT_RETRY_QUEUE_STORAGE_KEY]: trimmed });
  return trimmed;
}

function scheduleUsageRetry(delayMs = 60 * 1000) {
  try {
    if (chrome?.alarms?.create) {
      chrome.alarms.create(USAGE_EVENT_RETRY_ALARM, { when: Date.now() + Math.max(5000, delayMs) });
      return;
    }
  } catch {}
  setTimeout(() => flushPendingUsageEvents().catch(() => {}), Math.max(5000, delayMs));
}

// BUG-005 (round 10): the usage-event retry queue's read-modify-writes run under one lock,
// and a flush merges its results into the LATEST queue - it used to write back the list it
// read before uploading, deleting every report enqueued during the upload.
let usageRetryQueueLock = Promise.resolve();

function withUsageRetryQueueLock(task) {
  const run = usageRetryQueueLock.then(() => task());
  usageRetryQueueLock = run.then(() => undefined, () => undefined);
  return run;
}

let usageRetryFlushInFlight = null;

async function enqueueUsageEventRetry(payload, error) {
  return withUsageRetryQueueLock(() => enqueueUsageEventRetryLocked(payload, error));
}

async function enqueueUsageEventRetryLocked(payload, error) {
  const now = Date.now();
  const queue = await readUsageRetryQueue();
  const key = usageRetryKey(payload) || `usage_${now}_${Math.random().toString(36).slice(2)}`;
  const existingIndex = queue.findIndex((item) => item.key === key);
  const existing = existingIndex >= 0 ? queue[existingIndex] : null;
  const attempts = Number(existing?.attempts || 0);
  const queuedItem = {
    key,
    payload,
    attempts,
    firstQueuedAt: Number(existing?.firstQueuedAt || now),
    lastError: `${error?.message || error || 'Usage event request failed'}`.slice(0, 500),
    nextAttemptAt: now + getUsageRetryDelayMs(attempts),
  };

  if (existingIndex >= 0) {
    queue[existingIndex] = queuedItem;
  } else {
    queue.push(queuedItem);
  }

  await writeUsageRetryQueue(queue);
  scheduleUsageRetry(getUsageRetryDelayMs(attempts));
  return queuedItem;
}

function flushPendingUsageEvents() {
  // One flush at a time (alarm + timer + startup could overlap and post the same items twice).
  if (!usageRetryFlushInFlight) {
    usageRetryFlushInFlight = flushPendingUsageEventsOnce().finally(() => { usageRetryFlushInFlight = null; });
  }
  return usageRetryFlushInFlight;
}

async function flushPendingUsageEventsOnce() {
  const queue = await readUsageRetryQueue();
  if (!queue.length) return { attempted: 0, remaining: 0 };

  const settings = await getSettings();
  const now = Date.now();
  const outcome = new Map(); // key -> the item's new state, or null when it is done
  let attempted = 0;

  for (const item of queue) {
    if (attempted >= USAGE_EVENT_RETRY_BATCH_LIMIT || Number(item.nextAttemptAt || 0) > now) {
      continue;
    }

    attempted += 1;
    outcome.set(item.key, null);
    try {
      await postUsageEvent(settings, item.payload);
    } catch (error) {
      const attempts = Number(item.attempts || 0) + 1;
      if (attempts < USAGE_EVENT_RETRY_MAX_ATTEMPTS && isRetryableUsageEventError(error)) {
        outcome.set(item.key, {
          ...item,
          attempts,
          lastError: `${error?.message || error || 'Usage event retry failed'}`.slice(0, 500),
          nextAttemptAt: now + getUsageRetryDelayMs(attempts),
        });
      }
    }
  }

  const remaining = await withUsageRetryQueueLock(async () => {
    const latest = await readUsageRetryQueue();
    const merged = [];
    for (const item of latest) {
      if (!outcome.has(item.key)) { merged.push(item); continue; }
      const next = outcome.get(item.key);
      if (next) merged.push(next);
    }
    return writeUsageRetryQueue(merged);
  });
  const nextDueAt = remaining.reduce((min, item) => {
    const nextAttemptAt = Number(item.nextAttemptAt || 0);
    return nextAttemptAt > 0 ? Math.min(min, nextAttemptAt) : min;
  }, Number.POSITIVE_INFINITY);
  if (Number.isFinite(nextDueAt)) {
    scheduleUsageRetry(Math.max(5000, nextDueAt - Date.now()));
  }

  return { attempted, remaining: remaining.length };
}

async function getToolsForCurrentUser(settings) {
  const headers = {};
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/tools`, {
    method: 'GET',
    credentials: 'include',
    headers,
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success || !Array.isArray(data.tools)) {
    throw new Error(buildApiErrorMessage(data, response, 'Tool list request failed', settings));
  }

  return data.tools;
}

async function launchExtensionTool(settings, toolId) {
  const headers = {};
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }

  const response = await fetch(`${settings.apiBase}/api/it-tools/tools/${toolId}/launch`, {
    method: 'POST',
    credentials: 'include',
    headers,
  });

  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success || !data.extensionAutoFill || !data.extensionTicket) {
    throw new Error(buildApiErrorMessage(data, response, 'Tool launch request failed', settings));
  }

  return data;
}

function isMissingTotpSecretErrorMessage(errorMessage) {
  const normalized = `${errorMessage || ''}`.trim();
  return normalized.includes('No TOTP secret configured') || normalized.includes('http=404');
}

function normalizeLoginIdentifier(value) {
  return `${value || ''}`.trim().toLowerCase();
}

async function findFlowTotpFallbackLaunch(openerTabId = 0, hostname = '', pageUrl = '') {
  const openerLaunch = await getActiveLaunch(openerTabId, 'flow');
  if (openerLaunch?.ticket) {
    return openerLaunch;
  }

  const recentLaunch = await getRecentContinuationLaunch('flow', hostname, pageUrl);
  if (recentLaunch?.ticket) {
    return recentLaunch;
  }

  return null;
}

async function createFlowTotpFallbackLaunch(settings) {
  const tools = await getToolsForCurrentUser(settings);
  const flowTool = tools.find((tool) => normalizeToolSlug(tool?.slug) === 'flow');
  if (!flowTool?.id) {
    return null;
  }

  const launchResponse = await launchExtensionTool(settings, flowTool.id);
  const extensionTicket = `${launchResponse.extensionTicket || ''}`.trim();
  const expiresAtSec = Number(launchResponse.extensionTicketExpiresAt || 0);
  if (!extensionTicket || !expiresAtSec) {
    return null;
  }

  const serverTimeSec = Number(launchResponse.serverTime || 0);
  return {
    toolSlug: 'flow',
    ticket: extensionTicket,
    expiresAt: ticketExpiryToLocalMs(expiresAtSec, serverTimeSec),
    hostname: normalizeHostname(flowTool.websiteUrl || flowTool.loginUrl || ''),
  };
}

async function tryFetchChatgptTotpFromFlow(settings, message, openerTabId = 0) {
  if (normalizeToolSlug(message.toolSlug) !== 'chatgpt') {
    return null;
  }

  const flowLaunch = await findFlowTotpFallbackLaunch(openerTabId, message.hostname, message.pageUrl)
    || await createFlowTotpFallbackLaunch(settings);
  if (!flowLaunch?.ticket) {
    return null;
  }

  const expectedLoginIdentifier = normalizeLoginIdentifier(message.loginIdentifier);
  if (expectedLoginIdentifier) {
    try {
      const flowCredential = await postCredentialRequest(settings, {
        tool_slug: 'flow',
        hostname: message.hostname,
        page_url: message.pageUrl,
        extension_ticket: flowLaunch.ticket,
      });
      const flowLoginIdentifier = normalizeLoginIdentifier(flowCredential?.credential?.loginIdentifier);
      if (!flowLoginIdentifier || flowLoginIdentifier !== expectedLoginIdentifier) {
        return null;
      }
    } catch {
      return null;
    }
  }

  return postTotpRequest(settings, {
    tool_slug: 'flow',
    hostname: message.hostname,
    page_url: message.pageUrl,
    extension_ticket: flowLaunch.ticket,
  });
}

async function fetchTotp(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const extensionTicket = `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim();

  if (!extensionTicket) {
    throw new Error('Open this tool from the dashboard first.');
  }

  try {
    return await postTotpRequest(settings, {
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: extensionTicket || null,
    });
  } catch (error) {
    const errorMessage = `${error?.message || error || ''}`;
    if (isMissingTotpSecretErrorMessage(errorMessage)) {
      const fallbackResult = await tryFetchChatgptTotpFromFlow(settings, message, openerTabId);
      if (fallbackResult?.otp) {
        return fallbackResult;
      }
    }
    throw error;
  }
}

// Kling equivalents of background-freepik-capture.js's
// handleFreepikFetchMyActiveTasksMessage/handleFreepikFetchActiveClientsMessage -
// same generic /api/tasks/my-active and /api/clients/active endpoints (see
// utils/task_gate.py, utils/client_gate.py), just resolved against the
// Kling launch ticket instead of Freepik's. Kept here rather than in a new
// background-kling-capture.js since Kling's background-side footprint is
// otherwise just reportUsageEvent below - not worth a whole new file yet.
// content-kling.js's own TOOL_SLUG constant is 'kling-ai' - that's what
// actually gets stamped into the stored launch map entry (setActiveLaunch),
// and normalizeToolSlug() does NOT alias it to 'kling'. Every other
// kling-flavored getActiveLaunch() call in this file already tries
// 'kling-ai' before falling back to 'kling' (see e.g. line ~1846) - this
// mirrors that instead of hardcoding the wrong slug.
async function getActiveKlingLaunch(tabId) {
  return (await getActiveLaunch(tabId, 'kling-ai')) || (await getActiveLaunch(tabId, 'kling'));
}

async function handleKlingFetchMyActiveTasksMessage(message, senderTabId = 0, openerTabId = 0) {
  const tabId = senderTabId || message?.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveKlingLaunch(tabId);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveKlingLaunch(openerTabId);
  const activeLaunch = directLaunch || inheritedLaunch;

  if (!activeLaunch?.ticket && !activeLaunch?.usageTrackingTicket) {
    return { ok: false, error: 'Launch Kling from the dashboard before task selection can run.', reason: 'session_expired' };
  }

  try {
    const settings = await getSettings();
    const params = new URLSearchParams();
    // LEAK-009 (round 10): launch tickets travel in headers, never in the URL
    // (URLs end up in server / proxy access logs).
    const ticketHeaders = {};
    if (activeLaunch.usageTrackingTicket) ticketHeaders['X-Usage-Ticket'] = activeLaunch.usageTrackingTicket;
    if (activeLaunch.ticket) ticketHeaders['X-Extension-Ticket'] = activeLaunch.ticket;
    // Tells the backend to validate the ticket against the Kling tool row
    // instead of defaulting to Freepik (see tasks_router.py's
    // _resolve_generation_gate_tool) - without this a perfectly valid Kling
    // ticket fails validation because it was checked against the wrong tool.
    params.set('tool_slug', 'kling-ai');

    const headers = {};
    if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;

    const response = await fetch(`${settings.apiBase}/api/tasks/my-active?${params.toString()}`, {
      method: 'GET',
      credentials: 'include',
      headers: { ...headers, ...ticketHeaders },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) {
      const reason = response.status === 410 || response.status === 403 ? 'session_expired' : undefined;
      return { ok: false, error: buildApiErrorMessage(data, response, 'Unable to load your tasks', settings), reason };
    }
    return { ok: true, tasks: Array.isArray(data.tasks) ? data.tasks : [] };
  } catch (error) {
    return { ok: false, error: error?.message || 'Unable to load your tasks' };
  }
}

async function handleKlingFetchActiveClientsMessage(message, senderTabId = 0, openerTabId = 0) {
  const tabId = senderTabId || message?.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveKlingLaunch(tabId);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveKlingLaunch(openerTabId);
  const activeLaunch = directLaunch || inheritedLaunch;

  if (!activeLaunch?.ticket && !activeLaunch?.usageTrackingTicket) {
    return { ok: false, error: 'Launch Kling from the dashboard before client selection can run.', reason: 'session_expired' };
  }

  try {
    const settings = await getSettings();
    const params = new URLSearchParams();
    // LEAK-009 (round 10): launch tickets travel in headers, never in the URL
    // (URLs end up in server / proxy access logs).
    const ticketHeaders = {};
    if (activeLaunch.usageTrackingTicket) ticketHeaders['X-Usage-Ticket'] = activeLaunch.usageTrackingTicket;
    if (activeLaunch.ticket) ticketHeaders['X-Extension-Ticket'] = activeLaunch.ticket;
    // See the identical comment in handleKlingFetchMyActiveTasksMessage above.
    params.set('tool_slug', 'kling-ai');

    const headers = {};
    if (settings.sessionToken) headers['X-Session-Id'] = settings.sessionToken;

    const response = await fetch(`${settings.apiBase}/api/clients/active?${params.toString()}`, {
      method: 'GET',
      credentials: 'include',
      headers: { ...headers, ...ticketHeaders },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.success) {
      const reason = response.status === 410 || response.status === 403 ? 'session_expired' : undefined;
      return { ok: false, error: buildApiErrorMessage(data, response, 'Unable to load clients', settings), reason };
    }
    return { ok: true, clients: Array.isArray(data.clients) ? data.clients : [] };
  } catch (error) {
    return { ok: false, error: error?.message || 'Unable to load clients' };
  }
}

// Kling's Credit Details ledger rows -> backend, which records each charge on
// the generation it belongs to (backend utils/kling_trade_credits.py).
async function syncKlingLedger(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/kling/trade-credits`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim() || null,
      usage_ticket: `${message.usageTicket || activeLaunch?.usageTrackingTicket || ''}`.trim() || null,
      rows: Array.isArray(message.rows) ? message.rows.slice(0, 200) : [],
    }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    throw new Error(buildApiErrorMessage(data, response, 'Kling ledger sync failed', settings));
  }
  return data;
}

// Kling's credit balance -> backend "credits left" (backend utils/kling_balance.py).
async function syncKlingBalance(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const headers = { 'Content-Type': 'application/json' };
  if (settings.sessionToken) {
    headers['X-Session-Id'] = settings.sessionToken;
  }
  const response = await fetch(`${settings.apiBase}/api/it-tools/extension/kling/balance`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      credential_id: Number(message.credentialId || 0) || null,
      tool_slug: toBackendToolSlug(message.toolSlug),
      hostname: message.hostname,
      page_url: message.pageUrl,
      extension_ticket: `${message.extensionTicket || activeLaunch?.ticket || ''}`.trim() || null,
      usage_ticket: `${message.usageTicket || activeLaunch?.usageTrackingTicket || ''}`.trim() || null,
      scope: `${message.scope || 'PERSONAL'}`.slice(0, 20),
      data: message.data || {},
    }),
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok || !data.success) {
    throw new Error(buildApiErrorMessage(data, response, 'Kling balance sync failed', settings));
  }
  return data;
}

async function reportUsageEvent(message, senderTabId = 0, openerTabId = 0) {
  const settings = await getSettings();
  const tabId = senderTabId || message.tabId || 0; // SEC-045 (round 10): the real sender tab first; message.tabId only from extension pages
  const directLaunch = await getActiveLaunch(tabId, message.toolSlug);
  const inheritedLaunch = directLaunch?.ticket ? null : await getActiveLaunch(openerTabId, message.toolSlug);
  const activeLaunch = directLaunch || inheritedLaunch;
  const payload = buildUsageEventPayload(message, activeLaunch);

  try {
    return await postUsageEvent(settings, payload);
  } catch (error) {
    if (!isRetryableUsageEventError(error)) {
      throw error;
    }
    const queued = await enqueueUsageEventRetry(payload, error);
    return {
      success: true,
      queued: true,
      retryKey: queued.key,
      retryAttempts: queued.attempts,
      retryAt: queued.nextAttemptAt,
    };
  }
}

function handleRuntimeMessage(message, sender, sendResponse) {
  // Below the admin's minimum version (background-updater.js): no auto-fill or
  // tool launch until the user updates. Usage capture is not gated.
  const updateBlock = typeof rmwUpdateGate === 'function' ? rmwUpdateGate(message) : null;
  if (updateBlock) {
    sendResponse(updateBlock);
    return false;
  }
  const senderTabId = sender?.tab?.id || 0;
  const senderOpenerTabId = sender?.tab?.openerTabId || 0;
  const senderUrl = sender?.url || sender?.tab?.url || '';
  const senderIsDashboard = isAllowedDashboardUrl(senderUrl);

  if (message?.type === 'TOOL_HUB_LAUNCH_TIMELINE') {
    recordLaunchTimeline({
      at: new Date(Number(message.at) || Date.now()).toISOString(),
      tool: normalizeToolSlug(message.toolSlug),
      tab: senderTabId || undefined,
      page: pathOfUrl(senderUrl),
      step: `${message.step || ''}`.slice(0, 300),
    });
    sendResponse({ ok: true });
    return true;
  }

  if (message?.type === 'TOOL_HUB_ACTIVATE_LAUNCH') {
    activateLaunchForTab(
      senderTabId,
      message.toolSlug,
      message.hostname || message.pageUrl,
      `${message.extensionTicket || ''}`.trim()
    )
      .then((launch) => sendResponse({
        ok: true,
        authorized: true,
        expiresAt: Number(launch?.expiresAt || 0),
        // The original activation time - stable across extendActiveLaunch's
        // later expiresAt bumps (see that function's own comment), unlike
        // expiresAt itself. The content scripts' ensureFreshLaunchSession
        // keys its "is this a genuinely new launch, or the same one still
        // going" check off THIS field precisely so a keep-alive renewal
        // doesn't look like a brand new launch and wipe the session under a
        // still-signed-in tab.
        activatedAt: Number(launch?.activatedAt || 0),
        prepared: Boolean(launch?.freshSessionPreparedAt),
        authTransitionAt: Number(launch?.authTransitionAt || 0),
        // A tool launched into a brand new Incognito window starts with an
        // empty cookie jar, so the content script's "clear the session then
        // reload" preparation step has nothing to clear and only costs an
        // extra reload (see ensureFreshLaunchSession in the content scripts).
        incognito: Boolean(sender?.tab?.incognito),
      }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_GET_LAUNCH_STATE') {
    getAuthorizedLaunchForTabs(
      senderTabId,
      senderOpenerTabId,
      message.toolSlug,
      message.hostname,
      message.pageUrl
    )
      .then(async (launch) => {
        if (launch?.ticket) {
          return launch;
        }

        const pendingLaunch = await activatePendingLaunchForTab(
          senderTabId,
          message.toolSlug,
          message.hostname,
          message.pageUrl
        );
        if (pendingLaunch?.ticket || typeof tryDirectSigninLaunchForTab !== 'function') {
          return pendingLaunch;
        }
        // Last resort: admin-granted direct sign-in exception for this
        // user + tool (background-direct-signin.js). Null when not granted.
        return tryDirectSigninLaunchForTab(
          senderTabId,
          message.toolSlug,
          message.hostname,
          message.pageUrl
        ).catch(() => null);
      })
      .then((launch) => sendResponse({
        ok: true,
        authorized: Boolean(launch?.ticket),
        expiresAt: Number(launch?.expiresAt || 0),
        // See the matching comment on TOOL_HUB_ACTIVATE_LAUNCH's response
        // above - stable identity for ensureFreshLaunchSession, unaffected
        // by extendActiveLaunch's periodic expiresAt renewal.
        activatedAt: Number(launch?.activatedAt || 0),
        prepared: Boolean(launch?.freshSessionPreparedAt),
        authTransitionAt: Number(launch?.authTransitionAt || 0),
        remainingUses: Number(launch?.remainingUses || 0),
        remembered: false,
        toolSlug: normalizeToolSlug(launch?.toolSlug),
        hostname: normalizeHostname(launch?.hostname),
        incognito: Boolean(sender?.tab?.incognito),
      }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_GET_TAB_ID') {
    sendResponse({
      ok: true,
      tabId: senderTabId || 0,
      openerTabId: senderOpenerTabId || 0,
    });
    return true;
  }

  if (message?.type === 'TOOL_HUB_LIST_REMEMBERED_TOOLS') {
    sendResponse({ ok: true, tools: [] });
    return true;
  }

  if (message?.type === 'TOOL_HUB_CLEAR_REMEMBERED_TOOLS') {
    chrome.storage.local.remove('rememberedToolLaunches')
      .then(() => sendResponse({ ok: true }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_MARK_FRESH_SESSION_PREPARED') {
    markFreshSessionPrepared(senderTabId, message.toolSlug, message.returnUrl)
      .then((ok) => sendResponse({ ok }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_CONSUME_RETURN_URL') {
    consumeReturnUrl(senderTabId, message.toolSlug)
      .then((returnUrl) => sendResponse({ ok: true, returnUrl }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_MARK_AUTH_TRANSITION') {
    markAuthTransition(senderTabId, message.toolSlug)
      .then((ok) => sendResponse({ ok }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_REVOKE_ACTIVE_LAUNCH') {
    revokeActiveLaunch(senderTabId, message.toolSlug)
      .then((ok) => sendResponse({ ok }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_HAS_OTHER_TOOL_TABS') {
    hasOtherOpenToolTabs(message.toolSlug, senderTabId)
      .then((hasOtherTabs) => sendResponse({ ok: true, hasOtherTabs }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_CLEAR_TOOL_SESSION') {
    clearToolSession(message.toolSlug, {
      includeGoogle: Boolean(message.includeGoogle),
      reason: `${message.reason || 'content_script'}`.slice(0, 80),
      tabId: senderTabId,
      page: pathOfUrl(senderUrl),
    })
      .then(async (result) => {
        if (!message.preserveLaunch) {
          await clearActiveLaunch(senderTabId, message.toolSlug);
        }
        sendResponse({ ok: true, ...result });
      })
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_SET_PASSWORD_SAVING_SUPPRESSED') {
    setPasswordSavingSuppressedForTab(senderTabId, Boolean(message.suppressed), Boolean(sender?.tab?.incognito))
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_SAVE_PENDING_LAUNCH') {
    if (!senderIsDashboard) {
      sendResponse({ ok: false, error: 'Launches are only saved from the dashboard.' });
      return true;
    }
    savePendingLaunch(message.detail || {})
      .then((saved) => sendResponse({ ok: Boolean(saved) }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_SYNC_AUTH_CONTEXT') {
    if (!senderIsDashboard) {
      sendResponse({ ok: false, error: 'Auth sync is only allowed from the dashboard.' });
      return true;
    }

    syncAuthContext(message)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_OPEN_INCOGNITO_WINDOW' || message?.type === 'TOOL_HUB_OPEN_FLOW_ISOLATED_WINDOW') {
    if (!senderIsDashboard) {
      sendResponse({ ok: false, error: 'Tool launches are only allowed from the dashboard.' });
      return true;
    }

    if (!normalizeToolSlug(message.toolSlug) || !`${message.launchUrl || ''}`.trim()) {
      sendResponse({ ok: false, error: 'Incognito window launch details are incomplete.' });
      return true;
    }

    openToolIncognitoWindow(
      message.toolSlug,
      message.launchUrl,
      message.toolName,
      message.extensionTicket,
      message.usageTrackingTicket
    )
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_OPEN_GOOGLE_OAUTH_POPUP') {
    if (!isKlingTabUrl(sender?.tab?.url || '') && !isElevenLabsTabUrl(sender?.tab?.url || '')) {
      sendResponse({ ok: false, error: 'Google OAuth popup recovery is only allowed from Kling or ElevenLabs tabs.' });
      return true;
    }
    openRecoveredGoogleOauthPopup(`${message.url || ''}`.trim(), sender?.tab || null)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_ALLOW_KLING_GOOGLE_POPUPS') {
    if (!isKlingTabUrl(sender?.tab?.url || '')) {
      sendResponse({ ok: false, error: 'Kling popup allowance is only allowed from Kling tabs.' });
      return true;
    }

    allowKlingGooglePopups()
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_ALLOW_ELEVENLABS_GOOGLE_POPUPS') {
    if (!isElevenLabsTabUrl(sender?.tab?.url || '')) {
      sendResponse({ ok: false, error: 'ElevenLabs popup allowance is only allowed from ElevenLabs tabs.' });
      return true;
    }

    allowElevenLabsGooglePopups()
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_FETCH_OTP') {
    fetchOtp(message, senderTabId, senderOpenerTabId)
      .then((otp) => sendResponse({ ok: true, otp }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_PREPARE_OTP_BASELINE') {
    fetchOtpBaseline(message, senderTabId, senderOpenerTabId)
      .then((latestUid) => sendResponse({ ok: true, latestUid }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_FETCH_AUTH_LINK') {
    fetchAuthLink(message, senderTabId, senderOpenerTabId)
      .then((authLink) => sendResponse({ ok: true, authLink }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_FETCH_TOTP') {
    fetchTotp(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_REPORT_USAGE_EVENT') {
    reportUsageEvent(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_SYNC_KLING_BALANCE') {
    syncKlingBalance(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_SYNC_KLING_LEDGER') {
    syncKlingLedger(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse({ ok: true, ...result }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_UPLOAD_CAPTURED_MEDIA') {
    uploadCapturedMedia(message)
      .then((uploaded) => sendResponse({ ok: true, uploaded }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'CHATGPT_CAPTURE_EVENT') {
    handleChatGptCaptureEventMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'CHATGPT_CAPTURE_ATTACHMENT') {
    handleChatGptCaptureAttachmentMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'CHATGPT_MEDIA_CAPTURED') {
    handleChatGptCaptureMediaMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'CLAUDE_CAPTURE_EVENT') {
    handleClaudeCaptureEventMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'CLAUDE_CAPTURE_ATTACHMENT') {
    handleClaudeCaptureAttachmentMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FREEPIK_SYNC_BALANCE') {
    handleFreepikBalanceMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FREEPIK_CAPTURE_EVENT') {
    handleFreepikCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FREEPIK_SYNC_PROGRESS') {
    handleFreepikSyncProgressMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FREEPIK_FETCH_MY_ACTIVE_TASKS') {
    handleFreepikFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FREEPIK_FETCH_ACTIVE_CLIENTS') {
    handleFreepikFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FLOW_CAPTURE_EVENT') {
    handleFlowCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FLOW_SYNC_ASSETS') {
    handleFlowAssetsSyncMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FLOW_SYNC_BALANCE') {
    handleFlowBalanceMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FLOW_FETCH_MY_ACTIVE_TASKS') {
    handleFlowFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FLOW_FETCH_ACTIVE_CLIENTS') {
    handleFlowFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ELEVENLABS_SYNC_BALANCE') {
    handleElevenlabsBalanceMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ELEVENLABS_CAPTURE_EVENT') {
    handleElevenlabsCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ELEVENLABS_FETCH_MY_ACTIVE_TASKS') {
    handleElevenlabsFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ELEVENLABS_FETCH_ACTIVE_CLIENTS') {
    handleElevenlabsFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ELEVENLABS_CAPTURE_AUDIO') {
    handleElevenlabsCaptureAudioMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SUNO_CAPTURE_EVENT') {
    handleSunoCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SUNO_FETCH_MY_ACTIVE_TASKS') {
    handleSunoFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SUNO_FETCH_ACTIVE_CLIENTS') {
    handleSunoFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SUNO_CAPTURE_AUDIO') {
    handleSunoCaptureAudioMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HEYGEN_SYNC_BALANCE') {
    handleHeygenBalanceMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HEYGEN_CAPTURE_EVENT') {
    handleHeygenCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HEYGEN_SYNC_PROGRESS') {
    handleHeygenSyncProgressMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HEYGEN_FETCH_MY_ACTIVE_TASKS') {
    handleHeygenFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HEYGEN_FETCH_ACTIVE_CLIENTS') {
    handleHeygenFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HIGGSFIELD_SYNC_BALANCE') {
    handleHiggsfieldBalanceMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HIGGSFIELD_CAPTURE_EVENT') {
    handleHiggsfieldCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HIGGSFIELD_SYNC_PROGRESS') {
    handleHiggsfieldSyncProgressMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HIGGSFIELD_FETCH_MY_ACTIVE_TASKS') {
    handleHiggsfieldFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'HIGGSFIELD_FETCH_ACTIVE_CLIENTS') {
    handleHiggsfieldFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ENVATO_CAPTURE_EVENT') {
    handleEnvatoCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ENVATO_CAPTURE_DOWNLOAD_MEDIA') {
    handleEnvatoCaptureDownloadMediaMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ENVATO_SYNC_PROGRESS') {
    handleEnvatoSyncProgressMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ENVATO_FETCH_MY_ACTIVE_TASKS') {
    handleEnvatoFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'ENVATO_FETCH_ACTIVE_CLIENTS') {
    handleEnvatoFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'EPIDEMIC_CAPTURE_EVENT') {
    handleEpidemicCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'EPIDEMIC_CAPTURE_DOWNLOAD_MEDIA') {
    handleEpidemicCaptureDownloadMediaMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'EPIDEMIC_CAPTURE_ADAPTATION_MEDIA') {
    handleEpidemicCaptureAdaptationMediaMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'EPIDEMIC_FETCH_MY_ACTIVE_TASKS') {
    handleEpidemicFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'EPIDEMIC_FETCH_ACTIVE_CLIENTS') {
    handleEpidemicFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'FIGMA_CAPTURE_EVENT') {
    handleFigmaCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SPLICE_CAPTURE_EVENT') {
    handleSpliceCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SPLICE_CAPTURE_DOWNLOAD_MEDIA') {
    handleSpliceCaptureDownloadMediaMessage(message)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SPLICE_FETCH_MY_ACTIVE_TASKS') {
    handleSpliceFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'SPLICE_FETCH_ACTIVE_CLIENTS') {
    handleSpliceFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'GRAMMARLY_DOCS_CAPTURE_EVENT') {
    handleGrammarlyDocsCaptureEventMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'GRAMMARLY_DOCS_FETCH_ACTIVE_CLIENTS') {
    handleGrammarlyDocsFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'KLING_FETCH_MY_ACTIVE_TASKS') {
    handleKlingFetchMyActiveTasksMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'KLING_FETCH_ACTIVE_CLIENTS') {
    handleKlingFetchActiveClientsMessage(message, senderTabId, senderOpenerTabId)
      .then((result) => sendResponse(result))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_EXTEND_SIGNED_IN_LAUNCH') {
    extendActiveLaunch(senderTabId, message.toolSlug)
      .then((extended) => sendResponse({ ok: true, extended }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_CHECK_SESSION_STATUS') {
    runSafeStartupTask(armSingleSeatHeartbeat);
    runSafeStartupTask(ensureSingleSeatPresence);
    checkSingleSeatSessionStatus(message)
      .then((data) => sendResponse({ ok: true, data }))
      .catch((error) => sendResponse({ ok: false, error: error.message }));
    return true;
  }

  if (message?.type === 'TOOL_HUB_CLOSE_THIS_TAB') {
    // A single-seat tool's tab asking to close itself after losing its lock
    // (see content-semrush.js's showSessionRevokedBanner) - the extension
    // can't reach into another user's browser, but a tab CAN always close
    // its own self via its own background script.
    if (senderTabId) {
      runSafeStartupTask(() => chrome.tabs.remove(senderTabId));
    }
    sendResponse({ ok: true });
    return true;
  }

  if (!message || message.type !== 'TOOL_HUB_GET_CREDENTIAL') {
    return false;
  }

  fetchCredential(message, senderTabId, senderOpenerTabId)
    .then((data) => sendResponse({ ok: true, data }))
    .catch((error) => sendResponse({ ok: false, error: error.message }));

  return true;
}

if (chrome?.runtime?.onMessage) {
  chrome.runtime.onMessage.addListener(handleRuntimeMessage);
}

runSafeStartupTask(() => chrome.storage?.local?.remove?.('rememberedToolLaunches'));

if (chrome?.runtime?.onStartup) {
  chrome.runtime.onStartup.addListener(() => {
    runSafeStartupTask(flushPendingUsageEvents);
    runSafeStartupTask(runChatGptCaptureFlush);
    runSafeStartupTask(() => maybeReportChatGptCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(CHATGPT_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runClaudeCaptureFlush);
    runSafeStartupTask(() => maybeReportClaudeCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(CLAUDE_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runFreepikCaptureFlush);
    runSafeStartupTask(() => maybeReportFreepikCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(FREEPIK_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runHiggsfieldCaptureFlush);
    runSafeStartupTask(() => maybeReportHiggsfieldCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(HIGGSFIELD_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    // ElevenLabs/Suno have no health-check alarm (neither implements
    // maybeReportXCaptureHealth) - only a retry-flush kick on startup, same
    // as every other provider gets, to drain anything left over from before
    // the service worker last terminated.
    runSafeStartupTask(runElevenlabsCaptureFlush);
    runSafeStartupTask(runSunoCaptureFlush);
    runSafeStartupTask(runEnvatoCaptureFlush);
    runSafeStartupTask(() => maybeReportEnvatoCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(ENVATO_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runEpidemicCaptureFlush);
    runSafeStartupTask(() => maybeReportEpidemicCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(EPIDEMIC_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runSpliceCaptureFlush);
    runSafeStartupTask(() => maybeReportSpliceCaptureHealth(true));
    runSafeStartupTask(() => chrome.alarms.create(SPLICE_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    // Grammarly Docs has no health-check alarm (matches ElevenLabs/Suno's own
    // posture - see this file's own comment on those two) - only a
    // retry-flush kick on startup, to drain anything left over from before
    // the service worker last terminated.
    runSafeStartupTask(runGrammarlyDocsCaptureFlush);
    runSafeStartupTask(runFigmaCaptureFlush);
    // Round 11 (BUG-R11-E-01): Flow and HeyGen queues left when the worker stopped.
    runSafeStartupTask(runFlowCaptureFlush);
    runSafeStartupTask(runHeygenCaptureFlush);
  });
}

if (chrome?.runtime?.onInstalled) {
  chrome.runtime.onInstalled.addListener(() => {
    runSafeStartupTask(flushPendingUsageEvents);
    runSafeStartupTask(runChatGptCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(CHATGPT_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runClaudeCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(CLAUDE_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runFreepikCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(FREEPIK_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runHiggsfieldCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(HIGGSFIELD_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runElevenlabsCaptureFlush);
    runSafeStartupTask(runSunoCaptureFlush);
    runSafeStartupTask(runEnvatoCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(ENVATO_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runEpidemicCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(EPIDEMIC_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runSpliceCaptureFlush);
    runSafeStartupTask(() => chrome.alarms.create(SPLICE_CAPTURE_HEALTH_ALARM, { periodInMinutes: 5 }));
    runSafeStartupTask(runGrammarlyDocsCaptureFlush);
    runSafeStartupTask(runFigmaCaptureFlush);
    // Round 11 (BUG-R11-E-01): Flow and HeyGen queues left when the worker stopped.
    runSafeStartupTask(runFlowCaptureFlush);
    runSafeStartupTask(runHeygenCaptureFlush);
  });
}

// Round 11 (BUG-R11-E-04): how a capture queue treats a failed batch upload. Every failure
// used to count as an attempt and an event was deleted after ~12 (about 4 h) - so an expired
// dashboard session (401) or ONE event the server refuses in a batch (422 sinks the whole
// batch) deleted real usage.
//   401          -> not an attempt; wait 5 min (until the user signs in again)
//   422 / 413    -> a batch of several: not an attempt, retry each event on its own;
//                   a single event: refused for good (dropped, like a "rejected" result)
//   anything else (network, 429, 5xx, 403) -> an attempt, as before
const CAPTURE_AUTH_WAIT_MS = 5 * 60 * 1000;

function classifyCaptureUploadFailure(error, batchSize) {
  const status = Number(error?.status || 0);
  if (status === 401) return { countsAsAttempt: false, delayMs: CAPTURE_AUTH_WAIT_MS, isolate: false, refused: false };
  if (status === 422 || status === 413) {
    if (batchSize > 1) return { countsAsAttempt: false, delayMs: 5000, isolate: true, refused: false };
    return { countsAsAttempt: false, delayMs: 0, isolate: false, refused: true };
  }
  return { countsAsAttempt: true, delayMs: null, isolate: false, refused: false };
}

// The next upload batch: an event marked `isolate` (its batch was refused) goes alone.
function captureBatchOf(readyItems, max) {
  if (!readyItems.length) return [];
  if (readyItems[0]?.isolate) return [readyItems[0]];
  const batch = [];
  for (const item of readyItems) {
    if (item?.isolate || batch.length >= max) break;
    batch.push(item);
  }
  return batch;
}

// Round 11 (BUG-R11-E-03): the 1-minute flush backstop that fixed a "stranded forever"
// ChatGPT queue, for EVERY capture queue. Each queue's first flush is a setTimeout debounce,
// which dies with the MV3 service worker; an event enqueued just before the worker stopped
// then waited for the next event of that tool. Every enqueue now (re)arms this one-shot
// alarm (1 minute is Chrome's floor for packed extensions); when it fires it drains every
// queue - each flush is a no-op for an empty queue, and a failed one arms its own retry.
const CAPTURE_FLUSH_BACKSTOP_ALARM = 'rmwCaptureFlushBackstop';

function armCaptureFlushBackstop() {
  try {
    if (chrome?.alarms?.create) chrome.alarms.create(CAPTURE_FLUSH_BACKSTOP_ALARM, { delayInMinutes: 1 });
  } catch {}
}

function runAllCaptureFlushes() {
  for (const flush of [typeof runChatGptCaptureFlush === 'function' ? runChatGptCaptureFlush : null, typeof runClaudeCaptureFlush === 'function' ? runClaudeCaptureFlush : null, typeof runFreepikCaptureFlush === 'function' ? runFreepikCaptureFlush : null, typeof runHiggsfieldCaptureFlush === 'function' ? runHiggsfieldCaptureFlush : null, typeof runElevenlabsCaptureFlush === 'function' ? runElevenlabsCaptureFlush : null, typeof runSunoCaptureFlush === 'function' ? runSunoCaptureFlush : null, typeof runEnvatoCaptureFlush === 'function' ? runEnvatoCaptureFlush : null, typeof runEpidemicCaptureFlush === 'function' ? runEpidemicCaptureFlush : null, typeof runSpliceCaptureFlush === 'function' ? runSpliceCaptureFlush : null, typeof runGrammarlyDocsCaptureFlush === 'function' ? runGrammarlyDocsCaptureFlush : null, typeof runFigmaCaptureFlush === 'function' ? runFigmaCaptureFlush : null, typeof runFlowCaptureFlush === 'function' ? runFlowCaptureFlush : null, typeof runHeygenCaptureFlush === 'function' ? runHeygenCaptureFlush : null]) {
    if (flush) runSafeStartupTask(flush);
  }
}

if (chrome?.alarms?.onAlarm) {
  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm?.name === USAGE_EVENT_RETRY_ALARM) {
      runSafeStartupTask(flushPendingUsageEvents);
    }
    if (alarm?.name === CHATGPT_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runChatGptCaptureFlush);
    }
    if (alarm?.name === CHATGPT_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportChatGptCaptureHealth(true));
      // Belt-and-suspenders alongside armChatGptCaptureFlushBackstop()'s
      // per-enqueue alarm: this periodic, always-reliable alarm also nudges
      // the queue on every tick. A harmless no-op if it's already empty.
      runSafeStartupTask(() => runChatGptCaptureFlush());
    }
    if (alarm?.name === CLAUDE_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runClaudeCaptureFlush);
    }
    if (alarm?.name === CLAUDE_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportClaudeCaptureHealth(true));
      runSafeStartupTask(() => runClaudeCaptureFlush());
    }
    if (alarm?.name === FREEPIK_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runFreepikCaptureFlush);
    }
    if (alarm?.name === FREEPIK_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportFreepikCaptureHealth(true));
    }
    if (alarm?.name === HIGGSFIELD_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runHiggsfieldCaptureFlush);
    }
    if (alarm?.name === HIGGSFIELD_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportHiggsfieldCaptureHealth(true));
    }
    if (alarm?.name === ELEVENLABS_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runElevenlabsCaptureFlush);
    }
    if (alarm?.name === SUNO_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runSunoCaptureFlush);
    }
    if (alarm?.name === ENVATO_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runEnvatoCaptureFlush);
    }
    if (alarm?.name === ENVATO_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportEnvatoCaptureHealth(true));
    }
    if (alarm?.name === EPIDEMIC_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runEpidemicCaptureFlush);
    }
    if (alarm?.name === EPIDEMIC_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportEpidemicCaptureHealth(true));
    }
    if (alarm?.name === SPLICE_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runSpliceCaptureFlush);
    }
    if (alarm?.name === SPLICE_CAPTURE_HEALTH_ALARM) {
      runSafeStartupTask(() => maybeReportSpliceCaptureHealth(true));
    }
    if (alarm?.name === GRAMMARLY_DOCS_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runGrammarlyDocsCaptureFlush);
    }
    if (alarm?.name === FIGMA_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runFigmaCaptureFlush);
    }
    // Round 11 (BUG-R11-E-01): Flow and HeyGen schedule these retry alarms after a failed
    // upload, but nothing handled them - a failed batch sat until the next Flow/HeyGen event.
    if (alarm?.name === FLOW_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runFlowCaptureFlush);
    }
    if (alarm?.name === HEYGEN_CAPTURE_RETRY_ALARM) {
      runSafeStartupTask(runHeygenCaptureFlush);
    }
    // Round 11 (BUG-R11-E-03): one backstop for every capture queue (see armCaptureFlushBackstop).
    if (alarm?.name === CAPTURE_FLUSH_BACKSTOP_ALARM) {
      runAllCaptureFlushes();
    }
    if (alarm?.name === SINGLE_SEAT_HEARTBEAT_ALARM) {
      runSafeStartupTask(runSingleSeatHeartbeat);
    }
  });
}

if (chrome?.tabs?.onRemoved) {
  chrome.tabs.onRemoved.addListener((tabId) => {
    runSafeStartupTask(() => setPasswordSavingSuppressedForTab(tabId, false));
    runSafeStartupTask(() => cleanupToolSessionForClosedTab(tabId));
    // Last single-seat tab gone -> drop its presence socket. (The tab-close
    // release above has normally freed the lock already; this just stops
    // the socket from outliving the tab.)
    runSafeStartupTask(ensureSingleSeatPresence);
  });
}
