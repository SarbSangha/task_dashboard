import { useState } from 'react';
import { extensionReleaseAPI } from '../../../../services/extensionReleaseAPI';
import { formatDateTimeIndia } from '../../../../utils/dateTime';

/**
 * Admin Queue -> Extension Versions -> Release history.
 * Every published release is kept on the server (zip + version.json). In an
 * emergency an old one is brought back by RE-RELEASING its code under a new,
 * higher version (release_extension.py rollback) - extensions only install
 * versions newer than their own, so serving the old number again would not
 * reach browsers that already took the bad release.
 */

const kb = (bytes) => `${Math.max(1, Math.round((bytes || 0) / 1024))} KB`;

const versionTuple = (v) => `${v || ''}`.split('.').map((n) => parseInt(n, 10) || 0);
const compareVersions = (a, b) => {
  const pa = versionTuple(a);
  const pb = versionTuple(b);
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d) return d > 0 ? 1 : -1;
  }
  return 0;
};
const nextVersion = (v) => {
  const parts = versionTuple(v);
  parts[parts.length - 1] += 1;
  return parts.join('.');
};
const zipName = (version) => `rmw-tool-hub-extension-${version}.zip`;

function CopyCommand({ text }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="aev-cmd">
      <code>{text}</code>
      <button
        type="button"
        className="aev-btn"
        onClick={async () => {
          try { await navigator.clipboard.writeText(text); setCopied(true); window.setTimeout(() => setCopied(false), 1500); } catch { /* ignore */ }
        }}
      >
        {copied ? 'Copied' : 'Copy'}
      </button>
    </div>
  );
}

export default function ExtensionReleaseHistory({ releases, busy, onMakeCurrent, onError }) {
  const [rollbackFor, setRollbackFor] = useState(null);
  const [downloading, setDownloading] = useState('');

  if (!releases.length) return null;

  const highest = releases.reduce((max, r) => (compareVersions(r.version, max) > 0 ? r.version : max), '0');
  const target = nextVersion(highest);

  const download = async (version) => {
    setDownloading(version);
    try {
      const blob = await extensionReleaseAPI.downloadRelease(version);
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = zipName(version);
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 2000);
    } catch (err) {
      onError?.(err?.response?.status === 404
        ? `Release ${version} is no longer stored on the server.`
        : `Could not download ${version}: ${err?.message || 'unknown error'}`);
    } finally {
      setDownloading('');
    }
  };

  return (
    <section className="aev-history-card" aria-label="Release history">
      <div className="aev-history-head">
        <div>
          <strong>Release history</strong>
          <small>
            Every release is kept here. If one breaks, roll back to an earlier one — its code goes out again as
            <b> v{target}</b>, so every browser installs it, including those already on the broken version.
          </small>
        </div>
        <span className="aev-badge aev-badge--muted">{releases.length} release{releases.length === 1 ? '' : 's'}</span>
      </div>

      <ul className="aev-history">
        {releases.map((r) => {
          const open = rollbackFor === r.version;
          const canRollBack = compareVersions(r.version, highest) < 0;
          const command = 'cd browser-extension; ..\\backend\\venv\\Scripts\\python.exe release_extension.py rollback '
            + `--zip "$env:USERPROFILE\\Downloads\\${zipName(r.version)}" --version ${target}`;
          return (
            <li key={r.version} className={`${r.isCurrent ? 'is-current' : ''}${open ? ' is-open' : ''}`}>
              <div className="aev-history-row">
                <div className="aev-history-main">
                  <span className="aev-history-version">
                    <code>v{r.version}</code>
                    {r.isCurrent && <span className="aev-badge aev-badge--ok">Current</span>}
                    {r.rollbackOf && <span className="aev-badge aev-badge--info">Rollback of v{r.rollbackOf}</span>}
                  </span>
                  <small>
                    {formatDateTimeIndia(r.uploadedAt)}{r.uploadedBy ? ` · ${r.uploadedBy}` : ''} · {kb(r.sizeBytes)}
                    {r.files ? ` · ${r.files} files` : ''}
                  </small>
                  {r.notes && <span className="aev-history-notes">{r.notes}</span>}
                </div>
                <div className="aev-history-actions">
                  <button type="button" className="aev-btn" disabled={Boolean(downloading)} onClick={() => void download(r.version)}
                    title={r.sha256 ? `SHA-256 ${r.sha256}` : undefined}>
                    {downloading === r.version ? 'Downloading…' : 'Download zip'}
                  </button>
                  {canRollBack && (
                    <button type="button" className={`aev-btn${open ? '' : ' aev-btn--warn'}`} onClick={() => setRollbackFor(open ? null : r.version)}>
                      {open ? 'Close' : 'Roll back to this'}
                    </button>
                  )}
                </div>
              </div>

              {open && (
                <div className="aev-rollback">
                  <strong>Roll back to v{r.version}</strong>
                  <ol>
                    <li>
                      <button type="button" className="aev-btn aev-btn--primary" disabled={Boolean(downloading)} onClick={() => void download(r.version)}>
                        {downloading === r.version ? 'Downloading…' : `Download v${r.version}`}
                      </button>
                      {' '}It saves as <code>{zipName(r.version)}</code> in Downloads (fix the path below if Chrome renamed it).
                    </li>
                    <li>
                      On the computer with the signing key, run this in the project folder (PowerShell). It re-signs the
                      v{r.version} code as <b>v{target}</b>:
                      <CopyCommand text={command} />
                    </li>
                    <li>
                      Upload the two files it writes (<code>release-output</code>) in <b>Publish a new release</b> above,
                      then <b>Force update all outdated</b> to push it now.
                    </li>
                    <li>
                      Before your next normal release, set <code>manifest.json</code> “version” higher than {target}.
                    </li>
                  </ol>
                  {!r.isCurrent && (
                    <p className="aev-rollback-alt">
                      Stop-gap while you do that:{' '}
                      <button type="button" className="aev-btn aev-btn--quiet aev-btn--link" disabled={busy} onClick={() => onMakeCurrent(r.version)}>
                        serve v{r.version} to new installs
                      </button>
                      {' '}— browsers already on v{highest} keep it until the rollback release is published.
                    </p>
                  )}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
