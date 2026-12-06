// Splice subscription (plan, price, billing period, status) -> dashboard Tool
// Renewals (isolated world, splice.com). Seen live 2026-11-25 on Settings ->
// Plans (/profile/plans, a SvelteKit page - reached by full load or in-app
// navigation), one card per plan:
//   div.card-row > ... span "Sounds+" | span.badge "Canceled" |
//     div.card-details "$129.99/yr" | div.card-info "Canceled on November 19, 2026"
// Only those four texts per card are sent (as SPLICE_SYNC_SUBSCRIPTION,
// background-splice-subscription.js); the backend parses them
// (utils/tool_subscription.py parse_splice_subscription). Never the payment
// method, billing history, name or anything else on the page.
(function installRmwSpliceSubscriptionReader() {
  if (window !== window.top || window.__rmwSpliceSubscriptionReader) return;
  window.__rmwSpliceSubscriptionReader = true;

  const RESEND_UNCHANGED_MS = 30 * 60 * 1000;
  const STORE_KEY = 'rmwSpliceSubscriptionSent';
  const PLANS_PATH_RE = /^\/profile\/plans\/?$/i;
  const PRICE_RE = /^\s*(?:[$€£₹]|US\$|A\$)?\s*[\d][\d,]*(?:\.\d{1,2})?\s*(?:[A-Z]{3})?\s*\/\s*(?:yr|year|annually|mo|month|qtr|quarter)\b/i;
  let lastKey = null;
  let timer = 0;

  const clean = (value, limit = 120) => `${value || ''}`.replace(/\s+/g, ' ').trim().slice(0, limit);
  const leaves = (root) => [...root.querySelectorAll('*')].filter((el) => !el.children.length && clean(el.textContent));

  function cardFor(priceEl) {
    const row = priceEl.closest('.card-row');
    if (row) return row;
    let node = priceEl;
    for (let i = 0; node && i < 6; i += 1, node = node.parentElement) {
      if (node.querySelector('a, button') && leaves(node).length <= 12) return node;
    }
    return priceEl.parentElement;
  }

  function readCards() {
    const prices = leaves(document.body || document.documentElement).filter((el) => PRICE_RE.test(el.textContent || ''));
    const seen = new Set();
    const cards = [];
    for (const priceEl of prices) {
      const card = cardFor(priceEl);
      if (!card || seen.has(card)) continue;
      seen.add(card);
      const texts = leaves(card).filter((el) => el.tagName !== 'A' && el.tagName !== 'BUTTON');
      const badge = card.querySelector('.badge');
      const infoEl = card.querySelector('.card-info')
        || texts.find((el) => el !== priceEl && /\b\d{4}\b/.test(el.textContent || ''));
      const nameEl = texts.find((el) => el !== priceEl && el !== badge && el !== infoEl);
      cards.push({
        name: clean(nameEl && nameEl.textContent, 80),
        status: clean(badge && badge.textContent, 40),
        price: clean(priceEl.textContent, 40),
        info: clean(infoEl && infoEl.textContent, 160),
      });
      if (cards.length >= 10) break;
    }
    return cards;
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

  function check() {
    timer = 0;
    if (!PLANS_PATH_RE.test(location.pathname)) return;
    const cards = readCards();
    if (!cards.length) return;
    const key = JSON.stringify(cards);
    if (key === lastKey || alreadySent(key)) return;
    lastKey = key;
    remember(key);
    try {
      chrome.runtime.sendMessage({
        type: 'SPLICE_SYNC_SUBSCRIPTION',
        hostname: location.hostname,
        pageUrl: location.origin + location.pathname,
        cards,
        fieldNames: ['name', 'status', 'price', 'info'],
      }, (result) => {
        if (chrome.runtime.lastError || !result?.ok) {
          lastKey = null;
          forget();                                        // try again next time the page shows it
          console.warn('[RMW Splice] subscription sync failed', chrome.runtime.lastError?.message || result?.error);
          return;
        }
        console.debug('[RMW Splice] subscription synced', {
          changed: result.changed, applied: result.applied, skipped: result.skipped,
        });
      });
    } catch {
      // extension reloaded: this page's script is orphaned until the page reloads
    }
  }

  function schedule() {
    if (timer) return;
    timer = window.setTimeout(check, 800);           // let the card finish rendering
  }

  // In-app navigation (Billing -> Plans) re-renders without a page load.
  const observer = new MutationObserver(() => { if (PLANS_PATH_RE.test(location.pathname)) schedule(); });
  observer.observe(document.documentElement, { childList: true, subtree: true });
  schedule();
})();
