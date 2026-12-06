import { useCallback, useEffect, useState } from 'react';
import './SettingSidebar.css';
import './SettingsMenu.css';
import LoginSecurityPanel from './settingsButtons/profilesetting/LoginSecurityPanel';
import ProfileSettingsPanel from './settingsButtons/profilesetting/ProfileSettingPanel';
import AdminApprovalsPanel from './settingsButtons/admin/AdminApprovalsPanel';
import NotificationCenter from './settingsButtons/NotificationCenter';
import ExtensionInstallPanel from './settingsButtons/ExtensionInstallPanel';
import { useAuth } from '../../context/AuthContext';
import { useCustomDialogs } from '../common/CustomDialogs';
import { useTheme } from '../../context/ThemeContext';
import { usePermissions } from '../../hooks/usePermissions';
import { taskAPI } from '../../services/api';
import { UserAvatar } from '../common/UserAvatar';

// Settings popover opened from the gear in the top navbar. Grouped menu
// (Account / Admin / Preferences) with a profile header, a Light/Dark
// segmented control, an unread badge on Notifications and Logout set apart
// in the footer. Each sub-panel is a separate component and opens beside it.

const ICONS = {
  security: 'M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm0 10.99h7c-.53 4.12-3.28 7.79-7 8.94V12H5V6.3l7-3.11v8.8z',
  profile: 'M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z',
  approvals: 'M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm-1 14l-4-4 1.41-1.41L11 12.17l4.59-4.58L17 9l-6 6z',
  bell: 'M12 22c1.1 0 2-.9 2-2h-4c0 1.1.9 2 2 2zm6-6v-5c0-3.07-1.63-5.64-4.5-6.32V4c0-.83-.67-1.5-1.5-1.5s-1.5.67-1.5 1.5v.68C7.64 5.36 6 7.92 6 11v5l-2 2v1h16v-1l-2-2z',
  extension: 'M20.5 11H19V7a2 2 0 0 0-2-2h-4V3.5a2.5 2.5 0 0 0-5 0V5H4a2 2 0 0 0-2 2v3.8h1.5a2.7 2.7 0 0 1 0 5.4H2V20a2 2 0 0 0 2 2h3.8v-1.5a2.7 2.7 0 0 1 5.4 0V22H17a2 2 0 0 0 2-2v-4h1.5a2.5 2.5 0 0 0 0-5z',
  logout: 'M17 7l-1.41 1.41L18.17 11H8v2h10.17l-2.58 2.58L17 17l5-5zM4 5h8V3H4c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h8v-2H4V5z',
  sun: 'M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10zM2 13h2a1 1 0 0 0 0-2H2a1 1 0 0 0 0 2zm18 0h2a1 1 0 0 0 0-2h-2a1 1 0 0 0 0 2zM11 2v2a1 1 0 0 0 2 0V2a1 1 0 0 0-2 0zm0 18v2a1 1 0 0 0 2 0v-2a1 1 0 0 0-2 0zM5.99 4.58a1 1 0 0 0-1.41 1.41l1.06 1.06a1 1 0 0 0 1.41-1.41L5.99 4.58zm12.37 12.37a1 1 0 0 0-1.41 1.41l1.06 1.06a1 1 0 0 0 1.41-1.41l-1.06-1.06zm1.06-10.96a1 1 0 0 0-1.41-1.41l-1.06 1.06a1 1 0 0 0 1.41 1.41l1.06-1.06zM7.05 18.36a1 1 0 0 0-1.41-1.41l-1.06 1.06a1 1 0 0 0 1.41 1.41l1.06-1.06z',
  moon: 'M12.3 22h-.1a10.31 10.31 0 0 1-7.34-3.15 10.46 10.46 0 0 1-.26-14 10.13 10.13 0 0 1 4-2.74 1 1 0 0 1 1.06.22 1 1 0 0 1 .24 1 8.4 8.4 0 0 0 1.94 8.81 8.47 8.47 0 0 0 8.83 1.94 1 1 0 0 1 1.27 1.29A10.16 10.16 0 0 1 19.6 19a10.28 10.28 0 0 1-7.3 3z',
  chevron: 'M9.29 6.71a.996.996 0 000 1.41L13.17 12l-3.88 3.88a.996.996 0 101.41 1.41l4.59-4.59a.996.996 0 000-1.41L10.7 6.7c-.38-.39-1.02-.39-1.41-.01z',
};

function Glyph({ name, size = 18 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false">
      <path d={ICONS[name]} />
    </svg>
  );
}

function MenuItem({ icon, label, hint, active, badge, onClick }) {
  return (
    <button
      type="button"
      className={`stg-item${active ? ' is-active' : ''}`}
      onClick={onClick}
      aria-current={active ? 'true' : undefined}
    >
      <span className="stg-item-icon"><Glyph name={icon} /></span>
      <span className="stg-item-text">
        <span className="stg-item-label">{label}</span>
        {hint && <span className="stg-item-hint">{hint}</span>}
      </span>
      {badge ? <span className="stg-badge" aria-label={`${badge} unread`}>{badge > 99 ? '99+' : badge}</span> : null}
      <span className="stg-item-chevron"><Glyph name="chevron" size={16} /></span>
    </button>
  );
}

const SettingsSidebar = ({ isOpen, onClose }) => {
  const [activePanel, setActivePanel] = useState(null);
  const [unreadCount, setUnreadCount] = useState(0);
  const { logout, user } = useAuth();
  const { showAlert } = useCustomDialogs();
  const { isDarkMode, setTheme } = useTheme();
  const { can } = usePermissions();

  const refreshUnread = useCallback(async () => {
    try {
      const response = await taskAPI.getNotifications(true);
      setUnreadCount((response?.notifications || []).length);
    } catch {
      // badge is best-effort - the menu works without it
    }
  }, []);

  useEffect(() => {
    if (isOpen) void refreshUnread();
    else setActivePanel(null);
  }, [isOpen, refreshUnread]);

  // Escape closes the open sub-panel first, then the menu itself.
  useEffect(() => {
    if (!isOpen) return undefined;
    const onKeyDown = (event) => {
      if (event.key !== 'Escape') return;
      if (activePanel) setActivePanel(null);
      else onClose?.();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [isOpen, activePanel, onClose]);

  const togglePanel = (panelName) => {
    setActivePanel((current) => (current === panelName ? null : panelName));
  };

  const closePanel = () => {
    if (activePanel === 'notifications') void refreshUnread();
    setActivePanel(null);
  };

  const handleLogout = async () => {
    const result = await logout();
    if (result && result.success === false) await showAlert(result.message, { title: 'Logout failed' }); // round 9 (SEC-F1-05)
  };

  if (!isOpen) return null;

  const roleLabel = user?.position || user?.department || (user?.role ? `${user.role}`.toLowerCase() : 'Member');

  return (
    <>
      <LoginSecurityPanel isOpen={activePanel === 'login-security'} onClose={closePanel} />
      <ProfileSettingsPanel isOpen={activePanel === 'profile-settings'} onClose={closePanel} />
      <AdminApprovalsPanel isOpen={activePanel === 'admin-approvals'} onClose={closePanel} />
      <NotificationCenter
        isOpen={activePanel === 'notifications'}
        onClose={closePanel}
        onUnreadChange={setUnreadCount}
      />
      <ExtensionInstallPanel isOpen={activePanel === 'browser-extension'} onClose={closePanel} />

      <aside className={`settings-sidebar stg-menu ${isOpen ? 'open' : ''}`} aria-label="Settings">
        <div className="stg-header">
          <div className="stg-profile">
            <span className="stg-avatar">
              <UserAvatar avatar={user?.avatar} name={user?.name} size={42} />
            </span>
            <span className="stg-profile-text">
              <span className="stg-profile-name">{user?.name || 'Your account'}</span>
              <span className="stg-profile-role">{roleLabel}</span>
            </span>
          </div>
          <button type="button" className="stg-close" onClick={onClose} aria-label="Close settings">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" aria-hidden="true">
              <path d="M6 6l12 12M18 6L6 18" />
            </svg>
          </button>
        </div>

        <nav className="stg-body" aria-label="Settings sections">
          <div className="stg-group">
            <span className="stg-group-title">Account</span>
            <MenuItem
              icon="profile"
              label="Profile"
              hint="Name, photo and details"
              active={activePanel === 'profile-settings'}
              onClick={() => togglePanel('profile-settings')}
            />
            <MenuItem
              icon="security"
              label="Login & Security"
              hint="Password and sessions"
              active={activePanel === 'login-security'}
              onClick={() => togglePanel('login-security')}
            />
          </div>

          {can('approve_signups') && (
            <div className="stg-group">
              <span className="stg-group-title">Admin</span>
              <MenuItem
                icon="approvals"
                label="Admin Approvals"
                hint="Review new sign-ups"
                active={activePanel === 'admin-approvals'}
                onClick={() => togglePanel('admin-approvals')}
              />
            </div>
          )}

          <div className="stg-group">
            <span className="stg-group-title">Preferences</span>
            <MenuItem
              icon="bell"
              label="Notifications"
              hint="Alerts and sounds"
              badge={unreadCount}
              active={activePanel === 'notifications'}
              onClick={() => togglePanel('notifications')}
            />
            <MenuItem
              icon="extension"
              label="Browser Extension"
              hint="Install or update"
              active={activePanel === 'browser-extension'}
              onClick={() => togglePanel('browser-extension')}
            />

            <div className="stg-theme" role="radiogroup" aria-label="Appearance">
              <span className="stg-theme-label">Appearance</span>
              <div className="stg-segment">
                <button
                  type="button"
                  role="radio"
                  aria-checked={!isDarkMode}
                  className={!isDarkMode ? 'is-on' : ''}
                  onClick={() => setTheme('light')}
                >
                  <Glyph name="sun" size={14} /> Light
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={isDarkMode}
                  className={isDarkMode ? 'is-on' : ''}
                  onClick={() => setTheme('dark')}
                >
                  <Glyph name="moon" size={14} /> Dark
                </button>
              </div>
            </div>
          </div>
        </nav>

        <div className="stg-footer">
          <button type="button" className="stg-logout" onClick={handleLogout}>
            <Glyph name="logout" size={17} />
            <span>Log out</span>
          </button>
        </div>
      </aside>
    </>
  );
};

export default SettingsSidebar;
