// One-click updater: end-to-end against the REAL published release
// (backend/extension_releases, built + signed by release_extension.py),
// plus every way an update could be wrong or malicious.
// Run: node tests/updater_smoke.js
const fs = require('fs');
const os = require('os');
const path = require('path');
const core = require('../updater-core.js');

const EXT = path.join(__dirname, '..');
// The newest signed release on this machine: release-output/ (what you upload
// in the dashboard) or the older local backend/extension_releases folder.
const RELEASE = [path.join(EXT, '..', 'release-output'), path.join(EXT, '..', '..', 'backend', 'extension_releases')]
  .filter((dir) => fs.existsSync(path.join(dir, 'version.json')))
  .sort((a, b) => core.compareVersions(JSON.parse(fs.readFileSync(path.join(b, 'version.json'), 'utf8')).version,
    JSON.parse(fs.readFileSync(path.join(a, 'version.json'), 'utf8')).version))[0];
let failures = 0;
const check = (cond, msg) => { console.log(`${cond ? 'ok' : 'FAIL'} - ${msg}`); if (!cond) failures += 1; };
const rejects = async (promise, pattern, msg) => {
  try { await promise; check(false, `${msg} (was NOT refused)`); } catch (e) { check(pattern.test(e.message), `${msg} -> "${e.message}"`); }
};

// The public key the extension carries (update-config.js).
globalThis.RMW_UPDATE_CONFIG = null;
eval(fs.readFileSync(path.join(EXT, 'update-config.js'), 'utf8'));
const PUBLIC_KEY = globalThis.RMW_UPDATE_CONFIG.publicKey;
// Always start from an OLD install (the real folder may already be on the newest release).
const installedManifest = { ...JSON.parse(fs.readFileSync(path.join(EXT, 'manifest.json'), 'utf8')), version: '0.1.0' };
const writeOldManifest = (dir) => fs.writeFileSync(path.join(dir, 'manifest.json'), JSON.stringify(installedManifest));

// A FileSystemDirectoryHandle backed by a real folder (same calls Chrome's has).
function dirHandle(dir, { failAfter = Infinity } = {}) {
  const state = { writes: 0 };
  const make = (d) => ({
    kind: 'directory',
    async getDirectoryHandle(name, opts = {}) {
      const p = path.join(d, name);
      if (!fs.existsSync(p)) { if (!opts.create) throw new Error('NotFoundError'); fs.mkdirSync(p); }
      return make(p);
    },
    async getFileHandle(name, opts = {}) {
      const p = path.join(d, name);
      if (!fs.existsSync(p) && !opts.create) throw new Error('NotFoundError');
      return {
        async getFile() {
          const b = fs.readFileSync(p);
          return { size: b.length, text: async () => b.toString('utf8'), arrayBuffer: async () => b.buffer.slice(b.byteOffset, b.byteOffset + b.length) };
        },
        async createWritable() {
          const chunks = [];
          return {
            async write(data) { chunks.push(Buffer.from(data)); },
            async close() {
              state.writes += 1;
              if (state.writes > failAfter) throw new Error('disk error (simulated)');
              fs.writeFileSync(p, Buffer.concat(chunks));
            },
          };
        },
      };
    },
  });
  return make(dir);
}

function copyDir(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const e of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, e.name), d = path.join(dst, e.name);
    if (e.isDirectory()) copyDir(s, d); else fs.copyFileSync(s, d);
  }
}

// A tiny zip writer (stored entries) for hand-crafted malicious releases.
function crc32(buf) {
  let c, crc = 0xFFFFFFFF;
  for (const b of buf) { c = (crc ^ b) & 0xFF; for (let k = 0; k < 8; k += 1) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; crc = (crc >>> 8) ^ c; }
  return (crc ^ 0xFFFFFFFF) >>> 0;
}
function makeZip(entries) {
  const locals = [], centrals = []; let offset = 0;
  for (const [name, content] of Object.entries(entries)) {
    const data = Buffer.from(content), n = Buffer.from(name), crc = crc32(data);
    const lh = Buffer.alloc(30); lh.writeUInt32LE(0x04034b50, 0); lh.writeUInt16LE(20, 4); lh.writeUInt32LE(crc, 14);
    lh.writeUInt32LE(data.length, 18); lh.writeUInt32LE(data.length, 22); lh.writeUInt16LE(n.length, 26);
    const ch = Buffer.alloc(46); ch.writeUInt32LE(0x02014b50, 0); ch.writeUInt16LE(20, 4); ch.writeUInt16LE(20, 6); ch.writeUInt32LE(crc, 16);
    ch.writeUInt32LE(data.length, 20); ch.writeUInt32LE(data.length, 24); ch.writeUInt16LE(n.length, 28); ch.writeUInt32LE(offset, 42);
    locals.push(lh, n, data); centrals.push(ch, n); offset += 30 + n.length + data.length;
  }
  const cd = Buffer.concat(centrals), end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0); end.writeUInt16LE(Object.keys(entries).length, 8); end.writeUInt16LE(Object.keys(entries).length, 10);
  end.writeUInt32LE(cd.length, 12); end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, cd, end]);
}
async function signWith(privateKey, bytes) {
  return Buffer.from(await crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, privateKey, bytes)).toString('base64');
}

(async () => {
  const info = JSON.parse(fs.readFileSync(path.join(RELEASE, 'version.json'), 'utf8'));
  const zip = fs.readFileSync(path.join(RELEASE, 'extension.zip'));

  // ── 1. the real release installs ──
  const prepared = await core.prepareRelease({ versionInfo: info, zipBytes: zip, currentManifest: installedManifest, publicKey: PUBLIC_KEY });
  check(prepared.version === info.version && prepared.order.length === info.files, `real release ${info.version} verifies (${prepared.order.length} files, signature OK)`);
  check(prepared.order[prepared.order.length - 1] === 'manifest.json', 'manifest.json is written last');
  check(!prepared.order.some((p) => p.startsWith('tests/')), 'tests/ is not shipped');

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'rmw-ext-'));
  const installed = path.join(tmp, 'installed');
  copyDir(EXT, installed);                                  // a user's copy at the old version
  writeOldManifest(installed);
  const folder = dirHandle(installed);
  const same = await core.assertSameExtension(folder, installedManifest);
  check(same.version === installedManifest.version, 'the picked folder is recognised as this extension');
  const releaseFiles = core.rootFiles(await core.readZip(zip));
  let differing = 0;
  for (const [rel, data] of releaseFiles) {
    const p = path.join(installed, rel);
    if (!fs.existsSync(p) || Buffer.compare(fs.readFileSync(p), Buffer.from(data)) !== 0) differing += 1;
  }
  const written = await core.writeRelease(folder, prepared);
  const after = JSON.parse(fs.readFileSync(path.join(installed, 'manifest.json'), 'utf8'));
  check(after.version === info.version, `folder updated ${installedManifest.version} -> ${after.version}`);
  check(written === differing && written < prepared.order.length,
    `only changed files are written (${written} of ${prepared.order.length}; unchanged ones skipped)`);
  check(fs.existsSync(path.join(installed, 'RELEASE_TEST_MARKER.txt')), 'new file from the release is present');
  check(fs.readFileSync(path.join(installed, 'popup.html'), 'utf8').includes('Installed by the one-click updater'), 'changed file (popup.html) has the new content');
  const zipFiles = core.rootFiles(await core.readZip(zip));
  let identical = 0;
  for (const [rel, data] of zipFiles) if (Buffer.compare(fs.readFileSync(path.join(installed, rel)), Buffer.from(data)) === 0) identical += 1;
  check(identical === zipFiles.size, `every installed file is byte-identical to the release (${identical}/${zipFiles.size})`);
  check(fs.existsSync(path.join(installed, 'tests', 'updater_smoke.js')), 'files not in the release are left alone (harmless)');

  // ── 2. wrong folder ──
  const realExt = path.join(EXT, '..', 'tool-hub-autologin');
  await rejects(core.assertSameExtension(dirHandle(realExt), installedManifest), /Pick the folder/, 'picking a different extension folder is refused');
  await rejects(core.assertSameExtension(dirHandle(tmp), installedManifest), /not an extension folder/, 'picking a folder without manifest.json is refused');

  // ── 3. tampering / wrong key / lies ──
  const tampered = Buffer.from(zip); tampered[tampered.length - 200] ^= 0xFF;
  await rejects(core.prepareRelease({ versionInfo: { ...info, sha256: undefined, size: undefined }, zipBytes: tampered, currentManifest: installedManifest, publicKey: PUBLIC_KEY }),
    /Signature check FAILED/, 'a zip changed by one byte is refused (signature)');
  await rejects(core.prepareRelease({ versionInfo: info, zipBytes: tampered, currentManifest: installedManifest, publicKey: PUBLIC_KEY }),
    /checksum|Signature/, 'a damaged download is refused (checksum)');
  const attacker = await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify']);
  await rejects(core.prepareRelease({ versionInfo: { ...info, signature: await signWith(attacker.privateKey, zip) }, zipBytes: zip, currentManifest: installedManifest, publicKey: PUBLIC_KEY }),
    /Signature check FAILED/, 'a release signed with someone else\'s key is refused');
  await rejects(core.prepareRelease({ versionInfo: { ...info, version: '9.9.9' }, zipBytes: zip, currentManifest: installedManifest, publicKey: PUBLIC_KEY }),
    /does not match version.json/, 'version.json claiming a different version than the zip is refused');
  await rejects(core.prepareRelease({ versionInfo: info, zipBytes: zip, currentManifest: { ...installedManifest, version: info.version }, publicKey: PUBLIC_KEY }),
    /not newer/, 'installing the same version again is refused');
  await rejects(core.prepareRelease({ versionInfo: info, zipBytes: zip, currentManifest: { ...installedManifest, version: '0.2.0' }, publicKey: PUBLIC_KEY }),
    /not newer/, 'a downgrade is refused');

  // Hand-made malicious zips, validly signed by a key the test controls.
  const testKey = await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, true, ['sign', 'verify']);
  const testPub = Buffer.from(await crypto.subtle.exportKey('spki', testKey.publicKey)).toString('base64');
  const manifestV = (v, name = installedManifest.name) => JSON.stringify({ name, version: v, manifest_version: 3 });
  const release = async (entries, version) => {
    const z = makeZip(entries);
    return { versionInfo: { version, signature: await signWith(testKey.privateKey, z) }, zipBytes: z, currentManifest: installedManifest, publicKey: testPub };
  };
  await rejects(core.prepareRelease(await release({ 'manifest.json': manifestV('0.1.95'), '../evil.js': 'x' }, '0.1.95')),
    /Unsafe path/, 'a zip entry escaping the folder (../evil.js) is refused');
  await rejects(core.prepareRelease(await release({ 'manifest.json': manifestV('0.1.95', 'Some Other Extension') }, '0.1.95')),
    /not this extension/, 'a zip for a different extension is refused');
  await rejects(core.prepareRelease(await release({ 'popup.js': 'x' }, '0.1.95')), /no manifest.json/, 'a zip without manifest.json is refused');
  const wrapped = await core.prepareRelease(await release({ 'some/wrapper/manifest.json': manifestV('0.1.95'), 'some/wrapper/sub/a.js': 'a' }, '0.1.95'));
  check(wrapped.order.join(',') === 'sub/a.js,manifest.json', 'a zip with files inside one wrapping folder still installs correctly (stored entries too)');

  // ── 4. a failure half-way leaves the old version number ──
  const partial = path.join(tmp, 'partial');
  copyDir(EXT, partial);
  writeOldManifest(partial);
  // An older install differs in more than manifest.json: make a few files stale
  // so the update really has several files to write before manifest.json.
  prepared.order.filter((p) => p !== 'manifest.json' && !p.includes('/')).slice(0, 3)
    .forEach((rel) => fs.appendFileSync(path.join(partial, rel), '\n// older copy\n'));
  await rejects(core.writeRelease(dirHandle(partial, { failAfter: 1 }), prepared), /disk error/, 'a disk error mid-update stops the update');
  const partialManifest = JSON.parse(fs.readFileSync(path.join(partial, 'manifest.json'), 'utf8'));
  check(partialManifest.version === installedManifest.version, `...and manifest.json still says ${partialManifest.version}, so "Update now" simply runs again`);
  await core.writeRelease(dirHandle(partial), prepared);
  check(JSON.parse(fs.readFileSync(path.join(partial, 'manifest.json'), 'utf8')).version === info.version, '...and running it again completes the update');

  // ── 5. version compare ──
  check(core.compareVersions('0.1.92', '0.1.91') > 0 && core.compareVersions('0.1.10', '0.1.9') > 0
    && core.compareVersions('1.0', '1.0.0') === 0 && core.compareVersions('0.1.9', '0.2') < 0, 'version compare (0.1.10 > 0.1.9, 1.0 == 1.0.0)');

  fs.rmSync(tmp, { recursive: true, force: true });
  console.log(failures ? `\n${failures} check(s) failed` : '\nall updater checks passed');
  process.exit(failures ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
