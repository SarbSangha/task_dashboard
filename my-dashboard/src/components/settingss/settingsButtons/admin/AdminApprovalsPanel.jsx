import { useCallback, useEffect, useState } from 'react';
import { authAPI } from '../../../../services/api';
import { getAvatarInitials } from '../../../../utils/avatar';
import SettingsPanelShell from '../SettingsPanelShell';
import './ApprovalsPanel.css';

function RequestCard({ title, subtitle, chips, busy, onApprove, onReject }) {
  return (
    <div className={`apv-card${busy ? ' is-busy' : ''}`}>
      <span className="apv-avatar" aria-hidden="true">{getAvatarInitials(title)}</span>
      <div className="apv-main">
        <span className="apv-title">{title}</span>
        {subtitle && <span className="apv-subtitle">{subtitle}</span>}
        {chips.length > 0 && (
          <span className="apv-chips">
            {chips.map((chip) => <span key={chip} className="sps-chip">{chip}</span>)}
          </span>
        )}
      </div>
      <div className="apv-actions">
        <button type="button" className="sps-btn is-primary is-small" onClick={onApprove} disabled={busy}>
          {busy ? '…' : 'Approve'}
        </button>
        <button type="button" className="sps-btn is-danger is-small" onClick={onReject} disabled={busy}>
          Reject
        </button>
      </div>
    </div>
  );
}

function Queue({ title, emptyText, requests, renderRequest }) {
  return (
    <section className="sps-section">
      <div className="sps-section-head">
        <h4 className="sps-section-title">{title}</h4>
        <span className={`sps-count${requests.length ? ' is-active' : ''}`}>{requests.length}</span>
      </div>
      {requests.length === 0 ? (
        <div className="sps-empty">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M5 12.5l4.5 4.5L19 7.5" />
          </svg>
          {emptyText}
        </div>
      ) : (
        <div className="apv-list">{requests.map(renderRequest)}</div>
      )}
    </section>
  );
}

const AdminApprovalsPanel = ({ isOpen, onClose }) => {
  const [pendingSignups, setPendingSignups] = useState([]);
  const [pendingProfileChanges, setPendingProfileChanges] = useState([]);
  const [pendingPasswordChanges, setPendingPasswordChanges] = useState([]);
  const [loading, setLoading] = useState(false);
  const [loadedOnce, setLoadedOnce] = useState(false);
  const [busyId, setBusyId] = useState(null);
  const [message, setMessage] = useState(null); // { tone, text }

  const loadQueues = useCallback(async () => {
    setLoading(true);
    try {
      const [signups, profileChanges, passwordChanges] = await Promise.all([
        authAPI.getPendingSignups(),
        authAPI.getPendingProfileChanges(),
        authAPI.getPendingPasswordChanges()
      ]);
      setPendingSignups(signups.requests || []);
      setPendingProfileChanges(profileChanges.requests || []);
      setPendingPasswordChanges(passwordChanges.requests || []);
    } catch (error) {
      setMessage({ tone: 'error', text: error?.response?.data?.detail || 'Failed to load approval queues' });
    } finally {
      setLoading(false);
      setLoadedOnce(true);
    }
  }, []);

  useEffect(() => {
    if (isOpen) {
      setMessage(null);
      void loadQueues();
    } else {
      setLoadedOnce(false);
    }
  }, [isOpen, loadQueues]);

  const reviewRequest = async (requestId, approve) => {
    setBusyId(requestId);
    try {
      await authAPI.reviewApprovalRequest(requestId, approve);
      setMessage({ tone: approve ? 'success' : 'warning', text: approve ? 'Request approved.' : 'Request rejected.' });
      await loadQueues();
    } catch (error) {
      setMessage({ tone: 'error', text: error?.response?.data?.detail || 'Failed to review request' });
    } finally {
      setBusyId(null);
    }
  };

  if (!isOpen) return null;

  const total = pendingSignups.length + pendingProfileChanges.length + pendingPasswordChanges.length;
  const card = (req, title, subtitle, chips) => (
    <RequestCard
      key={req.id}
      title={title}
      subtitle={subtitle}
      chips={chips.filter(Boolean)}
      busy={busyId === req.id}
      onApprove={() => void reviewRequest(req.id, true)}
      onReject={() => void reviewRequest(req.id, false)}
    />
  );

  return (
    <SettingsPanelShell
      title="Admin Approvals"
      subtitle="Sign-ups and account changes waiting for review"
      icon="approvals"
      className="is-wide"
      onClose={onClose}
      badge={loadedOnce && !loading && (
        total > 0
          ? <span className="sps-pill">{total} pending</span>
          : <span className="sps-pill is-calm">All clear</span>
      )}
      headerActions={(
        <button type="button" className="sps-icon-btn" onClick={() => void loadQueues()} disabled={loading} aria-label="Refresh queues" title="Refresh">
          {loading ? <span className="sps-spinner" /> : (
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M20 11a8 8 0 0 0-14.9-3M4 4v4h4M4 13a8 8 0 0 0 14.9 3M20 20v-4h-4" />
            </svg>
          )}
        </button>
      )}
    >
      {message && <div className={`sps-alert tone-${message.tone}`} role="status">{message.text}</div>}

      {!loadedOnce ? (
        <div className="apv-list">{[0, 1, 2].map((key) => <div key={key} className="sps-skeleton" />)}</div>
      ) : (
        <>
          <Queue
            title="New sign-ups"
            emptyText="No sign-ups waiting."
            requests={pendingSignups}
            renderRequest={(req) => card(
              req,
              req.payload?.name || 'New user',
              req.payload?.email,
              [req.payload?.position, req.payload?.department],
            )}
          />
          <Queue
            title="Profile changes"
            emptyText="No profile changes waiting."
            requests={pendingProfileChanges}
            renderRequest={(req) => card(
              req,
              req.payload?.name || `User #${req.userId}`,
              [req.payload?.email, `User #${req.userId}`].filter(Boolean).join(' · '),
              [req.payload?.position, req.payload?.department],
            )}
          />
          <Queue
            title="Password changes"
            emptyText="No password changes waiting."
            requests={pendingPasswordChanges}
            renderRequest={(req) => card(
              req,
              `User #${req.userId}`,
              req.payload?.summary || 'Secure password change request',
              [],
            )}
          />
        </>
      )}
    </SettingsPanelShell>
  );
};

export default AdminApprovalsPanel;
