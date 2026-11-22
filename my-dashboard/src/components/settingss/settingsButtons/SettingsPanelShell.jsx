import { useEffect, useRef } from 'react';
import './SettingsPanelShell.css';

// Shared frame for every Settings sub-panel (Profile, Login & Security,
// Admin Approvals, Browser Extension) so they all match the Notifications
// panel: same position beside the settings menu, emerald header accent, icon
// tile, scrolling body and optional sticky footer. Content styling helpers
// (sps-section, sps-card, sps-field, sps-btn, sps-switch, sps-alert, ...)
// live in SettingsPanelShell.css.

const ICONS = {
  profile: 'M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z',
  security: 'M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm0 10.99h7c-.53 4.12-3.28 7.79-7 8.94V12H5V6.3l7-3.11v8.8z',
  approvals: 'M12 1L3 5v6c0 5.55 3.84 10.74 9 12 5.16-1.26 9-6.45 9-12V5l-9-4zm-1 14l-4-4 1.41-1.41L11 12.17l4.59-4.58L17 9l-6 6z',
  extension: 'M20.5 11H19V7a2 2 0 0 0-2-2h-4V3.5a2.5 2.5 0 0 0-5 0V5H4a2 2 0 0 0-2 2v3.8h1.5a2.7 2.7 0 0 1 0 5.4H2V20a2 2 0 0 0 2 2h3.8v-1.5a2.7 2.7 0 0 1 5.4 0V22H17a2 2 0 0 0 2-2v-4h1.5a2.5 2.5 0 0 0 0-5z',
};

export default function SettingsPanelShell({
  title,
  subtitle,
  icon,
  badge,
  headerActions,
  footer,
  onClose,
  className = '',
  children,
}) {
  const panelRef = useRef(null);

  // Move focus into the panel when it opens, so keyboard users land in it.
  useEffect(() => {
    panelRef.current?.focus({ preventScroll: true });
  }, []);

  return (
    <>
      <div className="sps-overlay" onClick={onClose} aria-hidden="true" />
      <section
        ref={panelRef}
        className={`sps-panel ${className}`.trim()}
        role="dialog"
        aria-label={title}
        tabIndex={-1}
      >
        <header className="sps-header">
          {icon && ICONS[icon] && (
            <span className="sps-header-icon" aria-hidden="true">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><path d={ICONS[icon]} /></svg>
            </span>
          )}
          <div className="sps-header-text">
            <div className="sps-title-row">
              <h3>{title}</h3>
              {badge}
            </div>
            {subtitle && <p>{subtitle}</p>}
          </div>
          <div className="sps-header-actions">
            {headerActions}
            <button type="button" className="sps-icon-btn" onClick={onClose} aria-label={`Close ${title}`}>
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" aria-hidden="true">
                <path d="M6 6l12 12M18 6L6 18" />
              </svg>
            </button>
          </div>
        </header>

        <div className="sps-body">{children}</div>

        {footer && <footer className="sps-footer">{footer}</footer>}
      </section>
    </>
  );
}
