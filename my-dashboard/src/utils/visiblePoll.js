// PERF-010 (round 10): wrap a polling callback for window.setInterval so it
//  - skips a tick while the tab is hidden or the window is minimized, and
//  - never starts while its previous call is still running (no pile-up on a slow server).
// Admin dashboards left open in background tabs otherwise kept hitting the API
// every few seconds for nobody.
export function whenVisible(fn) {
  let inFlight = false;
  return (...args) => {
    if (inFlight) return undefined;
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return undefined;
    inFlight = true;
    let result;
    try {
      result = fn(...args);
    } catch (error) {
      inFlight = false;
      throw error;
    }
    Promise.resolve(result).finally(() => {
      inFlight = false;
    }).catch(() => {});
    return result;
  };
}
