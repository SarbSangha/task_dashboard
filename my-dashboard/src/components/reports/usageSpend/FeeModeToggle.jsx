import { FEE_MODES } from './feeMode';

// The "Plan fees" switch (paid in period / spread monthly); state lives in feeMode.js.
export default function FeeModeToggle({ mode, onChange, className = '' }) {
  return (
    <div className={`zfm-toggle ${className}`} role="radiogroup" aria-label="How plan fees count">
      <span className="zfm-label">Plan fees</span>
      {FEE_MODES.map((m) => (
        <button
          key={m.key}
          type="button"
          role="radio"
          aria-checked={mode === m.key}
          className={mode === m.key ? 'on' : ''}
          title={m.hint}
          onClick={() => mode !== m.key && onChange(m.key)}
        >
          {m.label}
        </button>
      ))}
    </div>
  );
}
