import { safeHref } from '../../../../../../utils/safeUrl';
import { useCallback, useEffect, useState, useRef } from 'react';
import { sunoCaptureAPI } from '../../../../../../services/api';
import AdminCardActions from '../../../../../common/AdminCardActions';
import { AdminMediaDrawerPreview } from '../../../../../common/AdminMediaPreview';
import { UserAvatar } from '../../../../../common/UserAvatar';
// JsonViewer is byte-for-byte identical across every provider folder (no
// Suno-specific logic inside it, just a generic JSON pretty-printer built on
// copyTextToClipboard) - reused directly from elevenlabs-capture instead of
// duplicating a provider-agnostic file, per that folder's own JsonViewer.jsx
// comment.
import JsonViewer from '../elevenlabs-capture/JsonViewer';
import {
  copyTextToClipboard,
  formatAbsoluteTime,
  formatCount,
  getOwnershipStatusMeta,
  normalizeApiError,
} from './sunoCaptureUtils';
// Renders with Kling's drawer classes - mirrors
// elevenlabs-capture/GenerationDetailPanel.jsx, minus a dedicated owner-user
// fetch/panel (GET /api/providers/suno/users/{id} doesn't exist for this
// provider either) - instead the /generations endpoints batch-attach
// ownerName server-side, same as ElevenLabs, falling back to "User #<id>"
// only if that lookup came back empty (deleted/missing user).
import '../../../trending/kling/KlingGenerationDrawer.css';

function MetaField({ label, value }) {
  if (value === null || value === undefined || value === '') return null;
  return (
    <div>
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  );
}

const ASSET_MIRROR_STATUS_LABEL = {
  pending: 'Pending',
  mirrored: 'Mirrored',
  failed: 'Failed',
  skipped: 'Skipped (no audio output)',
};

export default function GenerationDetailPanel({ generationId, onGenerationUpdated, onGenerationDeleted }) {
  const [generation, setGeneration] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  // Round 9 (BUG-F2-09): only the newest load (the generation now selected) may set state.
  const loadTokenRef = useRef(0);
  const load = useCallback(async (id) => {
    if (!id) return;
    const token = ++loadTokenRef.current;
    setLoading(true);
    setError('');
    try {
      const response = await sunoCaptureAPI.getGeneration(id);
      if (token !== loadTokenRef.current) return;
      setGeneration(response.data);
    } catch (fetchError) {
      if (token !== loadTokenRef.current) return;
      setError(normalizeApiError(fetchError, 'Unable to load this generation.'));
    } finally {
      if (token === loadTokenRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    // A's card (with its edit / delete actions) must not stay on screen while B loads
    // (verifier, 2026-11-30).
    setGeneration(null);
    if (generationId) load(generationId);
  }, [generationId, load]);

  if (loading && !generation) {
    return <p className="kling-drawer-future-note">Loading…</p>;
  }

  if (error) {
    return <p className="kling-drawer-inline-error">{error}</p>;
  }

  if (!generation) return null;

  const ownershipMeta = getOwnershipStatusMeta(generation.ownershipStatus);
  // mirroredAssetUrl is our own permanent R2 copy of the audio - preferred
  // once it exists, since Suno's own mediaUrl may be time-limited/expiring.
  // Falls back to mediaUrl for anything not mirrored yet - same "our
  // mirrored copy first, provider's original as fallback" idiom
  // elevenlabs-capture/GenerationDetailPanel.jsx uses for mirroredAssetUrl
  // || mediaUrl.
  const primaryAudioUrl = generation.mirroredAssetUrl || generation.mediaUrl || null;
  const ownerLabel = generation.ownerName || (generation.ownerUserId ? `User #${generation.ownerUserId}` : 'Unclaimed — not yet attributed');

  const copyPrompt = async () => {
    if (!generation.prompt) return;
    await copyTextToClipboard(generation.prompt);
  };

  return (
    <>
      <div className="kling-drawer-preview">
        {generation.adminMedia ? (
          <AdminMediaDrawerPreview media={generation.adminMedia} />
        ) : primaryAudioUrl ? (
          <audio
            src={primaryAudioUrl}
            className="kling-drawer-preview-media"
            controls
            preload="metadata"
          />
        ) : (
          <div className="kling-drawer-preview-empty">
            {generation.assetMirrorStatus === 'skipped'
              ? 'This generation has no audio output (generation failed or was never rendered).'
              : "Audio not available yet — Suno's media URL for this generation hasn't resolved or been mirrored yet."}
          </div>
        )}
      </div>

      <div className="kling-drawer-actions">
        {primaryAudioUrl && (
          <a href={safeHref(primaryAudioUrl)} target="_blank" rel="noreferrer" className="kling-drawer-action-btn">
            Open Original
          </a>
        )}
        {primaryAudioUrl && (
          <a href={safeHref(primaryAudioUrl)} download className="kling-drawer-action-btn">
            Download
          </a>
        )}
        <button type="button" className="kling-drawer-action-btn" onClick={copyPrompt} disabled={!generation.prompt}>
          Copy Prompt
        </button>
      </div>

      <AdminCardActions
        provider="suno"
        generation={generation}
        onUpdated={(data) => {
          setGeneration((prev) => ({ ...prev, ...data }));
          onGenerationUpdated?.(data);
        }}
        onDeleted={onGenerationDeleted}
      />

      <div className="kling-drawer-section">
        <div className="kling-drawer-owner-row">
          <UserAvatar name={generation.ownerName || (generation.ownerUserId ? `User #${generation.ownerUserId}` : 'Unclaimed')} size={36} />
          <div>
            <div className="kling-drawer-owner-name">{ownerLabel}</div>
          </div>
        </div>
      </div>

      <div className="kling-drawer-section">
        <h4>Prompt</h4>
        <p className="kling-drawer-prompt">{generation.prompt || 'No prompt captured for this generation.'}</p>
      </div>

      <div className="kling-drawer-section kling-drawer-metadata-grid">
        <MetaField label="Linked Task" value={generation.linkedTaskName} />
        <MetaField label="Linked Client" value={generation.linkedClientName} />
        <MetaField label="Model" value={generation.modelName} />
        <MetaField label="Model Version" value={generation.majorModelVersion} />
        <MetaField
          label="Credits Used"
          value={generation.creditsUsed !== null && generation.creditsUsed !== undefined ? formatCount(generation.creditsUsed) : 'Not available'}
        />
        <MetaField label="Ownership" value={ownershipMeta.label} />
        <MetaField label="Attribution Source" value={generation.ownershipSource} />
        <MetaField label="Audio Backup Status" value={ASSET_MIRROR_STATUS_LABEL[generation.assetMirrorStatus] || generation.assetMirrorStatus} />
        <MetaField label="Generated" value={formatAbsoluteTime(generation.providerCreatedAt)} />
        <MetaField label="Captured" value={formatAbsoluteTime(generation.createdAt)} />
        <MetaField label="Downloaded" value={generation.downloadedAt ? formatAbsoluteTime(generation.downloadedAt) : 'Not downloaded yet'} />
        <MetaField label="Creation ID" value={generation.creationId} />
      </div>

      <div className="kling-drawer-section kling-drawer-future">
        <h4>Raw Metadata</h4>
        <JsonViewer data={generation.metadata} label="Decoded history row metadata" collapsedByDefault />
      </div>
    </>
  );
}
