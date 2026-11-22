import { useCallback, useEffect, useRef, useState } from 'react';
import { extensionReleaseAPI } from '../../../../services/extensionReleaseAPI';
import ExtensionReleaseHistory from './ExtensionReleaseHistory';

/**
 * Admin Queue -> Extension Versions -> "Publish a new release".
 * Upload the two files browser-extension/release_extension.py writes
 * (version.json + extension.zip). The server checks the signature, that the
 * files belong together and that the version is newer, then stores it - every
 * extension picks it up on its next check (or Force update).
 */

const kb = (bytes) => `${Math.max(1, Math.round((bytes || 0) / 1024))} KB`;

function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() ? detail : (error?.message || fallback);
}

export default function ExtensionReleasePublisher({ latestVersion, onPublished }) {
  const [versionFile, setVersionFile] = useState(null);
  const [zipFile, setZipFile] = useState(null);
  const [preview, setPreview] = useState(null);
  const [busy, setBusy] = useState(false);
  const [notify, setNotify] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [releases, setReleases] = useState([]);
  const pickerRef = useRef(null);

  const loadReleases = useCallback(async () => {
    try {
      const body = await extensionReleaseAPI.listReleases();
      setReleases(body.releases || []);
    } catch {
      // history is optional; the publish box still works
    }
  }, []);

  useEffect(() => { void loadReleases(); }, [loadReleases]);

  const takeFiles = async (fileList) => {
    setError('');
    setNotice('');
    const files = [...(fileList || [])];
    const json = files.find((f) => f.name.toLowerCase().endsWith('.json')) || null;
    const zip = files.find((f) => f.name.toLowerCase().endsWith('.zip')) || null;
    if (json) setVersionFile(json);
    if (zip) setZipFile(zip);
    if (!json && !zip) {
      setError('Pick version.json and extension.zip (from the release script\'s release-output folder).');
      return;
    }
    if (json) {
      try {
        const info = JSON.parse(await json.text());
        setPreview(info);
      } catch {
        setPreview(null);
        setError('That version.json is not valid JSON.');
      }
    }
  };

  const reset = () => {
    setVersionFile(null);
    setZipFile(null);
    setPreview(null);
  };

  const publish = async () => {
    if (!versionFile || !zipFile) return;
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = await extensionReleaseAPI.publishRelease(versionFile, zipFile, { notify });
      setNotice(`Published ${result.version} (${kb(result.sizeBytes)}). ${result.notified ? `${result.notified} signed-in user${result.notified === 1 ? '' : 's'} notified. ` : ''}It installs by itself on each computer when the user is away (where Chrome allows it) — use “Force update” to push it now.`);
      reset();
      await loadReleases();
      onPublished?.();
    } catch (err) {
      setError(errorText(err, 'Publishing failed.'));
    } finally {
      setBusy(false);
    }
  };

  const makeCurrent = async (version) => {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      await extensionReleaseAPI.makeReleaseCurrent(version);
      setNotice(`${version} is now served to new installs. Browsers already on a newer version keep theirs until you publish the rollback release.`);
      await loadReleases();
      onPublished?.();
    } catch (err) {
      setError(errorText(err, 'Could not switch release.'));
    } finally {
      setBusy(false);
    }
  };

  const versionMismatch = preview?.version && zipFile && preview.size && preview.size !== zipFile.size;

  return (
    <section className="aev-publish" aria-label="Publish a new extension release">
      <div className="aev-publish-head">
        <div>
          <strong>Publish a new release</strong>
          <small>
            Run <code>release_extension.py build</code>, then upload the two files from its <code>release-output</code> folder.
            {latestVersion ? <> Current release: <b>v{latestVersion}</b>.</> : ' No release published yet.'}
          </small>
        </div>
      </div>

      <div
        className="aev-drop"
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => { e.preventDefault(); void takeFiles(e.dataTransfer.files); }}
      >
        <button type="button" className="aev-btn" onClick={() => pickerRef.current?.click()} disabled={busy}>
          Choose files…
        </button>
        <input
          ref={pickerRef}
          type="file"
          multiple
          accept=".json,.zip,application/json,application/zip"
          hidden
          onChange={(e) => { void takeFiles(e.target.files); e.target.value = ''; }}
        />
        <span className={`aev-file${versionFile ? ' is-set' : ''}`}>{versionFile ? `✓ ${versionFile.name}` : 'version.json'}</span>
        <span className={`aev-file${zipFile ? ' is-set' : ''}`}>{zipFile ? `✓ ${zipFile.name} (${kb(zipFile.size)})` : 'extension.zip'}</span>
        <small>or drop both files here</small>
      </div>

      {preview && (
        <p className="aev-preview">
          About to publish <b>v{preview.version}</b>
          {preview.rollbackOf ? <> · <b>rollback</b> to the code of v{preview.rollbackOf}</> : ''}
          {preview.files ? ` · ${preview.files} files` : ''}
          {preview.notes ? ` · “${preview.notes}”` : ''}
          {versionMismatch && <span className="aev-err"> — this zip does not match the version.json (size differs)</span>}
        </p>
      )}

      <div className="aev-publish-actions">
        <button type="button" className="aev-btn aev-btn--primary" onClick={() => void publish()}
          disabled={busy || !versionFile || !zipFile}>
          {busy ? 'Checking & publishing…' : 'Publish release'}
        </button>
        {(versionFile || zipFile) && !busy && (
          <button type="button" className="aev-btn aev-btn--quiet" onClick={reset}>Clear</button>
        )}
        <label className="aev-notify" title="Turn off for test releases, so nobody gets a notification or phone push">
          <input type="checkbox" checked={notify} onChange={(e) => setNotify(e.target.checked)} disabled={busy} />
          Notify everyone (dashboard + push)
        </label>
      </div>

      {notice && <div className="aev-notice" role="status">{notice}</div>}
      {error && <div className="aev-alert" role="alert">{error}</div>}

      <ExtensionReleaseHistory
        releases={releases}
        busy={busy}
        onMakeCurrent={(version) => void makeCurrent(version)}
        onError={(message) => { setNotice(''); setError(message); }}
      />
    </section>
  );
}
