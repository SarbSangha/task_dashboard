// Envato subscription (plan, price, billing period, next renewal) -> dashboard
// Tool Renewals (isolated world, account.envato.com). Seen live 2026-11-25:
// the account dashboard is server-rendered (no API call carries the plan), with
//   [data-testid=dashboardTitle]          "Core Individual Subscription"
//   <span role=heading>Your subscription renews <strong>yearly</strong>. Your next
//     payment of <strong><div data-testid=individualRenewalPrice>USD $198.00</div>
//     </strong> (excluding tax) is scheduled for <strong>Dec 13, 2026</strong> ...
// Only the plan title and that one sentence are sent (as ENVATO_SYNC_SUBSCRIPTION,
// background-envato-subscription.js); the backend parses the wording
// (utils/tool_subscription.py parse_envato_subscription). Never the payment
// method, username or anything else on the page.
(function installRmwEnvatoSubscriptionReader() {
  if (window !== window.top || window.__rmwEnvatoSubscriptionReader) return;
  window.__rmwEnvatoSubscriptionReader = true;

  const RESEND_UNCHANGED_MS = 30 * 60 * 1000;
  const WATCH_MS = 20000;              // the page may render late; stop watching after this
  const STORE_KEY = 'rmwEnvatoSubscriptionSent';
  const SENTENCE_RE = /^\s*Your (?:subscription|plan)\b/i;
  let sent = false;

  const clean = (value, limit) => `${value || ''}`.replace(/\s+/g, ' ').trim().slice(0, limit);

  function renewalSentence() {
    const price = document.querySelector('[data-testid="individualRenewalPrice"], [data-testid*="RenewalPrice" i]');
    let node = price;
    for (let i = 0; node && i < 6; i += 1, node = node.parentElement) {
      if (SENTENCE_RE.test(node.textContent || '')) return clean(node.textContent, 500);
    }
    // No price on the page (e.g. a cancelled plan): the heading sentence itself.
    const candidates = document.querySelectorAll('[role="heading"], p, span');
    for (const el of candidates) {
      const text = el.textContent || '';
      if (SENTENCE_RE.test(text) && text.length < 500 && /\d{4}/.test(text)) return clean(text, 500);
    }
    return null;
  }

  function read() {
    const renewalText = renewalSentence();
    if (!renewalText) return null;
    const title = document.querySelector('[data-testid="dashboardTitle"]');
    return { planName: title ? clean(title.textContent, 120) : null, renewalText };
  }

  function alreadySent(key) {
    try {
      const prev = JSON.parse(sessionStorage.getItem(STORE_KEY) || 'null');
      return prev && prev.key === key && Date.now() - prev.at < RESEND_UNCHANGED_MS;
    } catch {
      return false;
    }
  }

  function remember(key) {
    try { sessionStorage.setItem(STORE_KEY, JSON.stringify({ key, at: Date.now() })); } catch {}
  }

  function forget() {
    try { sessionStorage.removeItem(STORE_KEY); } catch {}
  }

  function trySend() {
    if (sent) return true;
    const found = read();
    if (!found) return false;
    sent = true;
    const key = JSON.stringify(found);
    if (alreadySent(key)) return true;
    remember(key);
    try {
      chrome.runtime.sendMessage({
        type: 'ENVATO_SYNC_SUBSCRIPTION',
        hostname: location.hostname,
        pageUrl: location.origin + location.pathname,
        planName: found.planName,
        renewalText: found.renewalText,
        fieldNames: ['planName', 'renewalText'],
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          forget();                                        // try again next time the page loads
          console.warn('[RMW Envato] subscription sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Envato] subscription synced', {
          changed: result.changed, applied: result.applied, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
    return true;
  }

  function start() {
    if (trySend()) return;
    const observer = new MutationObserver(() => { if (trySend()) observer.disconnect(); });
    observer.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
    window.setTimeout(() => observer.disconnect(), WATCH_MS);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
