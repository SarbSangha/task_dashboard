const TOOL_SLUG = 'flow';
const LABS_HOST = 'labs.google';
const ONE_GOOGLE_HOST = 'one.google.com';
const LABS_HOME_URL = 'https://labs.google/fx';
const FLOW_TOOL_URL = 'https://labs.google/fx/tools/flow';
const LOGIN_URL = FLOW_TOOL_URL;
const EXTENSION_TICKET_KEY = 'rmw_extension_ticket';

const KEEP_ALIVE_MS = 1500;
const MUTATION_DEBOUNCE_MS = 200;
const MIN_RUN_GAP_MS = 150;
const SUBMIT_LOCK_MS = 8000;
const FLOW_TOOL_PATH_RE = /^\/fx(?:\/[^/]+)?\/tools\/flow\/?$/i;
const CHECKPOINT_KEY = 'rmw_flow_google_checkpoint';
const UNAUTHORIZED_RESET_KEY = 'rmw_flow_unauthorized_reset';
const FORCED_REAUTH_KEY = 'rmw_flow_forced_reauth';
const FLOW_ENTRY_CLICK_KEY = 'rmw_flow_entry_click';
const ONE_GOOGLE_REDIRECT_KEY = 'rmw_flow_offer_redirect';
const PAGE_OPEN_BRIDGE_MESSAGE_TYPE = 'RMW_FLOW_PAGE_OPEN';
const PAGE_OPEN_BRIDGE_SOURCE = 'rmw-flow-open-bridge';
const MAX_LAUNCH_RETRIES = 6;
const FLOW_ENTRY_AUTO_RETRY_WINDOW_MS = 45000;
const MAX_FLOW_ENTRY_AUTO_RETRIES = 3;
const ONE_GOOGLE_REDIRECT_RETRY_WINDOW_MS = 45000;
const MAX_ONE_GOOGLE_REDIRECT_RETRIES = 3;
const SCREEN_WAIT_MS = 500;
const LABS_SIGNIN_WAIT_MS = 1800;
const ACTION_SELECTORS = [
  'button',
  'a[href]',
  'input[type="button"]',
  'input[type="submit"]',
  '[role="button"]',
  '[data-identifier]',
  'div[tabindex]',
  'li[tabindex]',
].join(',');
const EMAIL_INPUT_SELECTORS = [
  'input[type="email"]',
  'input[type="text"]',
  'input[autocomplete="username"]',
  'input[aria-label*="email" i]',
  'input[name*="identifier" i]',
  'input[name="identifier"]',
  'input[id="identifierId"]',
  'input[inputmode="email"]',
];
const PASSWORD_INPUT_SELECTORS = [
  'input[type="password"]',
  'input[name="Passwd"]',
  'input[autocomplete="current-password"]',
];

const P = {
  BOOT: 'boot',
  AUTHORIZE: 'authorize',
  PREPARE_SESSION: 'prepareSession',
  LOAD_CRED: 'loadCredential',
  OPEN_GOOGLE: 'openGoogle',
  CHOOSER: 'chooser',
  EMAIL: 'email',
  PASSWORD: 'password',
  WAIT_REDIRECT: 'waitRedirect',
  DONE: 'done',
  BLOCKED: 'blocked',
};

const CTX = {
  phase: P.BOOT,
  busy: false,
  stopped: false,
  timer: null,
  keepAlive: null,
  observer: null,
  credential: null,
  submitAt: 0,
  submitLockUntil: 0,
  lastRunAt: 0,
  lastMutationAt: 0,
  ticket: '',
  launchRetries: 0,
  prepared: false,
  expiresAt: 0,
  authTransitionAt: 0,
  sessionClearDone: false,
  pageBridgeInstalled: false,
};

function ensureBadge() {
  let el = document.getElementById('rmw-google-badge');
  if (el) return el;

  el = document.createElement('div');
  el.id = 'rmw-google-badge';
  Object.assign(el.style, {
    position: 'fixed',
    top: '10px',
    right: '10px',
    zIndex: '2147483647',
    maxWidth: '320px',
    padding: '8px 12px',
    borderRadius: '8px',
    background: 'rgba(10, 15, 30, 0.90)',
    color: '#f0f4ff',
    font: '12px/1.5 system-ui, sans-serif',
    boxShadow: '0 4px 16px rgba(0, 0, 0, 0.4)',
    pointerEvents: 'none',
    whiteSpace: 'pre-wrap',
  });

  (document.body || document.documentElement).appendChild(el);
  return el;
}

function setStatus(message) {
  console.debug('[RMW Flow Google]', message);
  const badge = ensureBadge();
  if (badge) {
    badge.textContent = `Google auto-login\n${message}`;
  }
}

function msg(payload) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(payload, (response) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(response || { ok: false, error: 'No response' });
    });
  });
}

function writeCheckpoint(data) {
  try {
    window.sessionStorage.setItem(CHECKPOINT_KEY, JSON.stringify({ ...data, ts: Date.now() }));
  } catch {}
}

function readCheckpoint() {
  try {
    const raw = window.sessionStorage.getItem(CHECKPOINT_KEY);
    if (!raw) return null;
    const data = JSON.parse(raw);
    if (Date.now() - Number(data.ts || 0) > 60000) {
      clearCheckpoint();
      return null;
    }
    return data;
  } catch {
    return null;
  }
}

function clearCheckpoint() {
  try {
    window.sessionStorage.removeItem(CHECKPOINT_KEY);
  } catch {}
}

function markUnauthorizedResetAttempt() {
  try {
    window.sessionStorage.setItem(UNAUTHORIZED_RESET_KEY, `${Date.now()}`);
  } catch {}
}

function hasRecentUnauthorizedResetAttempt() {
  try {
    const raw = `${window.sessionStorage.getItem(UNAUTHORIZED_RESET_KEY) || ''}`.trim();
    if (!raw) return false;
    return (Date.now() - Number(raw || 0)) < 15000;
  } catch {
    return false;
  }
}

function clearUnauthorizedResetAttempt() {
  try {
    window.sessionStorage.removeItem(UNAUTHORIZED_RESET_KEY);
  } catch {}
}

function markForcedReauthAttempt() {
  try {
    window.sessionStorage.setItem(FORCED_REAUTH_KEY, `${Date.now()}`);
  } catch {}
}

function hasRecentForcedReauthAttempt() {
  try {
    const raw = `${window.sessionStorage.getItem(FORCED_REAUTH_KEY) || ''}`.trim();
    if (!raw) return false;
    return (Date.now() - Number(raw || 0)) < 20000;
  } catch {
    return false;
  }
}

function clearForcedReauthAttempt() {
  try {
    window.sessionStorage.removeItem(FORCED_REAUTH_KEY);
  } catch {}
}

function readRecentAttemptState(key, maxAgeMs) {
  try {
    const raw = `${window.sessionStorage.getItem(key) || ''}`.trim();
    if (!raw) return { count: 0, ts: 0 };

    let ts = 0;
    let count = 0;
    if (raw.startsWith('{')) {
      const parsed = JSON.parse(raw);
      ts = Number(parsed?.ts || 0);
      count = Math.max(0, Number(parsed?.count || 0));
    } else {
      ts = Number(raw || 0);
      count = ts ? 1 : 0;
    }

    if (!ts || (Date.now() - ts) >= maxAgeMs) return { count: 0, ts: 0 };
    return { count, ts };
  } catch {
    return { count: 0, ts: 0 };
  }
}

function markRecentAttempt(key, maxAgeMs) {
  const state = readRecentAttemptState(key, maxAgeMs);
  const next = {
    count: Math.max(0, Number(state.count || 0)) + 1,
    ts: Date.now(),
  };
  try {
    window.sessionStorage.setItem(key, JSON.stringify(next));
  } catch {}
  return next.count;
}

function getRecentAttemptCount(key, maxAgeMs) {
  return readRecentAttemptState(key, maxAgeMs).count;
}

function clearRecentAttempt(key) {
  try {
    window.sessionStorage.removeItem(key);
  } catch {}
}

function markFlowEntryClickAttempt() {
  return markRecentAttempt(FLOW_ENTRY_CLICK_KEY, FLOW_ENTRY_AUTO_RETRY_WINDOW_MS);
}

function getRecentFlowEntryClickAttemptCount() {
  return getRecentAttemptCount(FLOW_ENTRY_CLICK_KEY, FLOW_ENTRY_AUTO_RETRY_WINDOW_MS);
}

function hasRecentFlowEntryClickAttempt() {
  return getRecentFlowEntryClickAttemptCount() > 0;
}

function clearFlowEntryClickAttempt() {
  clearRecentAttempt(FLOW_ENTRY_CLICK_KEY);
}

function markOneGoogleRedirectAttempt() {
  return markRecentAttempt(ONE_GOOGLE_REDIRECT_KEY, ONE_GOOGLE_REDIRECT_RETRY_WINDOW_MS);
}

function getRecentOneGoogleRedirectAttemptCount() {
  return getRecentAttemptCount(ONE_GOOGLE_REDIRECT_KEY, ONE_GOOGLE_REDIRECT_RETRY_WINDOW_MS);
}

function hasRecentOneGoogleRedirectAttempt() {
  return getRecentOneGoogleRedirectAttemptCount() > 0;
}

function clearOneGoogleRedirectAttempt() {
  clearRecentAttempt(ONE_GOOGLE_REDIRECT_KEY);
}

function readTicketFromUrl() {
  try {
    const searchParams = new URLSearchParams(window.location.search || '');
    const queryTicket = `${searchParams.get('rmw_extension_ticket') || ''}`.trim();
    if (queryTicket) return queryTicket;

    const hash = `${window.location.hash || ''}`.replace(/^#/, '');
    if (!hash) return '';
    return `${new URLSearchParams(hash).get('rmw_extension_ticket') || ''}`.trim();
  } catch {
    return '';
  }
}

function storeTicket(ticket) {
  try {
    if (ticket) {
      window.sessionStorage.setItem(EXTENSION_TICKET_KEY, ticket);
    } else {
      window.sessionStorage.removeItem(EXTENSION_TICKET_KEY);
    }
  } catch {}
}

function loadStoredTicket() {
  try {
    return `${window.sessionStorage.getItem(EXTENSION_TICKET_KEY) || ''}`.trim();
  } catch {
    return '';
  }
}

function clearTicket() {
  try {
    window.sessionStorage.removeItem(EXTENSION_TICKET_KEY);
  } catch {}
}

function captureTicket() {
  const ticket = readTicketFromUrl();
  if (!ticket) return loadStoredTicket();

  storeTicket(ticket);
  try {
    window.history.replaceState(null, '', rmwUrlWithoutLaunchTickets());   // round 11 (SEC-R11-F2-01)
  } catch {}

  return ticket;
}

function isVisible(element) {
  if (!element) return false;
  const rect = element.getBoundingClientRect();
  const style = window.getComputedStyle(element);
  return rect.width > 0
    && rect.height > 0
    && style.display !== 'none'
    && style.visibility !== 'hidden'
    && style.opacity !== '0';
}

function isEnabled(element) {
  return Boolean(element) && !element.disabled && element.getAttribute('aria-disabled') !== 'true';
}

function textOf(element) {
  return normalizeText(
    `${element?.innerText || element?.textContent || element?.value || element?.getAttribute?.('aria-label') || ''}`
  );
}

function normalizeText(value) {
  return `${value || ''}`.replace(/\s+/g, ' ').trim().toLowerCase();
}

function descriptorText(element) {
  if (!element) return '';

  const parts = [
    element.innerText,
    element.textContent,
    element.value,
    element.getAttribute?.('aria-label'),
    element.getAttribute?.('title'),
    element.getAttribute?.('data-identifier'),
  ];
  element.querySelectorAll?.('img[alt], [aria-label], [title]').forEach((node) => {
    parts.push(
      node.getAttribute?.('alt'),
      node.getAttribute?.('aria-label'),
      node.getAttribute?.('title')
    );
  });

  return normalizeText(parts.filter(Boolean).join(' '));
}

function valuesMatch(left, right) {
  return `${left || ''}`.trim() === `${right || ''}`.trim();
}

function normalizeIdentifier(value) {
  return `${value || ''}`.trim().toLowerCase();
}

function findClickableAncestor(element) {
  let current = element;
  while (current && current !== document.body) {
    if (isActionLikeElement(current)) return current;
    current = current.parentElement;
  }
  return isActionLikeElement(element) ? element : null;
}

function isActionLikeElement(element) {
  if (!element || !isVisible(element) || !isEnabled(element)) return false;
  if (element.matches?.('button, a[href], input[type="button"], input[type="submit"], [role="button"]')) {
    return true;
  }

  if (element.tabIndex >= 0) return true;

  const style = window.getComputedStyle(element);
  return style.cursor === 'pointer' || typeof element.onclick === 'function';
}

function collectUniqueElements(elements) {
  return Array.from(new Set(elements.filter(Boolean)));
}

function collectActionCandidates(root = document) {
  return collectUniqueElements(
    Array.from(root.querySelectorAll(ACTION_SELECTORS))
      .map((element) => findClickableAncestor(element))
  ).filter(Boolean);
}

function findByText(selectors, matcher) {
  return Array.from(document.querySelectorAll(selectors))
    .find((element) => isVisible(element) && isEnabled(element) && matcher(textOf(element))) || null;
}

function matchesActionText(element, exactTexts = [], partialTexts = [], excludedTexts = []) {
  const label = textOf(element);
  const descriptor = descriptorText(element);
  if (excludedTexts.some((text) => label.includes(text) || descriptor.includes(text))) {
    return false;
  }

  if (exactTexts.some((text) => label === text || descriptor === text)) {
    return true;
  }

  return partialTexts.some((text) => label.includes(text) || descriptor.includes(text));
}

function getFieldRoots(anchor) {
  const roots = [];
  let current = anchor?.parentElement || null;
  while (current && current !== document.body) {
    roots.push(current);
    if (current.matches?.('form, [role="dialog"], [aria-modal="true"], main, section, article, c-wiz')) {
      break;
    }
    current = current.parentElement;
  }
  roots.push(document);
  return collectUniqueElements(roots);
}

function findActionByText(options = {}) {
  const roots = (options.roots || [document]).filter(Boolean);
  const exactTexts = (options.exact || []).map(normalizeText);
  const partialTexts = (options.partial || []).map(normalizeText);
  const excludedTexts = (options.exclude || []).map(normalizeText);

  for (const root of roots) {
    const candidates = collectActionCandidates(root)
      .filter((element) => (options.filter ? options.filter(element) : true));

    const matched = candidates.find((element) => matchesActionText(
      element,
      exactTexts,
      partialTexts,
      excludedTexts
    ));

    if (matched) return matched;
  }

  return null;
}

function dispatchMouseSequence(element) {
  const pointerCtor = typeof window.PointerEvent === 'function' ? window.PointerEvent : window.MouseEvent;
  [
    ['pointerdown', pointerCtor],
    ['mousedown', window.MouseEvent],
    ['pointerup', pointerCtor],
    ['mouseup', window.MouseEvent],
  ].forEach(([type, EventCtor]) => {
    try {
      element.dispatchEvent(new EventCtor(type, {
        bubbles: true,
        cancelable: true,
        composed: true,
        view: window,
      }));
    } catch {}
  });
}

function findRealClickableTarget(element) {
  const descendant = Array.from(
    element?.querySelectorAll?.('button, a[href], input[type="button"], input[type="submit"], [role="button"]') || []
  ).find((candidate) => isVisible(candidate) && isEnabled(candidate));
  if (descendant) return descendant;

  let current = element;
  while (current && current !== document.body) {
    if (
      current.matches?.('button, a[href], input[type="button"], input[type="submit"], [role="button"]')
      && isVisible(current)
      && isEnabled(current)
    ) {
      return current;
    }
    current = current.parentElement;
  }
  return element;
}

function resolveActionUrl(element) {
  const anchor = element?.closest?.('a[href]')
    || (element?.matches?.('a[href]') ? element : null)
    || element?.querySelector?.('a[href]');

  const rawHref = `${anchor?.getAttribute?.('href') || anchor?.href || element?.getAttribute?.('href') || element?.getAttribute?.('data-href') || ''}`.trim();
  if (!rawHref || rawHref === '#' || rawHref.toLowerCase().startsWith('javascript:')) {
    return '';
  }

  try {
    return new URL(rawHref, window.location.href).toString();
  } catch {
    return '';
  }
}

// SEC-057 / SEC-R11-F2-04 (recheck 2026-12-04): the launch ticket unlocks the launch's
// credential/OTP/TOTP fetches, so it must never reach a third-party host or a server log.
// Only the hosts that actually read it back get it (readTicketFromUrl above on the
// Flow/Labs pages, content-google.js's captureGoogleExtensionTicket on
// accounts.google.com); any other URL - e.g. an href scraped off the page by
// resolveActionUrl - is returned unchanged, without the ticket.
const TICKET_ATTACH_ALLOWED_HOSTS = ['labs.google', 'flow.google.com', 'accounts.google.com'];

function attachExtensionTicket(urlValue, ticket = CTX.ticket || loadStoredTicket()) {
  const resolvedTicket = `${ticket || ''}`.trim();
  if (!urlValue || !resolvedTicket) return urlValue;

  try {
    const url = new URL(urlValue, window.location.href);
    if (url.protocol !== 'https:' || !TICKET_ATTACH_ALLOWED_HOSTS.includes(url.hostname)) {
      return urlValue;
    }
    // And only in the #fragment, never the query, like appendExtensionLaunchParamsToUrl
    // (background-main.js): a query string is sent to (and logged by) the server, the
    // fragment never is. Both readers above check the fragment. The tool slug (not
    // secret) stays in the query - onOneGoogleFlowOfferPage reads it there.
    url.searchParams.delete('rmw_extension_ticket');
    url.searchParams.set('rmw_tool_slug', TOOL_SLUG);
    const hashParams = new URLSearchParams(`${url.hash || ''}`.replace(/^#/, ''));
    if (!hashParams.get('rmw_extension_ticket')) {
      hashParams.set('rmw_extension_ticket', resolvedTicket);
    }
    url.hash = hashParams.toString();
    return url.toString();
  } catch {
    return urlValue;
  }
}

// Round 11 (SEC-R11-E-04): exactly https://accounts.google.com. "hostname includes" let
// https://accounts.google.com.evil.example through, and ".google.com" let user-content hosts
// (sites.google.com) through - the Labs tab was navigated there WITH the extension ticket.
function isGoogleAuthUrl(urlValue) {
  try {
    const url = new URL(urlValue, window.location.href);
    return url.protocol === 'https:' && url.hostname === 'accounts.google.com';
  } catch {
    return false;
  }
}

function handlePageOpenBridgeMessage(event) {
  if (event.source !== window) return;
  if (event.data?.source !== PAGE_OPEN_BRIDGE_SOURCE) return;
  if (event.data?.type !== PAGE_OPEN_BRIDGE_MESSAGE_TYPE) return;

  const targetUrl = `${event.data?.url || ''}`.trim();
  if (!targetUrl || !isGoogleAuthUrl(targetUrl)) return;
  if (!onLabsPage()) return;

  const nextUrl = attachExtensionTicket(targetUrl);
  setStatus('Opening Labs sign-in...');
  writeCheckpoint({ phase: P.CHOOSER });
  window.location.assign(nextUrl);
}

function installLabsOpenBridge() {
  if (CTX.pageBridgeInstalled || !onLabsPage()) return;
  CTX.pageBridgeInstalled = true;
  window.addEventListener('message', handlePageOpenBridgeMessage);

  const script = document.createElement('script');
  script.dataset.rmwFlowBridge = '1';
  script.textContent = `
    (() => {
      const source = '${PAGE_OPEN_BRIDGE_SOURCE}';
      const type = '${PAGE_OPEN_BRIDGE_MESSAGE_TYPE}';
      const originalOpen = window.open;
      const originalFetch = window.fetch;
      const OriginalXHR = window.XMLHttpRequest;
      const shouldCapture = (value) => {
        try {
          const url = new URL(String(value || ''), window.location.href);
          return url.protocol === 'https:' && url.hostname === 'accounts.google.com';
        } catch {
          return false;
        }
      };
      const extractGoogleUrl = (value) => {
        const text = String(value || '');
        const match = text.match(/https:\\/\\/accounts\\.google\\.com[^"'\\s<]+/i);
        return match ? match[0] : '';
      };
      const postCapturedUrl = (value) => {
        const directUrl = shouldCapture(value) ? String(value) : '';
        const extractedUrl = directUrl || extractGoogleUrl(value);
        if (!extractedUrl || !shouldCapture(extractedUrl)) return;
        window.postMessage({ source, type, url: extractedUrl }, window.location.origin);
      };
      window.open = function patchedOpen(url, ...rest) {
        postCapturedUrl(url);
        return typeof originalOpen === 'function' ? originalOpen.call(this, url, ...rest) : null;
      };
      if (typeof originalFetch === 'function') {
        window.fetch = async function patchedFetch(...args) {
          const response = await originalFetch.apply(this, args);
          try {
            response.clone().text().then((text) => {
              postCapturedUrl(text);
            }).catch(() => {});
          } catch {}
          return response;
        };
      }
      if (typeof OriginalXHR === 'function') {
        window.XMLHttpRequest = function PatchedXHR() {
          const xhr = new OriginalXHR();
          xhr.addEventListener('load', function onLoad() {
            try {
              postCapturedUrl(xhr.responseURL);
              postCapturedUrl(xhr.responseText);
            } catch {}
          });
          return xhr;
        };
        window.XMLHttpRequest.prototype = OriginalXHR.prototype;
      }
    })();
  `;
  (document.documentElement || document.head || document.body).appendChild(script);
  script.remove();
}

function safeClick(element) {
  const target = findRealClickableTarget(element);
  if (!target || !isVisible(target) || !isEnabled(target)) return false;

  const anchor = target.closest?.('a[href]') || (target.matches?.('a[href]') ? target : null);
  if (anchor) {
    const href = `${anchor.getAttribute('href') || ''}`.trim();
    const linkTarget = `${anchor.getAttribute('target') || ''}`.trim().toLowerCase();
    if (href && href !== '#' && !href.toLowerCase().startsWith('javascript:') && linkTarget === '_blank') {
      try {
        anchor.setAttribute('target', '_self');
      } catch {}
    }
  }

  try {
    target.scrollIntoView({ block: 'center', inline: 'nearest' });
  } catch {}
  try {
    target.focus({ preventScroll: true });
  } catch {}

  dispatchMouseSequence(target);

  try {
    target.click();
    return true;
  } catch {
    try {
      target.dispatchEvent(new window.MouseEvent('click', {
        bubbles: true,
        cancelable: true,
        composed: true,
        view: window,
      }));
      return true;
    } catch {
      if (element && element !== target && isVisible(element) && isEnabled(element)) {
        try {
          dispatchMouseSequence(element);
          element.click?.();
          return true;
        } catch {}
      }
      return false;
    }
  }
}

function maybeForceGoogleAccountSelection(element) {
  const anchor = element?.closest?.('a[href]') || (element?.matches?.('a[href]') ? element : null);
  if (!anchor) return;

  try {
    const url = new URL(anchor.href, window.location.href);
    if (!url.hostname.includes('google.com')) return;
    if (!url.searchParams.get('prompt')) {
      url.searchParams.set('prompt', 'select_account');
      anchor.href = url.toString();
    }
  } catch {}
}

function buildForcedGoogleIdentifierUrl() {
  const signInUrl = resolveActionUrl(findGoogleSignInButton());
  if (signInUrl) {
    try {
      const url = new URL(attachExtensionTicket(signInUrl), window.location.href);
      url.searchParams.set('prompt', 'select_account');
      return url.toString();
    } catch {}
  }

  try {
    return attachExtensionTicket(LOGIN_URL);
  } catch {
    return attachExtensionTicket(LOGIN_URL);
  }
}

function findInput(selectors) {
  for (const selector of selectors) {
    const found = Array.from(document.querySelectorAll(selector))
      .find((element) => isVisible(element) && !element.disabled && !element.readOnly);
    if (found) return found;
  }
  return null;
}

function elementArea(element) {
  if (!element) return Number.POSITIVE_INFINITY;
  const rect = element.getBoundingClientRect();
  return Math.max(1, rect.width * rect.height);
}

function findLabsModalRoot() {
  if (!onLabsPage()) return null;

  const candidates = Array.from(document.querySelectorAll('div, section, main, [role="dialog"], [aria-modal="true"], c-wiz'))
    .filter((element) => isVisible(element))
    .filter((element) => {
      const text = normalizeText(element.innerText || element.textContent || '');
      return text.includes('labs.google/fx') && text.includes('sign in with google');
    })
    .sort((left, right) => elementArea(left) - elementArea(right));

  return candidates[0] || null;
}

function findLabsModalSignInButton() {
  const modalRoot = findLabsModalRoot();
  if (!modalRoot) return null;

  const matched = findActionByText({
    roots: [modalRoot],
    exact: ['sign in'],
    partial: ['sign in'],
    exclude: ['sign out'],
  });
  if (matched) return matched;

  const fallbackCandidates = collectActionCandidates(modalRoot)
    .filter((element) => {
      const label = textOf(element);
      const descriptor = descriptorText(element);
      return (
        label.includes('sign in')
        || descriptor.includes('sign in')
        || descriptor.includes('google')
      );
    })
    .sort((left, right) => elementArea(left) - elementArea(right));

  return fallbackCandidates[0] || null;
}

function hasNavigableActionUrl(element) {
  const actionUrl = resolveActionUrl(element);
  return Boolean(actionUrl && !actionUrl.endsWith('#'));
}

function findFlowEntryButton() {
  if (!onFlowToolPage() || !isSignedOutFlowRoute()) return null;

  const getStarted = findActionByText({
    exact: ['get started', 'create with flow'],
    partial: ['get started', 'start creating', 'create with flow'],
    exclude: ['overview', 'capabilities', 'partners', 'gallery', 'pricing', 'faq'],
    filter: (element) => hasNavigableActionUrl(element),
  });
  if (getStarted) return getStarted;

  return findActionByText({
    exact: ['create'],
    partial: ['create'],
    exclude: ['overview', 'capabilities', 'partners', 'gallery', 'pricing', 'faq', 'refine', 'compose'],
    filter: (element) => hasNavigableActionUrl(element) || element.matches?.('button, [role="button"]'),
  });
}

function findGoogleSignInButton() {
  const flowEntryButton = findFlowEntryButton();
  if (flowEntryButton) return flowEntryButton;

  if (onLabsPage()) {
    const modalButton = findLabsModalSignInButton();
    if (modalButton) return modalButton;

    return findActionByText({
      exact: ['sign in with google', 'sign in'],
      partial: ['sign in with google', 'continue with google', 'google sign in', 'sign in'],
      exclude: ['sign out'],
    });
  }

  return findActionByText({
    exact: ['sign in with google', 'continue with google'],
    partial: ['sign in with google', 'continue with google', 'google sign in'],
    exclude: ['sign out'],
  });
}

function findUseAnotherAccountButton() {
  return findActionByText({
    exact: ['use another account', 'choose another account', 'add another account'],
    partial: ['use another account', 'choose another account', 'add another account', 'use another'],
  });
}

function findTryAnotherWayButton() {
  return findActionByText({
    exact: ['try another way', 'choose another way'],
    partial: ['try another way', 'choose another way'],
  });
}

function findPasswordChoiceButton() {
  return findActionByText({
    exact: ['enter your password', 'use your password'],
    partial: ['enter your password', 'use your password', 'password instead'],
    exclude: ['forgot password', 'show password'],
  });
}

function findEmailInput() {
  return findInput(EMAIL_INPUT_SELECTORS);
}

function findPasswordInput() {
  return findInput(PASSWORD_INPUT_SELECTORS);
}

function getGoogleEmailValue(loginIdentifier, input) {
  const full = `${loginIdentifier || ''}`.trim();
  if (!full.includes('@')) return full;

  const screenText = `${input?.closest('form, main, section, div')?.innerText || document.body?.innerText || ''}`.toLowerCase();
  const domain = full.split('@')[1].toLowerCase();
  if (domain && screenText.includes(`@${domain}`)) {
    return full.split('@')[0];
  }

  return full;
}

function findNextButton(kind = 'generic', anchor = null) {
  const explicitSelector = kind === 'email'
    ? '#identifierNext button, #identifierNext [role="button"]'
    : kind === 'password'
      ? '#passwordNext button, #passwordNext [role="button"]'
      : '';

  if (explicitSelector) {
    const direct = Array.from(document.querySelectorAll(explicitSelector))
      .find((element) => isVisible(element) && isEnabled(element));
    if (direct) return direct;
  }

  return findActionByText({
    roots: getFieldRoots(anchor),
    exact: kind === 'password' ? ['next', 'continue', 'sign in'] : ['next', 'continue'],
    partial: kind === 'password'
      ? ['next', 'continue', 'sign in', 'yes, continue', 'confirm']
      : ['next', 'continue', 'yes, continue'],
    exclude: ['use another account', 'try another way'],
  });
}

function focusField(input) {
  try {
    input.scrollIntoView({ block: 'center', inline: 'nearest' });
  } catch {}
  try {
    input.focus({ preventScroll: true });
  } catch {}
  try {
    input.select?.();
  } catch {}
}

function fillField(input, value) {
  if (!input) return;

  focusField(input);

  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
  if (descriptor?.set) {
    descriptor.set.call(input, value);
  } else {
    input.value = value;
  }
  input.setAttribute('value', value);

  try {
    input.dispatchEvent(typeof window.InputEvent === 'function'
      ? new window.InputEvent('input', {
        bubbles: true,
        cancelable: true,
        data: `${value || ''}`,
        inputType: 'insertText',
      })
      : new Event('input', { bubbles: true, cancelable: true }));
  } catch {
    input.dispatchEvent(new Event('input', { bubbles: true, cancelable: true }));
  }

  ['change', 'blur'].forEach((eventName) => {
    input.dispatchEvent(new Event(eventName, { bubbles: true, cancelable: true }));
  });
}

function pressEnter(input) {
  if (!input) return false;

  focusField(input);
  ['keydown', 'keypress', 'keyup'].forEach((eventName) => {
    try {
      input.dispatchEvent(new window.KeyboardEvent(eventName, {
        key: 'Enter',
        code: 'Enter',
        keyCode: 13,
        which: 13,
        bubbles: true,
        cancelable: true,
      }));
    } catch {}
  });
  return true;
}

function submitStep(button, fallbackInput) {
  if (button && safeClick(button)) return true;
  return pressEnter(fallbackInput);
}

function onLabsPage() {
  return window.location.hostname === LABS_HOST && window.location.pathname.startsWith('/fx');
}

function onLabsHomePage() {
  return window.location.hostname === LABS_HOST && /^\/fx\/?$/.test(window.location.pathname);
}

// 2026-09-07: Google's own post-migration destination for the real,
// authenticated Flow app (see manifest.json/background-main.js's own
// 2026-09-07 comments for the domain move this whole file predates). NOT
// folded into onLabsPage()/onFlowToolPage() above - those two specifically
// mean "somewhere under labs.google/fx" (the shared Labs hub that also
// hosts Genie/MusicFX, and whose own sign-in-automation quirks - the
// "Create with Flow" entry button, the labs modal sign-in, etc. - are
// genuinely specific to that hub page) - conflating the two would make
// those labs.google-only branches fire wrongly once the user's tab is
// sitting on flow.google.com instead. This is consulted only by the
// authenticated/signed-out-route detection below, which is the ONE place
// this file decides "sign-in is done" - isAuthenticated() gated on
// onLabsPage() alone could never return true once Google's redirect chain
// actually lands the tab on flow.google.com, so the automation kept
// re-clicking sign-in forever and burned through the ticket's whole grace
// window (reported by Sarbjeet 2026-09-07: "signed in successfully" then an
// endless "booting" loop ending in "Launch expired").
function onFlowGoogleComPage() {
  return window.location.hostname === 'flow.google.com';
}

function onFlowToolPage() {
  return window.location.hostname === LABS_HOST && FLOW_TOOL_PATH_RE.test(window.location.pathname);
}

function onGooglePage() {
  return window.location.hostname === 'accounts.google.com';  // round 11 (SEC-R11-E-04)
}

function onOneGoogleFlowOfferPage() {
  if (window.location.hostname !== ONE_GOOGLE_HOST) return false;
  if (!window.location.pathname.startsWith('/ai')) return false;

  const searchParams = new URLSearchParams(window.location.search || '');
  const toolSlug = `${searchParams.get('rmw_tool_slug') || ''}`.trim().toLowerCase();
  const utmSource = `${searchParams.get('utm_source') || ''}`.trim().toLowerCase();
  const landingPage = `${searchParams.get('g1_landing_page') || ''}`.trim();
  return toolSlug === TOOL_SLUG || utmSource === TOOL_SLUG || Boolean(landingPage);
}

function cameFromLabs() {
  return `${document.referrer || ''}`.includes('https://labs.google');
}

function cameFromGoogle() {
  return `${document.referrer || ''}`.includes('https://accounts.google.com');
}

function hasFlowPageContext() {
  return Boolean(
    onLabsPage()
    || onOneGoogleFlowOfferPage()
    || loadStoredTicket()
    || readCheckpoint()
    || cameFromLabs()
  );
}

function hasLaunchEvidence() {
  return Boolean(
    onOneGoogleFlowOfferPage()
    || loadStoredTicket()
    || readCheckpoint()
    || cameFromLabs()
  );
}

function redirectOneGoogleOfferToFlow() {
  const redirectAttempts = getRecentOneGoogleRedirectAttemptCount();
  if (redirectAttempts >= MAX_ONE_GOOGLE_REDIRECT_RETRIES) {
    stop('Flow offer page is looping. Click Create with Flow once manually if it stays here.', P.DONE);
    return false;
  }
  const nextAttempt = markOneGoogleRedirectAttempt();
  const nextUrl = attachExtensionTicket(FLOW_TOOL_URL, CTX.ticket || loadStoredTicket());
  setStatus(
    nextAttempt > 1
      ? `Flow offer page returned again. Redirecting back to Flow (${nextAttempt}/${MAX_ONE_GOOGLE_REDIRECT_RETRIES})...`
      : 'Redirecting Google AI offer back to Flow...'
  );
  window.location.replace(nextUrl);
  return true;
}

function hasSignedInGoogleAccount() {
  const text = `${document.body?.innerText || ''}`.toLowerCase();
  return text.includes('you have signed in') || text.includes('welcome to labs.google/fx');
}

function getPageText() {
  return `${document.body?.innerText || ''}`.trim().toLowerCase();
}

function isSignedOutFlowRoute() {
  if (!onFlowToolPage() && !onFlowGoogleComPage()) return false;
  const text = getPageText();
  if (
    text.includes('where the next wave of storytelling happens')
    || text.includes('sign in to get a sneak peek')
    || text.includes('without a google ai subscription')
    || text.includes('flow is an ai creative studio')
    || text.includes('receive 100 credits free of charge')
    || text.includes('100 credits free of charge')
    || text.includes('50 credits daily')
    || text.includes('explore google ai subscriptions')
  ) {
    return true;
  }

  const marketingSignals = [
    'overview',
    'capabilities',
    'partners',
    'gallery',
    'pricing',
    'start creating',
    'google ai pro',
    'google ai ultra',
    'create with flow',
  ];
  const matchedSignals = marketingSignals.filter((signal) => text.includes(signal)).length;
  return matchedSignals >= 3;
}

function hasLabsLaunchSurface() {
  // flow.google.com has no Labs hub (no Genie/MusicFX launch tiles to find)
  // - the real app itself is the only "launch surface" there, so the same
  // content-length + not-signed-out-route check onFlowToolPage() uses below
  // is the whole test, same as it was, just no longer requiring onLabsPage().
  if (onFlowGoogleComPage()) {
    const body = getPageText();
    if (body.length < 80) return false;
    return !isSignedOutFlowRoute();
  }

  if (!onLabsPage()) return false;

  const body = getPageText();
  if (onFlowToolPage()) {
    if (body.length < 80) return false;
    return !isSignedOutFlowRoute();
  }
  if (body.includes('project genie') && body.includes('flow') && body.includes('musicfx')) {
    return true;
  }

  return Boolean(
    findByText('button, a, [role="button"]', (text) => (
      text.includes('launch flow')
      || text.includes('launch genie')
      || text.includes('launch musicfx')
    ))
  );
}

function isAuthenticated() {
  if (!onLabsPage() && !onFlowGoogleComPage()) return false;
  if (!document.body || document.readyState === 'loading') return false;
  if (findGoogleSignInButton()) return false;
  return hasLabsLaunchSurface();
}

async function checkAuthorization() {
  const storedTicket = loadStoredTicket();
  if (storedTicket) {
    const activation = await msg({
      type: 'TOOL_HUB_ACTIVATE_LAUNCH',
      toolSlug: TOOL_SLUG,
      hostname: window.location.hostname,
      pageUrl: window.location.href,
      extensionTicket: storedTicket,
    });
    if (activation?.ok && activation.authorized) {
      return {
        authorized: true,
        prepared: Boolean(activation.prepared),
        expiresAt: Number(activation.expiresAt || 0),
        authTransitionAt: Number(activation.authTransitionAt || 0),
      };
    }
  }

  const response = await msg({
    type: 'TOOL_HUB_GET_LAUNCH_STATE',
    toolSlug: TOOL_SLUG,
    hostname: window.location.hostname,
    pageUrl: window.location.href,
  });

  return {
    authorized: Boolean(response?.ok && response.authorized),
    prepared: Boolean(response?.ok && response.authorized && response.prepared),
    expiresAt: Number(response?.ok && response.authorized ? response.expiresAt || 0 : 0),
    authTransitionAt: Number(response?.ok && response.authorized ? response.authTransitionAt || 0 : 0),
  };
}

async function refreshAuthorizationState() {
  try {
    const auth = await checkAuthorization();
    CTX.prepared = Boolean(auth.prepared);
    CTX.expiresAt = Number(auth.expiresAt || 0);
    CTX.authTransitionAt = Number(auth.authTransitionAt || 0);
    return auth;
  } catch {
    CTX.authTransitionAt = 0;
    return { authorized: false, prepared: false, expiresAt: 0, authTransitionAt: 0 };
  }
}

let credFetchPromise = null;

function clearCredentialCache() {
  credFetchPromise = null;
  CTX.credential = null;
}

async function loadCredential() {
  if (CTX.credential) return CTX.credential;
  if (credFetchPromise) return credFetchPromise;

  credFetchPromise = msg({
    type: 'TOOL_HUB_GET_CREDENTIAL',
    toolSlug: TOOL_SLUG,
    hostname: window.location.hostname,
    pageUrl: window.location.href,
    extensionTicket: loadStoredTicket(),
  })
    .then((response) => {
      credFetchPromise = null;
      if (!response?.ok) {
        throw new Error(response?.error || 'Credential unavailable');
      }
      CTX.credential = response.data?.credential || null;
      return CTX.credential;
    })
    .catch((error) => {
      credFetchPromise = null;
      throw error;
    });

  return credFetchPromise;
}

async function clearFlowSession(options = {}) {
  return msg({
    type: 'TOOL_HUB_CLEAR_TOOL_SESSION',
    toolSlug: TOOL_SLUG,
    preserveLaunch: Boolean(options.preserveLaunch),
    includeGoogle: Boolean(options.includeGoogle),
  });
}

async function clearFlowSessionSafe(options = {}) {
  clearCredentialCache();
  clearCheckpoint();
  clearUnauthorizedResetAttempt();
  clearForcedReauthAttempt();
  const response = await clearFlowSession({
    preserveLaunch: Boolean(options.preserveLaunch),
    includeGoogle: Boolean(options.includeGoogle),
  });
  if (response?.ok) CTX.sessionClearDone = true;
  return response;
}

async function markFreshSessionPrepared() {
  const response = await msg({ type: 'TOOL_HUB_MARK_FRESH_SESSION_PREPARED', toolSlug: TOOL_SLUG });
  if (response?.ok) CTX.prepared = true;
  return Boolean(response?.ok);
}

async function cleanupFlowSessionOnFinish({ includeGoogle = false } = {}) {
  const response = await clearFlowSession({ includeGoogle, preserveLaunch: false });
  if (!response?.ok) {
    setStatus(`Flow cleanup failed: ${response?.error || 'unknown error'}`);
    return false;
  }

  CTX.credential = null;
  CTX.submitAt = 0;
  CTX.submitLockUntil = 0;
  CTX.launchRetries = 0;
  clearCheckpoint();
  clearUnauthorizedResetAttempt();
  clearForcedReauthAttempt();
  clearTicket();

  try {
    window.sessionStorage.removeItem(EXTENSION_TICKET_KEY);
    window.sessionStorage.removeItem(CHECKPOINT_KEY);
    window.sessionStorage.removeItem(UNAUTHORIZED_RESET_KEY);
    window.sessionStorage.removeItem(FORCED_REAUTH_KEY);
  } catch {}

  setStatus('Flow session cleaned');
  return true;
}

function stop(message, phase = P.DONE) {
  CTX.phase = phase;
  CTX.stopped = true;
  if (CTX.timer) {
    window.clearTimeout(CTX.timer);
    CTX.timer = null;
  }
  if (CTX.keepAlive) {
    window.clearInterval(CTX.keepAlive);
    CTX.keepAlive = null;
  }
  if (CTX.observer) {
    CTX.observer.disconnect();
    CTX.observer = null;
  }
  clearCheckpoint();
  clearUnauthorizedResetAttempt();
  clearForcedReauthAttempt();
  clearFlowEntryClickAttempt();
  clearOneGoogleRedirectAttempt();
  clearTicket();
  setStatus(message);
}

function stopSilently(phase = P.BLOCKED) {
  CTX.phase = phase;
  CTX.stopped = true;
  if (CTX.timer) {
    window.clearTimeout(CTX.timer);
    CTX.timer = null;
  }
  if (CTX.keepAlive) {
    window.clearInterval(CTX.keepAlive);
    CTX.keepAlive = null;
  }
  if (CTX.observer) {
    CTX.observer.disconnect();
    CTX.observer = null;
  }
  clearCheckpoint();
  clearForcedReauthAttempt();
  clearFlowEntryClickAttempt();
  clearOneGoogleRedirectAttempt();
  clearTicket();
  // "Silently" must mean silently - setStatus() only ever creates/updates
  // the badge, never hides it, so without this a call site that stops
  // BEFORE ever calling setStatus leaves nothing on screen (fine), but one
  // that stops AFTER an earlier setStatus (e.g. P.AUTHORIZE's own "Checking
  // dashboard authorization..." a few lines before its now-silent no-ticket
  // exit - 2026-09-07) left that stale, never-updated text stuck on screen
  // forever, looking like the extension was hung mid-check rather than
  // having quietly decided there's nothing for it to do here.
  const badge = document.getElementById('rmw-google-badge');
  if (badge) badge.remove();
}

function canTreatCurrentSessionAsSuccess() {
  return CTX.phase === P.WAIT_REDIRECT || cameFromGoogle() || hasRecentAuthTransition();
}

function hasRecentAuthTransition(maxAgeMs = 120000) {
  return Number(CTX.authTransitionAt || 0) > 0
    && (Date.now() - Number(CTX.authTransitionAt || 0)) < maxAgeMs;
}

function forceFreshGoogleSignIn() {
  if (hasRecentForcedReauthAttempt()) {
    stop('Existing browser Google session is taking over. Sign out of Google in this Chrome profile and launch Flow again.', P.BLOCKED);
    return true;
  }

  const targetUrl = buildForcedGoogleIdentifierUrl();
  clearCheckpoint();
  markForcedReauthAttempt();
  setStatus('Existing Google session detected. Forcing fresh sign-in...');
  window.location.replace(targetUrl);
  return true;
}

async function handleUnauthorizedAuthenticatedVisit() {
  if (!onLabsPage()) {
    stopSilently(P.BLOCKED);
    return;
  }

  if (onFlowToolPage() && isSignedOutFlowRoute()) {
    setStatus('Flow is still on the public entry page. Continuing sign-in...');
    CTX.phase = P.OPEN_GOOGLE;
    wake(0);
    return;
  }

  if (hasRecentUnauthorizedResetAttempt()) {
    stop('Launch this tool from the dashboard first', P.BLOCKED);
    return;
  }

  setStatus('Direct Flow access is blocked. Clearing session...');
  await cleanupFlowSessionOnFinish();
  markUnauthorizedResetAttempt();
  window.location.replace(LOGIN_URL);
}

function wake(delay = 0) {
  if (CTX.stopped || CTX.timer) return;
  CTX.timer = window.setTimeout(run, Math.max(0, delay));
}

async function run() {
  CTX.timer = null;
  if (CTX.stopped || CTX.busy) return;

  const now = Date.now();
  if (now - CTX.lastRunAt < MIN_RUN_GAP_MS) {
    wake(MIN_RUN_GAP_MS - (now - CTX.lastRunAt));
    return;
  }

  CTX.lastRunAt = now;
  CTX.busy = true;
  try {
    await tick();
  } catch (error) {
    setStatus(`Error: ${error?.message || 'Unknown'}`);
    wake(2000);
  } finally {
    CTX.busy = false;
  }
}

async function tick() {
  if (isAuthenticated()) {
    // Reported 2026-09-07: canTreatCurrentSessionAsSuccess() below leans on
    // CTX.authTransitionAt, which only ever gets populated from the
    // background (see refreshAuthorizationState()) - on a bare fresh CTX
    // (a brand-new content-flow.js instance, e.g. right after landing on
    // flow.google.com) it starts at 0. That refresh used to happen ONLY in
    // the !hasLaunchEvidence() branch below, but hasLaunchEvidence() is true
    // on a fresh flow.google.com landing purely from cameFromLabs() (the
    // referrer really is labs.google, the previous hop in Google's own
    // redirect chain) - a real signal, just not one that proves how RECENT
    // the underlying sign-in was. Skipping the refresh there meant
    // canTreatCurrentSessionAsSuccess() judged freshness against a
    // CTX.authTransitionAt of 0 (i.e. never), so it always concluded "not
    // recent" and forced yet another sign-in even moments after one had just
    // completed - the same infinite "booting" loop this whole 2026-09-07
    // pass fixes elsewhere, from a different angle. Moved here,
    // unconditionally, so both branches below judge freshness against the
    // real value.
    const auth = await refreshAuthorizationState();
    if (!hasLaunchEvidence()) {
      if (auth.authorized) {
        if (canTreatCurrentSessionAsSuccess()) {
          stop('Signed in successfully', P.DONE);
          return;
        }
        forceFreshGoogleSignIn();
        return;
      }
      await handleUnauthorizedAuthenticatedVisit();
      return;
    }
    if (canTreatCurrentSessionAsSuccess()) {
      stop('Signed in successfully', P.DONE);
      return;
    }
    forceFreshGoogleSignIn();
    return;
  }
  

  switch (CTX.phase) {
    case P.BOOT: {
      CTX.ticket = captureTicket();
      const checkpoint = readCheckpoint();
      if (checkpoint?.phase) {
        CTX.phase = checkpoint.phase;
        CTX.submitAt = Number(checkpoint.submitAt || 0);
        CTX.submitLockUntil = Number(checkpoint.submitLockUntil || 0);
        wake(300);
        return;
      }
      CTX.phase = P.AUTHORIZE;
      wake(0);
      return;
    }

    case P.AUTHORIZE: {
      const flowPageContext = hasFlowPageContext();
      if (!flowPageContext && !onGooglePage()) {
        stopSilently(P.BLOCKED);
        return;
      }

      if (flowPageContext) {
        setStatus('Checking dashboard authorization...');
      }
      let auth;
      try {
        auth = await checkAuthorization();
      } catch {
        auth = { authorized: false, prepared: false, expiresAt: 0 };
      }

      CTX.prepared = Boolean(auth.prepared);
      CTX.expiresAt = Number(auth.expiresAt || 0);
      CTX.authTransitionAt = Number(auth.authTransitionAt || 0);

      if (!auth.authorized && !flowPageContext) {
        stopSilently(P.BLOCKED);
        return;
      }

      if (!auth.authorized) {
        // Reported 2026-09-07 (Sarbjeet): "we are not forcing the user to go
        // through the dashboard only - user can come through [either way]".
        // Flow is deliberately the one tool that also works opened directly
        // (see this file's and background-flow-capture.js's own 2026-09-07
        // comments on the client/task gate's session-fallback identity) -
        // a tab with no launch ticket is therefore NOT an error state here,
        // it's the other, equally-supported half of the design. The retry
        // loop itself stays (a genuine dashboard launch can still hit a
        // brief race before its ticket is stored), but neither the retry
        // status nor the give-up state may say anything implying the
        // dashboard is required - that's exactly the message this replaces.
        // Silent stop either way: auto-login/autofill simply isn't
        // applicable without a ticket (nothing to fill in credentials
        // FROM), same as the sibling !flowPageContext branch just above.
        CTX.launchRetries += 1;
        if (CTX.launchRetries > MAX_LAUNCH_RETRIES) {
          stopSilently(P.BLOCKED);
          return;
        }

        wake(1200);
        return;
      }

      clearUnauthorizedResetAttempt();
      CTX.phase = P.PREPARE_SESSION;
      wake(0);
      return;
    }

    case P.PREPARE_SESSION: {
      if (CTX.expiresAt && !CTX.prepared && !CTX.sessionClearDone) {
        setStatus('Preparing fresh Flow session...');
        const cleared = await clearFlowSessionSafe({ preserveLaunch: true, includeGoogle: true });
        if (!cleared?.ok) {
          setStatus(`Flow session clear failed: ${cleared?.error || 'unknown error'}`);
          wake(1500);
          return;
        }
        await markFreshSessionPrepared();
        setStatus('Fresh Flow session prepared. Reloading sign-in...');
        window.location.replace(LOGIN_URL);
        return;
      }

      if (isAuthenticated()) {
        // Reported 2026-09-07: this check used to only ever see "already
        // authenticated" on labs.google, mid-flight BEFORE any real sign-in
        // had happened - genuinely a stale/wrong cached Google session, so
        // forcing a fresh one was correct. Now that isAuthenticated() also
        // recognizes flow.google.com (see that function's own 2026-09-07
        // comment), this branch is ALSO reached the moment a sign-in that
        // just legitimately completed lands back here - the redirect from
        // Google now crosses from labs.google to flow.google.com, a
        // different origin, so writeCheckpoint()'s sessionStorage record of
        // "we were already mid sign-in" doesn't survive the hop and P.BOOT
        // restarts fresh at P.AUTHORIZE/P.PREPARE_SESSION instead of resuming
        // via the checkpoint. Without this guard, that indistinguishable-
        // looking "already authenticated" state kept forcing ANOTHER fresh
        // sign-in every time, forever - each round trip through Google's
        // chooser + the labs.google-then-flow.google.com redirect chain
        // burning real time until the ticket's grace window ran out
        // ("Launch expired"). hasRecentAuthTransition() is populated from
        // the same background-persisted, cross-origin-safe authTransitionAt
        // P.AUTHORIZE just read above (extended by every real sign-in step,
        // including the account-chooser click - see content-google.js's
        // markAuthTransition() call there) - if we're authenticated AND a
        // real sign-in step happened recently, this is that sign-in
        // completing, not a stale session to distrust.
        if (hasRecentAuthTransition()) {
          stop('Signed in successfully', P.DONE);
          return;
        }
        forceFreshGoogleSignIn();
        return;
      }

      CTX.phase = P.LOAD_CRED;
      wake(0);
      return;
    }

    case P.LOAD_CRED: {
      // Defensive, same reasoning as P.PREPARE_SESSION's own 2026-09-07 guard
      // just above: reaching this phase while already authenticated (e.g.
      // the account chooser finished between that check and this one) means
      // there is nothing left to sign into - fetching credentials and
      // routing into P.OPEN_GOOGLE below would otherwise redirect an
      // already-signed-in flow.google.com tab straight back to labs.google
      // for no reason.
      if (isAuthenticated()) {
        stop('Signed in successfully', P.DONE);
        return;
      }
      setStatus('Fetching credentials...');
      try {
        const credential = await loadCredential();
        if (!credential?.loginIdentifier || !credential?.password) {
          setStatus('Credential missing');
          wake(2000);
          return;
        }
      } catch (error) {
        const message = error?.message || 'Unavailable';
        if (message.toLowerCase().includes('dashboard first')) {
          CTX.credential = null;
          CTX.prepared = false;
          CTX.expiresAt = 0;
          CTX.phase = P.AUTHORIZE;
          setStatus('Launch expired. Re-checking authorization...');
          wake(1200);
          return;
        }

        setStatus(`Credential error: ${message}`);
        wake(2000);
        return;
      }

      if (onLabsPage()) CTX.phase = P.OPEN_GOOGLE;
      else if (findUseAnotherAccountButton()) CTX.phase = P.CHOOSER;
      else if (findEmailInput()) CTX.phase = P.EMAIL;
      else if (findPasswordInput()) CTX.phase = P.PASSWORD;
      else CTX.phase = P.OPEN_GOOGLE;
      wake(0);
      return;
    }

    case P.OPEN_GOOGLE: {
      if (onOneGoogleFlowOfferPage()) {
        redirectOneGoogleOfferToFlow();
        return;
      }

      if (onLabsHomePage()) {
        setStatus('Opening Flow tool...');
        window.location.replace(attachExtensionTicket(FLOW_TOOL_URL));
        return;
      }
      if (findPasswordInput()) {
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }
      if (findEmailInput()) {
        CTX.phase = P.EMAIL;
        wake(0);
        return;
      }
      if (findUseAnotherAccountButton()) {
        CTX.phase = P.CHOOSER;
        wake(0);
        return;
      }

      if (!onLabsPage()) {
        setStatus('Opening Labs Flow...');
        window.location.replace(LOGIN_URL);
        return;
      }

      const signInButton = findGoogleSignInButton();
      const isFlowEntry = onFlowToolPage() && isSignedOutFlowRoute();
      if (!signInButton) {
        if (isFlowEntry) {
          setStatus('Waiting for Flow entry button...');
          wake(SCREEN_WAIT_MS);
          return;
        }
        setStatus('Waiting for Labs sign-in button...');
        wake(SCREEN_WAIT_MS);
        return;
      }

      setStatus(isFlowEntry ? 'Opening Flow entry...' : 'Clicking Labs sign-in...');
      console.debug('[RMW Flow Google] Labs sign-in target', signInButton, signInButton?.outerHTML || '');
      maybeForceGoogleAccountSelection(signInButton);

      if (isFlowEntry && safeClick(signInButton)) {
        markFlowEntryClickAttempt();
        const submittedAt = Date.now();
        const submitLockUntil = submittedAt + SUBMIT_LOCK_MS;
        writeCheckpoint({
          phase: P.WAIT_REDIRECT,
          submitAt: submittedAt,
          submitLockUntil,
        });
        CTX.submitAt = submittedAt;
        CTX.submitLockUntil = submitLockUntil;
        CTX.phase = P.WAIT_REDIRECT;
        wake(LABS_SIGNIN_WAIT_MS);
        return;
      }

      if (isFlowEntry) {
        setStatus('Flow entry button not clickable yet...');
        wake(SCREEN_WAIT_MS);
        return;
      }

      const signInUrl = attachExtensionTicket(resolveActionUrl(signInButton));
      if (signInUrl) {
        setStatus(isFlowEntry ? 'Opening Flow destination...' : 'Opening Labs sign-in...');
        writeCheckpoint({ phase: P.CHOOSER });
        window.location.assign(signInUrl);
        return;
      }
      if (!safeClick(signInButton)) {
        setStatus('Labs sign-in button not clickable yet...');
        wake(SCREEN_WAIT_MS);
        return;
      }
      console.debug('[RMW Flow Google] Clicked Labs sign-in, URL:', window.location.href);
      writeCheckpoint({ phase: P.CHOOSER });
      CTX.phase = P.CHOOSER;
      wake(LABS_SIGNIN_WAIT_MS);
      return;
    }

    case P.CHOOSER: {
      if (onFlowToolPage() && isSignedOutFlowRoute()) {
        const flowEntryAttempts = getRecentFlowEntryClickAttemptCount();
        if (flowEntryAttempts >= MAX_FLOW_ENTRY_AUTO_RETRIES) {
          stop('Flow returned to the landing page after sign-in. Click Create with Flow once manually.', P.DONE);
          return;
        }
        setStatus(
          flowEntryAttempts > 0
            ? `Flow returned to landing page after sign-in. Retrying Create with Flow (${flowEntryAttempts + 1}/${MAX_FLOW_ENTRY_AUTO_RETRIES})...`
            : 'Flow returned to landing page. Continuing sign-in...'
        );
        CTX.phase = P.OPEN_GOOGLE;
        wake(flowEntryAttempts > 0 ? 1200 : 0);
        return;
      }

      if (findPasswordInput()) {
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }
      if (findEmailInput()) {
        CTX.phase = P.EMAIL;
        wake(0);
        return;
      }

      if (findLabsModalSignInButton()) {
        setStatus('Labs modal sign-in is still visible. Retrying...');
        CTX.phase = P.OPEN_GOOGLE;
        wake(0);
        return;
      }

      const anotherAccount = findUseAnotherAccountButton();
      if (anotherAccount) {
        setStatus('Clicking Use another account...');
        if (!safeClick(anotherAccount)) {
          setStatus('Use another account is not clickable yet...');
          wake(SCREEN_WAIT_MS);
          return;
        }
        CTX.phase = P.EMAIL;
        writeCheckpoint({ phase: P.EMAIL });
        wake(1000);
        return;
      }

      const tryAnotherWayButton = findTryAnotherWayButton();
      if (tryAnotherWayButton) {
        setStatus('Trying alternate Google chooser...');
        if (!safeClick(tryAnotherWayButton)) {
          setStatus('Try another way is not clickable yet...');
          wake(SCREEN_WAIT_MS);
          return;
        }
        writeCheckpoint({ phase: P.CHOOSER });
        wake(900);
        return;
      }

      const passwordChoiceButton = findPasswordChoiceButton();
      if (passwordChoiceButton) {
        setStatus('Waiting for Google account switch option...');
        wake(SCREEN_WAIT_MS);
        return;
      }

      setStatus(onGooglePage() ? 'Waiting for account chooser...' : 'Waiting for Google account page...');
      wake(SCREEN_WAIT_MS);
      return;
    }

    case P.EMAIL: {
      clearForcedReauthAttempt();
      if (findPasswordInput()) {
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }

      const emailInput = findEmailInput();
      if (!emailInput) {
        setStatus('Waiting for Google email field...');
        wake(SCREEN_WAIT_MS);
        return;
      }

      if (!CTX.credential?.loginIdentifier) {
        CTX.phase = P.LOAD_CRED;
        wake(0);
        return;
      }

      const emailValue = getGoogleEmailValue(CTX.credential.loginIdentifier, emailInput);
      if (!valuesMatch(emailInput.value, emailValue)) {
        fillField(emailInput, emailValue);
      }

      const nextButton = findNextButton('email', emailInput);

      setStatus(nextButton ? 'Submitting email...' : 'Submitting email with Enter fallback...');
      const submittedAt = Date.now();
      const submitLockUntil = submittedAt + SUBMIT_LOCK_MS;
      if (!submitStep(nextButton, emailInput)) {
        setStatus('Email is filled. Waiting for a submit control...');
        wake(300);
        return;
      }
      writeCheckpoint({
        phase: P.PASSWORD,
        submitAt: submittedAt,
        submitLockUntil,
      });
      CTX.submitAt = submittedAt;
      CTX.submitLockUntil = submitLockUntil;
      CTX.phase = P.PASSWORD;
      wake(1200);
      return;
    }

    case P.PASSWORD: {
      clearForcedReauthAttempt();
      const passwordInput = findPasswordInput();
      if (!passwordInput) {
        const passwordChoiceButton = findPasswordChoiceButton();
        if (passwordChoiceButton) {
          setStatus('Opening password sign-in option...');
          if (!safeClick(passwordChoiceButton)) {
            setStatus('Password sign-in option not clickable yet...');
            wake(SCREEN_WAIT_MS);
            return;
          }
          wake(900);
          return;
        }

        const tryAnotherWayButton = findTryAnotherWayButton();
        if (tryAnotherWayButton) {
          setStatus('Trying alternate Google sign-in option...');
          if (!safeClick(tryAnotherWayButton)) {
            setStatus('Try another way is not clickable yet...');
            wake(SCREEN_WAIT_MS);
            return;
          }
          wake(900);
          return;
        }

        if (findEmailInput()) {
          CTX.phase = P.EMAIL;
          wake(0);
          return;
        }

        if (findUseAnotherAccountButton()) {
          CTX.phase = P.CHOOSER;
          wake(0);
          return;
        }

        if (Date.now() < CTX.submitLockUntil) {
          setStatus('Waiting for password screen...');
          wake(400);
          return;
        }
        setStatus('Password screen not found yet...');
        wake(SCREEN_WAIT_MS);
        return;
      }

      if (!CTX.credential?.password) {
        CTX.phase = P.LOAD_CRED;
        wake(0);
        return;
      }

      if (!valuesMatch(passwordInput.value, CTX.credential.password)) {
        fillField(passwordInput, CTX.credential.password);
      }

      const nextButton = findNextButton('password', passwordInput);

      setStatus(nextButton ? 'Submitting password...' : 'Submitting password with Enter fallback...');
      const submittedAt = Date.now();
      const submitLockUntil = submittedAt + SUBMIT_LOCK_MS;
      if (!submitStep(nextButton, passwordInput)) {
        setStatus('Password is filled. Waiting for a submit control...');
        wake(300);
        return;
      }
      writeCheckpoint({
        phase: P.WAIT_REDIRECT,
        submitAt: submittedAt,
        submitLockUntil,
      });
      CTX.submitAt = submittedAt;
      CTX.submitLockUntil = submitLockUntil;
      CTX.phase = P.WAIT_REDIRECT;
      wake(1500);
      return;
    }

    case P.WAIT_REDIRECT: {
      const elapsed = Date.now() - CTX.submitAt;

      if (onFlowToolPage() && isSignedOutFlowRoute()) {
        const auth = await refreshAuthorizationState();
        if (auth.authorized && hasRecentAuthTransition()) {
          const flowEntryAttempts = getRecentFlowEntryClickAttemptCount();
          if (flowEntryAttempts >= MAX_FLOW_ENTRY_AUTO_RETRIES) {
            stop('Flow returned to the landing page after sign-in. Click Create with Flow once manually.', P.DONE);
            return;
          }
          setStatus(
            flowEntryAttempts > 0
              ? `Google accepted sign-in. Retrying Flow entry (${flowEntryAttempts + 1}/${MAX_FLOW_ENTRY_AUTO_RETRIES})...`
              : 'Google accepted sign-in. Re-entering Flow...'
          );
          CTX.phase = P.OPEN_GOOGLE;
          wake(flowEntryAttempts > 0 ? 1200 : 0);
          return;
        }
      }

      if (isAuthenticated()) {
        stop('Signed in successfully', P.DONE);
        return;
      }

      if (hasSignedInGoogleAccount()) {
        setStatus('Google accepted login. Waiting for Labs Flow...');
        wake(1000);
        return;
      }

      if (findPasswordChoiceButton() && elapsed > 1200) {
        CTX.submitLockUntil = 0;
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }

      if (findTryAnotherWayButton() && elapsed > 1200) {
        CTX.submitLockUntil = 0;
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }

      if (findPasswordInput() && elapsed > 1200) {
        CTX.submitLockUntil = 0;
        CTX.phase = P.PASSWORD;
        wake(0);
        return;
      }

      if (findEmailInput() && elapsed > 1200) {
        CTX.submitLockUntil = 0;
        CTX.phase = P.EMAIL;
        wake(0);
        return;
      }

      if (findUseAnotherAccountButton() && elapsed > 1200) {
        CTX.submitLockUntil = 0;
        CTX.phase = P.CHOOSER;
        wake(0);
        return;
      }

      if (onLabsPage() && findGoogleSignInButton() && elapsed > 3000) {
        setStatus('Back on Labs sign-in screen. Retrying...');
        CTX.phase = P.OPEN_GOOGLE;
        wake(0);
        return;
      }

      if (elapsed > 12000) {
        setStatus('Login timed out. Retrying...');
        CTX.phase = P.OPEN_GOOGLE;
        wake(0);
        return;
      }

      setStatus('Waiting for Labs Flow to load...');
      wake(600);
      return;
    }

    case P.DONE:
    case P.BLOCKED:
    default:
      return;
  }
}

function onMutation() {
  if (CTX.stopped) return;
  const now = Date.now();
  if (now - CTX.lastMutationAt < MUTATION_DEBOUNCE_MS) return;
  CTX.lastMutationAt = now;
  if ([P.OPEN_GOOGLE, P.CHOOSER, P.EMAIL, P.PASSWORD, P.WAIT_REDIRECT].includes(CTX.phase)) {
    wake(100);
  }
}

// ============================================================================
// Task Mapping: Generation Capture System
//
// Everything below is independent of the autologin state machine above (P.*
// phases) - it self-registers its own listeners and works whenever the user
// is on the Flow tool page, logged in or not (the gate itself is harmless to
// register early; it only ever matches an actual "Generate" click). Mirrors
// content-freepik.js's Task Mapping section (arm/disarm state machine,
// click-gate, network-message bridge) - see that file for the full design
// history this ports rather than reinvents. Two simplifications versus
// Freepik's final version, both because nothing has been observed on Flow
// to justify the extra complexity:
//   - No dropdown/split-button handling (findFreepikActionTarget's
//     "nearest-vs-climbed-past-ancestor" text matching, isFreepikMenuTriggerOnly,
//     the menu-item-arming fallback) - Flow's confirmed Generate button is a
//     plain button with the literal text "Generate", not a split button with
//     an adjacent format-picker dropdown the way Freepik's Download button
//     is. If Flow turns out to have an equivalent (e.g. a model/aspect-ratio
//     picker attached to Generate), port that machinery from
//     content-freepik.js at that point rather than building for a case with
//     nothing to test it against.
//   - No websocket/eventsource transport handling - content-flow-network.js
//     only ever posts transport:'http' (see its own top comment for why).
// ============================================================================

function chromeStorageGet(keys) {
  return new Promise((resolve) => {
    try {
      chrome.storage.local.get(keys, (result) => resolve(result || {}));
    } catch {
      resolve({});
    }
  });
}

function chromeStorageSet(items) {
  return new Promise((resolve) => {
    try {
      chrome.storage.local.set(items, () => resolve(true));
    } catch {
      resolve(false);
    }
  });
}

// ---- On-page live-capture status badge (separate from the autologin status
// badge above - this one reflects generation-capture progress, not login) ----

let flowCaptureStatusHideTimer = null;

function ensureFlowCaptureStatusBadge() {
  const existing = document.getElementById('rmw-flow-capture-status');
  if (existing) return existing;
  const badge = document.createElement('div');
  badge.id = 'rmw-flow-capture-status';
  Object.assign(badge.style, {
    position: 'fixed',
    top: '60px',
    right: '12px',
    zIndex: '2147483647',
    maxWidth: '320px',
    padding: '10px 12px',
    borderRadius: '10px',
    background: 'rgba(15, 23, 42, 0.92)',
    color: '#f8fafc',
    font: '12px/1.4 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
    boxShadow: '0 8px 24px rgba(15, 23, 42, 0.28)',
    pointerEvents: 'none',
    whiteSpace: 'pre-wrap',
    display: 'none',
  });
  (document.body || document.documentElement).appendChild(badge);
  return badge;
}

function setFlowCaptureStatus(message, { autoHideMs } = {}) {
  const badge = ensureFlowCaptureStatusBadge();
  badge.textContent = `Flow capture\n${message}`;
  badge.style.display = 'block';
  if (flowCaptureStatusHideTimer) {
    window.clearTimeout(flowCaptureStatusHideTimer);
    flowCaptureStatusHideTimer = null;
  }
  if (autoHideMs) {
    flowCaptureStatusHideTimer = window.setTimeout(() => { badge.style.display = 'none'; }, autoHideMs);
  }
}

function hideFlowCaptureStatus() {
  const badge = document.getElementById('rmw-flow-capture-status');
  if (badge) badge.style.display = 'none';
}

// ---- Generation settings, for costing (2026-10-21) ----
//
// Flow reports no cost, but its price is published per model, resolution,
// duration and plan (backend providers/flow/pricing.py). All but the plan
// are on screen when Generate is clicked - seen live 2026-10-21:
//   - the composer's "Settings trigger" button always reads
//     "Video · 360p · 10s <crop_16_9 icon> x1" (type, resolution, duration,
//     aspect, outputs);
//   - the model is only in the DOM while the settings panel is open (its
//     "Select model family" menu button). Flow keeps that choice until the
//     user changes it, and changing it means opening the panel - so the
//     last model seen there (per media type, persisted) is the current one.
// The panel also prints "Generating will use N credits" (all outputs);
// kept as quotedCredits when seen for these exact settings, for auditing.
// Snapshotted at arm time and sent as metadata.rmwSettings on the cycle's
// rows. An unknown model goes up as null and the backend leaves the cost
// blank rather than guess.
const FLOW_SETTINGS_TRIGGER_SELECTOR = '[aria-label="Settings trigger"]';
const FLOW_MODEL_MENU_SELECTOR = '[aria-label="Select model family"]';
const FLOW_LAST_MODELS_KEY = 'rmw_flow_last_models';
const FLOW_CREDIT_QUOTE_RE = /Generating will use\s+(\d+)\s+credits?/i;
let flowLastModels = {};        // 'video' | 'image' -> model label
let flowLastCreditQuote = null; // { credits, settingsText, model }

chromeStorageGet([FLOW_LAST_MODELS_KEY]).then((stored) => {
  const saved = stored[FLOW_LAST_MODELS_KEY];
  // Anything read live since load is newer than what was stored.
  if (saved && typeof saved === 'object') flowLastModels = { ...saved, ...flowLastModels };
});

// A button's text minus its Material icon ligatures ("arrow_drop_down").
function flowTextWithoutIcons(el) {
  let text = `${el?.textContent || ''}`;
  const icons = Array.from(el?.querySelectorAll?.('mat-icon') || [])
    .map((icon) => `${icon.textContent || ''}`.trim())
    .filter(Boolean);
  for (const icon of icons) text = text.replace(icon, ' ');
  return { text: text.replace(/\s+/g, ' ').trim(), icons };
}

function readFlowSettingsTrigger() {
  const trigger = document.querySelector(FLOW_SETTINGS_TRIGGER_SELECTOR);
  if (!trigger) return null;
  const { text, icons } = flowTextWithoutIcons(trigger);
  const type = (/\b(video|image)\b/i.exec(text) || [])[1];
  const crop = icons.map((icon) => /^crop_(\d+)_(\d+)$/.exec(icon)).find(Boolean);
  return {
    type: type ? type.toLowerCase() : null,
    resolution: ((/\b(\d{3,4}p)\b/i.exec(text) || [])[1] || '').toLowerCase() || null,
    durationSeconds: Number((/\b(\d{1,2})s\b/.exec(text) || [])[1]) || null,
    aspectRatio: crop ? `${crop[1]}:${crop[2]}` : (icons.includes('crop_square') ? '1:1' : null),
    outputs: Number((/\bx(\d)\b/.exec(text) || [])[1]) || null,
    settingsText: text,
  };
}

function readFlowSettingsPanel() {
  const menu = document.querySelector(FLOW_MODEL_MENU_SELECTOR);
  if (!menu) return; // panel closed: keep the last model seen
  const model = flowTextWithoutIcons(menu).text;
  const trigger = readFlowSettingsTrigger();
  if (!model || !trigger?.type) return;
  if (flowLastModels[trigger.type] !== model) {
    flowLastModels = { ...flowLastModels, [trigger.type]: model };
    chromeStorageSet({ [FLOW_LAST_MODELS_KEY]: flowLastModels }).catch(() => {});
  }
  let quote = null;
  for (let box = menu, depth = 0; box && depth < 10 && !quote; box = box.parentElement, depth += 1) {
    quote = FLOW_CREDIT_QUOTE_RE.exec(`${box.textContent || ''}`);
  }
  flowLastCreditQuote = quote ? { credits: Number(quote[1]), settingsText: trigger.settingsText, model } : null;
}

// The panel opens, and the model changes, on clicks; Angular renders a
// beat later, so read twice.
document.addEventListener('click', () => {
  window.setTimeout(readFlowSettingsPanel, 300);
  window.setTimeout(readFlowSettingsPanel, 1000);
}, true);

// Taken at the Generate gesture itself, not at arm time: the session arms
// only after the task/client picker resolves, and by then Flow has already
// put the composer in its "generating" state with the settings trigger gone
// - a live capture (2026-10-21) armed with no settings at all. Same gestures
// content-flow-network.js arms its gate on; observed only, never blocked.
const FLOW_SETTINGS_AT_CLICK_MAX_AGE_MS = 120000;
let flowSettingsAtClick = null; // { settings, at }

function noteFlowSettingsAtClick() {
  const settings = snapshotFlowSettings();
  if (settings) flowSettingsAtClick = { settings, at: Date.now() };
}

document.addEventListener('pointerdown', (event) => {
  const control = event.target?.closest?.('button, [role="button"]');
  if (control && /generat/i.test(control.getAttribute?.('aria-label') || '')) noteFlowSettingsAtClick();
}, true);

document.addEventListener('keydown', (event) => {
  if (event.key !== 'Enter' || event.shiftKey) return;
  const target = event.target;
  if (target?.tagName === 'TEXTAREA' || target?.isContentEditable === true) noteFlowSettingsAtClick();
}, true);

// The click's snapshot if recent, else whatever the composer shows now.
function takeFlowSettingsForArm() {
  const atClick = flowSettingsAtClick && Date.now() - flowSettingsAtClick.at <= FLOW_SETTINGS_AT_CLICK_MAX_AGE_MS
    ? flowSettingsAtClick.settings : null;
  flowSettingsAtClick = null;
  const settings = atClick || snapshotFlowSettings();
  if (!settings) console.warn('[RMW Flow Capture] no generation settings found - this generation will have no cost');
  return settings;
}

function snapshotFlowSettings() {
  readFlowSettingsPanel(); // in case the panel is open right now
  const trigger = readFlowSettingsTrigger();
  if (!trigger) return null;
  const model = (trigger.type && flowLastModels[trigger.type]) || null;
  const quote = flowLastCreditQuote;
  return {
    ...trigger,
    model,
    quotedCredits: quote && quote.model === model && quote.settingsText === trigger.settingsText
      ? quote.credits : null,
  };
}

// ---- Arm/disarm ----

const FLOW_ARM_MAX_DURATION_MS = 10 * 60 * 1000; // generous for slow renders
const FLOW_ARM_QUIET_PERIOD_MS = 90 * 1000; // disarm 90s after the last qualifying row
const FLOW_CLOCK_SKEW_SLACK_MS = 60 * 1000;
const FLOW_LAST_LIVE_CAPTURED_AT_KEY = 'rmw_flow_last_live_captured_at';

// { generateIntentId, armedAt, expiresAt, capturedCreationIds: Map<string, {settled}> }
// null when idle - this IS the state machine, same as freepikActiveGeneration.
let flowActiveGeneration = null;
let flowArmQuietTimer = null;
let flowArmMaxTimer = null;
let flowLastLiveCapturedAt = 0;

chromeStorageGet([FLOW_LAST_LIVE_CAPTURED_AT_KEY]).then((stored) => {
  flowLastLiveCapturedAt = Number(stored[FLOW_LAST_LIVE_CAPTURED_AT_KEY] || 0);
});

function persistFlowLastLiveCapturedAt(timestampMs) {
  if (!(timestampMs > flowLastLiveCapturedAt)) return;
  flowLastLiveCapturedAt = timestampMs;
  chromeStorageSet({ [FLOW_LAST_LIVE_CAPTURED_AT_KEY]: timestampMs }).catch(() => {});
}

function clearFlowArmTimers() {
  if (flowArmQuietTimer) { window.clearTimeout(flowArmQuietTimer); flowArmQuietTimer = null; }
  if (flowArmMaxTimer) { window.clearTimeout(flowArmMaxTimer); flowArmMaxTimer = null; }
}

function flowGenerationLinkLabel(generation) {
  if (!generation) return '';
  const parts = [];
  if (generation.taskName) parts.push(`Task: ${generation.taskName}`);
  if (generation.clientName) parts.push(`Client: ${generation.clientName}`);
  return parts.length ? ` (${parts.join(', ')})` : '';
}

function disarmFlowGeneration() {
  // Flush before tearing down: the settle timer may still be counting down
  // on assets that were genuinely observed during the cycle, and dropping
  // them here would lose a real generation to a timing edge.
  if (flowMediaSettleTimer) {
    window.clearTimeout(flowMediaSettleTimer);
    flowMediaSettleTimer = null;
    flushFlowSynthesizedRows();
  }
  clearFlowArmTimers();
  const hadCaptures = Boolean(flowActiveGeneration && flowActiveGeneration.capturedCreationIds.size > 0);
  const linkLabel = flowGenerationLinkLabel(flowActiveGeneration);
  flowActiveGeneration = null;
  if (hadCaptures) {
    setFlowCaptureStatus(`Capture complete ✓${linkLabel}`, { autoHideMs: 6000 });
  } else {
    hideFlowCaptureStatus();
  }
}

function scheduleFlowArmQuietReset() {
  if (flowArmQuietTimer) window.clearTimeout(flowArmQuietTimer);
  flowArmQuietTimer = window.setTimeout(disarmFlowGeneration, FLOW_ARM_QUIET_PERIOD_MS);
}

function isFlowGenerationArmed() {
  return Boolean(flowActiveGeneration) && Date.now() <= flowActiveGeneration.expiresAt;
}

// Slow results (2026-11-06): a Flow Agent request, or any video. The quiet
// timer used to start at arm time, so a result that took over 90s to show
// up arrived after disarm and was dropped as old gallery content - seen live
// on an Agent-made video: picker answered, nothing captured. The Agent
// replies first and only then starts the render, so its first asset can be
// minutes away. For these, wait up to FLOW_ARM_MAX_DURATION_MS for the FIRST
// result; the 90s quiet period starts once something actually arrives
// (scheduleFlowArmQuietReset on every row/asset). Images keep the 90s
// start: a long open window would also accept old project media that only
// loads when scrolled into view.
function isFlowAgentModeOn() {
  try {
    return document.querySelector('.agent-mode-chip')?.getAttribute('aria-pressed') === 'true';
  } catch {
    return false;
  }
}

function isSlowFlowResult(settings) {
  return isFlowAgentModeOn() || settings?.type === 'video' || Boolean(settings?.durationSeconds);
}

function flowArmHasResult() {
  return Boolean(flowActiveGeneration?.capturedCreationIds?.size) || flowPendingSynthMedia.size > 0;
}

// Arm-time quiet timer: started now for a fast result, held back until the
// first result for a slow one (the max-duration timer still bounds the wait).
function scheduleFlowArmQuietResetAtArm() {
  if (flowActiveGeneration?.slowResult && !flowArmHasResult()) {
    if (flowArmQuietTimer) window.clearTimeout(flowArmQuietTimer);
    flowArmQuietTimer = null;
    return;
  }
  scheduleFlowArmQuietReset();
}

function armFlowGeneration() {
  const now = Date.now();
  // Consumed here (one-shot) regardless of which branch below runs -
  // handleFlowGenerateGateRequest() only calls this once the task/client
  // picker has actually resolved with a selection.
  const pendingSelection = flowPendingTaskSelection;
  flowPendingTaskSelection = null;

  if (isFlowGenerationArmed()) {
    // A second Generate click while still waiting on a prior one extends
    // the existing session rather than resetting capturedCreationIds, so
    // in-flight tracking for the first batch isn't lost.
    if (pendingSelection) {
      flowActiveGeneration.taskId = pendingSelection.taskId;
      flowActiveGeneration.taskName = pendingSelection.taskName;
      flowActiveGeneration.clientId = pendingSelection.clientId;
      flowActiveGeneration.clientName = pendingSelection.clientName;
    }
    flowPromptAtArm = flowLastPromptText || scanFlowComposerText();
    // Same trade-off as the prompt above: the newest click's settings win
    // for rows of this session not yet reported.
    flowActiveGeneration.settings = takeFlowSettingsForArm();
    flowActiveGeneration.slowResult = flowActiveGeneration.slowResult || isSlowFlowResult(flowActiveGeneration.settings);
    scheduleFlowArmQuietResetAtArm();
    setFlowCaptureStatus(`Waiting for generation…${flowGenerationLinkLabel(flowActiveGeneration)}`);
    return;
  }
  clearFlowArmTimers();
  flowActiveGeneration = {
    generateIntentId: `flowgen_${now}_${Math.random().toString(36).slice(2, 8)}`,
    armedAt: now,
    expiresAt: now + FLOW_ARM_MAX_DURATION_MS,
    capturedCreationIds: new Map(),
    taskId: pendingSelection?.taskId ?? null,
    taskName: pendingSelection?.taskName ?? null,
    clientId: pendingSelection?.clientId ?? null,
    clientName: pendingSelection?.clientName ?? null,
    settings: takeFlowSettingsForArm(), // see "Generation settings, for costing"
  };
  flowActiveGeneration.slowResult = isSlowFlowResult(flowActiveGeneration.settings);
  flowArmMaxTimer = window.setTimeout(disarmFlowGeneration, FLOW_ARM_MAX_DURATION_MS);
  scheduleFlowArmQuietResetAtArm();
  setFlowCaptureStatus(`Waiting for generation…${flowGenerationLinkLabel(flowActiveGeneration)}`);
  console.debug('[RMW Flow Capture] armed', {
    generateIntentId: flowActiveGeneration.generateIntentId,
    taskId: flowActiveGeneration.taskId,
    clientId: flowActiveGeneration.clientId,
    settings: flowActiveGeneration.settings,
    slowResult: flowActiveGeneration.slowResult,
  });
  onFlowGenerationArmed();
}

// ---- Generate gate: holds the real network request, not the DOM gesture ----
// Flow's generate endpoint is gated behind Google's reCAPTCHA Enterprise -
// confirmed live, every real flowMedia:batchGenerateImages request carries a
// fresh recaptchaContext.token, which can only be minted from a genuinely
// browser-trusted gesture. That ruled out two earlier designs: (1) block the
// real click/keydown, show the picker, re-dispatch a synthetic gesture - the
// synthetic redispatch can never produce a valid token, so Flow just hangs
// forever; (2) let the real gesture through untouched and show the picker
// concurrently - generation always fires regardless of Cancel, since nothing
// ever actually stopped it.
//
// The fix lives one layer down: content-flow-network.js (MAIN world) now
// intercepts the ACTUAL fetch/XHR call to flowMedia:batchGenerateImages and
// holds it - never calling the real fetch/send - until this (ISOLATED world)
// side posts back a decision. The DOM click/keydown that triggered it was
// never touched, so its recaptcha token was already legitimately minted by
// Flow's own code before fetch() was ever called; holding the outgoing HTTP
// call for the few seconds it takes to pick a task/client doesn't invalidate
// that token (enterprise recaptcha tokens are valid for ~2 minutes, not tied
// to network dispatch timing). This also drops the need for the old
// button-text/icon-ligature matching entirely - the gate now triggers on the
// one thing that unambiguously means "a generation is about to happen": the
// network request itself, regardless of what UI path produced it.
let flowPendingTaskSelection = null; // {taskId, taskName, clientId, clientName} - consumed by armFlowGeneration()

function postFlowGenerateGateDecision(gateId, allow) {
  try {
    window.postMessage({
      source: 'rmw-flow-network-telemetry-gate',
      type: 'FLOW_GENERATE_GATE_DECISION',
      payload: { gateId, allow },
    }, location.origin);
  } catch {}
}

async function handleFlowGenerateGateRequest(gateId) {
  if (!gateId) return;
  const selection = await openFlowTaskSelectionModal();
  if (!selection) {
    postFlowGenerateGateDecision(gateId, false); // Cancel - the real request is dropped, never sent
    return;
  }
  // Armed BEFORE the decision is sent, so the held request (released right
  // after) can never resolve before flowActiveGeneration exists - strictly
  // better ordering than either of the earlier designs managed.
  flowPendingTaskSelection = selection;
  armFlowGeneration();
  postFlowGenerateGateDecision(gateId, true);
}

// ---- Live-capture row evaluation + network-message bridge ----

function getFlowRowTimestampMs(row) {
  const raw = row?.metadata?.updateTime || row?.metadata?.createTime;
  if (!raw) return null;
  const parsed = Date.parse(raw);
  return Number.isNaN(parsed) ? null : parsed;
}

function isFlowRowSettled(row) {
  // No status field confirmed in any captured flowWorkflows payload (see
  // providers/flow/CAPTURE_CONTRACT.md's known gaps) - "has a
  // primaryMediaId" is the best available settled/still-processing signal.
  // Every confirmed image capture already carries one; a hypothetical
  // earlier snapshot without one (plausible for a slower video render) is
  // the only case this treats as still-processing.
  return Boolean(row?.metadata?.primaryMediaId);
}

// Tracks creation_ids already captured live but still possibly settling -
// independent of the arm/quiet-period timeout, same reasoning as
// content-freepik.js's freepikPendingSettlement (a render that takes longer
// than FLOW_ARM_QUIET_PERIOD_MS must not disarm before a later, more-settled
// snapshot of the same workflow arrives).
const flowPendingSettlement = new Map(); // creationId -> { expiresAt }
const FLOW_PENDING_SETTLEMENT_MAX_MS = 20 * 60 * 1000;

function evaluateFlowRowForLiveCapture(row, transport) {
  const creationId = row?.name ? String(row.name) : '';
  if (!creationId) return { qualifies: false, reason: 'no_creation_id' };

  const rowTimestampMs = getFlowRowTimestampMs(row);

  const pending = flowPendingSettlement.get(creationId);
  if (pending) {
    if (Date.now() > pending.expiresAt) {
      flowPendingSettlement.delete(creationId); // gave up waiting - falls through to normal (armed-only) rules below
    } else {
      return { qualifies: true, creationId, rowTimestampMs, isPendingCompletion: true };
    }
  }

  // No confirmed push transport for Flow - content-flow-network.js only
  // ever posts transport:'http'. This branch is dead in practice today but
  // kept for symmetry/safety in case one is added later, mirroring
  // content-freepik.js's identical rule: a shared-account push reaching
  // every open tab would not be proof THIS tab caused it.
  if (transport === 'websocket' || transport === 'eventsource') {
    return { qualifies: false, reason: 'new_id_via_push_channel_not_trusted' };
  }

  if (!isFlowGenerationArmed()) return { qualifies: false, reason: 'not_armed' };

  const alreadySettled = flowActiveGeneration.capturedCreationIds.get(creationId)?.settled;
  if (alreadySettled) return { qualifies: false, reason: 'already_settled_this_session' };

  if (rowTimestampMs === null) return { qualifies: false, reason: 'no_timestamp' };
  // Must post-date the click that armed us (a result cannot precede its own cause).
  if (rowTimestampMs < flowActiveGeneration.armedAt - FLOW_CLOCK_SKEW_SLACK_MS) {
    return { qualifies: false, reason: 'older_than_click' };
  }
  // A project's workflow list (positional rows, content-flow-network.js)
  // carries every item of the project, with real creation times: an older
  // item Flow merely touched after the click must not pass on its update
  // time, so these are judged by when they were created.
  if (row?.metadata?.rmwCaptureSource === 'batchexecute-positional') {
    const createdMs = Date.parse(row.metadata.createTime || '');
    if (Number.isNaN(createdMs) || createdMs < flowActiveGeneration.armedAt - FLOW_CLOCK_SKEW_SLACK_MS) {
      return { qualifies: false, reason: 'created_before_click' };
    }
  }
  // Must also be newer than the last thing ever captured live - a
  // monotonicity guard independent of arming.
  if (flowLastLiveCapturedAt && rowTimestampMs <= flowLastLiveCapturedAt - FLOW_CLOCK_SKEW_SLACK_MS) {
    return { qualifies: false, reason: 'not_newer_than_watermark' };
  }
  return { qualifies: true, creationId, rowTimestampMs };
}

async function reportFlowGenerationRow(row, { isReconciliation }) {
  const creationId = row?.name ? String(row.name) : '';
  // MUST change whenever the row's actual content changes (e.g. primaryMediaId
  // getting attached/updated), or the server's (provider, credential,
  // client_event_id) idempotency key treats an updated snapshot as an exact
  // duplicate of an earlier one and never re-normalizes it - see
  // content-freepik.js's reportFreepikGenerationRow for the real incident
  // this same change-token pattern exists to prevent.
  const changeToken = row?.metadata?.updateTime || row?.metadata?.createTime || 'unknown';
  const clientEventId = `flow:${creationId || `rand:${Math.random().toString(36).slice(2)}`}:${changeToken}`;
  // What the composer showed for this click (model, resolution, duration...)
  // - the backend prices the row from it. Live rows of the armed session only.
  const settings = !isReconciliation && flowActiveGeneration ? flowActiveGeneration.settings : null;
  let payload = settings && row?.metadata ? { ...row, metadata: { ...row.metadata, rmwSettings: settings } } : row;
  // Positional rows carry no batch id: group them by the click, as asset-built rows are.
  if (!isReconciliation && flowActiveGeneration && payload?.metadata && !payload.metadata.batchId
    && payload.metadata.rmwCaptureSource === 'batchexecute-positional') {
    payload = { ...payload, metadata: { ...payload.metadata, batchId: flowActiveGeneration.generateIntentId } };
  }
  try {
    const result = await msg({
      type: 'FLOW_CAPTURE_EVENT',
      event: {
        event_type: 'generation_workflow_row',
        client_event_id: clientEventId,
        creation_id: creationId || null,
        family_id: payload?.metadata?.batchId ? String(payload.metadata.batchId) : null,
        is_reconciliation: Boolean(isReconciliation),
        payload,
        capture_version: 1,
        // Task/Client Mapping - only ever present for a live-capture row
        // belonging to the currently-armed session.
        linked_task_id: !isReconciliation && flowActiveGeneration ? flowActiveGeneration.taskId : null,
        linked_client_id: !isReconciliation && flowActiveGeneration ? flowActiveGeneration.clientId : null,
      },
    });
    if (result?.ok) {
      console.debug('[RMW Flow Capture] reported generation row', { creationId, isReconciliation, queued: result.queued });
      // The row reaches the dashboard with the next queue flush: then its files can go up.
      scheduleFlowAssetSync(20 * 1000);
      // "Queued", not "Saved" - result.ok only confirms the local background
      // queue accepted it; the actual server upload happens later via the
      // batched flush (best-effort, see background-flow-capture.js).
      if (!isReconciliation) setFlowCaptureStatus('Queued for upload…');
    } else {
      console.warn('[RMW Flow Capture] failed to report generation row', { creationId, isReconciliation, error: result?.error });
      if (!isReconciliation) setFlowCaptureStatus(`Capture failed: ${result?.error || 'unknown error'}`, { autoHideMs: 8000 });
    }
  } catch (error) {
    console.warn('[RMW Flow Capture] unexpected error reporting generation row', { creationId, error: error?.message || error });
  }
}

// Pure enrichment of an EXISTING FlowGeneration row (by primary_media_id) -
// never creates a row, never touches ownership/attribution, so unlike
// reportFlowGenerationRow this is NOT gated by isFlowGenerationArmed() at
// all. Resolving a media URL only ever happens for an image the account can
// already see (whether just-generated or historical) - it's safe (and even
// beneficial - fills in thumbnails for older rows too) to report
// unconditionally.
async function reportFlowMediaUrl(mediaId, resolvedUrl) {
  if (!mediaId || !resolvedUrl) return;
  // The signed CDN URL carries a real Expires timestamp - folding it into
  // client_event_id (rather than a stable flow:media:<mediaId> key) means a
  // later re-resolution with a FRESH signature still gets captured instead
  // of being silently deduped away as an exact repeat of an already-expired
  // one. Same "the idempotency key must change on real state transitions"
  // rule as reportFlowGenerationRow's changeToken.
  let expiresToken = 'unknown';
  try {
    expiresToken = new URL(resolvedUrl).searchParams.get('Expires') || 'unknown';
  } catch {}
  // A video's poster and clip share BOTH the media id and the Expires value
  // (one signing pass), so without the kind the clip's event was an exact
  // repeat of the poster's and was deduped away - by the background queue
  // and by the backend's (provider, credential, client_event_id) index - and
  // the row kept the still. Image keys stay unchanged.
  const kindToken = FLOW_VIDEO_ASSET_RE.test(`${resolvedUrl}`) ? 'video:' : '';
  const clientEventId = `flow:media:${kindToken}${mediaId}:${expiresToken}`;
  try {
    const result = await msg({
      type: 'FLOW_CAPTURE_EVENT',
      event: {
        event_type: 'media_url_resolved',
        client_event_id: clientEventId,
        creation_id: null,
        family_id: null,
        is_reconciliation: false,
        payload: { mediaId, url: resolvedUrl },
        capture_version: 1,
        linked_task_id: null,
        linked_client_id: null,
      },
    });
    if (result?.ok) {
      console.debug('[RMW Flow Capture] reported resolved media URL', { mediaId, queued: result.queued });
    } else {
      console.warn('[RMW Flow Capture] failed to report resolved media URL', { mediaId, error: result?.error });
    }
  } catch (error) {
    console.warn('[RMW Flow Capture] unexpected error reporting resolved media URL', { mediaId, error: error?.message || error });
  }
}

// ---- Asset-observation capture (2026-09-07) ----------------------------
//
// The primary capture path. content-flow-network.js still decodes
// batchexecute and, if it ever finds a real flowWorkflows row, that row wins
// outright (see the precedence guard in flushFlowSynthesizedRows below) -
// but it cannot be relied on, and this file must not depend on it.
//
// Why: post-migration, flow.google.com dispatches everything through
// Google's generic /batchexecute RPC, whose method is an opaque `rpcids`
// code that rotates per Google build (two captures minutes apart shared not
// one code) and whose payloads are POSITIONAL arrays with no field names.
// Chasing that means re-deriving an unnamed wire format after every Google
// release - it is the most fragile thing in this whole system to build on.
//
// What this uses instead is the one artifact that CANNOT change without the
// product itself changing: the generated image has to be downloaded and
// shown to the user. That download is observable through Resource Timing,
// which needs no DOM selectors, no request-body shape, and no knowledge of
// Google's RPC naming - it survives Angular re-renders and build rotations
// alike.
//
// The join to the backend is exact, not inferred. Every one of the 26 rows
// already in flow_generations has media_url = ".../image/<uuid>" where that
// <uuid> is byte-for-byte the row's own primary_media_id, so the asset URL
// alone yields the identity the backend keys media resolution on. The
// remaining fields come from sources that are equally not-guessed:
//   projectId  - flow.google.com/project/<uuid>, straight off location
//   displayName- the prompt the user typed, read from the composer
//   batchId    - the arm cycle's own generateIntentId, which is precisely
//                the "one Generate click" grouping key batchId means
//   createTime - observation time (the render just completed)
// so _extract_fields() in providers/flow/normalization.py consumes this with
// NO backend change at all.

const FLOW_MEDIA_ASSET_RE = /flow-content\.google\/(?:image|video)\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
const FLOW_PROJECT_ID_RE = /\/project\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
// Settle delay after the LAST asset of a batch appears. Two purposes: it
// groups every image of one Generate click into a single batchId, and it
// gives content-flow-network.js's decoder a chance to land a real
// flowWorkflows row first, so the synthetic path only ever fills a genuine
// gap rather than racing the authoritative one.
const FLOW_MEDIA_SETTLE_MS = 5000;
// A scroll through an existing gallery loads old assets too. The seen-set
// below already excludes anything observed before arming, and the armed
// window is bounded, but this caps the blast radius if both are somehow
// defeated at once.
const FLOW_MEDIA_MAX_PER_CYCLE = 12;
const FLOW_MEDIA_DOM_SCAN_MS = 2000;

// Every media id ever observed in this tab, armed or not. An asset already
// in here is, by construction, not output of the generation being watched:
// it was on screen before the click, or it is a re-load of one that was.
const flowSeenMediaIds = new Set();
const flowSynthesizedMediaIds = new Set(); // ids already turned into a row
let flowPendingSynthMedia = new Map();     // mediaId -> asset url, current cycle
// Counts ONLY rows decoded from the network this cycle. Deliberately not
// derived from flowActiveGeneration.capturedCreationIds, which this file
// also writes its own asset-built rows into: using that as the precedence
// signal made the first flush of a cycle poison every later one, so a
// second Generate click inside the same arm window silently captured
// nothing.
let flowNetworkRowsThisCycle = 0;
let flowMediaSettleTimer = null;
let flowMediaDomScanTimer = null;
let flowLastPromptText = '';
let flowPromptAtArm = '';

function getFlowProjectId() {
  const match = FLOW_PROJECT_ID_RE.exec(window.location.pathname || '');
  return match ? match[1] : null;
}

function extractFlowMediaId(url) {
  const match = FLOW_MEDIA_ASSET_RE.exec(`${url || ''}`);
  return match ? match[1] : '';
}

// The composer is tracked continuously rather than read at click time on
// purpose: by the time the gate resolves, focus has usually left the prompt
// box (and Flow may have cleared it on submit), so a read-at-synthesis-time
// approach loses the prompt exactly when it matters. Listening for input
// keeps the last thing the user actually typed regardless of later focus or
// DOM churn.
function readFlowComposerText(el) {
  if (!el) return '';
  let text = '';
  if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') text = el.value || '';
  else if (el.isContentEditable || el.getAttribute?.('role') === 'textbox') text = el.innerText || el.textContent || '';
  return `${text}`.trim();
}

// User report (2026-12-01): an 'input' event from a prompt box inside a shadow root
// reaches the document with its target retargeted to the host element, which is not a
// textarea - composedPath()[0] is the real editor.
document.addEventListener('input', (event) => {
  let target = event.target;
  try { const path = event.composedPath?.(); if (path && path[0]) target = path[0]; } catch {}
  const text = readFlowComposerText(target);
  if (text) flowLastPromptText = text.slice(0, 2000);
}, true);

// Fallback for a prompt that was never typed in this page instance (e.g.
// restored by Flow itself, or pasted in a way that produced no input event).
// Looks inside open shadow roots too (user report, 2026-12-01).
function collectFlowComposerNodes(root, out, depth) {
  if (!root || depth > 6 || out.length > 200) return;
  try {
    for (const node of root.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"]')) out.push(node);
    for (const host of root.querySelectorAll('*')) if (host.shadowRoot) collectFlowComposerNodes(host.shadowRoot, out, depth + 1);
  } catch {}
}

function scanFlowComposerText() {
  let best = '';
  try {
    const nodes = [];
    collectFlowComposerNodes(document, nodes, 0);
    for (const node of nodes) {
      const text = readFlowComposerText(node);
      if (text.length > best.length) best = text;
    }
  } catch {}
  return best.slice(0, 2000);
}

// The prompt read from the generate request itself (content-flow-network.js
// postGeneratePrompt) - the ground truth for this arm cycle, ahead of whatever the
// composer listener saw (user report, 2026-12-01).
// batch id -> prompt, from the generate request (fourth user report, 2026-12-01).
const flowPromptByBatchId = new Map();
// The newest prompt read from a generate request: { prompt, at }.
let flowRequestPrompt = null;

function onFlowNetworkPrompt(payload) {
  const prompt = typeof payload?.prompt === 'string' ? payload.prompt.trim().slice(0, 2000) : '';
  if (!prompt) return;
  flowLastPromptText = prompt;
  flowPromptAtArm = prompt;
  flowRequestPrompt = { prompt, at: Date.now() };
  const batchIds = Array.isArray(payload?.batchIds) ? payload.batchIds.filter((id) => typeof id === 'string').slice(0, 20) : [];
  for (const id of batchIds) flowPromptByBatchId.set(id, prompt);
  while (flowPromptByBatchId.size > 200) flowPromptByBatchId.delete(flowPromptByBatchId.keys().next().value);
  console.debug('[RMW Flow Capture] prompt taken from the generate request', { chars: prompt.length, batchIds });
}

// A video generation's poster (.../image/<id>) and clip (.../video/<id>)
// share one media id, and the poster usually loads first - so the id-level
// dedupe below used to keep the poster and drop the clip, and every Flow
// video was captured (and mirrored) as a still. Clip URLs are now always
// forwarded; the backend makes the clip the row's asset and the poster its
// thumbnail (providers/flow/normalization.py's _normalize_media_url_event).
const FLOW_VIDEO_ASSET_RE = /flow-content\.google\/video\//i;
const flowVideoUrlByMediaId = new Map(); // mediaId -> clip URL, held until its row is reported
const flowReportedVideoKeys = new Set();  // mediaId|Expires already forwarded

function reportFlowVideoUrlOnce(mediaId, url) {
  let expires = 'unknown';
  try { expires = new URL(url).searchParams.get('Expires') || 'unknown'; } catch {}
  const key = `${mediaId}|${expires}`;
  if (flowReportedVideoKeys.has(key)) return;
  flowReportedVideoKeys.add(key);
  console.debug('[RMW Flow Capture] reporting video clip URL', { mediaId });
  reportFlowMediaUrl(mediaId, url);
}

function noteFlowVideoAsset(mediaId, url) {
  flowVideoUrlByMediaId.set(mediaId, `${url}`);
  // Still waiting to be flushed as a new row this cycle: the backend can
  // only attach a URL to a row that already exists, so the flush sends it
  // right after the row. Anything else (an earlier cycle's row, or an older
  // video opened from the gallery) already exists - send it now.
  if (flowPendingSynthMedia.has(mediaId)) return;
  reportFlowVideoUrlOnce(mediaId, url);
}

function noteFlowMediaAsset(url) {
  const mediaId = extractFlowMediaId(url);
  if (!mediaId) return;
  trackFlowMediaAssetForCapture(mediaId, url);
  // After tracking, so a brand-new clip is already queued for this cycle's
  // flush and is held until its row exists, not sent ahead of it.
  if (FLOW_VIDEO_ASSET_RE.test(`${url}`)) noteFlowVideoAsset(mediaId, url);
}

function trackFlowMediaAssetForCapture(mediaId, url) {
  // Not armed: this is pre-existing gallery content. Record it so it can
  // never later be mistaken for fresh output, and stop.
  if (!isFlowGenerationArmed()) {
    flowSeenMediaIds.add(mediaId);
    return;
  }
  if (flowSeenMediaIds.has(mediaId) || flowSynthesizedMediaIds.has(mediaId)) return;
  flowSeenMediaIds.add(mediaId);

  if (flowPendingSynthMedia.size >= FLOW_MEDIA_MAX_PER_CYCLE) return;
  flowPendingSynthMedia.set(mediaId, `${url}`);
  console.debug('[RMW Flow Capture] observed new generated asset', {
    mediaId, kind: FLOW_VIDEO_ASSET_RE.test(`${url}`) ? 'video' : 'image',
  });
  setFlowCaptureStatus('Generation detected — capturing…');
  scheduleFlowArmQuietReset(); // real activity: keep the arm window open

  if (flowMediaSettleTimer) window.clearTimeout(flowMediaSettleTimer);
  flowMediaSettleTimer = window.setTimeout(flushFlowSynthesizedRows, FLOW_MEDIA_SETTLE_MS);
}

function buildFlowWorkflowRowFromAsset(mediaId, batchId, nowIso) {
  const prompt = flowPromptAtArm || flowLastPromptText || scanFlowComposerText();
  return {
    name: mediaId,
    projectId: getFlowProjectId(),
    metadata: {
      displayName: prompt || null,
      createTime: nowIso,
      updateTime: nowIso,
      primaryMediaId: mediaId,
      batchId,
      // Provenance marker - lands in FlowGeneration.metadata_json, so a row
      // built from an observed asset is always distinguishable from one
      // decoded out of a real flowWorkflows response.
      rmwCaptureSource: 'asset-observation',
    },
  };
}

function flushFlowSynthesizedRows() {
  flowMediaSettleTimer = null;
  const pending = flowPendingSynthMedia;
  flowPendingSynthMedia = new Map();
  if (!pending.size) return;

  if (!flowActiveGeneration || !isFlowGenerationArmed()) {
    console.debug('[RMW Flow Capture] asset settle fired after disarm - dropping', { count: pending.size });
    return;
  }

  // Precedence: a real flowWorkflows row decoded from the network carries
  // Flow's own creation id, batch id and timestamps, all of which are more
  // authoritative than anything reconstructed here. If that path already
  // captured this cycle, stand down entirely rather than writing a second,
  // differently-keyed row for the same images.
  if (flowNetworkRowsThisCycle > 0) {
    console.debug('[RMW Flow Capture] network path already captured this cycle - skipping asset-built rows', {
      networkRows: flowNetworkRowsThisCycle, skipped: pending.size,
    });
    // Those rows exist now, so any clip held back for them can go.
    for (const mediaId of pending.keys()) {
      const videoUrl = flowVideoUrlByMediaId.get(mediaId);
      if (videoUrl) reportFlowVideoUrlOnce(mediaId, videoUrl);
    }
    return;
  }

  const batchId = flowActiveGeneration.generateIntentId;
  const nowIso = new Date().toISOString();
  for (const [mediaId, url] of pending) {
    flowSynthesizedMediaIds.add(mediaId);
    flowActiveGeneration.capturedCreationIds.set(mediaId, { settled: true });
    const row = buildFlowWorkflowRowFromAsset(mediaId, batchId, nowIso);
    console.debug('[RMW Flow Capture] reporting asset-built generation row', {
      mediaId, batchId, prompt: row.metadata.displayName,
    });
    reportFlowGenerationRow(row, { isReconciliation: false });
    // Separate, already-supported event: _normalize_media_url_event binds it
    // to the row above by primary_media_id, which is this same id.
    if (FLOW_VIDEO_ASSET_RE.test(url)) {
      reportFlowVideoUrlOnce(mediaId, url);
    } else {
      reportFlowMediaUrl(mediaId, url);
      const videoUrl = flowVideoUrlByMediaId.get(mediaId);
      if (videoUrl) reportFlowVideoUrlOnce(mediaId, videoUrl);
    }
  }
  persistFlowLastLiveCapturedAt(Date.now());
  scheduleFlowArmQuietReset();
}

// Resource Timing sees the <img> loads that fetch/XHR interception cannot -
// generated images are rendered as elements, never fetched by page JS.
function installFlowMediaObserver() {
  try {
    for (const entry of performance.getEntriesByType('resource')) noteFlowMediaAsset(entry.name);
  } catch {}
  try {
    new PerformanceObserver((list) => {
      for (const entry of list.getEntries()) noteFlowMediaAsset(entry.name);
    }).observe({ type: 'resource', buffered: true });
  } catch (error) {
    console.warn('[RMW Flow Capture] PerformanceObserver unavailable', error?.message || error);
  }
}

// Backstop for an asset served from the memory cache, which can produce no
// resource-timing entry at all. Only runs while armed, so it costs nothing
// in the idle case.
function scanFlowDomForMediaAssets() {
  try {
    for (const img of document.querySelectorAll('img[src]')) noteFlowMediaAsset(img.src);
    for (const video of document.querySelectorAll('video[src], source[src]')) noteFlowMediaAsset(video.src);
  } catch {}
}

function onFlowGenerationArmed() {
  flowPromptAtArm = flowLastPromptText || scanFlowComposerText();
  flowPendingSynthMedia = new Map();
  flowNetworkRowsThisCycle = 0;
  if (flowMediaSettleTimer) { window.clearTimeout(flowMediaSettleTimer); flowMediaSettleTimer = null; }
  if (!flowMediaDomScanTimer) {
    flowMediaDomScanTimer = window.setInterval(() => {
      if (!isFlowGenerationArmed()) {
        window.clearInterval(flowMediaDomScanTimer);
        flowMediaDomScanTimer = null;
        return;
      }
      scanFlowDomForMediaAssets();
    }, FLOW_MEDIA_DOM_SCAN_MS);
  }
  console.debug('[RMW Flow Capture] asset observation active', {
    promptAtArm: flowPromptAtArm, projectId: getFlowProjectId(), knownAssets: flowSeenMediaIds.size,
  });
}

// Flow names a generation with a cut-down title - the prompt's first ~32
// characters + "..." ("Regenerate frame without stamp i...") - and that title
// is the row's metadata.displayName. The prompt box held the full text at the
// Generate click: when the title is the start of it, report the full prompt
// (Flow's title is kept as rmwFlowTitle). Backend: providers/flow/
// normalization.py is_cut_title_of keeps a later snapshot from shortening it.
const FLOW_TITLE_ELLIPSIS_RE = /(?:\.\.\.|…)\s*$/;
const flowComparable = (text) => `${text || ''}`.replace(/\s+/g, ' ').trim().toLowerCase();

// User report (2026-12-01): newer Flow no longer cuts the prompt's start - it writes a
// SUMMARY title ("Residential tower and residents ..." for a 100-word prompt that begins
// "A photorealistic image of a luxury high-rise residential tower ..."), so the prefix test
// above failed and only the title reached the dashboard. A cut title now also matches when
// every meaningful word of it occurs in the prompt typed at the Generate click.
const FLOW_TITLE_STOPWORDS = new Set(('a an the and or of in on at to for with by from is are it its as this that into '
  + 'over under without their his her them he she we you your our one two some very more').split(' '));
const flowWords = (text) => flowComparable(text).split(/[^a-z0-9]+/).filter((w) => w.length >= 3 && !FLOW_TITLE_STOPWORDS.has(w));
// Fourth user report (2026-12-01): Flow's summaries change word forms ("speeding" for
// "speeds", "racing" for "race car"), so words are compared by stem, and most - not all -
// of the title's words must be in the prompt.
const flowStem = (w) => (w.length > 4 ? w.replace(/(ing|ings|ed|es|er|ers|ly|s|e)$/, '') : w);
const flowWordsMatch = (a, b) => {
  const x = flowStem(a);
  const y = flowStem(b);
  return x === y || (Math.min(x.length, y.length) >= 4 && (x.startsWith(y) || y.startsWith(x)));
};
const FLOW_TITLE_MIN_WORD_SHARE = 0.6;

function flowTitleMatchesPrompt(stem, full, { wordsOnly = false } = {}) {
  if (!stem || !full || full.length <= stem.length) return false;
  if (!wordsOnly && full.startsWith(stem)) return true;   // the classic cut-off start ("..." titles only)
  const titleWords = flowWords(stem);
  if (titleWords.length < 2) return false;                // too little to trust a summary
  const promptWords = flowWords(full);
  const found = titleWords.filter((w) => promptWords.some((p) => flowWordsMatch(w, p))).length;
  return found >= 2 && found / titleWords.length >= FLOW_TITLE_MIN_WORD_SHARE;
}

// Third user report (2026-12-01): Flow now also writes a short summary title with NO "..."
// ("Residential tower in Delhi NCR" for a 100-word prompt), so the ellipsis requirement
// stopped every swap. A title without one is replaced only when the prompt is clearly
// longer (FLOW_TITLE_MIN_EXTRA_CHARS) and every meaningful word of the title is in it.
const FLOW_TITLE_MIN_EXTRA_CHARS = 20;

function withFullFlowPrompt(row) {
  const meta = row && row.metadata;
  const title = meta && typeof meta.displayName === 'string' ? meta.displayName.trim() : '';
  if (!title) return row;
  // 1) Exact: the prompt of the generate request that carried this row's batch id.
  const bound = typeof meta.batchId === 'string' ? flowPromptByBatchId.get(meta.batchId) : '';
  if (bound && flowComparable(bound) !== flowComparable(title) && bound.length > title.replace(FLOW_TITLE_ELLIPSIS_RE, '').trim().length) {
    return { ...row, metadata: { ...meta, displayName: bound.slice(0, 2000), rmwFlowTitle: title, rmwPromptSource: 'request-batch' } };
  }
  // 2) Otherwise the title has to match the prompt read at Generate (request or composer).
  const hasEllipsis = FLOW_TITLE_ELLIPSIS_RE.test(title);
  const typed = `${flowPromptAtArm || flowLastPromptText || ''}`.trim();
  const stem = flowComparable(title.replace(FLOW_TITLE_ELLIPSIS_RE, ''));
  const full = flowComparable(typed);
  const longEnough = hasEllipsis || full.length >= stem.length + FLOW_TITLE_MIN_EXTRA_CHARS;
  if (!longEnough || !flowTitleMatchesPrompt(stem, full, { wordsOnly: !hasEllipsis })) {
    console.debug('[RMW Flow Capture] cut title kept - no matching prompt in the composer', { title, typedChars: typed.length });
    return row;
  }
  return { ...row, metadata: { ...meta, displayName: typed.slice(0, 2000), rmwFlowTitle: title, rmwPromptSource: 'title-match' } };
}

function onFlowNetworkGenerationMessage(payload) {
  const rows = payload && Array.isArray(payload.rows) ? payload.rows : [];
  const transport = (payload && payload.transport) || 'http';

  rows.forEach((row) => {
    const evaluation = evaluateFlowRowForLiveCapture(row, transport);
    if (!evaluation.qualifies) {
      // Not reported AT ALL by this path - matches content-freepik.js's
      // same rule: an un-armed (or otherwise non-qualifying) observation is
      // simply never sent, not sent-then-dropped.
      console.debug('[RMW Flow Capture] ignored non-qualifying row (not a live generation)', {
        creationId: row?.name, reason: evaluation.reason,
      });
      return;
    }

    const settled = isFlowRowSettled(row);

    if (flowActiveGeneration && isFlowGenerationArmed()) {
      flowActiveGeneration.capturedCreationIds.set(evaluation.creationId, { settled });
      scheduleFlowArmQuietReset(); // this counts as recent activity - extend the window
    }

    if (settled) {
      flowPendingSettlement.delete(evaluation.creationId);
    } else {
      flowPendingSettlement.set(evaluation.creationId, { expiresAt: Date.now() + FLOW_PENDING_SETTLEMENT_MAX_MS });
    }

    persistFlowLastLiveCapturedAt(evaluation.rowTimestampMs);
    flowNetworkRowsThisCycle += 1; // see flushFlowSynthesizedRows' precedence guard
    setFlowCaptureStatus(settled ? 'Capturing…' : 'Generation detected — rendering…');
    console.debug('[RMW Flow Capture] qualifying row - reporting as live', {
      creationId: evaluation.creationId, settled, isPendingCompletion: Boolean(evaluation.isPendingCompletion),
    });
    reportFlowGenerationRow(withFullFlowPrompt(row), { isReconciliation: false });
  });
}

// The account's credit balance -> dashboard "credits left" (backend
// utils/tool_balance.py parse_flow_credits). The backend picks the company
// Flow account by the signed-in Google login (or the account the extension
// logged in with, when this page knows it). Re-sent only when it changed or
// every 10 minutes.
let lastSentFlowCredits = { key: '', at: 0 };
function onFlowCreditsMessage(payload) {
  const credits = Array.isArray(payload?.credits) ? payload.credits : null;
  if (!credits || typeof credits[0] !== 'number') return;
  const accountEmail = typeof payload.accountEmail === 'string' ? payload.accountEmail.slice(0, 320) : '';
  const key = JSON.stringify([accountEmail, credits[0], credits[5]]);
  if (key === lastSentFlowCredits.key && Date.now() - lastSentFlowCredits.at < 10 * 60 * 1000) return;
  lastSentFlowCredits = { key, at: Date.now() };
  msg({
    type: 'FLOW_SYNC_BALANCE',
    credentialId: Number(CTX.credential?.id || 0) || null,
    hostname: location.hostname,
    pageUrl: location.href,
    credits,
    accountEmail: accountEmail || null,
  }).then((result) => {
    if (result?.ok) {
      console.debug('[RMW Flow] credit balance synced', { changed: result.changed, skipped: result.skipped || null });
      return;
    }
    lastSentFlowCredits = { key: '', at: 0 };          // retry on the next load
    console.warn('[RMW Flow] credit balance sync failed', result?.error);
  });
}

// ---- Flow files (video + thumbnail) for captured generations ----
// content-flow-network.js reports each media item's file token as Flow loads
// it; the background asks the dashboard which captured generations still lack
// their files, downloads those in this signed-in browser and uploads them
// (Flow's file links don't work outside the signed-in browser). Re-checked
// shortly after a generation is reported (its row exists then) and every few
// minutes (a video still rendering gets its file once it is ready).
const flowMediaTokens = new Map();          // mediaId -> /asb/<token>
const FLOW_ASSET_SYNC_DEBOUNCE_MS = 3000;
const FLOW_ASSET_SYNC_INTERVAL_MS = 3 * 60 * 1000;
let flowAssetSyncTimer = null;

function scheduleFlowAssetSync(delayMs = FLOW_ASSET_SYNC_DEBOUNCE_MS) {
  if (!flowMediaTokens.size) return;
  if (flowAssetSyncTimer) window.clearTimeout(flowAssetSyncTimer);
  flowAssetSyncTimer = window.setTimeout(() => {
    flowAssetSyncTimer = null;
    const items = [...flowMediaTokens.entries()].slice(-100).map(([mediaId, asbPath]) => ({ mediaId, asbPath }));
    msg({ type: 'FLOW_SYNC_ASSETS', items }).then((result) => {
      const done = (result?.results || []).filter((r) => r.ok);
      const failed = (result?.results || []).filter((r) => !r.ok);
      if (done.length || failed.length) console.debug('[RMW Flow Capture] files synced', { uploaded: done.length, failed });
    });
  }, delayMs);
}

function onFlowMediaTokens(payload) {
  const items = Array.isArray(payload?.items) ? payload.items : [];
  let added = false;
  for (const item of items) {
    if (!item?.mediaId || !item?.asbPath) continue;
    if (flowMediaTokens.get(item.mediaId) !== item.asbPath) added = true;
    flowMediaTokens.set(`${item.mediaId}`, `${item.asbPath}`);
  }
  if (added) scheduleFlowAssetSync();
}

window.setInterval(() => {
  if (document.visibilityState !== 'hidden') scheduleFlowAssetSync(0);
}, FLOW_ASSET_SYNC_INTERVAL_MS);

function onFlowNetworkMessage(event) {
  if (event.source !== window) return;
  const data = event.data;
  if (!data || data.source !== 'rmw-flow-network-telemetry') return;

  if (data.type === 'FLOW_NETWORK_MEDIA_TOKENS') {
    onFlowMediaTokens(data.payload);
    return;
  }

  if (data.type === 'FLOW_NETWORK_CREDITS') {
    onFlowCreditsMessage(data.payload);
    return;
  }

  if (data.type === 'FLOW_NETWORK_GENERATION') {
    onFlowNetworkGenerationMessage(data.payload);
    return;
  }

  if (data.type === 'FLOW_NETWORK_PROMPT') {
    onFlowNetworkPrompt(data.payload);
    return;
  }

  if (data.type === 'FLOW_NETWORK_MEDIA_URL') {
    const mediaId = data.payload?.mediaId ? String(data.payload.mediaId) : '';
    const resolvedUrl = data.payload?.url ? String(data.payload.url) : '';
    reportFlowMediaUrl(mediaId, resolvedUrl);
    return;
  }

  if (data.type === 'FLOW_GENERATE_GATE_REQUEST') {
    handleFlowGenerateGateRequest(data.payload?.gateId ? String(data.payload.gateId) : '');
  }
}

window.addEventListener('message', onFlowNetworkMessage);

function start() {
  globalThis.cleanupFlowSessionOnFinish = cleanupFlowSessionOnFinish;
  installFlowMediaObserver();
  CTX.ticket = captureTicket();
  if (onGooglePage()) return;
  ensureBadge();
  setStatus('Booting Flow auto-login');
  if (onOneGoogleFlowOfferPage()) {
    redirectOneGoogleOfferToFlow();
    return;
  }
  if (onLabsHomePage() && hasLaunchEvidence()) {
    setStatus('Opening Flow tool...');
    window.location.replace(attachExtensionTicket(FLOW_TOOL_URL, CTX.ticket || loadStoredTicket()));
    return;
  }
  installLabsOpenBridge();
  CTX.observer = new MutationObserver(onMutation);
  CTX.observer.observe(document.body || document.documentElement, {
    childList: true,
    subtree: true,
    attributes: false,
  });
  CTX.keepAlive = window.setInterval(() => {
    if (!CTX.stopped && !CTX.busy && !CTX.timer) {
      wake(0);
    }
  }, KEEP_ALIVE_MS);
  wake(0);
}

start();

// Round 11 (SEC-R11-F2-01): the launch tickets travel in the #fragment (SEC-057). Cleaning only
// the query and putting location.hash back left the extension ticket and the 24 h usage ticket
// in the address bar, the history and any copied URL. Our keys are removed from both; a hash
// that isn't ours (e.g. #section) is kept as it was.
function rmwUrlWithoutLaunchTickets() {
  const keys = ['rmw_extension_ticket', 'rmw_usage_ticket', 'rmw_tool_slug'];
  const search = new URLSearchParams(window.location.search || '');
  keys.forEach((key) => search.delete(key));
  const rawHash = `${window.location.hash || ''}`.replace(/^#/, '');
  let hash = rawHash;
  if (keys.some((key) => rawHash.includes(`${key}=`))) {
    const hashParams = new URLSearchParams(rawHash);
    keys.forEach((key) => hashParams.delete(key));
    hash = hashParams.toString();
  }
  const query = search.toString();
  return `${window.location.pathname}${query ? `?${query}` : ''}${hash ? `#${hash}` : ''}`;
}
