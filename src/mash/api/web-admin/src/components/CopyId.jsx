import { useState } from 'react';

const CopyIcon = () => (
  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
    <rect x="9" y="9" width="13" height="13" rx="2" />
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
  </svg>
);

// Standalone copy button. Pass `getValue` (called on click) or `value` (string).
export function CopyButton({ getValue, value, className = '' }) {
  const [copied, setCopied] = useState(false);
  const copy = async (e) => {
    e.stopPropagation();
    try {
      await navigator.clipboard.writeText(getValue ? getValue() : String(value));
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch {
      /* clipboard unavailable */
    }
  };
  return (
    <button
      type="button"
      onClick={copy}
      title="Copy to clipboard"
      className={`shrink-0 rounded p-0.5 text-slate-400 transition hover:bg-slate-100 hover:text-slate-600 ${className}`}
    >
      {copied ? <span className="text-xs text-emerald-600">✓</span> : <CopyIcon />}
    </button>
  );
}

// Identifier with a copy-to-clipboard affordance. The copy is always the full
// id. `short` shows only its last `:` segment on one line, with the full id on
// hover, for tables whose ids repeat a long prefix (workflow runs, schedules).
export function CopyId({ value, short = false, className = '' }) {
  if (!value) return <span className="text-slate-300">—</span>;
  const text = short ? String(value).split(':').pop() : value;
  return (
    <span className={`inline-flex items-center gap-1.5 ${className}`}>
      <code
        className={`font-mono text-xs text-slate-600 ${short ? 'whitespace-nowrap' : 'break-all'}`}
        title={short ? value : undefined}
      >
        {text}
      </code>
      <CopyButton value={value} />
    </span>
  );
}
