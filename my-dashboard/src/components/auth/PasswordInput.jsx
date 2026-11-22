// src/components/auth/PasswordInput.jsx
// Password field with a show/hide eye toggle. Styles live in Login.css
// (.login-password-wrapper / .login-password-toggle / .login-input--masked),
// which every auth page imports.
//
// Browser "Save password?" prompt: Chrome/Edge ignore autocomplete="off" on
// login forms, but their password managers only ever offer to save (or
// autofill) fields that are a real <input type="password">. So by default
// (preventSave) the field is rendered as type="text" and masked visually with
// -webkit-text-security - the browser never sees a password field, so it
// never offers to save it. The type is never switched to "password" even
// briefly, because Chrome remembers fields that were ever type=password.
// Browsers without -webkit-text-security support fall back to a normal
// password field (prompt possible there, but the field still stays masked).
import { useState } from 'react';

const SUPPORTS_TEXT_SECURITY =
  typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && CSS.supports('-webkit-text-security', 'disc');

// Tell Chrome plus common third-party managers (LastPass, 1Password,
// Dashlane, Bitwarden) not to offer save/fill on this field, and stop mobile
// keyboards from learning the typed password as a word suggestion.
const NO_SAVE_ATTRS = {
  type: 'text',
  autoComplete: 'off',
  autoCorrect: 'off',
  autoCapitalize: 'off',
  spellCheck: false,
  'data-lpignore': 'true',
  'data-1p-ignore': 'true',
  'data-form-type': 'other',
  'data-bwignore': 'true',
};

const EyeIcon = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
    <circle cx="12" cy="12" r="3" />
  </svg>
);

const EyeOffIcon = () => (
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94" />
    <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
    <path d="M14.12 14.12a3 3 0 1 1-4.24-4.24" />
    <line x1="1" y1="1" x2="23" y2="23" />
  </svg>
);

const PasswordInput = ({ className = 'login-input', disabled, preventSave = true, ...inputProps }) => {
  const [visible, setVisible] = useState(false);
  const label = visible ? 'Hide password' : 'Show password';
  const useMaskedText = preventSave && SUPPORTS_TEXT_SECURITY;
  const hidden = !visible;

  // A masked text field would otherwise let someone copy the dots and paste
  // out the plaintext - block copy/cut while it is hidden.
  const blockWhileHidden = (event) => {
    if (hidden) event.preventDefault();
  };

  const classes = [
    className,
    'login-input--with-toggle',
    useMaskedText && hidden ? 'login-input--masked' : '',
  ].filter(Boolean).join(' ');

  return (
    <div className="login-password-wrapper">
      <input
        {...inputProps}
        {...(useMaskedText ? NO_SAVE_ATTRS : { type: visible ? 'text' : 'password' })}
        disabled={disabled}
        className={classes}
        onCopy={blockWhileHidden}
        onCut={blockWhileHidden}
      />
      <button
        type="button"
        className="login-password-toggle"
        onClick={() => setVisible((v) => !v)}
        aria-label={label}
        aria-pressed={visible}
        title={label}
        disabled={disabled}
      >
        {visible ? <EyeOffIcon /> : <EyeIcon />}
      </button>
    </div>
  );
};

export default PasswordInput;
