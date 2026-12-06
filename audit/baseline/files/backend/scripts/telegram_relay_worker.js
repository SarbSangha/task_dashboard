// Telegram Bot API relay for RMW eye alerts - a Cloudflare Worker (free plan).
//
// Use it when Telegram throttles or blocks the backend's own internet address
// (e.g. an office/ISP connection shared by many users). The backend then calls
// this Worker, and Cloudflare calls Telegram from its own network.
//
// Setup (about 5 minutes):
//   1. dash.cloudflare.com -> Workers & Pages -> Create -> Create Worker.
//   2. Name it (e.g. rmw-telegram-relay) -> Deploy -> Edit code.
//   3. Replace the code with this file -> Deploy.
//   4. In backend/.env:  TELEGRAM_API_BASE=https://rmw-telegram-relay.<your-subdomain>.workers.dev
//   5. Restart the backend, then use "Diagnose connection" in Tool Renewals -> Telegram alerts.
//
// It only forwards Bot API calls (/bot<token>/<method>) to api.telegram.org and
// keeps nothing. The bot token passes through your own Cloudflare account, so
// only use a Worker on an account your team controls.

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (!/^\/bot\d+:[A-Za-z0-9_-]+\/[A-Za-z]+$/.test(url.pathname)) {
      return new Response('Not found', { status: 404 });
    }
    if (request.method !== 'POST' && request.method !== 'GET') {
      return new Response('Method not allowed', { status: 405 });
    }
    const upstream = await fetch(`https://api.telegram.org${url.pathname}${url.search}`, {
      method: request.method,
      headers: { 'content-type': request.headers.get('content-type') || 'application/json' },
      body: request.method === 'POST' ? await request.text() : undefined,
    });
    return new Response(upstream.body, {
      status: upstream.status,
      headers: { 'content-type': upstream.headers.get('content-type') || 'application/json' },
    });
  },
};
