import { defineConfig, loadEnv } from 'vite'
import process from 'node:process'
import react from '@vitejs/plugin-react'

// SEC-047: Content-Security-Policy for the built dashboard. It goes in as a
// <meta> tag so it applies on every host that serves dist/ (Render static
// site, the API's own dist/ fallback, Cloudflare). Build only: the dev server
// needs an inline script for React hot reload.
//
// What it blocks: injected <script> tags, inline scripts and handlers, eval,
// plugins (<object>/<embed>), <base> hijacking and form posts to other sites.
// Images, media, iframes and fetches stay open to https: - uploads go straight
// to storage URLs and previews load generated outputs from many tool hosts.
function contentSecurityPolicy(apiUrl) {
  let apiOrigins = ''
  try {
    const origin = new URL(apiUrl).origin
    apiOrigins = `${origin} ${origin.replace(/^http/i, 'ws')}`
  } catch {
    // no / invalid VITE_API_URL: same-origin + https: below still apply
  }
  return [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' data: https://fonts.gstatic.com",
    "img-src 'self' data: blob: https:",
    "media-src 'self' data: blob: https:",
    "frame-src 'self' blob: https:",
    `connect-src 'self' ${apiOrigins} https: wss:`.replace(/\s+/g, ' '),
    "worker-src 'self'",
    "manifest-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join('; ')
}

function cspPlugin(apiUrl) {
  return {
    name: 'rmw-content-security-policy',
    apply: 'build',
    transformIndexHtml(html) {
      const meta = `<meta http-equiv="Content-Security-Policy" content="${contentSecurityPolicy(apiUrl)}" />`
      const placeholder = /<!--rmw-csp[\s\S]*?-->/
      if (!placeholder.test(html)) throw new Error('index.html lost its <!--rmw-csp--> placeholder')
      return html.replace(placeholder, meta)
    },
  }
}

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [react(), cspPlugin(env.VITE_API_URL || 'http://localhost:8000')],
  }
})
