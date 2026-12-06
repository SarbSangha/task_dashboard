// Self-update core for the unpacked extension. No chrome.* APIs here, so it
// is shared by update.js (the update page) and the Node tests.
//
// A release is: extension.zip + version.json (version, size, sha256, and an
// ECDSA P-256 / SHA-256 signature of the zip made by release_extension.py).
// Nothing is written unless ALL of these hold:
//   * the zip's signature verifies against the public key built into this
//     extension (update-config.js) - so a replaced zip on the website is refused
//   * size + sha256 match version.json
//   * the zip's manifest.json has this extension's name and exactly the
//     version version.json announces, and that version is newer than ours
//   * every path stays inside the extension folder
//   * the folder the user picked really is this extension (its manifest.json)
// Files are written with manifest.json LAST, so an interrupted update leaves
// the old version number in place and the update can simply be run again.
(function (root) {
  'use strict';

  function compareVersions(a, b) {
    const pa = `${a || ''}`.split('.').map((n) => parseInt(n, 10) || 0);
    const pb = `${b || ''}`.split('.').map((n) => parseInt(n, 10) || 0);
    for (let i = 0; i < Math.max(pa.length, pb.length, 4); i += 1) {
      const d = (pa[i] || 0) - (pb[i] || 0);
      if (d) return d > 0 ? 1 : -1;
    }
    return 0;
  }

  function b64ToBytes(b64) {
    const bin = atob(`${b64 || ''}`.trim());
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
    return out;
  }

  async function sha256Hex(bytes) {
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
  }

  async function verifySignature(bytes, signatureB64, publicKeySpkiB64) {
    const key = await crypto.subtle.importKey(
      'spki', b64ToBytes(publicKeySpkiB64), { name: 'ECDSA', namedCurve: 'P-256' }, false, ['verify'],
    );
    const signature = b64ToBytes(signatureB64);
    if (signature.length !== 64) return false;      // raw r||s (P1363), as WebCrypto expects
    return crypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, key, signature, bytes);
  }

  // ---- zip (store + deflate; what any normal zip tool produces) -----------
  async function inflateRaw(bytes) {
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  async function readZip(buffer) {
    const bytes = new Uint8Array(buffer);
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    let eocd = -1;
    for (let i = bytes.length - 22; i >= Math.max(0, bytes.length - 22 - 65535); i -= 1) {
      if (view.getUint32(i, true) === 0x06054b50) { eocd = i; break; }
    }
    if (eocd < 0) throw new Error('Not a zip file.');
    const count = view.getUint16(eocd + 10, true);
    let ptr = view.getUint32(eocd + 16, true);
    const decoder = new TextDecoder();
    const files = new Map();
    for (let n = 0; n < count; n += 1) {
      if (view.getUint32(ptr, true) !== 0x02014b50) throw new Error('Damaged zip (central directory).');
      const flags = view.getUint16(ptr + 8, true);
      const method = view.getUint16(ptr + 10, true);
      const compSize = view.getUint32(ptr + 20, true);
      const size = view.getUint32(ptr + 24, true);
      const nameLen = view.getUint16(ptr + 28, true);
      const extraLen = view.getUint16(ptr + 30, true);
      const commentLen = view.getUint16(ptr + 32, true);
      const local = view.getUint32(ptr + 42, true);
      const name = decoder.decode(bytes.subarray(ptr + 46, ptr + 46 + nameLen));
      ptr += 46 + nameLen + extraLen + commentLen;
      if (name.endsWith('/')) continue;                                     // folder entry
      if (flags & 0x1) throw new Error(`Encrypted zip entries are not supported (${name}).`);
      if (view.getUint32(local, true) !== 0x04034b50) throw new Error(`Damaged zip (${name}).`);
      const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
      const raw = bytes.subarray(start, start + compSize);
      let data;
      if (method === 0) data = raw.slice();
      else if (method === 8) data = await inflateRaw(raw);
      else throw new Error(`Unsupported zip compression (${name}).`);
      if (data.length !== size) throw new Error(`Damaged zip entry (${name}).`);
      files.set(name, data);
    }
    return files;
  }

  // ---- paths ----------------------------------------------------------------
  function safePath(name) {
    const path = `${name || ''}`.replace(/\\/g, '/');
    if (!path || path.startsWith('/') || /^[a-zA-Z]:/.test(path)) return null;
    const parts = path.split('/');
    if (parts.some((p) => !p || p === '.' || p === '..')) return null;
    return parts.join('/');
  }

  // Accept zips with files at the top OR inside one wrapping folder
  // (e.g. "browser-extension/tool-hub-autologin/manifest.json").
  function rootFiles(files) {
    const manifests = [...files.keys()].filter((n) => n === 'manifest.json' || n.endsWith('/manifest.json'));
    if (!manifests.length) throw new Error('The zip has no manifest.json.');
    const shortest = manifests.sort((a, b) => a.length - b.length)[0];
    const prefix = shortest.slice(0, -'manifest.json'.length);
    const out = new Map();
    for (const [name, data] of files) {
      if (!name.startsWith(prefix)) continue;
      const rel = safePath(name.slice(prefix.length));
      if (!rel) throw new Error(`Unsafe path in the zip: ${name}`);
      out.set(rel, data);
    }
    return out;
  }

  // ---- the whole check, before anything touches the disk ---------------------
  async function prepareRelease({ versionInfo, zipBytes, currentManifest, publicKey }) {
    if (!versionInfo?.version || !versionInfo?.signature) throw new Error('version.json is incomplete.');
    if (compareVersions(versionInfo.version, currentManifest.version) <= 0) {
      throw new Error(`Version ${versionInfo.version} is not newer than ${currentManifest.version}.`);
    }
    const bytes = new Uint8Array(zipBytes);
    if (versionInfo.size && bytes.length !== versionInfo.size) throw new Error('Download incomplete (size mismatch).');
    if (versionInfo.sha256 && (await sha256Hex(bytes)) !== versionInfo.sha256) throw new Error('Download damaged (checksum mismatch).');
    if (!(await verifySignature(bytes, versionInfo.signature, publicKey))) {
      throw new Error('Signature check FAILED - this update was not signed by your team. Nothing was installed.');
    }
    const files = rootFiles(await readZip(bytes));
    let manifest;
    try {
      manifest = JSON.parse(new TextDecoder().decode(files.get('manifest.json')));
    } catch {
      throw new Error('The zip manifest.json is not valid JSON.');
    }
    if (manifest.name !== currentManifest.name) throw new Error(`This zip is for "${manifest.name}", not this extension.`);
    if (manifest.version !== versionInfo.version) throw new Error('The zip version does not match version.json.');
    const ordered = [...files.keys()].filter((p) => p !== 'manifest.json').sort();
    ordered.push('manifest.json');                                           // written last
    return { version: manifest.version, files, order: ordered };
  }

  // ---- folder ----------------------------------------------------------------
  async function readManifestFrom(dirHandle) {
    const fileHandle = await dirHandle.getFileHandle('manifest.json');
    return JSON.parse(await (await fileHandle.getFile()).text());
  }

  // The dashboard installs into C:\RMW EXT\RMW Extension. If the user picks
  // C:\RMW EXT itself, use the "RMW Extension" folder inside it - but only
  // when that folder really holds THIS extension (assertSameExtension still
  // runs on whatever this returns).
  const EXTENSION_SUBFOLDER = 'RMW Extension';
  async function resolveExtensionFolder(dirHandle, currentManifest) {
    try {
      await readManifestFrom(dirHandle);
      return dirHandle;                                  // the picked folder is an extension folder
    } catch { /* look one level down */ }
    try {
      const sub = await dirHandle.getDirectoryHandle(EXTENSION_SUBFOLDER);
      const manifest = await readManifestFrom(sub);
      if (manifest.name === currentManifest.name) return sub;
    } catch { /* not there */ }
    return dirHandle;                                    // assertSameExtension explains what is wrong
  }

  async function assertSameExtension(dirHandle, currentManifest) {
    let manifest;
    try {
      manifest = await readManifestFrom(dirHandle);
    } catch {
      throw new Error('That folder is not an extension folder (no manifest.json).');
    }
    if (manifest.name !== currentManifest.name) {
      throw new Error(`That folder holds "${manifest.name}". Pick the folder of "${currentManifest.name}".`);
    }
    return manifest;
  }

  // On Windows Chrome runs a safety check on every .js file a page writes
  // (about 1-2 s each), so writing ~130 files one by one took 3+ minutes.
  // Files already on disk with the same bytes are skipped (an update usually
  // changes a handful), the rest are written WRITE_CONCURRENCY at a time,
  // folder handles are made once, and the last file in `order`
  // (manifest.json) is written only after everything else succeeded.
  const WRITE_CONCURRENCY = 8;

  function sameBytes(a, b) {
    if (a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
    return true;
  }

  async function writeRelease(dirHandle, prepared, onProgress) {
    const order = prepared.order;
    const dirs = new Map([['', Promise.resolve(dirHandle)]]);
    const folderFor = (path) => {
      let key = '';
      for (const part of path.split('/').slice(0, -1)) {
        const parentKey = key;
        key = key ? `${key}/${part}` : part;
        if (!dirs.has(key)) dirs.set(key, dirs.get(parentKey).then((parent) => parent.getDirectoryHandle(part, { create: true })));
      }
      return dirs.get(key);
    };

    let done = 0;
    let written = 0;
    const writeOne = async (path) => {
      const dir = await folderFor(path);
      const name = path.split('/').pop();
      const data = prepared.files.get(path);
      let unchanged = false;
      try {
        const existing = await (await dir.getFileHandle(name)).getFile();
        unchanged = existing.size === data.length && sameBytes(new Uint8Array(await existing.arrayBuffer()), data);
      } catch { /* not there yet */ }
      if (!unchanged) {
        const writable = await (await dir.getFileHandle(name, { create: true })).createWritable();
        await writable.write(data);
        await writable.close();
        written += 1;
      }
      done += 1;
      if (onProgress) onProgress(done, order.length, path);
    };

    const last = order[order.length - 1];
    const queue = order.slice(0, -1);
    const workers = Array.from({ length: Math.min(WRITE_CONCURRENCY, queue.length) }, async () => {
      while (queue.length) await writeOne(queue.shift());
    });
    await Promise.all(workers);
    if (last) await writeOne(last);
    return written;
  }

  const api = { compareVersions, sha256Hex, verifySignature, readZip, safePath, rootFiles, prepareRelease, resolveExtensionFolder, assertSameExtension, writeRelease };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.RMWUpdaterCore = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
