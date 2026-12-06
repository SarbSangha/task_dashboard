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
//   3b. Settings -> Variables -> add ALLOWED_BOT_ID = the number before ':' in your
//       bot token (round 9, SEC-B6-27: without it the relay refuses every call, so
//       nobody else can spend this Worker's free daily quota on their own bot).
//   4. In backend/.env:  TELEGRAM_API_BASE=https://rmw-telegram-relay.<your-subdomain>.workers.dev
//   5. Restart the backend, then use "Diagnose connection" in Tool Renewals -> Telegram alerts.
//
// It only forwards Bot API calls (/bot<token>/<method>) to api.telegram.org and
// keeps nothing. The bot token passes through your own Cloudflare account, so
// only use a Worker on an account your team controls.

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const match = /^\/bot(\d+):[A-Za-z0-9_-]+\/[A-Za-z]+$/.exec(url.pathname);
    if (!match) {
      return new Response('Not found', { status: 404 });
    }
    // Round 9 (SEC-B6-27): only our own bot - an open relay for any token let third
    // parties exhaust the free plan (100k requests/day) and silence our alerts.
    const allowedBotId = `${(env && env.ALLOWED_BOT_ID) || ''}`.trim();
    if (!allowedBotId) {
      return new Response('Relay not configured: set ALLOWED_BOT_ID', { status: 503 });
    }
    if (match[1] !== allowedBotId) {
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
