import { safeHref } from '../../../utils/safeUrl';
import { useCallback, useEffect, useState } from 'react';
import api, { API_URL } from '../../../services/api';
import { detectExtension } from '../../../utils/extensionPresence';
import { formatDateTimeIndia } from '../../../utils/dateTime';
import {
  folderPickerSupported, installIntoFolder, INSTALL_PATH, INSTALL_ROOT_NAME, INSTALL_ROOT_PATH, SUBFOLDER_NAME,
} from '../../../utils/extensionFolderInstaller';
import SettingsPanelShell from './SettingsPanelShell';
import './ExtensionInstallPanel.css';

// Settings -> Browser Extension.
// Websites cannot install Chrome extensions, so this panel does the next best
// thing: shows whether this browser has the extension (and which version),
// offers the latest signed release as a download, and walks through the
// one-time "Load unpacked" install. After that, updates install themselves.

const compareVersions = (a, b) => {
  const pa = `${a || ''}`.split('.').map((n) => parseInt(n, 10) || 0);
  const pb = `${b || ''}`.split('.').map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i += 1) {
    const d = (pa[i] || 0) - (pb[i] || 0);
    if (d) return d > 0 ? 1 : -1;
  }
  return 0;
};

function CopyText({ text }) {
  const [copied, setCopied] = useState(false);
  return (
    <span className="eip-copy">
      <code>{text}</code>
      <button
        type="button"
        onClick={async () => {
          try { await navigator.clipboard.writeText(text); setCopied(true); window.setTimeout(() => setCopied(false), 1500); } catch { /* ignore */ }
        }}
      >
        {copied ? 'Copied' : 'Copy'}
      </button>
    </span>
  );
}

export default function ExtensionInstallPanel({ isOpen, onClose }) {
  const [presence, setPresence] = useState(null);       // { installed, version }
  const [latest, setLatest] = useState(null);           // version.json or null
  const [checking, setChecking] = useState(false);
  const [accountInstalls, setAccountInstalls] = useState([]);   // this user's browsers that reported in (7 days)
  const [installing, setInstalling] = useState(false);
  const [stage, setStage] = useState('');
  const [progress, setProgress] = useState(null);       // { done, total }
  const [installResult, setInstallResult] = useState(null);
  const [installError, setInstallError] = useState('');

  const pickAndInstall = async () => {
    setInstallError('');
    setInstallResult(null);
    let picked;
    try {
      picked = await window.showDirectoryPicker({ id: 'rmw-extension-install', mode: 'readwrite' });
    } catch (error) {
      if (error?.name !== 'AbortError') {
        setInstallError(`Chrome would not open that folder (${error?.message || error}). Pick or create the folder ${INSTALL_ROOT_PATH} instead.`);
      }
      return;                                          // cancelled: nothing happened
    }
    setInstalling(true);
    setProgress(null);
    try {
      const result = await installIntoFolder(picked, {
        onStage: setStage,
        onProgress: (done, total) => setProgress({ done, total }),
      });
      setInstallResult(result);
    } catch (error) {
      const detail = error?.response?.data?.detail;
      setInstallError(typeof detail === 'string' ? detail : (error?.message || 'Installing failed.'));
    } finally {
      setInstalling(false);
      setStage('');
    }
  };

  const refresh = useCallback(async () => {
    setChecking(true);
    const [found, release, mine] = await Promise.all([
      detectExtension(),
      api.get('/api/extension-release/version.json').then((r) => r.data).catch(() => null),
      api.get('/api/extension-release/installs/mine').then((r) => r.data?.installs || []).catch(() => []),
    ]);
    setPresence(found);
    setLatest(release);
    setAccountInstalls(mine);
    setChecking(false);
  }, []);

  useEffect(() => {
    if (isOpen) void refresh();
  }, [isOpen, refresh]);

  if (!isOpen) return null;

  const latestVersion = latest?.version || '';
  const installed = presence?.installed;
  const upToDate = installed && latestVersion && compareVersions(presence.version, latestVersion) >= 0;
  const downloadUrl = `${`${API_URL}`.replace(/\/+$/, '')}/api/extension-release/extension.zip`;

  let status;
  if (!presence || checking) status = { cls: 'is-checking', title: 'Checking this browser…', text: '' };
  else if (upToDate) status = { cls: 'is-ok', title: `Installed — version ${presence.version}`, text: 'You have the latest version. Updates install by themselves.' };
  else if (installed) status = { cls: 'is-warn', title: `Installed — version ${presence.version}`, text: `Version ${latestVersion} is available. It installs by itself when you step away, or open the extension and click Update.` };
  else if (accountInstalls.length) {
    // Not detected here, but this account's extension has been reporting in:
    // most likely an older copy in this browser that can't answer the check.
    const recent = accountInstalls[0];
    status = {
      cls: 'is-warn',
      title: `Installed on your account — version ${recent.version}`,
      text: `${recent.browser || 'A browser'}${recent.platform ? ` on ${recent.platform}` : ''} last checked in ${formatDateTimeIndia(recent.lastSeenAt)}. `
        + 'The copy in this browser is too old to confirm itself here: click ↻ Reload on it in chrome://extensions (or let it update), then Check again. '
        + 'Only install below if this browser really has no RMW extension.',
    };
  } else status = { cls: 'is-missing', title: 'Not installed in this browser', text: 'Follow the steps below once. After that, updates install by themselves.' };

  return (
    <SettingsPanelShell
      title="Browser Extension"
      subtitle="RMW Tool Hub — auto sign-in and usage tracking"
      icon="extension"
      className="is-wide eip-panel"
      onClose={onClose}
      badge={latestVersion ? <span className="sps-chip is-primary">Latest v{latestVersion}</span> : null}
    >
        <div className="eip-body">
          <div className={`eip-status ${status.cls}`} role="status">
            <span className="eip-status-icon" aria-hidden="true">
              {status.cls === 'is-checking' ? <span className="sps-spinner" /> : (
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                  {status.cls === 'is-ok' && <path d="M5 12.5l4.5 4.5L19 7.5" />}
                  {status.cls === 'is-warn' && <path d="M12 8v5M12 16.5v.5M10.3 3.9L2.4 18a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z" />}
                  {status.cls === 'is-missing' && <path d="M12 4v11m0 0l-4-4m4 4l4-4M5 20h14" />}
                </svg>
              )}
            </span>
            <span className="eip-status-text">
              <strong>{status.title}</strong>
              {status.text && <span>{status.text}</span>}
            </span>
            <button type="button" className="sps-btn is-small" onClick={() => void refresh()} disabled={checking}>
              {checking ? 'Checking…' : 'Check again'}
            </button>
          </div>

          {!upToDate && (
            <>
              {!installed && (
                <p className="eip-note">
                  Already using an older RMW extension? Older versions can't be detected here — remove the old one in
                  <code> chrome://extensions </code> first, so you don't run two copies.
                </p>
              )}

              {folderPickerSupported() && (
                <div className="eip-install">
                  <button
                    type="button"
                    className="eip-download"
                    onClick={() => void pickAndInstall()}
                    disabled={installing || !latestVersion}
                  >
                    {installing ? 'Installing…' : `Install to a folder…${latestVersion ? ` (v${latestVersion})` : ''}`}
                  </button>
                  <small>
                    Puts the extension&apos;s code straight onto this computer — no zip to save or extract. In the folder window click
                    <b> Local Disk (C:)</b> → <b>New folder</b> → name it <code>{INSTALL_ROOT_NAME}</code> → open it → <b>Select Folder</b>,
                    then allow editing. The code goes into <code>{INSTALL_PATH}</code>.
                  </small>
                  {installing && (
                    <div className="eip-progress" role="status">
                      <span>{stage}</span>
                      {progress && <progress max={progress.total} value={progress.done} />}
                    </div>
                  )}
                  {installError && <p className="eip-error" role="alert">{installError}</p>}
                  {installResult && (
                    <div className="eip-result" role="status">
                      <strong>
                        {installResult.mode === 'repair'
                          ? `Updated “${installResult.folderLabel}” to version ${installResult.version}`
                            + ` (${installResult.writtenCount || 0} of ${installResult.fileCount} files changed).`
                          : `Installed version ${installResult.version} into “${installResult.folderLabel}”.`}
                      </strong>
                      <span>
                        {installResult.mode === 'repair'
                          ? 'If it is already loaded in Chrome, click ↻ Reload on it in chrome://extensions.'
                          : 'Now load it in Chrome once — steps below.'}
                      </span>
                    </div>
                  )}
                </div>
              )}

              <ol className="eip-steps">
                {folderPickerSupported() ? (
                  <li>
                    Click <b>Install to a folder…</b> above and pick or create <code>{INSTALL_ROOT_PATH}</code>. The extension&apos;s
                    code lands in <code>{INSTALL_PATH}</code>. Don&apos;t delete, move or rename it later — Chrome runs the
                    extension from it and updates install into it.
                  </li>
                ) : (
                  <li>
                    <b>Download</b> the zip below and extract it (right-click → <b>Extract All…</b>) to
                    <CopyText text={INSTALL_PATH} />. Don&apos;t delete, move or rename it later.
                  </li>
                )}
                <li>
                  <b>Open Chrome&apos;s extensions page</b>: paste this into the address bar <CopyText text="chrome://extensions" />
                </li>
                <li>
                  Turn on <b>Developer mode</b> (switch at the top right).
                </li>
                <li>
                  Click <b>Load unpacked</b> and select <b>{installResult ? `“${installResult.folderLabel}”` : `${INSTALL_PATH}`}</b> —
                  the <b>{SUBFOLDER_NAME}</b> folder inside <b>{INSTALL_ROOT_NAME}</b>, the one that contains <code>manifest.json</code>.
                </li>
                <li>
                  A <b>welcome page</b> opens: click <b>Allow automatic updates</b>, pick <b>{INSTALL_ROOT_PATH}</b> again
                  (or the <b>{SUBFOLDER_NAME}</b> folder inside it), and choose
                  <b> “Allow on every visit”</b> if Chrome offers it. From then on, updates install by themselves.
                </li>
                <li>
                  Come back here and click <b>Check again</b> — it should say <b>Installed</b>.
                </li>
              </ol>

              <details className="eip-manual" open={!folderPickerSupported()}>
                <summary>Prefer to download the zip yourself?</summary>
                <a
                  className={`eip-download eip-download--secondary${latestVersion ? '' : ' is-disabled'}`}
                  href={safeHref(latestVersion ? downloadUrl : undefined)}
                  aria-disabled={!latestVersion}
                >
                  {latestVersion
                    ? `Download extension v${latestVersion} (.zip)`
                    : (checking || !presence ? 'Loading latest version…' : 'No release published yet')}
                </a>
                <p className="eip-note">
                  If Chrome asks where to save it: <b>Local Disk (C:)</b> → <b>New folder</b> → <code>{INSTALL_ROOT_NAME}</code> → save there
                  (Windows doesn&apos;t allow saving files loose in <code>C:\</code> itself). Then right-click the zip →
                  <b> Extract All…</b> → <CopyText text={INSTALL_PATH} /> and load that folder in step 4.
                  Avoid <code>Program Files</code>, <code>Windows</code> and OneDrive-synced folders.
                </p>
              </details>
            </>
          )}
        </div>
    </SettingsPanelShell>
  );
}
