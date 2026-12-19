import { useState } from 'react';

import { shortId } from '../lib/format.js';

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

// Identifier with a copy-to-clipboard affordance. By default the full id is
// shown untruncated (detail views). With `short`, only the last segment of a
// composite id is shown on one line (tables); hovering shows the full id and
// the copy button still copies the whole thing.
export function CopyId({ value, className = '', short = false }) {
  if (!value) return <span className="text-slate-300">—</span>;
  return (
    <span className={`inline-flex items-center gap-1.5 ${className}`}>
      <code
        className={`${short ? 'whitespace-nowrap' : 'break-all'} font-mono text-xs text-slate-600`}
        title={short ? String(value) : undefined}
      >
        {short ? shortId(value) : value}
      </code>
      <CopyButton value={value} />
    </span>
  );
}
