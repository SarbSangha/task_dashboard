// Round 11 (REL-R11-A-03): deploys no longer cut work off mid-way, and can run with no outage.
//
// 1. Graceful stop (always): uvicorn gets GRACEFUL_SHUTDOWN_SECONDS (60) to finish the requests
//    it is serving - an OTP wait polls the mailbox for up to 60 s, exports and uploads take a
//    while - and pm2 waits kill_timeout (70 s) before it kills. pm2's default was 1.6 s, so every
//    `pm2 reload` killed uploads, OTP waits, exports and background runs half way.
// 2. Rolling restart (opt-in, BACKEND_ROLLING=1): a second copy, `backend-b`, on port 8001. With
//    nginx balancing BOTH ports (upstream { server 127.0.0.1:8000; server 127.0.0.1:8001; }),
//    `pm2 reload backend && pm2 reload backend-b` restarts one copy at a time, so nginx always
//    has one answering - no 502 window during a deploy. Without the nginx change leave it off
//    (one copy on 8000, exactly as before). Background jobs already take a database lease, so
//    two copies never run the same job twice.
//
// SEC-B6-25: the backend binds 127.0.0.1 - only nginx on this machine can reach it. Server
// checks passed 2026-12-06: nginx proxy_pass is http://127.0.0.1:8000, the Cloudflare worker's
// FASTAPI_URL is an https domain (and nothing routes API traffic through the worker), and
// port 8000 was already firewalled from outside. Rollback without a deploy:
// BACKEND_HOST=0.0.0.0 pm2 startOrReload backend/ecosystem.config.cjs --update-env

const GRACEFUL_SHUTDOWN_SECONDS = Number(process.env.GRACEFUL_SHUTDOWN_SECONDS || 60);

const sharedEnv = {
  PYTHONUNBUFFERED: '1',
  // Per worker. Postgres allows 100 connections in total (3 reserved):
  // 2 workers x 25 = 50 leaves room for local dev backends on the SSH
  // tunnel, scripts and psql. 20 + 20 (80) plus one dev backend (30)
  // went over the limit.
  DB_POOL_SIZE: '15',
  DB_MAX_OVERFLOW: '10',
  DB_POOL_TIMEOUT: '5',
  DB_POOL_RECYCLE: '1800',
  SLOW_REQUEST_LOG_MS: '3000',
  LOGIN_RATE_LIMIT_ATTEMPTS: '5',
  LOGIN_RATE_LIMIT_WINDOW_SECONDS: '60',
  AUTH_RESPONSE_CACHE_TTL_SECONDS: '10',
  AUTH_CLEANUP_INTERVAL_SECONDS: '3600',
  NOTIFICATION_QUEUE_MAX_SIZE: '1000',
  NOTIFICATION_QUEUE_WORKERS: '2',
  WEB_CONCURRENCY: process.env.WEB_CONCURRENCY || '2',
};

const rolling = ['1', 'true', 'yes', 'on'].includes(`${process.env.BACKEND_ROLLING || ''}`.toLowerCase());

// With two copies each runs half the workers, so the total (and the DB connections) stay the same.
const workersPerCopy = rolling
  ? String(Math.max(1, Math.ceil(Number(process.env.WEB_CONCURRENCY || 2) / 2)))
  : (process.env.WEB_CONCURRENCY || '2');

const backendApp = (name, port) => ({
  name,
  cwd: __dirname,
  script: 'venv/bin/python3',
  args: [
    '-m',
    'uvicorn',
    'main:app',
    '--host',
    process.env.BACKEND_HOST || '127.0.0.1',
    '--port',
    String(port),
    '--workers',
    workersPerCopy,
    '--timeout-graceful-shutdown',
    String(GRACEFUL_SHUTDOWN_SECONDS),
  ],
  interpreter: 'none',
  autorestart: true,
  watch: false,
  time: true,
  merge_logs: true,
  // pm2 sends SIGINT, then waits this long before SIGKILL (default 1600 ms).
  kill_timeout: (GRACEFUL_SHUTDOWN_SECONDS + 10) * 1000,
  env: { ...sharedEnv, WEB_CONCURRENCY: workersPerCopy },
});

module.exports = {
  apps: rolling
    ? [backendApp('backend', 8000), backendApp('backend-b', 8001)]
    : [backendApp('backend', 8000)],
};
