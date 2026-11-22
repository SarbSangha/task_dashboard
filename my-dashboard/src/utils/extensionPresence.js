// Is the RMW Tool Hub extension installed in THIS browser, and which version?
// The extension's dashboard content script (content-dashboard.js) sets
// <html data-rmw-extension-version> and answers a window "ping". Versions
// built before this existed do not answer, so "not detected" can also mean
// "an older copy is installed".
export function detectExtension(timeoutMs = 700) {
  return new Promise((resolve) => {
    const fromDom = () => document.documentElement.dataset.rmwExtensionVersion || '';
    if (fromDom()) {
      resolve({ installed: true, version: fromDom() });
      return;
    }
    let done = false;
    const finish = (result) => {
      if (done) return;
      done = true;
      window.removeEventListener('message', onMessage);
      resolve(result);
    };
    const onMessage = (event) => {
      if (event.source !== window || event.data?.source !== 'rmw-tool-hub-extension') return;
      if (event.data?.type === 'RMW_EXTENSION_PONG') finish({ installed: true, version: `${event.data.version || ''}` });
    };
    window.addEventListener('message', onMessage);
    window.postMessage({ source: 'rmw-tool-hub-page', type: 'RMW_EXTENSION_PING' }, window.location.origin);
    window.setTimeout(() => finish(fromDom() ? { installed: true, version: fromDom() } : { installed: false, version: '' }), timeoutMs);
  });
}
