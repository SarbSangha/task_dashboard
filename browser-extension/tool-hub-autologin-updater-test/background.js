try {
  importScripts('background-chatgpt-capture.js', 'background-chatgpt-subscription.js', 'background-claude-capture.js', 'background-claude-cic-capture.js', 'background-claude-subscription.js', 'background-freepik-capture.js', 'background-heygen-capture.js', 'background-higgsfield-capture.js', 'background-envato-capture.js', 'background-envato-subscription.js', 'background-flow-capture.js', 'background-elevenlabs-capture.js', 'background-suno-capture.js', 'background-suno-balance.js','background-epidemicsound-capture.js', 'background-epidemicsound-balance.js','background-splice-capture.js', 'background-splice-subscription.js', 'background-figma-capture.js', 'background-figma-subscription.js', 'background-grammarly-docs-capture.js', 'background-main.js');
} catch (error) {
  try {
    console.error('RMW Tool Hub background failed to load:', error);
  } catch (_) {}

  if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.onMessage) {
    chrome.runtime.onMessage.addListener(function (_message, _sender, sendResponse) {
      sendResponse({
        ok: false,
        error: 'Extension background failed to load: ' + (error && error.message ? error.message : String(error || 'Unknown error')),
      });
      return false;
    });
  }
}

// Admin-granted direct sign-in exceptions. Loaded separately so a failure here
// can never stop the main background from loading.
try {
  importScripts('background-direct-signin.js');
} catch (error) {
  try {
    console.error('RMW Tool Hub direct sign-in module failed to load:', error);
  } catch (_) {}
}

// One-click self-update (update.html / background-updater.js). Separate try:
// a problem here can never stop the main background from loading.
try {
  importScripts('update-config.js', 'updater-core.js', 'background-updater.js');
} catch (error) {
  try {
    console.error('RMW Tool Hub updater failed to load:', error);
  } catch (_) {}
}
