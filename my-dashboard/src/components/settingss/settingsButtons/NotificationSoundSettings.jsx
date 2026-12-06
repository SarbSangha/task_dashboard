import { useCallback, useEffect, useRef, useState } from 'react';
import { notificationSoundsAPI } from '../../../services/notificationSoundsAPI';
import { usePermissions } from '../../../hooks/usePermissions';
import {
  invalidateSoundConfig,
  loadSoundConfig,
  playNotificationSound,
  probeAudioFile,
  setSoundConfig,
} from '../../../utils/notificationSoundPlayer';
import './NotificationSoundSettings.css';

// Settings -> Notifications -> "Notification sound".
// Everyone: sound on/off, volume, play a test.
// Admins: upload a custom sound per kind of notification, or reset it to the
// built-in chime (backend: routers/notification_sounds_router.py).

const KINDS = [
  { id: 'messages', label: 'Chat messages', adminOnly: false },
  { id: 'tasks', label: 'Task notifications', adminOnly: false },
  { id: 'admin', label: 'Admin alerts', adminOnly: true },
];
const MAX_SECONDS = 10;

function errorText(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === 'string' && detail.trim() ? detail : (error?.message || fallback);
}

const kb = (bytes) => `${Math.max(1, Math.round((bytes || 0) / 1024))} KB`;

async function preview(category, volume) {
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) return;
  const ctx = new AudioContextClass();          // created on a click, so it may play
  try {
    if (ctx.state === 'suspended') await ctx.resume().catch(() => {});
    await playNotificationSound(ctx, category, { ignorePreference: true, volume });
  } finally {
    // Always released, even if playing failed (browsers cap open audio contexts).
    window.setTimeout(() => void ctx.close?.().catch?.(() => {}), 12000);
  }
}

export default function NotificationSoundSettings() {
  const { isAdmin } = usePermissions();
  const [settings, setSettings] = useState(null);
  const [volume, setVolume] = useState(80);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const fileInputs = useRef({});

  const load = useCallback(async () => {
    try {
      const body = await loadSoundConfig({ force: true });
      setSettings(body);
      setVolume(Number(body.volume ?? 80));
    } catch (err) {
      setError(errorText(err, 'Could not load sound settings.'));
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // Round 11 (BUG-R11-F4-08): only the NEWEST save may update the slider. Each key-up (even Tab
  // / Shift) used to save, answers came back in any order, and an older one snapped the slider
  // (and the shared sound config) back to an earlier volume.
  const saveSeqRef = useRef(0);
  const volumeDirtyRef = useRef(false);
  const savePrefs = async (next) => {
    const seq = ++saveSeqRef.current;
    setError('');
    setBusy('prefs');
    try {
      const body = await notificationSoundsAPI.savePreferences(next);
      if (seq !== saveSeqRef.current) return;           // a newer save is on its way
      const merged = setSoundConfig({ enabled: body.enabled, volume: body.volume });
      setSettings(merged);
      if (!volumeDirtyRef.current) setVolume(Number(body.volume));
    } catch (err) {
      if (seq === saveSeqRef.current) setError(errorText(err, 'Could not save.'));
    } finally {
      if (seq === saveSeqRef.current) setBusy('');
    }
  };

  // The slider saves once it settles (0.5 s after the last change), and only a real change -
  // no save per arrow key, none for Tab / Shift.
  useEffect(() => {
    if (!volumeDirtyRef.current) return undefined;
    const id = setTimeout(() => {
      volumeDirtyRef.current = false;
      if (Number(settings?.volume) !== Number(volume)) void savePrefs({ enabled: settings?.enabled !== false, volume });
    }, 500);
    return () => clearTimeout(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [volume]);

  const onPickFile = async (category, file) => {
    if (!file) return;
    setError('');
    setNotice('');
    const maxBytes = settings?.maxBytes || 1024 * 1024;
    if (file.size > maxBytes) {
      setError(`That file is ${kb(file.size)}; sounds can be at most ${kb(maxBytes)}.`);
      return;
    }
    let seconds = null;
    try {
      seconds = await probeAudioFile(file);
    } catch {
      setError('This browser cannot play that file. Use MP3, WAV, OGG, M4A or WebM.');
      return;
    }
    if (seconds && seconds > MAX_SECONDS) {
      setError(`That sound is ${seconds.toFixed(1)} seconds long; keep notification sounds under ${MAX_SECONDS} seconds.`);
      return;
    }
    setBusy(category);
    try {
      const body = await notificationSoundsAPI.uploadSound(category, file);
      invalidateSoundConfig();
      setSettings(setSoundConfig({ sounds: body.sounds }));
      setNotice(`${KINDS.find((k) => k.id === category)?.label}: now plays “${file.name}”.`);
    } catch (err) {
      setError(errorText(err, 'Upload failed.'));
    } finally {
      setBusy('');
    }
  };

  const onReset = async (category) => {
    setError('');
    setNotice('');
    setBusy(category);
    try {
      const body = await notificationSoundsAPI.resetSound(category);
      setSettings(setSoundConfig({ sounds: body.sounds }));
      setNotice(`${KINDS.find((k) => k.id === category)?.label}: back to the built-in chime.`);
    } catch (err) {
      setError(errorText(err, 'Could not reset.'));
    } finally {
      setBusy('');
    }
  };

  if (!settings) {
    return <section className="nss-root"><p className="nss-muted">{error || 'Loading sound settings…'}</p></section>;
  }

  const enabled = settings.enabled !== false;
  const kinds = KINDS.filter((k) => isAdmin || !k.adminOnly);

  return (
    <section className="nss-root" aria-label="Notification sound">
      <div className="nss-row">
        <div>
          <strong>Notification sound</strong>
          <p className="nss-muted">Plays when a notification arrives while the dashboard is open.</p>
        </div>
        <label className="nss-switch">
          <input
            type="checkbox"
            checked={enabled}
            disabled={busy === 'prefs'}
            onChange={(e) => void savePrefs({ enabled: e.target.checked, volume })}
          />
          <span>{enabled ? 'On' : 'Off'}</span>
        </label>
      </div>

      <div className={`nss-row nss-volume${enabled ? '' : ' nss-disabled'}`}>
        <label htmlFor="nss-volume">Volume</label>
        <input
          id="nss-volume"
          type="range"
          min="0"
          max="100"
          step="5"
          value={volume}
          disabled={!enabled}
          onChange={(e) => { volumeDirtyRef.current = true; setVolume(Number(e.target.value)); }}
        />
        <span className="nss-volume-n">{volume}%</span>
      </div>

      <ul className="nss-kinds">
        {kinds.map((kind) => {
          const sound = settings.sounds?.[kind.id] || {};
          return (
            <li key={kind.id} className="nss-kind">
              <div className="nss-kind-text">
                <span>{kind.label}</span>
                <small className="nss-muted">
                  {sound.custom ? `Custom: ${sound.fileName} (${kb(sound.sizeBytes)})` : 'Built-in chime'}
                </small>
              </div>
              <div className="nss-kind-actions">
                <button type="button" className="nss-btn" onClick={() => void preview(kind.id, volume)}
                  disabled={busy === kind.id} aria-label={`Play ${kind.label} sound`}>
                  ▶ Play
                </button>
                {isAdmin && (
                  <>
                    <button type="button" className="nss-btn" disabled={!!busy}
                      onClick={() => fileInputs.current[kind.id]?.click()}>
                      {busy === kind.id ? 'Saving…' : sound.custom ? 'Replace' : 'Upload'}
                    </button>
                    <input
                      ref={(el) => { fileInputs.current[kind.id] = el; }}
                      type="file"
                      accept="audio/*,.mp3,.wav,.ogg,.m4a,.webm"
                      hidden
                      onChange={(e) => {
                        const file = e.target.files?.[0];
                        e.target.value = '';
                        void onPickFile(kind.id, file);
                      }}
                    />
                    {sound.custom && (
                      <button type="button" className="nss-btn nss-btn--quiet" disabled={!!busy}
                        onClick={() => void onReset(kind.id)}>
                        Use chime
                      </button>
                    )}
                  </>
                )}
              </div>
            </li>
          );
        })}
      </ul>

      {isAdmin && (
        <p className="nss-muted nss-admin-note">
          Admin: custom sounds apply to everyone. MP3, WAV, OGG, M4A or WebM, up to {kb(settings.maxBytes)} and {MAX_SECONDS} seconds.
        </p>
      )}
      {notice && <p className="nss-notice" role="status">{notice}</p>}
      {error && <p className="nss-error" role="alert">{error}</p>}
    </section>
  );
}
