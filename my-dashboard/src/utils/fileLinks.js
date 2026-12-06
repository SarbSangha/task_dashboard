const FILES_API_BASE = import.meta.env.VITE_API_URL || 'http://localhost:8000';

function appendFileParams(params, file) {
  if (!file) return;

  if (typeof file === 'string') {
    params.set('url', file);
    return;
  }

  if (file.url) params.set('url', file.url);
  if (file.path) params.set('path', file.path);
  // Round 9 (SEC-B1-04): proof that this user uploaded it, so a just-uploaded
  // file previews before it is attached to a task or message.
  if (file.uploaderSig) params.set('sig', file.uploaderSig);
}

export function buildFileActionUrl(file, action = 'open', fallbackName) {
  const params = new URLSearchParams();
  appendFileParams(params, file);

  if (!params.toString()) return '';

  if (action === 'download') {
    params.set('filename', fallbackName || file?.originalName || file?.filename || 'download');
  }

  return `${FILES_API_BASE}/api/files/${action}?${params.toString()}`;
}

export function buildFileOpenUrl(file) {
  return buildFileActionUrl(file, 'open');
}

export function buildFileDownloadUrl(file, fallbackName) {
  return buildFileActionUrl(file, 'download', fallbackName);
}

// Round 9 (PERF-B1-03 fix-check): the server answers "busy, retry" (503) when
// many new thumbnails are generated at once, and an <img> can't see the status.
// Call from onError: retries a /api/files/thumbnail image (round 11, BUG-R11-B1-03: the
// server now answers "busy" within ~1-2 s instead of holding a thread for up to 60 s, so the
// browser waits instead - 5 tries, ~3 / 6 / 9 / 12 / 15 s apart, slightly randomised so a
// gallery doesn't come back in one burst) and returns true while retrying; false means show
// the fallback.
export function retryThumbnailOnError(event, maxRetries = 5) {
  const img = event?.currentTarget;
  if (!img || !String(img.src || '').includes('/api/files/thumbnail')) return false;
  const tries = Number(img.dataset.thumbRetries || 0);
  if (tries >= maxRetries) return false;
  img.dataset.thumbRetries = String(tries + 1);
  const url = new URL(img.src, window.location.href);
  url.searchParams.set('retry', String(tries + 1));
  setTimeout(() => {
    if (img.isConnected) img.src = url.toString();
  }, 3000 * (tries + 1) + Math.floor(Math.random() * 1000));
  return true;
}

export function buildFileThumbnailUrl(file, width = 360) {
  const params = new URLSearchParams();
  appendFileParams(params, file);

  if (!params.toString()) return '';

  params.set('width', String(width));
  return `${FILES_API_BASE}/api/files/thumbnail?${params.toString()}`;
}

export function getFileDisplayName(file, fallbackName = 'Attachment') {
  if (typeof file === 'string') {
    const cleanValue = file.split('?')[0];
    const parts = cleanValue.split('/').filter(Boolean);
    return parts[parts.length - 1] || fallbackName;
  }

  if (file?.relativePath) {
    const parts = String(file.relativePath).split(/[\\/]/).filter(Boolean);
    if (parts.length) return parts[parts.length - 1];
  }

  return file?.originalName || file?.filename || fallbackName;
}

function getFileExtension(file) {
  const displayName = getFileDisplayName(file, '').toLowerCase();
  const lastDot = displayName.lastIndexOf('.');
  return lastDot >= 0 ? displayName.slice(lastDot + 1) : '';
}

export function getFilePreviewKind(file) {
  const mimeType = `${file?.mimetype || ''}`.toLowerCase();
  const extension = getFileExtension(file);

  if (mimeType.startsWith('image/')) return 'image';
  if (mimeType.startsWith('video/')) return 'video';
  if (mimeType.startsWith('audio/')) return 'audio';
  if (mimeType.includes('pdf') || extension === 'pdf') return 'pdf';
  if (
    mimeType.startsWith('text/') ||
    ['txt', 'md', 'json', 'csv', 'html', 'htm', 'svg'].includes(extension)
  ) {
    return 'frame';
  }

  return 'unsupported';
}

export function openUrlInNewTab(url) {
  if (!url || typeof document === 'undefined') return;

  const link = document.createElement('a');
  link.href = url;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
}
