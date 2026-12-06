// Reads Cursor's local data (prompts + per-response tokens) and the account's
// usage events. Has no dependency on the VS Code API, so it can be tested in plain Node.
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');

// ---------- locating Cursor's database ----------

function defaultDbPath() {
  const home = os.homedir();
  switch (process.platform) {
    case 'win32':
      return path.join(process.env.APPDATA || path.join(home, 'AppData', 'Roaming'),
        'Cursor', 'User', 'globalStorage', 'state.vscdb');
    case 'darwin':
      return path.join(home, 'Library', 'Application Support', 'Cursor', 'User', 'globalStorage', 'state.vscdb');
    default:
      return path.join(process.env.XDG_CONFIG_HOME || path.join(home, '.config'),
        'Cursor', 'User', 'globalStorage', 'state.vscdb');
  }
}

// ---------- SQLite access (built-in node:sqlite first, sql.js fallback) ----------

// Round 11 (PERF-R11-A-02): the sql.js fallback loads the WHOLE file into memory. Cursor's
// state.vscdb grows with every conversation (multi-GB for heavy users); beyond this it is
// reported instead of loaded.
const SQLJS_MAX_DB_BYTES = 256 * 1024 * 1024;

async function openDb(dbPath) {
  if (!fs.existsSync(dbPath)) throw new Error(`Cursor database not found at ${dbPath}`);

  // 1) node:sqlite — reads the file in place, low memory.
  try {
    const { DatabaseSync } = require('node:sqlite');
    const db = new DatabaseSync(dbPath, { readOnly: true });
    return {
      all: (sql, params = []) => db.prepare(sql).all(...params),
      close: () => db.close(),
      engine: 'node:sqlite',
    };
  } catch (_) { /* not available in this runtime */ }

  // 2) sql.js (WebAssembly) — loads the whole file into memory.
  const dbBytes = fs.statSync(dbPath).size;
  if (dbBytes > SQLJS_MAX_DB_BYTES) {
    throw new Error(`Cursor database is ${Math.round(dbBytes / 1048576)} MB - too large to read without node:sqlite `
      + `(limit ${SQLJS_MAX_DB_BYTES / 1048576} MB). Update Cursor / VS Code to a build whose Node has node:sqlite.`);
  }
  const initSqlJs = require('sql.js/dist/sql-wasm.js');
  const SQL = await initSqlJs({
    locateFile: f => path.join(path.dirname(require.resolve('sql.js/dist/sql-wasm.js')), f),
  });
  const db = new SQL.Database(fs.readFileSync(dbPath));
  return {
    all: (sql, params = []) => {
      const stmt = db.prepare(sql);
      stmt.bind(params);
      const rows = [];
      while (stmt.step()) rows.push(stmt.getAsObject());
      stmt.free();
      return rows;
    },
    close: () => db.close(),
    engine: 'sql.js',
  };
}

// ---------- helpers ----------

function toMs(v) {
  if (v === null || v === undefined || v === '') return null;
  if (typeof v === 'number') return v < 1e12 ? v * 1000 : v;
  const s = String(v);
  if (/^\d+$/.test(s)) { const n = Number(s); return n < 1e12 ? n * 1000 : n; }
  const t = Date.parse(s);
  return Number.isNaN(t) ? null : t;
}

function num(v) { const n = Number(v); return Number.isFinite(n) ? n : 0; }

function parseJson(s) { try { return JSON.parse(s); } catch { return null; } }

// ---------- reading auth from the database ----------

function readAuth(db) {
  const rows = db.all(
    "SELECT key, CAST(value AS TEXT) AS value FROM ItemTable WHERE key IN ('cursorAuth/accessToken','cursorAuth/cachedEmail','cursorAuth/stripeMembershipType')"
  );
  const m = Object.fromEntries(rows.map(r => [r.key, r.value]));
  const token = m['cursorAuth/accessToken'];
  let userId = null;
  if (token) {
    const payload = parseJson(Buffer.from(token.split('.')[1] || '', 'base64url').toString('utf8'));
    if (payload && payload.sub) userId = String(payload.sub).split('|').pop();
  }
  return {
    token: token || null,
    userId,
    email: m['cursorAuth/cachedEmail'] || null,
    plan: m['cursorAuth/stripeMembershipType'] || null,
  };
}

// ---------- reading prompts from the chat history ----------

// Round 11 (PERF-R11-A-02): bubbles are fetched by exact key, in chunks (SQLite's old
// bound-parameter limit is 999).
const BUBBLE_KEY_CHUNK = 400;
// Only a prompt's own text is needed; selecting '$.text' of every AI answer / tool step
// parsed and copied the bulk of the history for nothing.
const BUBBLE_SELECT = `
      SELECT key,
             json_extract(CAST(value AS TEXT), '$.type') AS type,
             json_extract(CAST(value AS TEXT), '$.createdAt') AS createdAt,
             json_extract(CAST(value AS TEXT), '$.tokenCount.inputTokens') AS inTok,
             json_extract(CAST(value AS TEXT), '$.tokenCount.outputTokens') AS outTok,
             json_extract(CAST(value AS TEXT), '$.modelInfo.modelName') AS model,
             json_extract(CAST(value AS TEXT), '$.isAgentic') AS agentic,
             json_extract(CAST(value AS TEXT), '$.unifiedMode') AS mode,
             CASE WHEN json_extract(CAST(value AS TEXT), '$.type') = 1
                  THEN json_extract(CAST(value AS TEXT), '$.text') END AS text
      FROM cursorDiskKV WHERE `;

/**
 * Returns one record per prompt you typed: the text, when it was sent,
 * and the tokens/models of every AI response that followed it.
 *
 * Round 11 (PERF-R11-A-02): this used to read EVERY message ever stored (with its full
 * text) on each sync and apply the time window at the end - minutes of blocked editor
 * for a long history. Now it reads the small per-conversation rows first, skips the
 * conversations last updated before `sinceMs`, and fetches only the remaining
 * conversations' messages, by key.
 */
function readPrompts(db, { sinceMs = 0, includeText = true, maxTextChars = 4000 } = {}) {
  const hasTable = db.all("SELECT name FROM sqlite_master WHERE type='table' AND name='cursorDiskKV'").length > 0;
  if (!hasTable) return [];

  // Conversation names + message order (one small row per conversation)
  const composers = new Map();
  for (const r of db.all(`
      SELECT key,
             json_extract(CAST(value AS TEXT), '$.name') AS name,
             json_extract(CAST(value AS TEXT), '$.createdAt') AS createdAt,
             json_extract(CAST(value AS TEXT), '$.lastUpdatedAt') AS lastUpdatedAt,
             json_extract(CAST(value AS TEXT), '$.fullConversationHeadersOnly') AS headers
      FROM cursorDiskKV WHERE key LIKE 'composerData:%'`)) {
    const id = String(r.key).slice('composerData:'.length);
    const lastUpdatedAt = toMs(r.lastUpdatedAt);
    // A conversation whose last change is older than the window has no prompt in it.
    // (No lastUpdatedAt -> read it, to be safe.)
    if (sinceMs && lastUpdatedAt && lastUpdatedAt < sinceMs) continue;
    const headers = parseJson(r.headers) || [];
    composers.set(id, {
      name: r.name || null,
      createdAt: toMs(r.createdAt),
      order: new Map(headers.map((h, i) => [h.bubbleId, i])),
      bubbleKeys: headers.map(h => h && h.bubbleId ? `bubbleId:${id}:${h.bubbleId}` : null).filter(Boolean),
    });
  }

  // Individual messages ("bubbles") of those conversations only
  const byComposer = new Map();
  const addBubble = (r) => {
    const parts = String(r.key).split(':');
    if (parts.length < 3) return;
    const composerId = parts[1];
    const bubbleId = parts.slice(2).join(':');
    if (!byComposer.has(composerId)) byComposer.set(composerId, []);
    byComposer.get(composerId).push({
      bubbleId,
      type: num(r.type),
      ts: toMs(r.createdAt),
      inTok: num(r.inTok),
      outTok: num(r.outTok),
      model: r.model && r.model !== 'default' ? String(r.model) : (r.model === 'default' ? 'auto' : null),
      agentic: r.agentic === 1 || r.agentic === true,
      mode: r.mode,
      text: r.text || '',
    });
  };
  const keys = [];
  for (const [id, meta] of composers) {
    if (meta.bubbleKeys.length) keys.push(...meta.bubbleKeys);
    else for (const r of db.all(BUBBLE_SELECT + 'key LIKE ?', [`bubbleId:${id}:%`])) addBubble(r); // no header list: by prefix
  }
  for (let i = 0; i < keys.length; i += BUBBLE_KEY_CHUNK) {
    const chunk = keys.slice(i, i + BUBBLE_KEY_CHUNK);
    for (const r of db.all(BUBBLE_SELECT + `key IN (${chunk.map(() => '?').join(',')})`, chunk)) addBubble(r);
  }

  const prompts = [];
  for (const [composerId, bubbles] of byComposer) {
    const meta = composers.get(composerId) || { name: null, order: new Map() };

    bubbles.sort((a, b) => {
      const oa = meta.order.get(a.bubbleId), ob = meta.order.get(b.bubbleId);
      if (oa !== undefined && ob !== undefined) return oa - ob;
      return (a.ts || 0) - (b.ts || 0);
    });

    let current = null;
    let lastTs = meta.createdAt || null;
    for (const b of bubbles) {
      if (b.ts) lastTs = b.ts; else b.ts = lastTs;

      if (b.type === 1) { // a prompt you sent
        current = {
          id: `${composerId}:${b.bubbleId}`,
          conversationId: composerId,
          conversationName: meta.name,
          ts: b.ts,
          endTs: b.ts,
          text: includeText ? b.text.slice(0, maxTextChars) : '',
          textTruncated: includeText && b.text.length > maxTextChars,
          mode: b.mode === 1 ? 'ask' : b.mode === 2 ? 'agent' : b.agentic ? 'agent' : null,
          models: b.model ? [b.model] : [], // Cursor 3 stores the model on the prompt itself
          inputTokens: 0,
          outputTokens: 0,
          responses: 0,
        };
        prompts.push(current);
      } else if (current) { // AI responses / tool steps that followed it
        current.inputTokens += b.inTok;
        current.outputTokens += b.outTok;
        current.responses += 1;
        if (b.ts && b.ts > current.endTs) current.endTs = b.ts;
        if (b.model && !current.models.includes(b.model)) current.models.push(b.model);
      }
    }
  }

  return prompts
    .filter(p => p.ts && p.ts >= sinceMs)
    .sort((a, b) => a.ts - b.ts);
}

// ---------- reading account usage events from cursor.com ----------

async function fetchUsageEvents(auth, { startMs, endMs = Date.now(), pageSize = 500, fetchImpl = fetch } = {}) {
  if (!auth || !auth.token || !auth.userId) throw new Error('Not signed in to Cursor (no access token found).');

  const cookie = `WorkosCursorSessionToken=${auth.userId}%3A%3A${auth.token}`;
  const events = [];
  let page = 1;
  let total = Infinity;

  while (events.length < total && page <= 50) {
    const res = await fetchImpl('https://cursor.com/api/dashboard/get-filtered-usage-events', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Origin: 'https://cursor.com',
        Referer: 'https://cursor.com/dashboard',
        Cookie: cookie,
      },
      body: JSON.stringify({ teamId: 0, startDate: String(startMs), endDate: String(endMs), page, pageSize }),
    });
    if (!res.ok) throw new Error(`cursor.com usage request failed: HTTP ${res.status}`);
    const data = await res.json();
    const batch = data.usageEventsDisplay || [];
    total = num(data.totalUsageEventsCount) || batch.length;
    for (const e of batch) events.push(normalizeEvent(e));
    if (batch.length === 0) break;
    page += 1;
  }
  return events;
}

function normalizeEvent(e) {
  const t = e.tokenUsage || {};
  const ts = toMs(e.timestamp);
  const ev = {
    ts,
    model: e.model || 'unknown',
    kind: e.kind || null,
    maxMode: !!e.maxMode,
    inputTokens: num(t.inputTokens),
    outputTokens: num(t.outputTokens),
    cacheReadTokens: num(t.cacheReadTokens),
    cacheWriteTokens: num(t.cacheWriteTokens),
    totalCents: t.totalCents === undefined ? null : num(t.totalCents),
    chargedCents: e.chargedCents === undefined ? null : num(e.chargedCents),
    requestsCosts: e.requestsCosts === undefined ? null : num(e.requestsCosts),
    isChargeable: !!e.isChargeable,
  };
  ev.id = `${ev.ts}:${ev.model}:${ev.inputTokens}:${ev.outputTokens}:${ev.cacheReadTokens}`;
  return ev;
}

// ---------- reading everything local off the extension host ----------

async function collectInline(dbPath, options) {
  let db;
  try {
    db = await openDb(dbPath);
    return { auth: readAuth(db), prompts: readPrompts(db, options), engine: db.engine, worker: false };
  } finally {
    if (db) try { db.close(); } catch { /* already closed */ }
  }
}

/**
 * Round 11 (PERF-R11-A-02): opens the database and reads auth + prompts on a
 * worker thread, so the editor's extension host (the thread every extension
 * shares) never blocks on the SQLite scan. Falls back to the inline read when a
 * worker can't be started in this runtime.
 */
function collectLocal(dbPath, options) {
  let Worker;
  try { ({ Worker } = require('worker_threads')); } catch { return collectInline(dbPath, options); }
  return new Promise((resolve, reject) => {
    let settled = false;
    let worker;
    try {
      worker = new Worker(path.join(__dirname, 'collectorWorker.js'), { workerData: { dbPath, options } });
    } catch { return collectInline(dbPath, options).then(resolve, reject); }
    worker.once('message', (m) => {
      settled = true;
      if (m && m.ok) resolve({ auth: m.auth, prompts: m.prompts, engine: m.engine, worker: true });
      else reject(new Error((m && m.message) || 'Reading the Cursor history failed'));
    });
    worker.once('error', (e) => {
      // The worker itself failed (not the read): do it on this thread instead.
      if (settled) return;
      settled = true;
      collectInline(dbPath, options).then(resolve, () => reject(e));
    });
    worker.once('exit', (code) => {
      if (settled) return;
      settled = true;
      reject(new Error(`Cursor history reader stopped unexpectedly (exit code ${code})`));
    });
  });
}

module.exports = {
  defaultDbPath, openDb, readAuth, readPrompts, fetchUsageEvents, normalizeEvent, toMs,
  collectLocal, collectInline, SQLJS_MAX_DB_BYTES,
};
