// "Install to a folder…" (Settings -> Browser Extension).
// The user picks (or creates) a folder in Chrome's folder picker; this writes
// the latest published extension straight into it, unpacked - no zip to save,
// no "Extract All". Same zip reader and path rules as the extension's own
// updater (browser-extension/.../updater-core.js).
//
// Where it installs, given the picked folder. The standard layout is
//   C:\RMW EXT\                 <- the folder the user picks (or creates) once
//   C:\RMW EXT\RMW Extension\   <- the extension's code; "Load unpacked" points here
// so:
//   * already holds the RMW extension (its manifest.json) -> repair/update in place
//                                                            (also older installs made right in C:\RMW)
//   * anything else, empty or not                          -> its "RMW Extension" subfolder,
//                                                            so nothing of the user's is mixed in or overwritten
import api from '../services/api';

export const SUBFOLDER_NAME = 'RMW Extension';
export const INSTALL_ROOT_NAME = 'RMW EXT';
export const INSTALL_ROOT_PATH = 'C:\\RMW EXT';
export const INSTALL_PATH = `${INSTALL_ROOT_PATH}\\${SUBFOLDER_NAME}`;
const EXTENSION_NAME_HINT = 'RMW Tool Hub';

export const folderPickerSupported = () => typeof window !== 'undefined' && typeof window.showDirectoryPicker === 'function';

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

async function inflateRaw(bytes) {
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

export async function readZip(buffer) {
  const bytes = new Uint8Array(buffer);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let eocd = -1;
  for (let i = bytes.length - 22; i >= Math.max(0, bytes.length - 22 - 65535); i -= 1) {
    if (view.getUint32(i, true) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error('The download is not a zip file.');
  const count = view.getUint16(eocd + 10, true);
  let ptr = view.getUint32(eocd + 16, true);
  const decoder = new TextDecoder();
  const files = new Map();
  for (let n = 0; n < count; n += 1) {
    if (view.getUint32(ptr, true) !== 0x02014b50) throw new Error('The download is damaged.');
    const method = view.getUint16(ptr + 10, true);
    const compSize = view.getUint32(ptr + 20, true);
    const size = view.getUint32(ptr + 24, true);
    const nameLen = view.getUint16(ptr + 28, true);
    const extraLen = view.getUint16(ptr + 30, true);
    const commentLen = view.getUint16(ptr + 32, true);
    const local = view.getUint32(ptr + 42, true);
    const name = decoder.decode(bytes.subarray(ptr + 46, ptr + 46 + nameLen));
    ptr += 46 + nameLen + extraLen + commentLen;
    if (name.endsWith('/')) continue;
    const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
    const raw = bytes.subarray(start, start + compSize);
    let data;
    if (method === 0) data = raw.slice();
    else if (method === 8) data = await inflateRaw(raw);
    else throw new Error(`Unsupported compression in ${name}.`);
    if (data.length !== size) throw new Error(`The download is damaged (${name}).`);
    files.set(name, data);
  }
  return files;
}

export function safePath(name) {
  const path = `${name || ''}`.replace(/\\/g, '/');
  if (!path || path.startsWith('/') || /^[a-zA-Z]:/.test(path)) return null;
  const parts = path.split('/');
  if (parts.some((p) => !p || p === '.' || p === '..')) return null;
  return parts.join('/');
}

// Files relative to the folder holding manifest.json, written with manifest.json last.
export function extensionFiles(files) {
  const manifests = [...files.keys()].filter((n) => n === 'manifest.json' || n.endsWith('/manifest.json'));
  if (!manifests.length) throw new Error('The download has no manifest.json.');
  const prefix = manifests.sort((a, b) => a.length - b.length)[0].slice(0, -'manifest.json'.length);
  const out = new Map();
  for (const [name, data] of files) {
    if (!name.startsWith(prefix)) continue;
    const rel = safePath(name.slice(prefix.length));
    if (!rel) throw new Error(`Unsafe path in the download: ${name}`);
    out.set(rel, data);
  }
  const order = [...out.keys()].filter((p) => p !== 'manifest.json').sort();
  order.push('manifest.json');
  return { files: out, order };
}

async function readManifest(dir) {
  try {
    const file = await (await dir.getFileHandle('manifest.json')).getFile();
    return JSON.parse(await file.text());
  } catch {
    return null;
  }
}

// Decide where in the picked folder to install. -> { dir, label, mode }
export async function chooseTarget(picked) {
  const existing = await readManifest(picked);
  if (existing?.name?.includes(EXTENSION_NAME_HINT)) return { dir: picked, label: picked.name, mode: 'repair', existingVersion: existing.version };
  if (existing) throw new Error(`"${picked.name}" holds a different extension. Pick or create the folder ${INSTALL_ROOT_NAME} instead.`);
  const sub = await picked.getDirectoryHandle(SUBFOLDER_NAME, { create: true });
  const subManifest = await readManifest(sub);
  if (subManifest && !subManifest.name?.includes(EXTENSION_NAME_HINT)) {
    throw new Error(`"${picked.name}\\${SUBFOLDER_NAME}" already holds something else. Pick another folder.`);
  }
  return { dir: sub, label: `${picked.name}\\${SUBFOLDER_NAME}`, mode: subManifest ? 'repair' : 'fresh', existingVersion: subManifest?.version };
}

// Each write costs Chrome a temp (.crswap) file, a safety scan and a move - a
// few hundred ms on Windows - so writing ~130 files one by one took minutes.
// Now: files whose bytes are already on disk are skipped (an update/repair
// only writes what changed), the rest are written WRITE_CONCURRENCY at a time,
// folder handles are created once, and manifest.json still goes last so Chrome
// never loads a half-written extension.
const WRITE_CONCURRENCY = 6;

function sameBytes(a, b) {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) if (a[i] !== b[i]) return false;
  return true;
}

async function writeAll(dir, { files, order }, onProgress, { skipUnchanged = false } = {}) {
  const dirs = new Map([['', Promise.resolve(dir)]]);
  const folderFor = (path) => {
    const parts = path.split('/').slice(0, -1);
    let key = '';
    for (const part of parts) {
      const parentKey = key;
      key = key ? `${key}/${part}` : part;
      if (!dirs.has(key)) dirs.set(key, dirs.get(parentKey).then((parent) => parent.getDirectoryHandle(part, { create: true })));
    }
    return dirs.get(key);
  };

  let done = 0;
  let written = 0;
  const writeOne = async (path) => {
    const folder = await folderFor(path);
    const name = path.split('/').pop();
    const data = files.get(path);
    if (skipUnchanged) {
      try {
        const existing = await (await folder.getFileHandle(name)).getFile();
        if (existing.size === data.length && sameBytes(new Uint8Array(await existing.arrayBuffer()), data)) {
          done += 1;
          onProgress?.(done, order.length);
          return;
        }
      } catch {
        // not there yet: write it
      }
    }
    const writable = await (await folder.getFileHandle(name, { create: true })).createWritable();
    await writable.write(data);
    await writable.close();
    written += 1;
    done += 1;
    onProgress?.(done, order.length);
  };

  const last = order[order.length - 1];                 // manifest.json
  const queue = order.slice(0, -1);
  const workers = Array.from({ length: Math.min(WRITE_CONCURRENCY, queue.length) }, async () => {
    while (queue.length) await writeOne(queue.shift());
  });
  await Promise.all(workers);
  if (last) await writeOne(last);
  return written;
}

// Download the current release, check it, unpack it into the picked folder.
export async function installIntoFolder(picked, { onStage, onProgress } = {}) {
  onStage?.('Checking the latest release…');
  const info = (await api.get('/api/extension-release/version.json')).data;
  onStage?.(`Downloading version ${info.version}…`);
  const zip = (await api.get('/api/extension-release/extension.zip', { responseType: 'arraybuffer', timeout: 120000 })).data;
  const bytes = new Uint8Array(zip);
  if (info.size && bytes.length !== info.size) throw new Error('The download was incomplete. Try again.');
  if (info.sha256 && (await sha256Hex(bytes)) !== info.sha256) throw new Error('The download was damaged. Try again.');
  const unpacked = extensionFiles(await readZip(bytes));
  const manifest = JSON.parse(new TextDecoder().decode(unpacked.files.get('manifest.json')));
  if (manifest.version !== info.version) throw new Error('The download does not match the published version.');

  const target = await chooseTarget(picked);
  onStage?.(target.mode === 'repair' ? `Updating the changed files in ${target.label}…` : `Installing into ${target.label}…`);
  const written = await writeAll(target.dir, unpacked, onProgress, { skipUnchanged: target.mode === 'repair' });
  return {
    version: info.version, folderLabel: target.label, mode: target.mode, previousVersion: target.existingVersion || null,
    fileCount: unpacked.order.length, writtenCount: written,
  };
}
