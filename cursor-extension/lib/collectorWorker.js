// Worker thread for collector.collectLocal (round 11, PERF-R11-A-02): opens Cursor's
// database and reads the sign-in details + recent prompts here, off the extension host.
'use strict';

const { parentPort, workerData } = require('worker_threads');
const { openDb, readAuth, readPrompts } = require('./collector');

(async () => {
  let db;
  try {
    db = await openDb(workerData.dbPath);
    const auth = readAuth(db);
    const prompts = readPrompts(db, workerData.options || {});
    parentPort.postMessage({ ok: true, auth, prompts, engine: db.engine });
  } catch (e) {
    parentPort.postMessage({ ok: false, message: e && e.message ? e.message : String(e) });
  } finally {
    if (db) try { db.close(); } catch { /* already closed */ }
  }
})();
