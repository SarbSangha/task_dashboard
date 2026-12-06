const memCache = new Map()
const CACHEABLE_ROUTES = [
  { prefix: '/api/tasks/all', namespace: 'tasks_all', ttl: 60 },
  { prefix: '/api/tasks/assets', namespace: 'tasks_assets', ttl: 90 },
  { prefix: '/api/auth/departments', namespace: 'auth_departments', ttl: 300 },
  { prefix: '/api/groups/users', namespace: 'group_users', ttl: 120 },
  { prefix: '/api/tasks/inbox/unread-count', namespace: 'tasks_unread', ttl: 30 },
]

function splitCsv(value) {
  return `${value || ''}`
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function isAllowedOrigin(origin, env) {
  if (!origin) return false

  const configuredOrigins = [
    ...splitCsv(env.FRONTEND_URL),
    ...splitCsv(env.CORS_ORIGINS),
  ]
  if (configuredOrigins.includes(origin)) {
    return true
  }

  // SEC-044: exact configured origins only. Credentialed CORS for "any
  // *.workers.dev / *.onrender.com / 192.168.*" let any page on those free
  // hosts call the API through this worker as the signed-in user. Local
  // development origins only when explicitly enabled.
  if (`${env.ALLOW_LOCALHOST_ORIGINS || ''}`.toLowerCase() === 'true') {
    try {
      const host = (new URL(origin).hostname || '').toLowerCase()
      return host === 'localhost' || host === '127.0.0.1'
    } catch {
      return false
    }
  }
  return false
}

function applyCorsHeaders(headers, request, env) {
  const nextHeaders = new Headers(headers || {})
  const origin = request.headers.get('Origin')

  if (!origin || !isAllowedOrigin(origin, env)) {
    return nextHeaders
  }

  nextHeaders.set('Access-Control-Allow-Origin', origin)
  nextHeaders.set('Access-Control-Allow-Credentials', 'true')
  nextHeaders.set('Access-Control-Allow-Methods', 'GET,POST,PUT,PATCH,DELETE,OPTIONS')
  nextHeaders.set(
    'Access-Control-Allow-Headers',
    request.headers.get('Access-Control-Request-Headers') || 'Content-Type, X-Session-Id',
  )
  nextHeaders.set('Access-Control-Expose-Headers', 'Set-Cookie, X-Cache')
  nextHeaders.append('Vary', 'Origin')

  return nextHeaders
}

function withCors(response, request, env) {
  const headers = applyCorsHeaders(response.headers, request, env)
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  })
}

function handleCorsPreflight(request, env) {
  const headers = applyCorsHeaders({}, request, env)
  if (!headers.has('Access-Control-Allow-Origin')) {
    return new Response(null, { status: 403 })
  }
  return new Response(null, { status: 204, headers })
}

function isSpaNavigationRequest(request, url) {
  if (request.method !== 'GET' && request.method !== 'HEAD') return false
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/edge/')) return false
  if (url.pathname.includes('.')) return false
  const accept = request.headers.get('Accept') || ''
  return accept.includes('text/html') || accept.includes('*/*')
}

async function fetchAssetOrSpaFallback(request, env, url) {
  const assetResponse = await env.ASSETS.fetch(request)
  if (assetResponse.status !== 404 || !isSpaNavigationRequest(request, url)) {
    return assetResponse
  }

  const indexUrl = new URL('/index.html', url.origin)
  const indexRequest = new Request(indexUrl.toString(), request)
  return env.ASSETS.fetch(indexRequest)
}

function json(data, init = {}) {
  const headers = new Headers(init.headers || {})
  if (!headers.has('content-type')) {
    headers.set('content-type', 'application/json; charset=utf-8')
  }

  return new Response(JSON.stringify(data), {
    ...init,
    headers,
  })
}

function getRouteConfig(pathname) {
  return CACHEABLE_ROUTES.find((route) => pathname.startsWith(route.prefix)) || null
}

function isOriginProxyPath(pathname) {
  return pathname.startsWith('/api/')
    || pathname === '/upload'
    || pathname.startsWith('/upload/')
}

function getSessionValue(request) {
  return getSessionCredential(request).value
}

// Round 11 (SEC-R11-B6-01 / SEC-R11-B6-07): the ONE credential this request is cached under,
// and where it came from. Two session_id cookies are ambiguous (the cache used the first, the
// origin's /api/auth/me the last - a revoked token's copy was served on someone else's valid
// session), so such a request is never served from the cache.
function getSessionCredential(request) {
  const sessionHeader = request.headers.get('X-Session-Id')
  if (sessionHeader) return { value: sessionHeader, source: 'header', ambiguous: false }

  const cookieHeader = request.headers.get('cookie') || ''
  const matches = [...cookieHeader.matchAll(/(?:^|;\s*)session_id=([^;]+)/g)]
  if (matches.length) {
    let value = matches[0][1]
    try {
      value = decodeURIComponent(value)
    } catch {
      // keep the raw value
    }
    return { value, source: 'cookie', ambiguous: matches.length > 1 }
  }

  return { value: 'public', source: 'none', ambiguous: false }
}

async function hashText(value) {
  const data = new TextEncoder().encode(value)
  const digest = await crypto.subtle.digest('SHA-256', data)
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('')
    .slice(0, 20)
}

async function buildCacheKey(url, request, route, env) {
  // Round 9 (SEC-B6-22): bound to the browser too (the server's session fingerprint
  // uses the User-Agent) - a replayed token from another browser no longer gets a
  // cached copy of this user's data.
  const sessionHash = await hashText(`${getSessionValue(request)}|${request.headers.get('user-agent') || ''}`)
  const version = await getNamespaceVersion(env, route.namespace)
  return `${route.namespace}:v${version}:${url.pathname}${url.search}:${sessionHash}`
}

// Round 11 (BUG-R11-B6-05): a purge bumps the namespace's version (one KV write per prefix)
// instead of listing and deleting every per-session key one by one - that ran past the
// per-invocation KV limit under normal load, failed half way and left stale copies, and only
// cleared the memory cache of the one isolate that got the purge. Keys carry the version, so
// older copies are simply never read again (and expire by their TTL); every isolate re-reads
// the version at most every NAMESPACE_VERSION_TTL_MS.
const NAMESPACE_VERSION_TTL_MS = 5_000
const namespaceVersions = new Map()

async function getNamespaceVersion(env, namespace) {
  const now = Date.now()
  const cached = namespaceVersions.get(namespace)
  if (cached && now - cached.at < NAMESPACE_VERSION_TTL_MS) return cached.version
  let version = cached?.version || '0'
  if (env?.DASHBOARD_KV) {
    try {
      version = (await env.DASHBOARD_KV.get(`ver:${namespace}`, { type: 'text' })) || '0'
    } catch {
      // keep the last known version
    }
  }
  namespaceVersions.set(namespace, { version, at: now })
  return version
}

function buildOriginRequest(request, env, url) {
  const originUrl = new URL(url.pathname + url.search, env.FASTAPI_URL)
  return new Request(originUrl.toString(), request)
}

function setCacheHeaders(headers, cacheStatus, ttl) {
  const nextHeaders = new Headers(headers || {})
  nextHeaders.set('X-Cache', cacheStatus)
  // SEC-044: these responses are per user (the cache key includes the session
  // hash), so no shared/browser-proxy cache may store them: private only.
  nextHeaders.set('Cache-Control', `private, max-age=${Math.min(ttl, 30)}`)
  nextHeaders.append('Vary', 'Cookie, X-Session-Id')
  return nextHeaders
}

// Round 9 (LEAK-B6-05): the map was unbounded - every (session x full URL) kept its
// whole JSON body until that exact key was read again. Bounded, swept, size-capped.
const MEM_CACHE_MAX_ENTRIES = 500
const MEM_CACHE_MAX_BODY_CHARS = 512 * 1024

function writeMemCache(key, data, ttl, status = 200, bodyChars = 0) {
  // bodyChars: the JSON text length (callers hold parsed objects, so the old
  // typeof-string check never fired - verifier, 2026-11-30).
  if (bodyChars > MEM_CACHE_MAX_BODY_CHARS) return
  const now = Date.now()
  for (const [k, entry] of memCache) {
    if (entry.exp <= now) memCache.delete(k)
  }
  memCache.delete(key) // re-insert at the end (newest)
  while (memCache.size >= MEM_CACHE_MAX_ENTRIES) {
    memCache.delete(memCache.keys().next().value)
  }
  memCache.set(key, {
    data,
    status,
    exp: now + Math.min(ttl * 1000, 30_000),
  })
}

function readMemCache(key) {
  const cached = memCache.get(key)
  if (!cached) return null
  if (cached.exp <= Date.now()) {
    memCache.delete(key)
    return null
  }
  return cached
}

async function proxyToOrigin(request, env, url) {
  return fetch(buildOriginRequest(request, env, url))
}

async function cacheOriginJson(request, env, url, route, cacheKey) {
  const response = await proxyToOrigin(request, env, url)
  if (!response.ok) {
    return response
  }

  const contentType = response.headers.get('content-type') || ''
  if (!contentType.includes('application/json')) {
    return response
  }

  const text = await response.text()
  const data = JSON.parse(text)
  const ttl = route.ttl

  if (env.DASHBOARD_KV) {
    try {
      // Round 9 (SEC-B6-22): per-user copies live at most 60 s in KV (KV's minimum) -
      // was up to 300 s, served after logout / deactivation to a replayed token.
      await env.DASHBOARD_KV.put(cacheKey, text, {
        expirationTtl: Math.min(Math.max(ttl, 60), 60),
      })
    } catch (error) {
      console.warn('KV cache write failed:', error)
    }
  }
  writeMemCache(cacheKey, data, ttl, response.status, text.length)

  return json(data, {
    status: response.status,
    headers: setCacheHeaders(response.headers, 'MISS', ttl),
  })
}

// Round 10 (SEC-B6-22): a cached per-user copy is only served while the session is
// still good. Cache hits used to be answered from the session hash alone, so after a
// logout / revoke / deactivation a replayed token kept reading cached data for up to
// 60 s. Before a hit the worker asks the origin (/api/auth/me, the same cookie /
// header / User-Agent) at most once per SESSION_CHECK_MS per session; a 401/403 drops
// the copy and returns the refusal. An origin that is busy or down (5xx / network
// error) does not block the cache - only a definite "not signed in" does.
//
// Round 11:
// * SEC-R11-B6-01 / SEC-R11-B6-07: the check sends ONLY the credential the cache entry is keyed
//   on (X-Session-Id or a single session_id cookie) plus the User-Agent - never the caller's
//   own Cookie header, which let a second session cookie or an oversized cookie decide the
//   answer. And it fails CLOSED: only a 2xx confirms the session; 401 / 403 is passed back;
//   any other answer means "no cached copy" (the request goes to the origin as usual).
// * BUG-R11-B6-01: the check has a timeout, and an origin that is down or overloaded (5xx /
//   timeout) is remembered for SESSION_FAIL_BACKOFF_MS per session instead of being asked again
//   on every hit. During such a brown-out a session confirmed within SESSION_GRACE_MS keeps
//   getting its cached copy - the cache shields the origin exactly when it is struggling.
const SESSION_CHECK_MS = 10_000
const SESSION_CHECK_TIMEOUT_MS = 2_500
const SESSION_FAIL_BACKOFF_MS = 10_000
const SESSION_GRACE_MS = 5 * 60_000
const SESSION_CHECK_MAX_ENTRIES = 1000
const sessionCheckedAt = new Map()   // sessionHash -> { okAt, failAt }

function rememberSessionCheck(sessionHash, patch) {
  const entry = { ...(sessionCheckedAt.get(sessionHash) || {}), ...patch }
  sessionCheckedAt.delete(sessionHash) // re-insert as newest
  while (sessionCheckedAt.size >= SESSION_CHECK_MAX_ENTRIES) {
    sessionCheckedAt.delete(sessionCheckedAt.keys().next().value)
  }
  sessionCheckedAt.set(sessionHash, entry)
}

async function sessionStillValid(request, env, url, sessionHash) {
  const credential = getSessionCredential(request)
  if (credential.ambiguous || credential.source === 'none') return { ok: false }
  const now = Date.now()
  const entry = sessionCheckedAt.get(sessionHash) || {}
  if (entry.okAt && now - entry.okAt < SESSION_CHECK_MS) return { ok: true }
  const lastGood = Math.max(Number(entry.okAt || 0), Number(entry.servedAt || 0))
  const withinGrace = Boolean(lastGood && now - lastGood < SESSION_GRACE_MS)
  if (entry.failAt && now - entry.failAt < SESSION_FAIL_BACKOFF_MS) return { ok: withinGrace }

  let response
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), SESSION_CHECK_TIMEOUT_MS)
  try {
    const meUrl = new URL('/api/auth/me', env.FASTAPI_URL)
    const headers = new Headers()
    if (credential.source === 'header') headers.set('x-session-id', credential.value)
    else headers.set('cookie', `session_id=${encodeURIComponent(credential.value)}`)
    const userAgent = request.headers.get('user-agent')
    if (userAgent) headers.set('user-agent', userAgent.slice(0, 512))
    response = await fetch(meUrl.toString(), { method: 'GET', headers, signal: controller.signal })
  } catch {
    rememberSessionCheck(sessionHash, { failAt: now }) // origin unreachable / too slow
    return { ok: withinGrace }
  } finally {
    clearTimeout(timer)
  }
  if (response.status === 401 || response.status === 403) {
    sessionCheckedAt.delete(sessionHash)
    return { ok: false, response }
  }
  if (response.ok) {
    rememberSessionCheck(sessionHash, { okAt: now, failAt: 0 })
    return { ok: true }
  }
  if (response.status >= 500) {
    rememberSessionCheck(sessionHash, { failAt: now })
    return { ok: withinGrace }
  }
  return { ok: false } // any other answer is not a confirmation
}

async function refuseCachedCopy(env, cacheKey, refusal) {
  memCache.delete(cacheKey)
  if (env.DASHBOARD_KV) {
    try {
      await env.DASHBOARD_KV.delete(cacheKey)
    } catch {
      // the copy expires on its own within 60 s
    }
  }
  const body = await refusal.text().catch(() => '')
  return new Response(body || JSON.stringify({ detail: 'Not authenticated' }), {
    status: refusal.status,
    headers: { 'content-type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' },
  })
}

async function handleCachedGet(request, env, url, route) {
  // Round 11 (SEC-R11-B6-01): an ambiguous session (two session_id cookies) is never served
  // from - or written to - the cache.
  if (getSessionCredential(request).ambiguous) return proxyToOrigin(request, env, url)
  const cacheKey = await buildCacheKey(url, request, route, env)
  const sessionHash = cacheKey.slice(cacheKey.lastIndexOf(':') + 1)
  const hasSession = getSessionValue(request) !== 'public'
  const mem = readMemCache(cacheKey)
  if (mem && hasSession) {
    const check = await sessionStillValid(request, env, url, sessionHash)
    if (!check.ok) {
      if (check.response) return refuseCachedCopy(env, cacheKey, check.response)
      return cacheOriginJson(request, env, url, route, cacheKey)   // not confirmed: ask the origin
    }
  }
  if (mem) {
    return json(mem.data, {
      status: mem.status,
      headers: setCacheHeaders({}, 'HIT-MEM', route.ttl),
    })
  }

  if (env.DASHBOARD_KV) {
    try {
      const kvText = await env.DASHBOARD_KV.get(cacheKey, { type: 'text' })
      const kvData = kvText ? JSON.parse(kvText) : null
      if (kvData && hasSession) {
        const check = await sessionStillValid(request, env, url, sessionHash)
        if (!check.ok) {
          if (check.response) return refuseCachedCopy(env, cacheKey, check.response)
          return cacheOriginJson(request, env, url, route, cacheKey)
        }
      }
      if (kvData) {
        writeMemCache(cacheKey, kvData, route.ttl, 200, kvText.length)
        return json(kvData, {
          status: 200,
          headers: setCacheHeaders({}, 'HIT-KV', route.ttl),
        })
      }
    } catch (error) {
      console.warn('KV cache read failed:', error)
    }
  }

  const fresh = await cacheOriginJson(request, env, url, route, cacheKey)
  // The origin just answered this authenticated route for this session, so through a later
  // brown-out its copy may still be served (within SESSION_GRACE_MS); a normal hit still checks.
  if (hasSession && fresh.status >= 200 && fresh.status < 300) {
    rememberSessionCheck(sessionHash, { servedAt: Date.now() })   // grace only, not the 10 s trust
  }
  return fresh
}

// Constant-time compare (SEC-044): hash both, then timingSafeEqual on equal-length digests.
async function secretsMatch(given, expected) {
  const enc = new TextEncoder()
  const [a, b] = await Promise.all([
    crypto.subtle.digest('SHA-256', enc.encode(given)),
    crypto.subtle.digest('SHA-256', enc.encode(expected)),
  ])
  if (crypto.subtle.timingSafeEqual) return crypto.subtle.timingSafeEqual(a, b)
  const x = new Uint8Array(a)
  const y = new Uint8Array(b)
  let diff = 0
  for (let i = 0; i < x.length; i += 1) diff |= x[i] ^ y[i]
  return diff === 0
}

async function handlePurge(request, env) {
  const secret = request.headers.get('X-Purge-Secret')
  if (!secret || !env.PURGE_SECRET || !(await secretsMatch(secret, env.PURGE_SECRET))) {
    return json({ success: false, message: 'Unauthorized' }, { status: 401 })
  }

  const payload = await request.json().catch(() => ({}))
  const patterns = Array.isArray(payload?.patterns)
    ? payload.patterns.map((pattern) => `${pattern || ''}`.trim()).filter(Boolean)
    : []

  // Round 11 (BUG-R11-B6-05): one version bump per namespace (see getNamespaceVersion).
  const namespaces = [...new Set(patterns.map((pattern) => pattern.replace(/:+$/, '')).filter(Boolean))]
  const version = `${Date.now()}`
  let bumped = 0
  for (const namespace of namespaces) {
    if (env.DASHBOARD_KV) {
      try {
        await env.DASHBOARD_KV.put(`ver:${namespace}`, version)
        bumped += 1
      } catch (error) {
        console.warn('KV version bump failed:', namespace, error)
      }
    }
    namespaceVersions.set(namespace, { version, at: Date.now() })
  }

  for (const key of Array.from(memCache.keys())) {
    if (namespaces.some((namespace) => key.startsWith(`${namespace}:`))) {
      memCache.delete(key)
    }
  }

  return json({
    success: true,
    bumped,
    patterns,
  })
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url)
    try {
      const isWebSocketUpgrade = request.headers.get('Upgrade') === 'websocket'
      const isProxyPath = isOriginProxyPath(url.pathname)
      const route = getRouteConfig(url.pathname)

      if (request.method === 'OPTIONS' && (isProxyPath || url.pathname.startsWith('/edge/') || url.pathname === '/purge')) {
        return handleCorsPreflight(request, env)
      }

      if (url.pathname === '/edge/health') {
        return withCors(json({
          ok: true,
          route: '/edge/health',
          fastapiUrl: env.FASTAPI_URL || null,
          hyperdriveBound: Boolean(env.HYPERDRIVE),
          kvBound: Boolean(env.DASHBOARD_KV),
          timestamp: new Date().toISOString(),
        }), request, env)
      }

      if ((url.pathname === '/edge/purge' || url.pathname === '/purge') && request.method === 'POST') {
        return withCors(await handlePurge(request, env), request, env)
      }

      if (isProxyPath) {
        if (isWebSocketUpgrade) {
          return proxyToOrigin(request, env, url)
        }
        if (request.method === 'GET' && route) {
          return withCors(await handleCachedGet(request, env, url, route), request, env)
        }
        return withCors(await proxyToOrigin(request, env, url), request, env)
      }

      if (url.pathname.startsWith('/edge/')) {
        return withCors(json(
          {
            ok: false,
            message: 'Unknown edge route',
          },
          { status: 404 },
        ), request, env)
      }

      if (env.ASSETS) {
        return fetchAssetOrSpaFallback(request, env, url)
      }

      return new Response('Not found', { status: 404 })
    } catch (error) {
      console.error('Worker request failed:', error)
      return withCors(json(
        {
          ok: false,
          message: 'Worker request failed',
        },
        { status: 500 },
      ), request, env)
    }
  },
}
