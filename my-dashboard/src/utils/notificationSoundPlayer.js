// Plays the notification sound for a kind of notification:
//   'messages' (chat), 'tasks' (task / workflow events), 'admin' (new admin requests).
// Uses the admin-uploaded sound for that kind when there is one, otherwise the
// built-in two-note chime the dashboard always had. Honours the user's on/off
// switch and volume. Settings are cached and refreshed every few minutes, and
// immediately when they change (in this tab or another one).
import { notificationSoundsAPI } from '../services/notificationSoundsAPI';

export const SOUND_CATEGORIES = ['messages', 'tasks', 'admin'];
const CONFIG_TTL_MS = 5 * 60 * 1000;
const CHANGED_STORAGE_KEY = 'rmw_notification_sounds_changed_v1';
const DEFAULTS = { enabled: true, volume: 80, sounds: {}, maxBytes: 1024 * 1024 };

let config = null;
let configLoadedAt = 0;
let configPromise = null;
const decoded = new Map();   // "category:version" -> Promise<AudioBuffer | null>

export function invalidateSoundConfig() {
  configLoadedAt = 0;
}

// Another dashboard tab saved new settings.
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event) => {
    if (event.key === CHANGED_STORAGE_KEY) invalidateSoundConfig();
  });
}

export async function loadSoundConfig({ force = false } = {}) {
  const fresh = config && Date.now() - configLoadedAt < CONFIG_TTL_MS;
  if (fresh && !force) return config;
  if (!configPromise) {
    configPromise = notificationSoundsAPI.getSettings()
      .then((body) => {
        config = { ...DEFAULTS, ...body };
        configLoadedAt = Date.now();
        return config;
      })
      .catch(() => config || DEFAULTS)   // offline/old server: keep what we had, or the chime
      .finally(() => { configPromise = null; });
  }
  return configPromise;
}

// After the settings panel saved something: use it now, and tell other tabs.
export function setSoundConfig(next) {
  config = { ...DEFAULTS, ...(config || {}), ...next };
  configLoadedAt = Date.now();
  try {
    window.localStorage.setItem(CHANGED_STORAGE_KEY, `${Date.now()}`);
  } catch {
    // no-op
  }
  return config;
}

function decodeAudio(ctx, arrayBuffer) {
  // Older Safari only has the callback form.
  return new Promise((resolve, reject) => {
    const result = ctx.decodeAudioData(arrayBuffer, resolve, reject);
    if (result && typeof result.then === 'function') result.then(resolve, reject);
  });
}

function customBuffer(ctx, category, cfg) {
  const sound = cfg?.sounds?.[category];
  if (!sound?.custom || !sound.version) return Promise.resolve(null);
  const key = `${category}:${sound.version}`;
  if (!decoded.has(key)) {
    decoded.set(key, notificationSoundsAPI.fetchSound(category, sound.version)
      .then((bytes) => decodeAudio(ctx, bytes))
      .catch(() => {
        decoded.delete(key);          // try again next time
        return null;                  // and fall back to the chime now
      }));
  }
  return decoded.get(key);
}

// Fetch + decode every custom sound ahead of time so the first alert is instant.
export async function preloadNotificationSounds(ctx) {
  if (!ctx) return;
  const cfg = await loadSoundConfig();
  await Promise.all(SOUND_CATEGORIES.map((category) => customBuffer(ctx, category, cfg)));
}

function playChime(ctx, volume) {
  const nowAt = ctx.currentTime + 0.02;
  const master = ctx.createGain();
  master.connect(ctx.destination);
  // 80 (the default) plays exactly as loud as the original chime.
  master.gain.setValueAtTime(volume / 0.8, nowAt);
  [
    { frequency: 880, start: 0, duration: 0.09, gain: 0.12 },
    { frequency: 1174.66, start: 0.12, duration: 0.14, gain: 0.1 },
  ].forEach((note) => {
    const oscillator = ctx.createOscillator();
    const noteGain = ctx.createGain();
    oscillator.type = 'sine';
    oscillator.frequency.setValueAtTime(note.frequency, nowAt + note.start);
    noteGain.gain.setValueAtTime(0.0001, nowAt + note.start);
    noteGain.gain.exponentialRampToValueAtTime(note.gain, nowAt + note.start + 0.012);
    noteGain.gain.exponentialRampToValueAtTime(0.0001, nowAt + note.start + note.duration);
    oscillator.connect(noteGain);
    noteGain.connect(master);
    oscillator.start(nowAt + note.start);
    oscillator.stop(nowAt + note.start + note.duration + 0.03);
  });
  return 'chime';
}

function playBuffer(ctx, buffer, volume) {
  const source = ctx.createBufferSource();
  const gain = ctx.createGain();
  source.buffer = buffer;
  gain.gain.setValueAtTime(volume, ctx.currentTime);
  source.connect(gain);
  gain.connect(ctx.destination);
  source.start(ctx.currentTime + 0.01);
  return 'custom';
}

/**
 * Play the sound for `category` on a running AudioContext.
 * Returns 'custom' | 'chime' | null (null = not played: switched off, volume 0).
 * opts.ignorePreference / opts.volume: for the settings panel's preview.
 */
export async function playNotificationSound(ctx, category, opts = {}) {
  if (!ctx || ctx.state !== 'running') return null;
  const cfg = await loadSoundConfig();
  if (!opts.ignorePreference && cfg.enabled === false) return null;
  const volume = Math.max(0, Math.min(100, Number(opts.volume ?? cfg.volume ?? DEFAULTS.volume))) / 100;
  if (volume === 0) return null;
  const buffer = await customBuffer(ctx, category, cfg);
  return buffer ? playBuffer(ctx, buffer, volume) : playChime(ctx, volume);
}

/** Can this browser play the file? Returns its duration in seconds (rejects if not). */
export async function probeAudioFile(file) {
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) return null;
  const ctx = new AudioContextClass();
  try {
    const buffer = await decodeAudio(ctx, await file.arrayBuffer());
    return buffer.duration;
  } finally {
    void ctx.close?.().catch?.(() => {});
  }
}
