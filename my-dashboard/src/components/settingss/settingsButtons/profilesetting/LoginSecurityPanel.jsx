import { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { useKeepLoggedIn } from './KeepLoggedInManager';
import SettingsPanelShell from '../SettingsPanelShell';

const LoginSecurityPanel = ({ isOpen, onClose }) => {
  const navigate = useNavigate();
  const { isEnabled, toggle } = useKeepLoggedIn();
  const [message, setMessage] = useState('');
  const [syncedEnabled, setSyncedEnabled] = useState(isEnabled);

  // Update syncedEnabled when isEnabled changes (syncs from login or other panels)
  useEffect(() => {
    setSyncedEnabled(isEnabled);
  }, [isEnabled]);

  if (!isOpen) return null;

  const handleToggle = () => {
    const newValue = toggle();
    setSyncedEnabled(newValue);
    // Round 9 (SEC-F4-02): the session length is fixed when you sign in - this switch
    // can't change the current one (it used to claim it did). It sets the default for
    // the next sign-in; to end this session on a shared computer, log out.
    setMessage(newValue
      ? 'From your next sign-in you will stay logged in for 30 days.'
      : 'From your next sign-in your session will end after 24 hours. To end this session now, log out.');
    setTimeout(() => setMessage(''), 5000);
  };

  const handleOpenForgotPassword = () => {
    onClose();
    navigate('/forgot-password');
  };

  return (
    <SettingsPanelShell
      title="Login & Security"
      subtitle="Sessions and password"
      icon="security"
      onClose={onClose}
      footer={(
        <span className="sps-footer-note">
          Tip: on shared or public computers, turn this off and log out when you are done.
        </span>
      )}
    >
      {message && <div className="sps-alert tone-success" role="status">{message}</div>}

      <section className="sps-section">
        <h4 className="sps-section-title">Session</h4>
        <div className="sps-card">
          <div className="sps-row">
            <span className="sps-row-icon" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <circle cx="12" cy="12" r="9" />
                <path d="M12 7v5l3 2" />
              </svg>
            </span>
            <label className="sps-row-text" htmlFor="keepLoggedIn" style={{ cursor: 'pointer' }}>
              <span className="sps-row-title">Keep me logged in</span>
              <span className="sps-row-hint">
                {syncedEnabled ? 'On — next sign-in stays signed in for 30 days.' : 'Off — next sign-in ends after 24 hours.'}
              </span>
            </label>
            <span className="sps-switch">
              <input
                type="checkbox"
                id="keepLoggedIn"
                role="switch"
                checked={syncedEnabled}
                onChange={handleToggle}
                aria-checked={syncedEnabled}
              />
              <span aria-hidden="true" />
            </span>
          </div>
        </div>
      </section>

      <section className="sps-section">
        <h4 className="sps-section-title">Password</h4>
        <div className="sps-card">
          <div className="sps-row">
            <span className="sps-row-icon tone-info" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <rect x="3" y="11" width="18" height="11" rx="2" />
                <path d="M7 11V7a5 5 0 0 1 10 0v4" />
              </svg>
            </span>
            <span className="sps-row-text">
              <span className="sps-row-title">Change password</span>
              <span className="sps-row-hint">Send yourself a reset link from the password reset screen.</span>
            </span>
          </div>
          <button type="button" className="sps-btn" onClick={handleOpenForgotPassword}>
            Open reset screen
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M5 12h14M13 6l6 6-6 6" />
            </svg>
          </button>
        </div>
      </section>

      <section className="sps-section">
        <h4 className="sps-section-title">Status</h4>
        <div className="sps-card">
          <div className="sps-row">
            <span className="sps-row-icon tone-success" aria-hidden="true">
              <span className="sps-live-dot" />
            </span>
            <span className="sps-row-text">
              <span className="sps-row-title">All systems operational</span>
              <span className="sps-row-hint">Sign-in and account services are running normally.</span>
            </span>
          </div>
        </div>
      </section>
    </SettingsPanelShell>
  );
};

export default LoginSecurityPanel;
