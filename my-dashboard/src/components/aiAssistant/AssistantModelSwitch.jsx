import React, { useState } from 'react';
import { assistantAPI } from '../../services/assistant';

// Admin-only panel inside RMW AI: switch the AI that answers everyone between
// Claude and Gemini, and pick the model. API keys stay on the server
// (backend/.env); a provider without its key is shown but can't be picked.
// Backend: GET/PUT /api/assistant/settings (services/assistant_settings.py).
const AssistantModelSwitch = ({ settings, onSaved, onClose }) => {
  const providers = settings?.providers || [];
  const [provider, setProvider] = useState(settings?.provider || 'claude');
  const [models, setModels] = useState({
    claude: settings?.claudeModel || '',
    gemini: settings?.geminiModel || '',
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  // The parent remounts this panel (key) when the saved settings change.

  const chosen = providers.find((p) => p.id === provider);
  const modelOptions = (() => {
    const list = chosen?.models || [];
    const current = models[provider];
    // Keep a model saved earlier (or set in .env) selectable even if it isn't listed.
    return current && !list.some((m) => m.id === current) ? [...list, { id: current, label: current }] : list;
  })();
  const unchanged = provider === settings?.provider
    && models.claude === (settings?.claudeModel || '')
    && models.gemini === (settings?.geminiModel || '');

  const handleSave = async () => {
    setSaving(true);
    setError('');
    try {
      const data = await assistantAPI.saveSettings({
        provider,
        claudeModel: models.claude,
        geminiModel: models.gemini,
      });
      onSaved?.(data);
    } catch (err) {
      const detail = err?.response?.data?.detail;
      setError(typeof detail === 'string' && detail ? detail : 'Could not save. Please try again.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="assistant-switch" role="region" aria-label="Choose the AI for RMW AI">
      <div className="assistant-switch-head">
        <strong>AI for everyone</strong>
        <span>Admins only. Applies to every user from their next question.</span>
      </div>

      <div className="assistant-switch-providers" role="radiogroup" aria-label="AI provider">
        {providers.map((p) => (
          <button
            key={p.id}
            type="button"
            role="radio"
            aria-checked={provider === p.id}
            className={`assistant-switch-provider${provider === p.id ? ' is-active' : ''}`}
            disabled={!p.configured || saving}
            onClick={() => setProvider(p.id)}
            title={p.configured ? undefined : `Add ${p.keyName} to the server's .env to enable ${p.label}`}
          >
            <span className="assistant-switch-provider-name">{p.label}</span>
            <span className="assistant-switch-provider-note">
              {p.configured ? (settings?.provider === p.id ? 'In use' : 'Ready') : `Needs ${p.keyName}`}
            </span>
          </button>
        ))}
      </div>

      <label className="assistant-switch-field">
        <span>{chosen?.label || 'Model'} model</span>
        <select
          value={models[provider] || ''}
          disabled={saving || !chosen?.configured}
          onChange={(e) => setModels((prev) => ({ ...prev, [provider]: e.target.value }))}
        >
          {modelOptions.map((m) => (
            <option key={m.id} value={m.id}>{m.label}</option>
          ))}
        </select>
      </label>

      {error && <p className="assistant-switch-error" role="alert">{error}</p>}

      <div className="assistant-switch-actions">
        <button type="button" className="assistant-switch-cancel" onClick={onClose} disabled={saving}>Close</button>
        <button
          type="button"
          className="assistant-switch-save"
          onClick={handleSave}
          disabled={saving || unchanged || !chosen?.configured}
        >
          {saving ? 'Saving…' : 'Save'}
        </button>
      </div>
    </div>
  );
};

export default AssistantModelSwitch;
