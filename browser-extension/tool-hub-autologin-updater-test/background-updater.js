// Background half of the self-updater. Installs silently (offscreen-updater.js)
// when Chrome holds the folder permission and the user is away; otherwise the
// one-click update page (update.html) does it.
//  * every 6 h (and at startup) checks <apiBase>/api/extension-release/version.json
//    and shows a "NEW" badge on the extension icon when a newer version exists
//  * right after an update (runtime.onInstalled reason "update"), reloads the
//    open dashboard tabs - and tool tabs if the user ticked that box - so they
//    run the new content scripts instead of the orphaned old ones, then
//    reopens the update page to confirm.
// Self-contained: only uses update-config.js / updater-core.js globals.

const RMW_UPDATE_ALARM = 'rmwExtensionUpdateCheck';
const RMW_UPDATE_AVAILABLE_KEY = 'rmw_update_available_v1';
const RMW_UPDATE_RELOAD_KEY = 'rmw_update_reload_v1';
const RMW_UPDATE_DEFAULT_API_BASE = 'https://dashboard.ritzmediaworld.in';

async function rmwReleaseBase() {
  const stored = await chrome.storage.local.get(['apiBase']);
  const releasePath = globalThis.RMW_UPDATE_CONFIG?.releasePath || '/api/extension-release';
  // Never ask a server outside the dashboard allow-list for updates or
  // commands (background-main.js isAllowedApiBase).
  const storedBase = `${stored.apiBase || ''}`;
  const base = typeof isAllowedApiBase === 'function' && !isAllowedApiBase(storedBase)
    ? RMW_UPDATE_DEFAULT_API_BASE
    : (storedBase || RMW_UPDATE_DEFAULT_API_BASE);
  return `${base.replace(/\/+$/, '')}${releasePath}`;
}

async function rmwCheckForUpdate() {
  const current = chrome.runtime.getManifest().version;
  try {
    const response = await fetch(`${await rmwReleaseBase()}/version.json`, { cache: 'no-store' });
    if (!response.ok) return null;
    const info = await response.json();
    const newer = globalThis.RMWUpdaterCore.compareVersions(info.version, current) > 0;
    if (newer) {
      await chrome.storage.local.set({ [RMW_UPDATE_AVAILABLE_KEY]: { version: info.version, notes: info.notes || '', checkedAt: Date.now() } });
      await chrome.action.setBadgeText({ text: 'NEW' });
      await chrome.action.setBadgeBackgroundColor({ color: '#4f46e5' });
      // A new release: install it by itself if Chrome still holds the folder
      // permission and the user is away. Otherwise the "NEW" badge stays.
      const silent = await rmwTrySilentUpdate();
      if (silent.ok) return info;                              // restarting into the new version
    } else {
      await chrome.storage.local.remove(RMW_UPDATE_AVAILABLE_KEY);
      await chrome.action.setBadgeText({ text: '' });
    }
    await rmwApplyMinVersion(info.minVersion);
    return info;
  } catch {
    return null;    // offline: try again at the next check
  }
}

// ---- admin-forced updates + minimum required version ----------------------
// Admin Queue -> Extension Versions can (a) "Force update" one browser and
// (b) set a minimum version. Below the minimum, auto-fill and tool launches
// are refused (rmwUpdateGate, used by background-main.js) until the user
// updates; usage capture keeps working. Either way the update page opens and
// installs by itself when Chrome still holds the folder permission.
const RMW_FORCE_ALARM = 'rmwForceUpdatePoll';
const RMW_REQUIRED_KEY = 'rmw_update_required_v1';
const RMW_PROMPTED_KEY = 'rmw_update_prompted_v1';
const RMW_REPROMPT_MS = 10 * 60 * 1000;
const RMW_GATED_MESSAGES = new Set(['TOOL_HUB_GET_CREDENTIAL', 'TOOL_HUB_GET_LAUNCH_STATE', 'TOOL_HUB_ACTIVATE_LAUNCH']);
globalThis.rmwUpdateRequired = null;

function rmwBelow(version, minimum) {
  return Boolean(minimum) && globalThis.RMWUpdaterCore.compareVersions(version, minimum) < 0;
}

async function rmwApplyMinVersion(minVersion) {
  const current = chrome.runtime.getManifest().version;
  if (rmwBelow(current, minVersion)) {
    globalThis.rmwUpdateRequired = { minVersion };
    await chrome.storage.local.set({ [RMW_REQUIRED_KEY]: { minVersion } });
    await chrome.action.setBadgeText({ text: '!' });
    await chrome.action.setBadgeBackgroundColor({ color: '#b91c1c' });
    const silent = await rmwTrySilentUpdate();
    if (!silent.ok) await rmwOpenUpdatePage('required', minVersion);   // blocked: they need to act now
  } else if (globalThis.rmwUpdateRequired || minVersion !== undefined) {
    globalThis.rmwUpdateRequired = null;
    await chrome.storage.local.remove(RMW_REQUIRED_KEY);
  }
}

// Synchronous: background-main.js calls it at the top of its message handler.
globalThis.rmwUpdateGate = (message) => {
  const required = globalThis.rmwUpdateRequired;
  if (!required || !RMW_GATED_MESSAGES.has(message?.type)) return null;
  void rmwOpenUpdatePage('required', required.minVersion);
  return {
    ok: false,
    authorized: false,
    updateRequired: true,
    error: `Extension update required (minimum ${required.minVersion}). Open the extension and click Update.`,
  };
};

// requestKey: which admin request this is (its requestedAt). Within 10
// minutes the same request is not shown again on every poll - but a NEW
// "Force update" click always brings the page to the front at once.
async function rmwOpenUpdatePage(mode, target, requestKey = '') {
  const stored = (await chrome.storage.local.get([RMW_PROMPTED_KEY]))[RMW_PROMPTED_KEY];
  if (stored && stored.mode === mode && stored.target === target && (stored.requestKey || '') === requestKey
      && Date.now() - Number(stored.at || 0) < RMW_REPROMPT_MS) return;
  await chrome.storage.local.set({ [RMW_PROMPTED_KEY]: { mode, target, requestKey, at: Date.now() } });
  const pageUrl = chrome.runtime.getURL('update.html');
  try {
    if (chrome.runtime.getContexts) {
      const open = (await chrome.runtime.getContexts({ contextTypes: ['TAB'] }))
        .find((c) => `${c.documentUrl || ''}`.startsWith(pageUrl));
      if (open && open.tabId > 0) {
        // Already open (maybe behind other tabs or windows): bring it to the front.
        await chrome.tabs.update(open.tabId, { active: true });
        if (open.windowId > 0 && chrome.windows?.update) {
          await chrome.windows.update(open.windowId, { focused: true, drawAttention: true }).catch(() => {});
        }
        return;
      }
    }
  } catch {
    // fall through and open a new tab
  }
  await chrome.tabs.create({ url: `${pageUrl}?mode=${mode}&target=${encodeURIComponent(target || '')}`, active: true });
}

async function rmwPollForceCommand() {
  try {
    const settings = typeof getSettings === 'function' ? await getSettings() : await chrome.storage.local.get(['apiBase', 'sessionToken']);
    const token = `${settings.sessionToken || ''}`.trim();
    if (!token) return null;
    const base = `${settings.apiBase || RMW_UPDATE_DEFAULT_API_BASE}`.replace(/\/+$/, '');
    const response = await fetch(`${base}/api/extension-release/installs/command?install_id=${encodeURIComponent(await rmwInstallId())}`, {
      credentials: 'include',
      headers: { 'X-Session-Id': token },
      cache: 'no-store',
    });
    if (!response.ok) return null;
    const command = await response.json();
    await rmwApplyMinVersion(command.minVersion);
    const current = chrome.runtime.getManifest().version;
    if (command.forceUpdate && globalThis.RMWUpdaterCore.compareVersions(command.targetVersion, current) > 0) {
      await rmwHandleForcedUpdate(command.targetVersion, `${command.requestedAt || ''}`);
    } else {
      await chrome.storage.local.remove(RMW_FORCE_PENDING_KEY);
    }
    return command;
  } catch {
    return null;
  }
}

// ---- silent install (no tab) ---------------------------------------------
// Runs the update in a hidden offscreen page when (a) Chrome still holds the
// folder permission - it never prompts - and (b) the user is away (idle 60 s
// or screen locked), so open tool tabs are only refreshed when nobody is
// typing in them. A forced update that cannot go silently within
// RMW_SILENT_WAIT_MS falls back to the one-click update page.
const RMW_FORCE_PENDING_KEY = 'rmw_force_pending_v1';
const RMW_LAST_AUTO_UPDATE_KEY = 'rmw_last_auto_update_v1';
const RMW_SILENT_WAIT_MS = 30 * 60 * 1000;
const RMW_IDLE_SECONDS = 60;
let rmwSilentInFlight = null;

async function rmwUserIsAway() {
  if (!chrome.idle?.queryState) return false;
  try {
    const state = await chrome.idle.queryState(RMW_IDLE_SECONDS);
    return state === 'idle' || state === 'locked';
  } catch {
    return false;
  }
}

async function rmwEnsureOffscreen() {
  const url = chrome.runtime.getURL('offscreen-updater.html');
  if (chrome.runtime.getContexts) {
    const existing = await chrome.runtime.getContexts({ contextTypes: ['OFFSCREEN_DOCUMENT'], documentUrls: [url] });
    if (existing.length) return;
  }
  await chrome.offscreen.createDocument({
    url,
    reasons: ['BLOBS'],
    justification: 'Install a signed extension update into the extension folder without opening a tab.',
  });
}

async function rmwReportCommandStatus(state, message = '') {
  try {
    const settings = typeof getSettings === 'function' ? await getSettings() : await chrome.storage.local.get(['apiBase', 'sessionToken']);
    if (!settings.sessionToken) return;
    await fetch(`${`${settings.apiBase || RMW_UPDATE_DEFAULT_API_BASE}`.replace(/\/+$/, '')}/api/extension-release/installs/command/status`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'X-Session-Id': settings.sessionToken },
      body: JSON.stringify({ install_id: await rmwInstallId(), state, message: `${message}`.slice(0, 300) }),
    });
  } catch {
    // the version report after the restart still marks a forced update done
  }
}

// -> { ok: true, version } (restarting now) | { ok: false, reason }
async function rmwTrySilentUpdate() {
  if (rmwSilentInFlight) return rmwSilentInFlight;
  rmwSilentInFlight = (async () => {
    if (!chrome.offscreen) return { ok: false, reason: 'no_offscreen' };
    const manifest = chrome.runtime.getManifest();
    const ask = async (probeOnly) => chrome.runtime.sendMessage({
      type: 'RMW_OFFSCREEN_SILENT_UPDATE',
      releaseBase: await rmwReleaseBase(),
      manifest: { name: manifest.name, version: manifest.version },
      probeOnly,
    });
    let result;
    try {
      await rmwEnsureOffscreen();
      // 1. Is the folder permission there at all? (never prompts)
      const probe = await ask(true);
      if (probe?.reason !== 'ready') return probe || { ok: false, reason: 'error' };
      // 2. Only while the user is away, so refreshing tabs disturbs nobody.
      if (!(await rmwUserIsAway())) return { ok: false, reason: 'user_active' };
      result = await ask(false);
    } catch (error) {
      result = { ok: false, reason: 'error', message: `${error?.message || error}` };
    } finally {
      try { await chrome.offscreen.closeDocument(); } catch { /* already closed */ }
    }
    if (!result?.ok) return result || { ok: false, reason: 'error' };
    await chrome.storage.local.set({
      [RMW_UPDATE_RELOAD_KEY]: { from: manifest.version, to: result.version, tools: true, silent: true, at: Date.now() },
    });
    await rmwReportCommandStatus('installing', 'Installed in the background while the user was away');
    setTimeout(() => chrome.runtime.reload(), 300);
    return result;
  })().finally(() => { rmwSilentInFlight = null; });
  return rmwSilentInFlight;
}

async function rmwHandleForcedUpdate(target, requestKey = '') {
  const stored = (await chrome.storage.local.get([RMW_FORCE_PENDING_KEY]))[RMW_FORCE_PENDING_KEY];
  // A new admin click (new requestKey) starts over: report and show it again.
  const pending = stored && stored.target === target && (stored.requestKey || '') === requestKey
    ? stored : { target, requestKey, since: Date.now(), reported: '' };
  const silent = await rmwTrySilentUpdate();
  if (silent.ok) return;
  if (silent.reason === 'up_to_date') {
    // The server no longer offers anything newer (e.g. an admin rolled the
    // release back): nothing to install, so don't keep opening an update
    // page that can only say "already up to date".
    await chrome.storage.local.remove(RMW_FORCE_PENDING_KEY);
    return;
  }
  const waitedTooLong = Date.now() - Number(pending.since) > RMW_SILENT_WAIT_MS;
  if (silent.reason === 'user_active' && !waitedTooLong) {
    // Permission looks usable but the user is busy: install when they step away.
    if (pending.reported !== 'scheduled') {
      await rmwReportCommandStatus('scheduled', 'Will install by itself when the user is away from the computer');
      pending.reported = 'scheduled';
    }
    await chrome.storage.local.set({ [RMW_FORCE_PENDING_KEY]: pending });
    return;
  }
  // No permission (or waited 30 min): the one-click update page. Reported
  // from here too, so the admin sees "Waiting for user" even when the page
  // was already open and only brought to the front.
  if (pending.reported !== 'waiting_user') {
    await rmwReportCommandStatus('waiting_user', silent.reason === 'user_active'
      ? 'Update page is open on their screen (they stayed busy for 30 minutes)'
      : 'Update page is open on their screen - Chrome needs one click to allow folder access');
    pending.reported = 'waiting_user';
  }
  await chrome.storage.local.set({ [RMW_FORCE_PENDING_KEY]: pending });
  await rmwOpenUpdatePage('force', target, requestKey);
}

// CHK-003 (round 10): every 5 minutes (was every minute - the whole fleet polled the
// server each minute), and the first check after install / wake-up is spread over the next
// few minutes so browsers don't ask in step. A forced update reaches a running, signed-in
// browser within about 5 minutes. The alarm is only created when missing: re-creating it
// on every service-worker wake-up restarted its countdown.
const RMW_FORCE_POLL_MINUTES = 5;
async function rmwEnsureForceAlarm() {
  try {
    if (await chrome.alarms.get(RMW_FORCE_ALARM)) return;
  } catch {}
  chrome.alarms.create(RMW_FORCE_ALARM, {
    delayInMinutes: 1 + Math.random() * (RMW_FORCE_POLL_MINUTES - 1),
    periodInMinutes: RMW_FORCE_POLL_MINUTES,
  });
}

// Restore the "update required" state when the service worker wakes up -
// and drop it if this version already meets the minimum (just updated).
async function rmwRestoreRequiredState() {
  try {
    const required = (await chrome.storage.local.get([RMW_REQUIRED_KEY]))[RMW_REQUIRED_KEY];
    if (required && rmwBelow(chrome.runtime.getManifest().version, required.minVersion)) {
      globalThis.rmwUpdateRequired = required;
    } else if (required) {
      await chrome.storage.local.remove(RMW_REQUIRED_KEY);
    }
  } catch {
    // storage unavailable: the next update check sets it again
  }
}
void rmwRestoreRequiredState();

function rmwContentScriptPatterns() {
  const groups = chrome.runtime.getManifest().content_scripts || [];
  const dashboard = new Set();
  const tools = new Set();
  groups.forEach((group) => {
    const target = (group.js || []).includes('content-dashboard.js') ? dashboard : tools;
    (group.matches || []).forEach((pattern) => target.add(pattern));
  });
  dashboard.forEach((pattern) => tools.delete(pattern));
  return { dashboard: [...dashboard], tools: [...tools] };
}

async function rmwReloadTabsAfterUpdate() {
  const stored = await chrome.storage.local.get([RMW_UPDATE_RELOAD_KEY]);
  const flag = stored[RMW_UPDATE_RELOAD_KEY];
  if (!flag) return;
  await chrome.storage.local.remove(RMW_UPDATE_RELOAD_KEY);
  if (Date.now() - Number(flag.at || 0) > 10 * 60 * 1000) return;     // stale flag: do nothing
  const { dashboard, tools } = rmwContentScriptPatterns();
  const patterns = flag.tools ? [...dashboard, ...tools] : dashboard;
  const tabs = patterns.length ? await chrome.tabs.query({ url: patterns }).catch(() => []) : [];
  await Promise.all(tabs.map((tab) => chrome.tabs.reload(tab.id).catch(() => {})));
  await chrome.storage.local.remove([RMW_FORCE_PENDING_KEY, RMW_UPDATE_AVAILABLE_KEY]);
  await chrome.action.setBadgeText({ text: '' }).catch(() => {});
  if (flag.silent) {
    // Installed in the background: no tab - the popup shows "Updated automatically".
    await chrome.storage.local.set({ [RMW_LAST_AUTO_UPDATE_KEY]: { from: flag.from, to: flag.to, at: Date.now() } });
    return;
  }
  await chrome.tabs.create({ url: chrome.runtime.getURL(`update.html?updated=${encodeURIComponent(flag.to || '')}`) });
}

// ---- version tracking: tell the dashboard which version this browser runs ----
// One random installId per browser profile (kept in storage, so it survives
// updates). Reported with the signed-in dashboard session; while signed out
// it waits and reports as soon as the session syncs. Admins see the result in
// Admin Queue -> Extension Versions.
const RMW_INSTALL_ID_KEY = 'rmw_install_id_v1';
const RMW_LAST_REPORT_KEY = 'rmw_version_reported_v1';
const RMW_REPORT_MIN_INTERVAL_MS = 30 * 60 * 1000;

async function rmwInstallId() {
  const stored = await chrome.storage.local.get([RMW_INSTALL_ID_KEY]);
  if (stored[RMW_INSTALL_ID_KEY]) return stored[RMW_INSTALL_ID_KEY];
  const id = crypto.randomUUID();
  await chrome.storage.local.set({ [RMW_INSTALL_ID_KEY]: id });
  return id;
}

function rmwBrowserLabel() {
  const brands = navigator.userAgentData?.brands || [];
  const brand = brands.find((b) => !/Not.?A.?Brand|Chromium/i.test(b.brand)) || brands.find((b) => /Chromium/i.test(b.brand));
  if (brand) return `${brand.brand} ${brand.version}`;
  const match = navigator.userAgent.match(/(Edg|OPR|Chrome)\/(\d+)/);
  return match ? `${match[1] === 'Edg' ? 'Microsoft Edge' : match[1] === 'OPR' ? 'Opera' : 'Chrome'} ${match[2]}` : 'Unknown browser';
}

async function rmwReportVersion({ force = false } = {}) {
  try {
    const settings = typeof getSettings === 'function'          // background-main.js: handles per-server tokens
      ? await getSettings()
      : await chrome.storage.local.get(['apiBase', 'sessionToken']);
    const token = `${settings.sessionToken || ''}`.trim();
    if (!token) return null;                                     // not signed in yet
    const version = chrome.runtime.getManifest().version;
    const last = (await chrome.storage.local.get([RMW_LAST_REPORT_KEY]))[RMW_LAST_REPORT_KEY];
    if (!force && last?.version === version && Date.now() - Number(last.at || 0) < RMW_REPORT_MIN_INTERVAL_MS) return null;
    const base = `${settings.apiBase || RMW_UPDATE_DEFAULT_API_BASE}`.replace(/\/+$/, '');
    const response = await fetch(`${base}/api/extension-release/installs/report`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', 'X-Session-Id': token },
      body: JSON.stringify({
        install_id: await rmwInstallId(),
        version,
        name: chrome.runtime.getManifest().name,
        browser: rmwBrowserLabel(),
        platform: navigator.userAgentData?.platform || navigator.platform || '',
      }),
    });
    if (!response.ok) return null;
    await chrome.storage.local.set({ [RMW_LAST_REPORT_KEY]: { version, at: Date.now() } });
    return response.json().catch(() => null);
  } catch {
    return null;                                                 // offline: next trigger retries
  }
}

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === 'local' && changes.sessionToken?.newValue && changes.sessionToken.newValue !== changes.sessionToken.oldValue) {
    void rmwReportVersion({ force: true });                      // just signed in
    rmwEnsureForceAlarm();
    void rmwPollForceCommand();
  }
});

chrome.runtime.onInstalled.addListener((details) => {
  chrome.alarms.create(RMW_UPDATE_ALARM, { periodInMinutes: 360 });
  rmwEnsureForceAlarm();
  if (details.reason === 'update') {
    void rmwReloadTabsAfterUpdate();
  }
  if (details.reason === 'install') {
    // First install: open the welcome / setup page once.
    void chrome.tabs.create({ url: chrome.runtime.getURL('update.html?welcome=1') });
  }
  void rmwCheckForUpdate();
  void rmwReportVersion({ force: true });
});

chrome.runtime.onStartup.addListener(() => {
  chrome.alarms.create(RMW_UPDATE_ALARM, { periodInMinutes: 360 });
  rmwEnsureForceAlarm();
  void rmwCheckForUpdate();
  void rmwReportVersion({ force: true });
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === RMW_UPDATE_ALARM) {
    void rmwCheckForUpdate();
    void rmwReportVersion();
  }
  if (alarm.name === RMW_FORCE_ALARM) {
    void rmwPollForceCommand();
  }
});

// The popup asks for a fresh check when it opens.
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type !== 'RMW_CHECK_EXTENSION_UPDATE') return false;
  rmwCheckForUpdate().then((info) => sendResponse({ ok: true, info, current: chrome.runtime.getManifest().version }));
  return true;
});
