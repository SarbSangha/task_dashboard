// Round 10 (SEC-B6-22): a cached per-user copy is served only while the session is good.
// Run: node cloudflare/worker_session_check.test.mjs   (no network: origin and KV are fakes)
import assert from 'node:assert/strict'
import worker from './worker.js'

let sessionValid = true
let originDown = false
const calls = { me: 0, tasks: 0 }

globalThis.fetch = async (input) => {
  const url = typeof input === 'string' ? input : input.url
  if (originDown) throw new Error('origin unreachable')
  if (url.includes('/api/auth/me')) {
    calls.me += 1
    return new Response(JSON.stringify(sessionValid ? { success: true } : { detail: 'Session revoked' }), {
      status: sessionValid ? 200 : 401,
      headers: { 'content-type': 'application/json' },
    })
  }
  calls.tasks += 1
  return new Response(JSON.stringify({ tasks: ['secret task'] }), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
}

const kv = new Map()
const env = {
  FASTAPI_URL: 'https://origin.example',
  DASHBOARD_KV: {
    get: async (k) => kv.get(k) ?? null,
    put: async (k, v) => { kv.set(k, v) },
    delete: async (k) => { kv.delete(k) },
    list: async () => ({ keys: [], list_complete: true }),
  },
}
const get = (session, ua = 'UA-1') => worker.fetch(new Request('https://dash.example/api/tasks/all', {
  headers: { 'X-Session-Id': session, 'user-agent': ua },
}), env)

// 1. first request fills the cache from the origin
let r = await get('tok-A')
assert.equal(r.status, 200)
assert.equal(r.headers.get('X-Cache'), 'MISS')
assert.equal(calls.tasks, 1)

// 2. a cache hit checks the session once, then trusts it for 10 s
r = await get('tok-A')
assert.equal(r.headers.get('X-Cache'), 'HIT-MEM')
assert.equal(calls.me, 1)
r = await get('tok-A')
assert.equal(r.headers.get('X-Cache'), 'HIT-MEM')
assert.equal(calls.me, 1, 'second hit within 10 s does not re-check')
assert.equal(calls.tasks, 1, 'hits never reach the heavy origin route')
console.log('ok  cache hits are served after one session check per 10 s')

// 3. after logout / revoke, a replayed token gets 401 and the copy is dropped
const r2 = await get('tok-B')
assert.equal(r2.status, 200) // fill tok-B's copy (MISS, no check needed)
const kvBefore = kv.size
sessionValid = false
r = await get('tok-B')
assert.equal(r.status, 401, 'revoked session: no cached data')
assert.equal(r.headers.get('X-Cache'), null)
assert.equal(kv.size, kvBefore - 1, "the refused session's KV copy is deleted")
const before = calls.tasks
sessionValid = true
r = await get('tok-B')
assert.equal(r.headers.get('X-Cache'), 'MISS', 'the refused copy was deleted, the next request refetches')
assert.equal(calls.tasks, before + 1)
console.log('ok  a logged-out / revoked session is refused instead of served from cache')

// 4. origin down: cached copy still served (only a definite 401/403 refuses)
await get('tok-C') // MISS fills
originDown = true
r = await get('tok-C')
assert.equal(r.status, 200)
assert.equal(r.headers.get('X-Cache'), 'HIT-MEM')
originDown = false
console.log('ok  an unreachable origin does not block the cache')

// 5. no session (public route use) is not checked
const pub = await worker.fetch(new Request('https://dash.example/api/auth/departments'), env)
assert.equal(pub.status, 200)
const meBefore = calls.me
const pub2 = await worker.fetch(new Request('https://dash.example/api/auth/departments'), env)
assert.equal(pub2.headers.get('X-Cache'), 'HIT-MEM')
assert.equal(calls.me, meBefore, 'public hits need no session check')
console.log('ok  public (no session) cache hits are unchanged')

// ---- Round 11 -------------------------------------------------------------------------------
// The fake origin records the headers of each /api/auth/me check and can answer other codes.
let meHeaders = null
let meStatus = null      // null = normal (200 / 401 by sessionValid)
let meHang = false
const baseFetch = globalThis.fetch
globalThis.fetch = async (input, init = {}) => {
  const url = typeof input === 'string' ? input : input.url
  if (url.includes('/api/auth/me')) {
    meHeaders = new Headers(init.headers || {})
    if (meHang) {
      return new Promise((_, reject) => init.signal?.addEventListener('abort', () => reject(new Error('aborted'))))
    }
    if (meStatus) {
      calls.me += 1
      return new Response('{}', { status: meStatus, headers: { 'content-type': 'application/json' } })
    }
  }
  return baseFetch(input, init)
}
const getCookie = (cookie, ua = 'UA-9') => worker.fetch(new Request('https://dash.example/api/tasks/all', {
  headers: { cookie, 'user-agent': ua },
}), env)

// SEC-R11-B6-01: two session_id cookies are never served from (or written to) the cache
await getCookie('session_id=tok-D')                 // fill tok-D's copy
r = await getCookie('session_id=tok-D; session_id=tok-E')
assert.notEqual(r.headers.get('X-Cache'), 'HIT-MEM', 'an ambiguous session never gets a cached copy')
console.log('ok  SEC-R11-B6-01: duplicate session cookies bypass the cache')

// SEC-R11-B6-07: the check carries only the cached credential - not the caller's Cookie header
r = await getCookie('session_id=tok-D; pad=' + 'x'.repeat(9000))
assert.equal(meHeaders.get('cookie'), 'session_id=tok-D', 'only the session cookie is forwarded to /api/auth/me')
// and an answer that is not a 2xx / 401 / 403 / 5xx is not a confirmation
const tasksBefore = calls.tasks
meStatus = 400
r = await get('tok-F')                               // fill
r = await get('tok-F')                               // hit -> check answers 400
assert.notEqual(r.headers.get('X-Cache'), 'HIT-MEM', 'a 400 from the check is not a confirmation')
assert.ok(calls.tasks > tasksBefore + 1, 'the request went to the origin instead')
meStatus = null
console.log('ok  SEC-R11-B6-07: the check sends only the cached credential and fails closed')

// BUG-R11-B6-01: a hanging origin times out, is remembered, and a recently served session keeps its copy
meHang = true
await get('tok-G')                                    // fill (the origin route itself still answers)
const started = Date.now()
r = await get('tok-G')                                // check hangs -> timeout -> grace
assert.equal(r.headers.get('X-Cache'), 'HIT-MEM', 'brown-out: a recently served session keeps its cached copy')
assert.ok(Date.now() - started < 4000, 'the session check times out instead of waiting on the origin')
const t2 = Date.now()
r = await get('tok-G')
assert.equal(r.headers.get('X-Cache'), 'HIT-MEM')
assert.ok(Date.now() - t2 < 200, 'the failure is remembered - no second wait on the origin')
meHang = false
console.log('ok  BUG-R11-B6-01: the session check times out, backs off, and the cache shields a struggling origin')

// BUG-R11-B6-05: a purge is one version bump per namespace; old copies are never served again
await get('tok-H')                                    // fill
await get('tok-H')                                    // hit
const purge = await worker.fetch(new Request('https://dash.example/purge', {
  method: 'POST',
  headers: { 'X-Purge-Secret': 's3cret', 'content-type': 'application/json' },
  body: JSON.stringify({ patterns: ['tasks_all:', 'tasks_unread:'] }),
}), { ...env, PURGE_SECRET: 's3cret' })
const purgeBody = await purge.json()
assert.equal(purgeBody.bumped, 2, 'one KV write per namespace')
assert.ok(kv.get('ver:tasks_all'), 'the namespace version was bumped')
r = await get('tok-H')
assert.equal(r.headers.get('X-Cache'), 'MISS', 'the pre-purge copy is not served')
console.log('ok  BUG-R11-B6-05: purge bumps the namespace version instead of deleting keys one by one')

console.log('\nworker session-check tests passed')
