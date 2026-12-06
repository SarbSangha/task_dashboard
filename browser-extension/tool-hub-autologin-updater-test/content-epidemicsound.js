const TOOL_SLUG = 'epidemic-sound';
const LOGIN_URL = 'https://www.epidemicsound.com/';
const AUTH_URL = 'https://login.epidemicsound.com/';
const BLOCKED_NOTICE_KEY = 'rmw_epidemic_blocked_notice';
const EXTENSION_TICKET_KEY = 'rmw_extension_ticket';
const ENFORCE_LOOP_GUARD_KEY = 'rmw_epidemic_enforce_loop_guard';
const FRESH_SESSION_GUARD_KEY = 'rmw_epidemic_fresh_session_guard';
const MAX_ENFORCE_REDIRECTS = 2;
// ensureFreshLaunchSession() reloads the tab exactly once to drop whatever
// session the profile already had. Anything past that is a loop, not a
// preparation step - see the comment on that function.
const MAX_FRESH_SESSION_REDIRECTS = 1;
const SCRIPT_VERSION = 'debug-2026-09-06-epidemic-14-click-target-hardening';

const STATE = {
  credential: null,
  requested: false,
  requestAttempts: 0,
  lastRequestAt: 0,
  lastSubmitAt: 0,
  lastActionAt: 0,
  loginOpenAttempts: 0,
  scheduledTimer: null,
  keepAliveTimer: null,
  mouseActivityTimer: null,
  observer: null,
  lastRunAt: 0,
  lastMutationHandledAt: 0,
  settled: false,
  launchChecked: false,
  launchAuthorized: false,
  launchExpiresAt: 0,
  launchPrepared: false,
  launchIncognito: false,
  passwordSavingInFlight: false,
  passwordSavingSuppressed: false,
  passwordSavingRestoreTimer: null,
  passwordSwitchTimer: null,
  lastCookieDismissAt: 0,
  status: 'Waiting for Epidemic Sound login form',
};

const MIN_RUN_GAP_MS = 500;
const KEEP_ALIVE_MS = 4000;
const MOUSE_ACTIVITY_INTERVAL_MS = 800;
const ACTION_THROTTLE_MS = 700;
const PASSWORD_PROMPT_RESTORE_DELAY_MS = 8000;
const COOKIE_DISMISS_THROTTLE_MS = 1500;
// Epidemic Sound is a Next.js SSR app: acting before React finishes hydrating trips a
// hydration mismatch (React #418) and our click lands on a node React discards,
// so the login modal never opens on first launch. Wait for load + a short settle
// (enough for hydration, small enough to keep the popup opening quickly).
const PAGE_SETTLE_AFTER_LOAD_MS = 550;
const COOKIE_CONSENT_BUTTON_TEXTS = [
  'accept all cookies',
  'accept all',
  'accept cookies',
  'allow all cookies',
  'allow all',
  'reject all',
  'reject all cookies',
  'got it',
  'i agree',
];

const EMAIL_SELECTORS = [
  'input[type="email"]',
  'input[name="email"]',
  'input[id*="email" i]',
  'input[name*="email" i]',
  'input[autocomplete="username"]',
  'input[autocomplete="email"]',
  'input[placeholder*="email" i]',
  'input[aria-label*="email" i]',
];

const PASSWORD_SELECTORS = [
  'input[type="password"]',
  'input[name="password"]',
  'input[id*="password" i]',
  'input[name*="password" i]',
  'input[autocomplete="current-password"]',
  'input[placeholder*="password" i]',
  'input[aria-label*="password" i]',
];

const ACTION_SELECTORS = [
  'button',
  'a[href]',
  'input[type="submit"]',
  'input[type="button"]',
  '[role="button"]',
  '[tabindex]',
];

function ensureStatusBadge() {
  const existing = document.getElementById('rmw-epidemic-autologin-status');
  if (existing) return existing;

  const badge = document.createElement('div');
  badge.id = 'rmw-epidemic-autologin-status';
  badge.style.position = 'fixed';
  badge.style.top = '12px';
  badge.style.right = '12px';
  badge.style.zIndex = '2147483647';
  badge.style.maxWidth = '320px';
  badge.style.padding = '10px 12px';
  badge.style.borderRadius = '10px';
  badge.style.background = 'rgba(15, 23, 42, 0.92)';
  badge.style.color = '#f8fafc';
  badge.style.font = '12px/1.4 system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
  badge.style.boxShadow = '0 8px 24px rgba(15, 23, 42, 0.28)';
  badge.style.pointerEvents = 'none';
  badge.style.whiteSpace = 'pre-wrap';
  badge.textContent = `Epidemic Sound auto-login ${SCRIPT_VERSION}\n${STATE.status || 'Starting auto-login'}`;
  (document.body || document.documentElement).appendChild(badge);
  return badge;
}

// One line per step into the extension's launch timeline (background-main.js
// recordLaunchTimeline), so a slow launch shows where its time went.
function timeline(step) {
  try {
    chrome.runtime.sendMessage({ type: 'TOOL_HUB_LAUNCH_TIMELINE', toolSlug: TOOL_SLUG, step, at: Date.now() }, () => {
      void chrome.runtime.lastError;
    });
  } catch {}
}

function setStatus(message) {
  if (STATE.status === message) return;
  // First line only: some statuses append a multi-line state snapshot.
  const firstLine = `${message}`.split('\n')[0];
  if (firstLine !== `${STATE.status || ''}`.split('\n')[0]) timeline(firstLine);
  STATE.status = message;
  const badge = ensureStatusBadge();
  if (badge) {
    badge.textContent = `Epidemic Sound auto-login ${SCRIPT_VERSION}\n${message}`;
  }
  console.debug('[RMW Epidemic Sound Auto Login]', message);
}

function debugLog(label, data = {}) {
  console.log(`[RMW Epidemic Sound Auto Login] ${label}`, data);
}

function exposeDebugState() {
  try {
    window.__RMW_STATE = STATE;
    window.__RMW_EPIDEMIC_DEBUG = {
      state: STATE,
      attemptFill,
      attemptOpenEpidemicLogin,
      findEmailOptionAction,
      findGoogleOptionAction,
      shouldUseGoogleProvider,
      findUsePasswordInsteadAction,
      clickVisibleText,
      diagnoseEmailStep,
      diagnosePasswordStep,
      forceScheduleAttempt,
    };
  } catch {}
}

function sendRuntimeMessage(message) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(message, (response) => {
      if (chrome.runtime.lastError) {
        resolve({ ok: false, error: chrome.runtime.lastError.message });
        return;
      }
      resolve(response || { ok: false, error: 'No response received' });
    });
  });
}

function delay(ms) {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

// A page load is often the very first thing that wakes the (MV3, non-persistent)
// background service worker, so the first message can race its cold start and
// come back empty/disconnected even though the request itself was fine. That is
// especially costly here because the launch ticket is single-use and this tool
// is direct-ticket-only (no pending-launch/continuation fallback), so losing it
// to a transient wake-up race strands the tab with no way to re-authorize, which
// cascades into the "not authorized" -> clear session -> redirect loop. Retry a
// few times before treating the response as a real failure.
async function sendRuntimeMessageWithRetry(message, attempts = 3, gapMs = 300) {
  let lastResponse = null;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    lastResponse = await sendRuntimeMessage(message);
    if (lastResponse?.ok) return lastResponse;
    if (attempt < attempts) await delay(gapMs);
  }
  return lastResponse;
}

function readLaunchTicketFromUrl() {
  const searchParams = new URLSearchParams(window.location.search || '');
  const directQueryTicket = `${searchParams.get('rmw_extension_ticket') || ''}`.trim();
  if (directQueryTicket) {
    return directQueryTicket;
  }

  const hash = `${window.location.hash || ''}`.replace(/^#/, '');
  if (!hash) return '';
  const hashParams = new URLSearchParams(hash);
  return `${hashParams.get('rmw_extension_ticket') || ''}`.trim();
}

function getStoredLaunchTicket() {
  try {
    return `${window.sessionStorage.getItem(EXTENSION_TICKET_KEY) || ''}`.trim();
  } catch {
    return '';
  }
}

function clearStoredLaunchTicket() {
  try {
    window.sessionStorage.removeItem(EXTENSION_TICKET_KEY);
  } catch {}
}

function storeLaunchTicket(ticket) {
  try {
    if (ticket) {
      window.sessionStorage.setItem(EXTENSION_TICKET_KEY, ticket);
    } else {
      window.sessionStorage.removeItem(EXTENSION_TICKET_KEY);
    }
  } catch {}
}

function captureLaunchTicketFromHash() {
  const ticket = readLaunchTicketFromUrl();
  if (!ticket) return '';

  storeLaunchTicket(ticket);
  try {
    const searchParams = new URLSearchParams(window.location.search || '');
    searchParams.delete('rmw_extension_ticket');
    searchParams.delete('rmw_tool_slug');
    const nextSearch = searchParams.toString();
    const cleanUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ''}`;
    window.history.replaceState(null, '', cleanUrl);
  } catch {}
  return ticket;
}

// Marketing pages inject third-party chrome (consent frames, Google Identity
// Services' One Tap prompt, experiment overlays) that is full-size but not
// actually interactive, and whose id/class text often matches the same words
// the sign-in finders below look for. Clicking one of those does nothing, and
// the automation has no way to tell it failed - it just retries forever. Treat
// only genuinely clickable, on-screen nodes as visible. (This is the same
// hardening content-suno.js needed after One Tap chrome was being matched as
// Suno's own "Continue with Google" button.)
const NON_INTERACTIVE_CONTAINER_SELECTOR = [
  'iframe',
  '#credential_picker_container',
  '[id^="credential_picker"]',
  '#g_id_onload',
  '[aria-hidden="true"]',
  '#rmw-epidemic-autologin-status',
].join(',');

function isInsideNonInteractiveContainer(element) {
  try {
    return Boolean(element?.closest?.(NON_INTERACTIVE_CONTAINER_SELECTOR));
  } catch {
    return false;
  }
}

function isVisible(element) {
  if (!element) return false;
  const rect = element.getBoundingClientRect();
  if (!(rect.width > 0 && rect.height > 0)) return false;

  const style = window.getComputedStyle(element);
  if (style.visibility === 'hidden' || style.display === 'none') return false;
  if (Number(style.opacity) === 0) return false;
  if (style.pointerEvents === 'none') return false;
  // Parked off-canvas (the other way these overlays hide themselves: a
  // left:-10000px / top:-9999px wrapper). Deliberately measured in DOCUMENT
  // coordinates against a generous margin, not against the viewport: a real
  // control that merely sits below the fold or above the current scroll
  // position is perfectly clickable once safeClick() scrolls to it, and must
  // not be rejected here.
  const docLeft = rect.left + (window.scrollX || 0);
  const docTop = rect.top + (window.scrollY || 0);
  if (docLeft + rect.width < -500 || docTop + rect.height < -500) return false;

  return !isInsideNonInteractiveContainer(element);
}

function isDisabled(element) {
  if (!element) return true;
  return Boolean(
    element.disabled
    || element.getAttribute('aria-disabled') === 'true'
    || element.getAttribute('disabled') !== null
  );
}

function normalizeText(value) {
  return `${value || ''}`.replace(/\s+/g, ' ').trim().toLowerCase();
}

function normalizeLoginMethod(value) {
  const method = normalizeText(value).replace(/[-\s]+/g, '_');
  if (!method) return 'email_password';
  if (method === 'google' || method.includes('google')) return 'google';
  if (method === 'email' || method.includes('email') || method.includes('password')) return 'email_password';
  return method;
}

function buttonText(button) {
  return normalizeText(
    `${button?.innerText || button?.textContent || button?.value || button?.getAttribute?.('aria-label') || ''}`
  );
}

function descriptorText(element) {
  const parts = [
    element?.innerText,
    element?.textContent,
    element?.value,
    element?.getAttribute?.('aria-label'),
    element?.getAttribute?.('title'),
    element?.getAttribute?.('alt'),
    element?.getAttribute?.('id'),
    element?.getAttribute?.('class'),
    element?.getAttribute?.('data-provider'),
    element?.getAttribute?.('data-testid'),
    element?.getAttribute?.('data-test'),
    element?.getAttribute?.('href'),
  ];
  element?.querySelectorAll?.('img[alt], svg[aria-label], [aria-label], [title], [alt], [data-provider], [data-testid], [data-test]').forEach((node) => {
    parts.push(
      node.getAttribute?.('alt'),
      node.getAttribute?.('aria-label'),
      node.getAttribute?.('title'),
      node.getAttribute?.('data-provider'),
      node.getAttribute?.('data-testid'),
      node.getAttribute?.('data-test'),
      node.getAttribute?.('class')
    );
  });
  return normalizeText(parts.filter(Boolean).join(' '));
}

function providerHintText(element) {
  if (!element) return '';
  const parts = [descriptorText(element)];
  let current = element.parentElement;
  let depth = 0;
  while (current && current !== document.body && depth < 3) {
    parts.push(
      current.getAttribute?.('aria-label'),
      current.getAttribute?.('title'),
      current.getAttribute?.('data-provider'),
      current.getAttribute?.('data-testid'),
      current.getAttribute?.('data-test'),
      current.getAttribute?.('class'),
      current.getAttribute?.('href')
    );
    current = current.parentElement;
    depth += 1;
  }
  return normalizeText(parts.filter(Boolean).join(' '));
}

function collectActionCandidates(root = document) {
  const directCandidates = Array.from(root.querySelectorAll(ACTION_SELECTORS.join(',')));
  const textCandidates = Array.from(root.querySelectorAll('button, a[href], [role="button"], [tabindex], div, span, p'))
    .map((element) => findClickableAncestor(element));

  return Array.from(new Set([...directCandidates, ...textCandidates]))
    .filter((element) => element && !isDisabled(element) && isVisible(element));
}

function isActionLikeElement(element) {
  if (!element || !isVisible(element) || isDisabled(element)) return false;
  if (element.matches?.(ACTION_SELECTORS.join(','))) return true;
  const style = window.getComputedStyle(element);
  return style.cursor === 'pointer' || typeof element.onclick === 'function';
}

function findClickableAncestor(element) {
  let current = element;
  while (current && current !== document.body) {
    if (isActionLikeElement(current)) return current;
    current = current.parentElement;
  }
  return isVisible(element) ? element : null;
}

function findActionByText({ exact = [], partial = [], exclude = [] } = {}) {
  const exactSet = exact.map(normalizeText);
  const partialSet = partial.map(normalizeText);
  const excludeSet = exclude.map(normalizeText);
  const candidates = collectActionCandidates();

  const matches = candidates.map((element) => {
    const text = buttonText(element);
    const descriptor = descriptorText(element);
    if (!text && !descriptor) return null;
    if (excludeSet.some((value) => text.includes(value) || descriptor.includes(value))) {
      return null;
    }
    const exactTextMatch = exactSet.some((value) => text === value);
    const exactDescriptorMatch = exactSet.some((value) => descriptor === value);
    const partialTextMatch = partialSet.some((value) => text.includes(value));
    const partialDescriptorMatch = partialSet.some((value) => descriptor.includes(value));
    if (!exactTextMatch && !exactDescriptorMatch && !partialTextMatch && !partialDescriptorMatch) {
      return null;
    }

    const rect = element.getBoundingClientRect();
    const area = rect.width * rect.height;
    return {
      element,
      rank: [
        exactTextMatch ? 0 : exactDescriptorMatch ? 1 : partialTextMatch ? 2 : 3,
        text.length || descriptor.length || 999,
        Number.isFinite(area) ? area : Number.MAX_SAFE_INTEGER,
      ],
    };
  }).filter(Boolean);

  matches.sort((a, b) => {
    for (let index = 0; index < a.rank.length; index += 1) {
      if (a.rank[index] !== b.rank[index]) return a.rank[index] - b.rank[index];
    }
    return 0;
  });

  return matches[0]?.element || null;
}

function findVisibleButtonByText(textValues = []) {
  const textSet = textValues.map(normalizeText);
  const candidates = Array.from(document.querySelectorAll('button, a[href], [role="button"]'));
  return candidates.find((element) => {
    if (!element || isDisabled(element) || !isVisible(element)) return false;
    const text = buttonText(element);
    const descriptor = descriptorText(element);
    return textSet.some((value) => text === value || descriptor === value);
  }) || null;
}

function findExactTextAction(textValues = []) {
  const textSet = textValues.map(normalizeText);
  const candidates = Array.from(document.querySelectorAll('*'));
  const textElement = candidates.find((element) => {
    if (!element || !isVisible(element)) return false;
    const directText = normalizeText(element.innerText || element.textContent || '');
    return textSet.some((value) => directText === value);
  });
  if (!textElement) return null;

  const explicitAction = textElement.closest?.('button, a[href], [role="button"], [tabindex]');
  if (explicitAction && !isDisabled(explicitAction) && isVisible(explicitAction)) {
    return explicitAction;
  }

  return findClickableAncestor(textElement) || textElement;
}

function textNodeMatches(node, textValues = []) {
  const text = normalizeText(node?.nodeValue || '');
  if (!text) return false;
  return textValues.map(normalizeText).some((value) => text === value || text.includes(value));
}

function getTextNodeRect(node, textValues = []) {
  try {
    const source = `${node.nodeValue || ''}`;
    const normalizedSource = normalizeText(source);
    const matchValue = textValues.map(normalizeText).find((value) => normalizedSource === value || normalizedSource.includes(value));
    if (!matchValue) return null;
    const sourceLower = source.toLowerCase();
    const matchIndex = sourceLower.indexOf(matchValue.toLowerCase());
    const range = document.createRange();
    if (matchIndex >= 0) {
      range.setStart(node, matchIndex);
      range.setEnd(node, Math.min(source.length, matchIndex + matchValue.length));
    } else {
      range.selectNodeContents(node);
    }
    const rect = Array.from(range.getClientRects()).find((item) => item.width > 0 && item.height > 0)
      || range.getBoundingClientRect();
    range.detach?.();
    return rect && rect.width > 0 && rect.height > 0 ? rect : null;
  } catch {
    return null;
  }
}

function clickAtRenderedText(node, textValues = []) {
  const rect = getTextNodeRect(node, textValues);
  if (!rect) return false;
  const clientX = rect.left + (rect.width / 2);
  const clientY = rect.top + (rect.height / 2);
  const pointTarget = document.elementFromPoint(clientX, clientY);

  // Overlays like the cookie-consent banner often keep `pointer-events: none`
  // while they animate in. `elementFromPoint` honors that and falls through to
  // whatever page content sits underneath (e.g. a track link), so a click
  // fired mid-animation can navigate the page instead of dismissing the
  // banner. Only trust the point-based hit when it actually resolves inside
  // (or to) the text node we aimed at; otherwise use its DOM ancestor instead
  // of clicking unrelated content.
  const pointIsRelated = Boolean(
    pointTarget
    && node.parentElement
    && (pointTarget === node.parentElement || pointTarget.contains(node.parentElement) || node.parentElement.contains(pointTarget))
  );
  const target = pointIsRelated ? pointTarget : (findClickableAncestor(node.parentElement) || node.parentElement);
  if (!target) return false;

  const action = findClickableAncestor(target) || target;
  const targets = Array.from(new Set([target, action, target.parentElement, action.parentElement].filter(Boolean)));
  const clickOptions = {
    bubbles: true,
    cancelable: true,
    composed: true,
    clientX,
    clientY,
    view: window,
  };

  return targets.some((element) => {
    if (!element || !isVisible(element) || isDisabled(element)) return false;
    try {
      element.focus?.({ preventScroll: true });
    } catch {}
    try {
      if (typeof PointerEvent === 'function') {
        element.dispatchEvent(new PointerEvent('pointerdown', { ...clickOptions, pointerType: 'mouse', isPrimary: true }));
        element.dispatchEvent(new PointerEvent('pointerup', { ...clickOptions, pointerType: 'mouse', isPrimary: true }));
      }
      element.dispatchEvent(new MouseEvent('mousedown', clickOptions));
      element.dispatchEvent(new MouseEvent('mouseup', clickOptions));
      element.dispatchEvent(new MouseEvent('click', clickOptions));
      element.click?.();
      return true;
    } catch {
      return false;
    }
  });
}

function clickVisibleText(textValues = [], label = 'text action') {
  const values = Array.isArray(textValues) ? textValues : [textValues];
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement;
      if (!parent || !isVisible(parent)) return NodeFilter.FILTER_REJECT;
      return textNodeMatches(node, values) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
    },
  });

  let node = walker.nextNode();
  while (node) {
    debugLog('clickVisibleText candidate', {
      label,
      text: normalizeText(node.nodeValue),
      parent: describeElement(node.parentElement),
    });
    if (clickAtRenderedText(node, values)) return true;
    node = walker.nextNode();
  }
  return false;
}

function collectVisibleTextCandidates(textValues = []) {
  const values = Array.isArray(textValues) ? textValues : [textValues];
  const matches = [];
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      const parent = node.parentElement;
      if (!parent || !isVisible(parent)) return NodeFilter.FILTER_REJECT;
      return textNodeMatches(node, values) ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
    },
  });

  let node = walker.nextNode();
  while (node) {
    const rect = getTextNodeRect(node, values);
    const clientX = rect ? rect.left + (rect.width / 2) : 0;
    const clientY = rect ? rect.top + (rect.height / 2) : 0;
    const pointTarget = rect ? document.elementFromPoint(clientX, clientY) : null;
    matches.push({
      text: normalizeText(node.nodeValue),
      rect: rect ? {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      } : null,
      parent: describeElement(node.parentElement),
      pointTarget: describeElement(pointTarget),
      clickableAncestor: describeElement(findClickableAncestor(pointTarget || node.parentElement)),
    });
    node = walker.nextNode();
  }
  return matches;
}

function diagnoseActionStep({ label, textValues, finder }) {
  const beforeStatus = STATE.status;
  const finderElement = finder?.() || null;
  const textCandidates = collectVisibleTextCandidates(textValues);
  const textClickResult = clickVisibleText(textValues, `${label} diagnostic`);
  const finderClickResult = finderElement ? clickAction(finderElement, `${label} diagnostic`) : false;
  const result = {
    label,
    beforeStatus,
    afterStatus: STATE.status,
    credentialLoaded: Boolean(STATE.credential),
    loginMethod: STATE.credential?.loginMethod || '',
    hasLoginIdentifier: Boolean(STATE.credential?.loginIdentifier),
    hasPassword: Boolean(STATE.credential?.password),
    shouldUseGoogleProvider: shouldUseGoogleProvider(),
    finderElement: describeElement(finderElement),
    textCandidates,
    textClickResult,
    finderClickResult,
  };
  console.log(`[RMW Epidemic Sound Auto Login] ${label} diagnostic result`, result);
  return result;
}

function diagnoseEmailStep() {
  return diagnoseActionStep({
    label: 'Use email',
    textValues: ['use email', 'sign in with email', 'continue with email'],
    finder: findEmailOptionAction,
  });
}

function diagnosePasswordStep() {
  return diagnoseActionStep({
    label: 'Use password',
    textValues: ['use password', 'use password instead', 'sign in with password', 'log in with password'],
    finder: findUsePasswordInsteadAction,
  });
}

function findInput(selectors) {
  for (const selector of selectors) {
    const inputs = Array.from(document.querySelectorAll(selector));
    const match = inputs.find((input) => !input.disabled && !input.readOnly && isVisible(input));
    if (match) return match;
  }
  return null;
}

function clearPageStorage() {
  try {
    window.localStorage.clear();
  } catch {}
  try {
    const blockedNotice = window.sessionStorage.getItem(BLOCKED_NOTICE_KEY);
    const extensionTicket = window.sessionStorage.getItem(EXTENSION_TICKET_KEY);
    const enforceLoopGuard = window.sessionStorage.getItem(ENFORCE_LOOP_GUARD_KEY);
    const freshSessionGuard = window.sessionStorage.getItem(FRESH_SESSION_GUARD_KEY);
    window.sessionStorage.clear();
    if (blockedNotice) {
      window.sessionStorage.setItem(BLOCKED_NOTICE_KEY, blockedNotice);
    }
    if (extensionTicket) {
      window.sessionStorage.setItem(EXTENSION_TICKET_KEY, extensionTicket);
    }
    if (enforceLoopGuard) {
      window.sessionStorage.setItem(ENFORCE_LOOP_GUARD_KEY, enforceLoopGuard);
    }
    // Both loop guards have to survive the wipe they are guarding against,
    // otherwise clearing the page's storage resets the very counter that
    // stops the clear-and-redirect from repeating.
    if (freshSessionGuard) {
      window.sessionStorage.setItem(FRESH_SESSION_GUARD_KEY, freshSessionGuard);
    }
  } catch {}
}

function setInputValue(input, value) {
  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
  if (descriptor?.set) descriptor.set.call(input, value);
  else input.value = value;

  input.setAttribute('value', value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.dispatchEvent(new Event('change', { bubbles: true }));
  input.dispatchEvent(new Event('blur', { bubbles: true }));
}

function safeClick(element) {
  if (!element || isDisabled(element) || !isVisible(element)) return false;
  try {
    element.scrollIntoView({ block: 'center', inline: 'nearest' });
  } catch {}
  try {
    element.focus({ preventScroll: true });
  } catch {}

  const rect = element.getBoundingClientRect();
  const clickOptions = {
    bubbles: true,
    cancelable: true,
    composed: true,
    clientX: rect.left + (rect.width / 2),
    clientY: rect.top + (rect.height / 2),
    view: window,
  };

  try {
    if (typeof PointerEvent === 'function') {
      ['pointerdown', 'pointerup'].forEach((eventName) => {
        try {
          element.dispatchEvent(new PointerEvent(eventName, {
            ...clickOptions,
            pointerType: 'mouse',
            isPrimary: true,
          }));
        } catch {}
      });
    }
    ['mousedown', 'mouseup', 'click'].forEach((eventName) => {
      try {
        element.dispatchEvent(new MouseEvent(eventName, clickOptions));
      } catch {}
    });
    if (typeof element.click === 'function') {
      element.click();
    }
    return true;
  } catch {
    try {
      element.dispatchEvent(new MouseEvent('click', clickOptions));
      return true;
    } catch {
      return false;
    }
  }
}

function dispatchKeyboardActivation(element) {
  if (!element || isDisabled(element) || !isVisible(element)) return false;
  try {
    element.focus({ preventScroll: true });
  } catch {}

  ['keydown', 'keyup'].forEach((eventName) => {
    try {
      element.dispatchEvent(new KeyboardEvent(eventName, {
        bubbles: true,
        cancelable: true,
        composed: true,
        key: 'Enter',
        code: 'Enter',
        view: window,
      }));
    } catch {}
  });
  return true;
}

// Epidemic Sound loads OneTrust/CookiePro (cookie consent) and Optimizely
// (experiments, incl. redirect-style variations), both of which commonly key
// behavior off real engagement signals. Our clicks never produce a mousemove,
// so a page that reloads/re-prompts on perceived inactivity can loop forever
// even while we're actively clicking things. Emit a harmless synthetic
// mousemove/pointermove periodically so any such "is a user really here"
// check keeps seeing activity, matching what waving the real cursor does.
function simulateMouseActivity() {
  try {
    const x = Math.max(1, Math.round(Math.random() * (window.innerWidth - 1)));
    const y = Math.max(1, Math.round(Math.random() * (window.innerHeight - 1)));
    const options = {
      bubbles: true,
      cancelable: true,
      composed: true,
      clientX: x,
      clientY: y,
      view: window,
    };
    if (typeof PointerEvent === 'function') {
      window.dispatchEvent(new PointerEvent('pointermove', { ...options, pointerType: 'mouse', isPrimary: true }));
    }
    window.dispatchEvent(new MouseEvent('mousemove', options));
    document.dispatchEvent(new MouseEvent('mousemove', options));
    // Some engagement/idle checks key off scroll instead of (or in addition
    // to) pointer movement. dispatchEvent alone doesn't move the viewport, so
    // this is a no-op for the page's actual scroll position.
    window.dispatchEvent(new Event('scroll', { bubbles: true, cancelable: true }));
  } catch {}
}

function describeElement(element) {
  if (!element) return 'none';
  const rect = element.getBoundingClientRect();
  return {
    tag: element.tagName,
    text: element.innerText || element.textContent || element.value || element.getAttribute?.('aria-label') || '',
    className: element.className,
    rect: {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
    },
  };
}

function clickAction(element, label, delays = [0, 250, 900]) {
  if (!element) return false;
  console.log('[RMW Epidemic Sound Auto Login] clicking action', label, describeElement(element));
  delays.forEach((delay) => {
    window.setTimeout(() => {
      if (!isVisible(element) || isDisabled(element)) return;
      console.log('[RMW Epidemic Sound Auto Login] click attempt', label, delay);
      safeClick(element);
      dispatchKeyboardActivation(element);
    }, delay);
  });
  return true;
}

function findEmailInput() {
  return findInput(EMAIL_SELECTORS);
}

function findPasswordInput() {
  return findInput(PASSWORD_SELECTORS);
}

function findCookieConsentAction() {
  const directButton = findVisibleButtonByText(COOKIE_CONSENT_BUTTON_TEXTS);
  if (directButton) return directButton;
  return findActionByText({
    exact: COOKIE_CONSENT_BUTTON_TEXTS,
    partial: ['accept all', 'reject all', 'allow all', 'accept cookies'],
    exclude: ['manage', 'settings', 'preferences', 'customize', 'more options', 'privacy choices'],
  });
}

// Fresh (incognito) sessions always show Epidemic Sound's cookie-consent banner, whose
// backdrop can swallow the click that opens the login modal. Clear it first.
function maybeDismissCookieConsent() {
  const now = Date.now();
  if (now - STATE.lastCookieDismissAt < COOKIE_DISMISS_THROTTLE_MS) return false;

  const consentAction = findCookieConsentAction();
  if (consentAction) {
    STATE.lastCookieDismissAt = now;
    debugLog('Dismissing Epidemic Sound cookie consent', describeElement(consentAction));
    safeClick(consentAction);
    return true;
  }

  if (clickVisibleText(COOKIE_CONSENT_BUTTON_TEXTS, 'Cookie consent')) {
    STATE.lastCookieDismissAt = now;
    return true;
  }
  return false;
}

function findHomeSignInAction() {
  return findActionByText({
    exact: ['log in', 'sign in', 'log in / sign up'],
    partial: ['log in', 'sign in'],
    exclude: ['google', 'apple', 'sso', 'email', 'phone', 'microsoft', 'discord', 'cookie'],
  });
}

function findEmailOptionAction() {
  const directButton = findVisibleButtonByText(['use email', 'sign in with email', 'continue with email']);
  if (directButton) return directButton;

  const exactTextAction = findExactTextAction(['use email', 'sign in with email', 'continue with email']);
  if (exactTextAction) return exactTextAction;

  return findActionByText({
    exact: ['sign in with email', 'use email', 'email'],
    partial: [
      'sign in with email',
      'continue with email',
      'use email',
      'email sign-in',
      'email login',
    ],
  });
}

function findGoogleOptionAction() {
  const directMatch = findVisibleButtonByText([
    'sign in with google',
    'continue with google',
    'log in with google',
    'login with google',
    'google',
  ]);
  if (directMatch) return directMatch;

  const broadMatch = collectActionCandidates().find((element) => {
    const text = buttonText(element);
    const descriptor = descriptorText(element);
    const hints = providerHintText(element);
    const href = normalizeText(element.getAttribute?.('href') || '');
    return text.includes('sign in with google')
      || text.includes('continue with google')
      || text.includes('log in with google')
      || text.includes('login with google')
      || text.includes('continue using google')
      || text === 'google'
      || descriptor.includes('sign in with google')
      || descriptor.includes('continue with google')
      || descriptor.includes('log in with google')
      || descriptor.includes('login with google')
      || descriptor.includes('continue using google')
      || descriptor === 'google'
      || href.includes('accounts.google.com')
      || (href.includes('oauth') && href.includes('google'))
      || (hints.includes('google') && (hints.includes('oauth') || hints.includes('social') || hints.includes('continue') || hints.includes('sign')));
  });
  if (broadMatch) return broadMatch;

  return findActionByText({
    exact: ['sign in with google', 'continue with google'],
    partial: ['sign in with google', 'continue with google', 'log in with google', 'login with google', 'continue using google'],
  });
}

// On the Keycloak login page "Continue with Google" is an anchor to a broker
// endpoint. A synthetic click on its inner content only focuses it, so the page
// never leaves login.epidemicsound.com. Resolve the real href and navigate to it.
function resolveGoogleOptionHref(option) {
  if (!option) return '';
  const candidates = [];
  if (option.matches?.('a[href]')) candidates.push(option);
  const closestAnchor = option.closest?.('a[href]');
  if (closestAnchor) candidates.push(closestAnchor);
  option.querySelectorAll?.('a[href]').forEach((anchor) => candidates.push(anchor));

  for (const anchor of candidates) {
    const href = `${anchor.getAttribute?.('href') || anchor.href || ''}`.trim();
    if (!href) continue;
    const lowered = href.toLowerCase();
    if (lowered.startsWith('#') || lowered.startsWith('javascript:')) continue;
    if (lowered.includes('google')
      || lowered.includes('broker')
      || lowered.includes('oauth')
      || lowered.includes('social')
      || lowered.includes('kc_idp_hint')
      || lowered.includes('/idp')) {
      try {
        return new URL(href, window.location.href).toString();
      } catch {
        return href;
      }
    }
  }
  return '';
}

// Keycloak's social sign-in is always an anchor to a broker endpoint. Scan the
// whole page for it so we can navigate directly regardless of how the visible
// button/wrapper is structured (and regardless of trusted-click requirements).
function findGoogleBrokerHref() {
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  for (const anchor of anchors) {
    const rawHref = `${anchor.getAttribute?.('href') || anchor.href || ''}`.trim();
    if (!rawHref) continue;
    const lowered = rawHref.toLowerCase();
    if (lowered.startsWith('#') || lowered.startsWith('javascript:')) continue;
    // Ignore footer policy links to google.com (privacy/terms/reCAPTCHA).
    if (lowered.includes('policies.google.com') || lowered.includes('google.com/intl')) continue;
    const looksLikeGoogleBroker = lowered.includes('/broker/google/')
      || (lowered.includes('broker') && lowered.includes('google'))
      || lowered.includes('kc_idp_hint=google')
      || (lowered.includes('idp') && lowered.includes('google'));
    if (looksLikeGoogleBroker) {
      try {
        return new URL(rawHref, window.location.href).toString();
      } catch {
        return rawHref;
      }
    }
  }
  return '';
}

function activateGoogleOption(option, label = 'Google sign-in') {
  try {
    debugLog('activateGoogleOption target', {
      tag: option?.tagName,
      href: option?.getAttribute?.('href') || option?.closest?.('a[href]')?.getAttribute?.('href') || '',
      brokerHref: findGoogleBrokerHref(),
      html: `${option?.outerHTML || ''}`.slice(0, 400),
    });
  } catch {}

  const href = findGoogleBrokerHref() || resolveGoogleOptionHref(option);
  if (href) {
    setStatus('Opening Google sign-in');
    debugLog('Navigating to Google broker href', { href });
    window.location.assign(href);
    return true;
  }

  clickAction(option, label);

  // Some Keycloak themes render the social button as a real submit button with
  // no href. Submit its form directly (never the email/password form).
  const form = option?.closest?.('form');
  if (form && !form.contains(findEmailInput()) && !form.contains(findPasswordInput())) {
    window.setTimeout(() => {
      if (STATE.settled) return;
      setStatus('Submitting Google sign-in');
      try {
        if (typeof form.requestSubmit === 'function') {
          form.requestSubmit(option?.matches?.('button, input[type="submit"]') ? option : undefined);
        } else {
          form.submit();
        }
      } catch {}
    }, 350);
  }
  return true;
}

function isGoogleCredential() {
  return normalizeLoginMethod(STATE.credential?.loginMethod) === 'google';
}

function shouldUseGoogleProvider() {
  return isGoogleCredential();
}

function credentialLoginRoute() {
  return shouldUseGoogleProvider() ? 'google' : 'email';
}

function stateSnapshotText() {
  return [
    `route=${credentialLoginRoute()}`,
    `checked=${STATE.launchChecked ? '1' : '0'}`,
    `auth=${STATE.launchAuthorized ? '1' : '0'}`,
    `prep=${STATE.launchPrepared ? '1' : '0'}`,
    `settled=${STATE.settled ? '1' : '0'}`,
  ].join(' ');
}

function findUsePasswordInsteadAction() {
  const directButton = findVisibleButtonByText([
    'use password',
    'use password instead',
    'sign in with password',
    'log in with password',
  ]);
  if (directButton) return directButton;

  const exactTextAction = findExactTextAction([
    'use password',
    'use password instead',
    'sign in with password',
    'log in with password',
  ]);
  if (exactTextAction) return exactTextAction;

  return findActionByText({
    exact: [
      'use password',
      'use password instead',
      'sign in with password',
      'log in with password',
    ],
    partial: [
      'use password',
      'use password instead',
      'sign in with password',
      'log in with password',
      'password login',
    ],
  });
}

function findSubmitButton(emailInput, passwordInput) {
  const candidates = collectActionCandidates();
  const priorityWords = passwordInput
    ? ['log in', 'login', 'sign in']
    : ['continue', 'next', 'log in', 'login', 'sign in'];

  const directMatch = candidates.find((element) => {
    const text = buttonText(element);
    return priorityWords.some((word) => text === word);
  });
  if (directMatch) return directMatch;

  const partialMatch = candidates.find((element) => {
    const text = buttonText(element);
    return priorityWords.some((word) => text.includes(word));
  });
  if (partialMatch) return partialMatch;

  return candidates.find((element) => element.type === 'submit') || null;
}

function onEpidemicHost() {
  return window.location.hostname === 'epidemicsound.com'
    || window.location.hostname.endsWith('.epidemicsound.com');
}

// Epidemic Sound uses a dedicated Keycloak login page rather than an on-site
// modal (login.epidemicsound.com), similar to HeyGen's separate auth host.
function onAuthHost() {
  return window.location.hostname === 'login.epidemicsound.com';
}

function isLandingPage() {
  const host = window.location.hostname;
  const path = `${window.location.pathname || '/'}`;
  return (host === 'epidemicsound.com' || host === 'www.epidemicsound.com') && (path === '/' || path === '');
}

function isLoginPage() {
  return onAuthHost()
    || Boolean(findEmailInput())
    || Boolean(findPasswordInput())
    || Boolean(findEmailOptionAction())
    || Boolean(findGoogleOptionAction())
    || Boolean(findUsePasswordInsteadAction())
    || (onEpidemicHost() && Boolean(findHomeSignInAction()));
}

function looksLikeAuthenticatedWorkspace() {
  if (!onEpidemicHost()) return false;
  if (onAuthHost()) return false;
  if (findEmailInput() || findPasswordInput() || findEmailOptionAction() || findGoogleOptionAction() || findUsePasswordInsteadAction()) {
    return false;
  }
  if (findHomeSignInAction()) {
    return false;
  }

  const workspaceWords = ['music', 'sound effects', 'my sounds', 'projects', 'browse', 'discover', 'playlists', 'download', 'favorites', 'collections'];
  const matched = new Set();
  Array.from(document.querySelectorAll('a, button, nav *, main *')).forEach((element) => {
    const text = buttonText(element);
    if (!text) return;
    workspaceWords.forEach((word) => {
      if (text === word || text.startsWith(`${word} `) || text.includes(` ${word} `)) {
        matched.add(word);
      }
    });
  });
  return matched.size >= 3;
}

async function ensurePasswordSavingSuppressed() {
  if (STATE.passwordSavingSuppressed) return true;

  const response = await sendRuntimeMessage({
    type: 'TOOL_HUB_SET_PASSWORD_SAVING_SUPPRESSED',
    suppressed: true,
  });

  if (!response?.ok) {
    setStatus(response?.error || 'Could not suppress Chrome password prompt');
    return false;
  }

  STATE.passwordSavingSuppressed = true;
  return true;
}

function requestPasswordSavingSuppression() {
  if (STATE.passwordSavingSuppressed || STATE.passwordSavingInFlight) {
    return;
  }

  STATE.passwordSavingInFlight = true;
  setStatus('Disabling Chrome password-save prompt...');

  ensurePasswordSavingSuppressed()
    .then((ok) => {
      if (!ok) {
        STATE.passwordSavingInFlight = false;
        STATE.settled = true;
        setStatus('Blocked: Chrome password-save prompt could not be disabled.');
        return;
      }

      STATE.passwordSavingInFlight = false;
      scheduleAttempt(50);
    })
    .catch((error) => {
      STATE.passwordSavingInFlight = false;
      STATE.settled = true;
      setStatus(`Blocked: ${error?.message || 'Could not disable Chrome password-save prompt.'}`);
    });
}

function releasePasswordSavingSuppressed(delay = 0) {
  if (STATE.passwordSavingRestoreTimer) {
    window.clearTimeout(STATE.passwordSavingRestoreTimer);
    STATE.passwordSavingRestoreTimer = null;
  }

  STATE.passwordSavingRestoreTimer = window.setTimeout(() => {
    sendRuntimeMessage({
      type: 'TOOL_HUB_SET_PASSWORD_SAVING_SUPPRESSED',
      suppressed: false,
    });
    STATE.passwordSavingSuppressed = false;
    STATE.passwordSavingRestoreTimer = null;
  }, Math.max(0, delay));
}

async function loadLaunchState() {
  const directTicket = captureLaunchTicketFromHash() || getStoredLaunchTicket();
  if (directTicket) {
    const activation = await sendRuntimeMessageWithRetry({
      type: 'TOOL_HUB_ACTIVATE_LAUNCH',
      toolSlug: TOOL_SLUG,
      hostname: window.location.hostname,
      pageUrl: window.location.href,
      extensionTicket: directTicket,
    });

    if (activation?.ok && activation.authorized) {
      clearStoredLaunchTicket();
      STATE.launchChecked = true;
      STATE.launchAuthorized = true;
      STATE.launchExpiresAt = Number(activation.expiresAt || 0);
      STATE.launchPrepared = Boolean(activation.prepared);
      STATE.launchIncognito = Boolean(activation.incognito);
      return;
    }

    clearStoredLaunchTicket();
  }

  const response = await sendRuntimeMessageWithRetry({
    type: 'TOOL_HUB_GET_LAUNCH_STATE',
    toolSlug: TOOL_SLUG,
    hostname: window.location.hostname,
    pageUrl: window.location.href,
  });

  STATE.launchChecked = true;
  STATE.launchAuthorized = Boolean(response?.ok && response.authorized);
  STATE.launchExpiresAt = Number(response?.ok && response.authorized ? response.expiresAt || 0 : 0);
  STATE.launchPrepared = Boolean(response?.ok && response.authorized && response.prepared);
  STATE.launchIncognito = Boolean(response?.ok && response.incognito);
}

async function clearToolSession(options = {}) {
  clearPageStorage();
  await sendRuntimeMessage({
    type: 'TOOL_HUB_CLEAR_TOOL_SESSION',
    toolSlug: TOOL_SLUG,
    preserveLaunch: Boolean(options.preserveLaunch),
  });
}

async function enforceDashboardOnlyAccess() {
  const alreadyNotified = window.sessionStorage.getItem(BLOCKED_NOTICE_KEY) === '1';
  releasePasswordSavingSuppressed(0);

  if (!isLoginPage()) {
    // Guard against reload storms: if this redirect-to-LOGIN_URL fires again
    // right after landing on LOGIN_URL (e.g. isLoginPage() misjudging a page
    // that is still hydrating, or a cookie-consent banner interfering with
    // detection), don't keep clearing the session and redirecting forever.
    const redirectCount = Number(window.sessionStorage.getItem(ENFORCE_LOOP_GUARD_KEY) || 0) + 1;
    if (redirectCount > MAX_ENFORCE_REDIRECTS) {
      setStatus('Blocked: could not detect the Epidemic Sound login page after repeated redirects');
      STATE.settled = true;
      return false;
    }
    try {
      window.sessionStorage.setItem(ENFORCE_LOOP_GUARD_KEY, String(redirectCount));
    } catch {}
    await clearToolSession();
    window.sessionStorage.setItem(BLOCKED_NOTICE_KEY, '1');
    window.location.replace(LOGIN_URL);
    return false;
  }

  try {
    window.sessionStorage.removeItem(ENFORCE_LOOP_GUARD_KEY);
  } catch {}

  if (!alreadyNotified) {
    window.sessionStorage.setItem(BLOCKED_NOTICE_KEY, '1');
  }

  setStatus('Launch this tool from the dashboard first');
  STATE.settled = true;
  return false;
}

function readFreshSessionRedirectCount() {
  try {
    return Number(window.sessionStorage.getItem(FRESH_SESSION_GUARD_KEY) || 0) || 0;
  } catch {
    return 0;
  }
}

function noteFreshSessionRedirect(count) {
  try {
    window.sessionStorage.setItem(FRESH_SESSION_GUARD_KEY, String(count));
  } catch {}
}

// Wipes whatever session the profile already had so a dashboard launch never
// lands on somebody else's still-signed-in account, then reloads once so the
// SSR'd page is rendered against the now-empty cookie jar.
//
// This used to be the extension's own reload storm on epidemicsound.com. Three
// separate things could make the single preparation reload repeat forever:
//   1. The redirect fired unconditionally, even when
//      TOOL_HUB_MARK_FRESH_SESSION_PREPARED came back not-ok. The MV3 service
//      worker is very often still cold-starting on the first message of a
//      fresh tab (the exact race sendRuntimeMessageWithRetry was added for
//      further up this file), so the "prepared" flag never got written, the
//      reloaded page saw prepared=false again, and it cleared + reloaded on
//      every single load. Retry the mark, and never redirect without it.
//   2. Nothing counted the redirects. Every other redirecting path in this
//      file (enforceDashboardOnlyAccess) is capped; this one was not.
//   3. A launch opened into a brand new Incognito window (which is how a
//      Google-login tool is launched - see shouldLaunchExtensionToolInIncognito
//      in the dashboard's Tools.jsx) starts with an empty cookie jar, so there
//      is nothing to clear and the reload is pure cost. content-splice.js
//      already carries this same fix for the same symptom.
async function ensureFreshLaunchSession() {
  if (!STATE.launchExpiresAt) {
    return false;
  }

  if (STATE.launchPrepared) {
    return true;
  }

  // (3) Fresh Incognito window: already a clean session, so mark it prepared
  // in place and let the login flow continue on THIS page load.
  if (STATE.launchIncognito) {
    await sendRuntimeMessageWithRetry({
      type: 'TOOL_HUB_MARK_FRESH_SESSION_PREPARED',
      toolSlug: TOOL_SLUG,
    });
    STATE.launchPrepared = true;
    window.sessionStorage.removeItem(BLOCKED_NOTICE_KEY);
    setStatus('Fresh Incognito session - skipping session reset');
    return true;
  }

  // (2) Never redirect more than once per tab, whatever the reason.
  const redirectCount = readFreshSessionRedirectCount() + 1;
  if (redirectCount > MAX_FRESH_SESSION_REDIRECTS) {
    STATE.launchPrepared = true;
    setStatus('Session reset already done - continuing without another reload');
    return true;
  }

  await clearToolSession({ preserveLaunch: true });
  const preparedResponse = await sendRuntimeMessageWithRetry({
    type: 'TOOL_HUB_MARK_FRESH_SESSION_PREPARED',
    toolSlug: TOOL_SLUG,
  });
  window.sessionStorage.removeItem(BLOCKED_NOTICE_KEY);

  // (1) The mark is what stops the reloaded page from repeating this step.
  // Without it, carry on here instead of reloading into the same state.
  if (!preparedResponse?.ok) {
    STATE.launchPrepared = true;
    setStatus('Session cleared, could not record it - continuing without reload');
    return true;
  }

  STATE.launchPrepared = true;
  noteFreshSessionRedirect(redirectCount);
  setStatus('Preparing fresh Epidemic Sound session');

  window.location.replace(LOGIN_URL);
  return false;
}

const CREDENTIAL_MAX_ATTEMPTS = 8;

// Backs off the gap between retries as attempts climb (2s, 3s, 4.5s, ...)
// instead of hammering the background worker at a fixed interval.
function credentialRetryGapMs(attempt) {
  return Math.min(2000 * Math.pow(1.5, Math.max(0, attempt - 1)), 12000);
}

async function requestCredential() {
  const now = Date.now();
  if (STATE.requested) return;
  if (STATE.requestAttempts >= CREDENTIAL_MAX_ATTEMPTS) return;
  if (now - STATE.lastRequestAt < credentialRetryGapMs(STATE.requestAttempts)) return;

  STATE.requested = true;
  STATE.lastRequestAt = now;
  STATE.requestAttempts += 1;
  const attemptNumber = STATE.requestAttempts;
  setStatus(`Fetching credential (attempt ${attemptNumber}/${CREDENTIAL_MAX_ATTEMPTS})`);

  // Raw sendMessage previously treated any chrome.runtime.lastError (most
  // commonly the MV3 service worker still waking up from a cold start racing
  // this very message) as a fatal, unrecoverable error and permanently
  // stopped the automation. Route through the same retry wrapper already
  // used for TOOL_HUB_ACTIVATE_LAUNCH/TOOL_HUB_GET_LAUNCH_STATE above so a
  // transient connection failure here gets retried instead of ending the run.
  const response = await sendRuntimeMessageWithRetry(
    {
      type: 'TOOL_HUB_GET_CREDENTIAL',
      toolSlug: TOOL_SLUG,
      hostname: window.location.hostname,
      pageUrl: window.location.href,
      extensionTicket: getStoredLaunchTicket(),
    },
    3,
    300
  );

  STATE.requested = false;

  if (!response?.ok) {
    const errorText = `${response?.error || ''}`.toLowerCase();
    const isTerminal = errorText.includes('launch this tool from the dashboard first');
    if (isTerminal) {
      clearStoredLaunchTicket();
      // Not a transient failure - retrying won't help, so stop burning
      // attempts and surface the real, final status immediately.
      STATE.requestAttempts = CREDENTIAL_MAX_ATTEMPTS;
      setStatus(response?.error || 'Credential unavailable');
      return;
    }

    setStatus(
      attemptNumber >= CREDENTIAL_MAX_ATTEMPTS
        ? `${response?.error || 'Credential unavailable'} (gave up after ${CREDENTIAL_MAX_ATTEMPTS} attempts)`
        : `${response?.error || 'Credential fetch failed'}, retrying...`
    );
    if (attemptNumber < CREDENTIAL_MAX_ATTEMPTS) {
      forceScheduleAttempt(credentialRetryGapMs(attemptNumber));
    }
    return;
  }

  clearStoredLaunchTicket();
  STATE.credential = response.data?.credential || null;
  STATE.settled = false;
  setStatus(STATE.credential ? `Credential loaded, chooser queued\n${stateSnapshotText()}` : 'Credential missing');
  exposeDebugState();
  debugLog('CREDENTIAL RECEIVED', {
    credentialLoaded: Boolean(STATE.credential),
    hasLoginIdentifier: Boolean(STATE.credential?.loginIdentifier),
    hasPassword: Boolean(STATE.credential?.password),
    launchChecked: STATE.launchChecked,
    launchAuthorized: STATE.launchAuthorized,
    launchPrepared: STATE.launchPrepared,
    settled: STATE.settled,
  });
  debugLog('FORCING RUN');
  window.setTimeout(() => {
    debugLog('DIRECT provider choice AFTER CREDENTIAL');
    try {
      if (!attemptProviderChoice('credential-loaded')) {
        debugLog('DIRECT attemptFill AFTER CREDENTIAL');
        attemptFill();
      }
    } catch (error) {
      setStatus(`Epidemic Sound direct run error: ${error?.message || 'Unknown error'}`);
      releasePasswordSavingSuppressed(0);
    }
  }, 0);
  forceScheduleAttempt(150);
}

function canActNow() {
  return Date.now() - STATE.lastActionAt > ACTION_THROTTLE_MS;
}

function nextActionDelay() {
  return Math.max(100, ACTION_THROTTLE_MS - (Date.now() - STATE.lastActionAt) + 50);
}

function markActionTaken() {
  STATE.lastActionAt = Date.now();
}

function schedulePasswordSwitchAfterEmailChoice(attempt = 1) {
  if (STATE.passwordSwitchTimer) {
    window.clearTimeout(STATE.passwordSwitchTimer);
    STATE.passwordSwitchTimer = null;
  }

  STATE.passwordSwitchTimer = window.setTimeout(() => {
    STATE.passwordSwitchTimer = null;
    if (STATE.settled || shouldUseGoogleProvider()) return;

    const passwordInput = findPasswordInput();
    if (passwordInput) {
      forceScheduleAttempt(50);
      return;
    }

    const emailInput = findEmailInput();
    const passwordOption = findUsePasswordInsteadAction();
    if (passwordOption || emailInput) {
      setStatus(`Opening Epidemic Sound password sign-in (attempt ${attempt})`);
      if (attemptSwitchToPassword(emailInput)) return;
    }

    if (attempt < 8) {
      schedulePasswordSwitchAfterEmailChoice(attempt + 1);
    } else {
      setStatus('Epidemic Sound password option not found after email choice');
      forceScheduleAttempt(200);
    }
  }, attempt === 1 ? 500 : 750);
}

function attemptOpenEpidemicLogin() {
  debugLog('attemptOpenEpidemicLogin CALLED', {
    canActNow: canActNow(),
    loginOpenAttempts: STATE.loginOpenAttempts,
  });

  const emailInput = findEmailInput();
  const passwordInput = findPasswordInput();
  debugLog('attemptOpenEpidemicLogin fields', {
    emailInput: describeElement(emailInput),
    passwordInput: describeElement(passwordInput),
  });
  if (emailInput || passwordInput) {
    debugLog('attemptOpenEpidemicLogin EXIT existing fields');
    return false;
  }

  // Clear the consent banner before trying to open the modal so its backdrop
  // cannot intercept the click.
  if (maybeDismissCookieConsent()) {
    scheduleAttempt(200);
    return true;
  }

  if (shouldUseGoogleProvider()) {
    const googleOption = findGoogleOptionAction();
    debugLog('googleOption=', describeElement(googleOption));
    if (googleOption) {
      if (canActNow()) {
        markActionTaken();
        STATE.loginOpenAttempts += 1;
        setStatus('Opening Epidemic Sound Google sign-in');
        activateGoogleOption(googleOption, 'Google sign-in');
        scheduleAttempt(600);
      } else {
        debugLog('Google option found, waiting for action throttle');
        scheduleAttempt(nextActionDelay());
      }
      return true;
    }
  }

  const emailOption = findEmailOptionAction();
  debugLog('emailOption=', describeElement(emailOption));
  if (emailOption) {
    if (canActNow()) {
      markActionTaken();
      STATE.loginOpenAttempts += 1;
      setStatus('Opening Epidemic Sound email sign-in');
      clickAction(emailOption, 'Use email');
      scheduleAttempt(600);
    } else {
      debugLog('Email option found, waiting for action throttle');
      scheduleAttempt(nextActionDelay());
    }
    return true;
  }

  const homeSignIn = findHomeSignInAction();
  debugLog('homeSignIn=', describeElement(homeSignIn));
  if (homeSignIn) {
    if (canActNow()) {
      markActionTaken();
      STATE.loginOpenAttempts += 1;
      setStatus('Opening Epidemic Sound sign-in');
      clickAction(homeSignIn, 'Log in');
      scheduleAttempt(600);
    } else {
      debugLog('Sign-in option found, waiting for action throttle');
      scheduleAttempt(nextActionDelay());
    }
    return true;
  }

  // Fallback: click the "Log in" label directly when it is not exposed as a
  // conventional button/anchor the finder recognises.
  if (canActNow() && clickVisibleText(['log in', 'sign in', 'log in / sign up'], 'Log in')) {
    markActionTaken();
    STATE.loginOpenAttempts += 1;
    setStatus('Opening Epidemic Sound sign-in');
    scheduleAttempt(600);
    return true;
  }

  if (!onEpidemicHost() && canActNow()) {
    markActionTaken();
    STATE.loginOpenAttempts += 1;
    setStatus('Redirecting to Epidemic Sound sign-in');
    window.location.replace(LOGIN_URL);
    return true;
  }

  return false;
}

function attemptProviderChoice(source = 'provider-choice') {
  const route = credentialLoginRoute();
  setStatus(`Inspecting Epidemic Sound ${route} sign-in (${source})\n${stateSnapshotText()}`);

  const emailInput = findEmailInput();
  const passwordInput = findPasswordInput();
  const googleOption = findGoogleOptionAction();
  const emailOption = findEmailOptionAction();
  debugLog('attemptProviderChoice', {
    source,
    route,
    emailInput: describeElement(emailInput),
    passwordInput: describeElement(passwordInput),
    googleOption: describeElement(googleOption),
    emailOption: describeElement(emailOption),
  });

  if (route === 'google') {
    setStatus(`Choosing Epidemic Sound Google sign-in (${source})`);
    const brokerHref = findGoogleBrokerHref();
    if (brokerHref) {
      setStatus('Opening Google sign-in');
      debugLog('Navigating to Google broker href (provider-choice)', { href: brokerHref });
      window.location.assign(brokerHref);
      return true;
    }
    if (googleOption) {
      activateGoogleOption(googleOption, 'Google sign-in');
      scheduleAttempt(600);
      return true;
    }
    if (clickVisibleText(['sign in with google', 'continue with google', 'log in with google', 'login with google'], 'Google sign-in')) {
      scheduleAttempt(600);
      return true;
    }
    // The Google option lives behind the "Log in" button on the landing page.
    if (findHomeSignInAction() && attemptOpenEpidemicLogin()) {
      return true;
    }
    setStatus('Epidemic Sound Google sign-in option not found');
    return false;
  }

  if ((emailInput || passwordInput) && !emailOption && !googleOption) {
    setStatus(`Epidemic Sound form already open (${source})\n${stateSnapshotText()}`);
    return false;
  }

  setStatus(`Choosing Epidemic Sound email sign-in (${source})`);
    if (emailOption) {
      clickAction(emailOption, 'Use email');
      schedulePasswordSwitchAfterEmailChoice();
      scheduleAttempt(600);
      return true;
    }
    if (clickVisibleText(['use email', 'sign in with email', 'continue with email'], 'Use email')) {
      schedulePasswordSwitchAfterEmailChoice();
      scheduleAttempt(600);
      return true;
    }
  setStatus('Epidemic Sound email sign-in option not found');
  return false;
}

function attemptSwitchToPassword(emailInput) {
  const usePasswordAction = findUsePasswordInsteadAction();
  if (!usePasswordAction) {
    if (canActNow() && clickVisibleText(['use password', 'use password instead', 'sign in with password', 'log in with password'], 'Use password')) {
      markActionTaken();
      setStatus('Switching Epidemic Sound to password login');
      requestPasswordSavingSuppression();
      scheduleAttempt(600);
      return true;
    }
    return false;
  }

  if (!STATE.credential?.loginIdentifier) {
    requestCredential();
    setStatus('Waiting for Epidemic Sound email credential');
    return true;
  }

  if (emailInput && emailInput.value !== STATE.credential.loginIdentifier) {
    emailInput.focus();
    setInputValue(emailInput, STATE.credential.loginIdentifier);
  }

  if (canActNow()) {
    markActionTaken();
    setStatus('Switching Epidemic Sound to password login');
    requestPasswordSavingSuppression();
    clickAction(usePasswordAction, 'Use password');
    scheduleAttempt(600);
  } else {
    debugLog('Password option found, waiting for action throttle');
    scheduleAttempt(nextActionDelay());
  }

  return true;
}

function stopAutomation(message, hideBadgeAfterMs = 2500) {
  STATE.settled = true;
  if (STATE.scheduledTimer) {
    window.clearTimeout(STATE.scheduledTimer);
    STATE.scheduledTimer = null;
  }
  if (STATE.keepAliveTimer) {
    window.clearInterval(STATE.keepAliveTimer);
    STATE.keepAliveTimer = null;
  }
  if (STATE.mouseActivityTimer) {
    window.clearInterval(STATE.mouseActivityTimer);
    STATE.mouseActivityTimer = null;
  }
  if (STATE.observer) {
    STATE.observer.disconnect();
    STATE.observer = null;
  }

  setStatus(message);
  releasePasswordSavingSuppressed(PASSWORD_PROMPT_RESTORE_DELAY_MS);

  if (hideBadgeAfterMs > 0) {
    window.setTimeout(() => {
      const badge = document.getElementById('rmw-epidemic-autologin-status');
      if (badge) {
        badge.remove();
      }
    }, hideBadgeAfterMs);
  }
}

function attemptFill() {
  debugLog('attemptFill START', {
    settled: STATE.settled,
    launchChecked: STATE.launchChecked,
    launchAuthorized: STATE.launchAuthorized,
    launchPrepared: STATE.launchPrepared,
    launchExpiresAt: STATE.launchExpiresAt,
    credentialLoaded: Boolean(STATE.credential),
    hasLoginIdentifier: Boolean(STATE.credential?.loginIdentifier),
    hasPassword: Boolean(STATE.credential?.password),
  });

  if (STATE.settled) {
    debugLog('attemptFill EXIT settled');
    return;
  }
  // 'interactive' is enough: the DOM (and therefore the sign-in control) is
  // parsed and hydrated by then. Insisting on 'complete' would undo boot()'s
  // early start, since 'complete' is the same `load` milestone the third-party
  // stack holds open for seconds.
  if (document.readyState === 'loading') {
    debugLog('attemptFill EXIT page not ready');
    setStatus('Waiting for Epidemic Sound page to finish loading');
    scheduleAttempt(300);
    return;
  }
  if (!STATE.launchChecked) {
    debugLog('attemptFill EXIT launch not checked');
    setStatus('Checking dashboard launch');
    return;
  }
  if (!STATE.launchAuthorized) {
    debugLog('attemptFill EXIT launch unauthorized', {
      launchChecked: STATE.launchChecked,
      launchAuthorized: STATE.launchAuthorized,
    });
    scheduleAsyncStep(enforceDashboardOnlyAccess);
    return;
  }
  if (STATE.launchExpiresAt && !STATE.launchPrepared) {
    debugLog('attemptFill EXIT launch needs prep', {
      launchExpiresAt: STATE.launchExpiresAt,
      launchPrepared: STATE.launchPrepared,
    });
    scheduleAsyncStep(ensureFreshLaunchSession);
    return;
  }

  if (looksLikeAuthenticatedWorkspace()) {
    debugLog('attemptFill EXIT looks authenticated');
    stopAutomation('Signed in successfully');
    return;
  }

  // On Epidemic Sound's Keycloak login page the "Continue with Google" button is
  // a standard broker anchor. For a Google credential we navigate straight to it;
  // the actual Google credential is applied later on accounts.google.com by
  // content-google.js. Give the credential one brief chance to load (so an
  // email-method credential is still respected) but never let a failing
  // login-host fetch block the Google hand-off.
  if (onAuthHost()) {
    const credentialMethod = normalizeLoginMethod(STATE.credential?.loginMethod);
    const isEmailCredential = STATE.credential && credentialMethod !== 'google';
    if (!isEmailCredential) {
      // Navigate straight to the Google broker anchor WITHOUT fetching the
      // credential here — fetching on the login host churns and can loop. The
      // credential is applied on accounts.google.com by content-google.js.
      const brokerHref = findGoogleBrokerHref();
      debugLog('auth-host broker check', { brokerHref, credentialMethod });
      if (brokerHref) {
        setStatus('Opening Google sign-in');
        window.location.assign(brokerHref);
        STATE.settled = true;
        return;
      }
    }
  }

  const emailInput = findEmailInput();
  const passwordInput = findPasswordInput();
  const emailOption = findEmailOptionAction();
  const passwordOption = findUsePasswordInsteadAction();
  const googleOption = findGoogleOptionAction();
  debugLog('attemptFill DOM snapshot', {
    emailInput: describeElement(emailInput),
    passwordInput: describeElement(passwordInput),
    emailOption: describeElement(emailOption),
    passwordOption: describeElement(passwordOption),
    googleOption: describeElement(googleOption),
  });

  if (!STATE.credential?.loginIdentifier || (!STATE.credential?.password && !shouldUseGoogleProvider())) {
    debugLog('attemptFill credential incomplete');
    // Never fetch the credential on Epidemic's own pages — the Google broker
    // navigation above handles the login host, and the credential is applied on
    // accounts.google.com. Fetching here churns and can loop.
    // googleOption belongs in this list: shouldUseGoogleProvider() reads
    // STATE.credential.loginMethod, so a sign-in modal that only offers
    // "Continue with Google" left the credential unfetched forever, which in
    // turn kept shouldUseGoogleProvider() false and sent the flow down the
    // email branch of attemptOpenEpidemicLogin() - clicking "Use email" on an
    // account that has no password, for the life of the tab.
    if (!onAuthHost() && (emailInput || passwordInput || emailOption || passwordOption || googleOption)) {
      requestCredential();
    }
    if (attemptOpenEpidemicLogin()) {
      return;
    }
    if (!emailInput && !passwordInput && canActNow() && clickVisibleText(['use email', 'sign in with email', 'continue with email'], 'Use email')) {
      markActionTaken();
      STATE.loginOpenAttempts += 1;
      setStatus('Opening Epidemic Sound email sign-in');
      scheduleAttempt(600);
      return;
    }
    return;
  }

  if (shouldUseGoogleProvider()) {
    if (attemptProviderChoice('attempt-fill') || attemptOpenEpidemicLogin()) {
      return;
    }
    setStatus('Waiting for Epidemic Sound Google sign-in option');
    return;
  }

  if (!emailInput && !passwordInput && attemptProviderChoice('attempt-fill')) {
    return;
  }

  if (!passwordInput && emailOption) {
    debugLog('attemptFill opening email option');
    attemptOpenEpidemicLogin();
    return;
  }

  if (!emailInput && !passwordInput && canActNow() && clickVisibleText(['use email', 'sign in with email', 'continue with email'], 'Use email')) {
    markActionTaken();
    STATE.loginOpenAttempts += 1;
    setStatus('Opening Epidemic Sound email sign-in');
    scheduleAttempt(600);
    return;
  }

  if (!passwordInput && attemptSwitchToPassword(emailInput)) {
    return;
  }

  if (emailInput && !passwordInput) {
    requestPasswordSavingSuppression();
    setStatus('Waiting for Epidemic Sound password login');
    return;
  }

  if (!emailInput && !passwordInput) {
    attemptOpenEpidemicLogin();
    setStatus('Waiting for Epidemic Sound login field');
    return;
  }

  if (emailInput && emailInput.value !== STATE.credential.loginIdentifier) {
    emailInput.focus();
    setInputValue(emailInput, STATE.credential.loginIdentifier);
  }

  if (passwordInput) {
    if (!STATE.passwordSavingSuppressed) {
      requestPasswordSavingSuppression();
      return;
    }
    if (passwordInput.value !== STATE.credential.password) {
      passwordInput.focus();
      setInputValue(passwordInput, STATE.credential.password);
    }
  }

  const readyForSubmit = (!emailInput || emailInput.value) && (!passwordInput || passwordInput.value);
  if (!readyForSubmit) {
    setStatus('Waiting for credential fields');
    return;
  }

  const submitButton = findSubmitButton(emailInput, passwordInput);
  if (!submitButton) {
    setStatus(passwordInput ? 'Credential filled, log in button not found' : 'Email filled, waiting for password login option');
    return;
  }

  const now = Date.now();
  if (now - STATE.lastSubmitAt > 3000) {
    STATE.lastSubmitAt = now;
    setStatus(passwordInput ? 'Credential filled, logging in' : 'Email filled, continuing');
    window.setTimeout(() => safeClick(submitButton), 300);
    return;
  }

  setStatus(passwordInput ? 'Credential filled' : 'Email filled');
}

function scheduleAsyncStep(task) {
  if (STATE.settled) {
    debugLog('scheduleAsyncStep SKIP settled');
    return;
  }
  debugLog('scheduleAsyncStep START', {
    task: task?.name || 'anonymous',
  });
  STATE.settled = true;
  Promise.resolve()
    .then(task)
    .then((result) => {
      debugLog('scheduleAsyncStep DONE', {
        task: task?.name || 'anonymous',
        result,
      });
      if (result !== false) {
        STATE.settled = false;
        forceScheduleAttempt(150);
      }
    })
    .catch((error) => {
      setStatus(`Session check failed: ${error?.message || 'Unknown error'}`);
      releasePasswordSavingSuppressed(0);
    });
}

function runAttempt() {
  debugLog('runAttempt START', {
    settled: STATE.settled,
    lastRunAt: STATE.lastRunAt,
  });
  STATE.scheduledTimer = null;

  const now = Date.now();
  if (now - STATE.lastRunAt < MIN_RUN_GAP_MS) {
    debugLog('runAttempt THROTTLED', {
      remainingMs: MIN_RUN_GAP_MS - (now - STATE.lastRunAt),
    });
    scheduleAttempt(MIN_RUN_GAP_MS - (now - STATE.lastRunAt));
    return;
  }

  STATE.lastRunAt = now;

  try {
    attemptFill();
  } catch (error) {
    STATE.settled = true;
    setStatus(`Script error: ${error?.message || 'Unknown error'}`);
    releasePasswordSavingSuppressed(0);
  }
}

function scheduleAttempt(delay = 0) {
  if (STATE.settled) {
    debugLog('scheduleAttempt SKIP settled', { delay });
    setStatus(`Epidemic Sound scheduler skipped: settled\n${stateSnapshotText()}`);
    return;
  }
  if (STATE.scheduledTimer) {
    debugLog('scheduleAttempt SKIP existing timer', { delay });
    return;
  }
  debugLog('scheduleAttempt SET', { delay });
  STATE.scheduledTimer = window.setTimeout(runAttempt, Math.max(0, delay));
}

function forceScheduleAttempt(delay = 0) {
  if (STATE.settled) {
    debugLog('forceScheduleAttempt SKIP settled', { delay });
    setStatus(`Epidemic Sound force scheduler skipped: settled\n${stateSnapshotText()}`);
    return;
  }
  if (STATE.scheduledTimer) {
    window.clearTimeout(STATE.scheduledTimer);
    STATE.scheduledTimer = null;
  }
  STATE.lastRunAt = 0;
  debugLog('forceScheduleAttempt SET', { delay });
  STATE.scheduledTimer = window.setTimeout(runAttempt, Math.max(0, delay));
}

function handleMutations() {
  if (STATE.settled) return;

  const now = Date.now();
  if (now - STATE.lastMutationHandledAt < 400) return;

  STATE.lastMutationHandledAt = now;
  scheduleAttempt(150);
}

function start() {
  exposeDebugState();
  ensureStatusBadge();
  captureLaunchTicketFromHash();
  STATE.observer = new MutationObserver(() => handleMutations());
  STATE.observer.observe(document.body || document.documentElement, { childList: true, subtree: true });
  STATE.keepAliveTimer = window.setInterval(() => scheduleAttempt(0), KEEP_ALIVE_MS);
  // LEAK-006 (round 10): once auto-login has settled, stop watching the whole page
  // (subtree MutationObserver + keep-alive timer ran for the life of the tab). If the
  // script un-settles later (SPA navigation back to a login page, a new launch), both
  // are re-attached with the same settings - auto-login behaves as before.
  {
    const rmwKeepAliveTick = () => scheduleAttempt(0);
    let rmwWatchAsleep = false;
    window.setInterval(() => {
      if (STATE.settled && !rmwWatchAsleep) {
        STATE.observer?.disconnect();
        window.clearInterval(STATE.keepAliveTimer);
        rmwWatchAsleep = true;
      } else if (!STATE.settled && rmwWatchAsleep) {
        STATE.observer?.observe(document.body || document.documentElement, { childList: true, subtree: true });
        STATE.keepAliveTimer = window.setInterval(rmwKeepAliveTick, KEEP_ALIVE_MS);
        rmwWatchAsleep = false;
        rmwKeepAliveTick();
      }
    }, 5000);
  }
  LAUNCH_STATE_READY.finally(() => {
    STATE.settled = false;
    scheduleAttempt(0);
  });
}

// Grab the launch ticket from the URL immediately so a later navigation cannot
// drop it, but defer all DOM work (badge, clicks) until React has hydrated.
captureLaunchTicketFromHash();

// Resolving the dashboard launch is a pure background round-trip with no DOM
// involvement, so there is no reason to serialize it behind window.onload +
// PAGE_SETTLE_AFTER_LOAD_MS the way the click/fill work has to be. On a heavy
// page - and against a cold-starting MV3 worker, where the retry wrapper can
// spend a second or more - that ordering put its whole latency at the front of
// every launch, after the site had already finished loading. Start it now and
// let start() await whatever it resolved to.
const LAUNCH_STATE_READY = loadLaunchState().catch(() => {
  STATE.launchChecked = true;
  STATE.launchAuthorized = false;
  STATE.launchExpiresAt = 0;
});

// Start the activity heartbeat immediately at script load rather than waiting
// for start()'s PAGE_SETTLE_AFTER_LOAD_MS delay. Every fresh navigation begins
// this script from zero, so any gap here is a window where the page looks
// completely idle to whatever (OneTrust/Optimizely) is watching for real
// engagement — and a short gap was enough for it to reload again before we got
// a chance to signal activity, which is why the reload count varied run to run.
simulateMouseActivity();
STATE.mouseActivityTimer = window.setInterval(simulateMouseActivity, MOUSE_ACTIVITY_INTERVAL_MS);

// `load` does not fire until every last third-party subresource has settled -
// on the Epidemic Sound landing page that is OneTrust, Optimizely and the
// analytics stack (plus, per this tab's console, a pile of tracker requests
// its own CSP blocks), well after the page is interactive and the "Log in"
// button is real. Waiting for it put all of that dead time at the front of
// every launch. Race `load` against the thing we actually need and take
// whichever arrives first; the PAGE_SETTLE_AFTER_LOAD_MS hydration settle
// still applies either way, so this does not reintroduce the React #418
// click-on-a-discarded-node problem.
function boot() {
  let begun = false;
  let readyPoll = null;

  const begin = () => {
    if (begun) return;
    begun = true;
    timeline(`page usable (${document.readyState}) - automation starts in ${PAGE_SETTLE_AFTER_LOAD_MS}ms`);
    if (readyPoll) {
      window.clearInterval(readyPoll);
      readyPoll = null;
    }
    window.setTimeout(start, PAGE_SETTLE_AFTER_LOAD_MS);
  };

  if (document.readyState === 'complete') {
    begin();
    return;
  }

  window.addEventListener('load', begin, { once: true });
  readyPoll = window.setInterval(() => {
    if (begun) return;
    try {
      if (findHomeSignInAction() || findGoogleOptionAction() || findEmailInput() || findPasswordInput()) {
        begin();
      }
    } catch {}
  }, 150);
}

timeline('script loaded on this page');
// The site's own load times for this page, once it has finished loading -
// separates "Epidemic Sound is slow" from "the automation is slow".
window.addEventListener('load', () => {
  window.setTimeout(() => {
    try {
      const nav = performance.getEntriesByType('navigation')[0];
      if (nav) {
        timeline(`site load: first byte ${Math.round(nav.responseStart)}ms, DOM ready ${Math.round(nav.domContentLoadedEventEnd)}ms, fully loaded ${Math.round(nav.loadEventEnd)}ms (${nav.type})`);
      }
    } catch {}
  }, 0);
}, { once: true });

boot();
