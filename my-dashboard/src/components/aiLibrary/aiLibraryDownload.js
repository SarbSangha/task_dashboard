import { aiLibraryAPI } from '../../services/aiLibrary';
import { API_URL } from '../../services/api';

/**
 * Download one AI Library file through the dashboard (no Drive access
 * needed). The backend records the download, returns a short-lived signed
 * link, and that link answers with Content-Disposition: attachment, so the
 * browser saves the file without leaving the page.
 */
export async function downloadUpload(uploadId) {
  const res = await aiLibraryAPI.downloadLink(uploadId);
  const anchor = document.createElement('a');
  anchor.href = `${API_URL}${res.url}`;
  anchor.rel = 'noopener';
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  return res.fileName;
}

export function apiErrorText(err, fallback) {
  // A server fault's detail is raw internals (SQL etc.) - never show it.
  const status = err?.response?.status || 0;
  const detail = err?.response?.data?.detail;
  return status && status < 500 && typeof detail === 'string' && detail ? detail : fallback;
}
