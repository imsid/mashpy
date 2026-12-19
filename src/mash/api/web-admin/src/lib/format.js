export function formatIso(isoString) {
  if (!isoString) return '—';
  return new Date(isoString).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function compactNumber(n) {
  const value = Number(n) || 0;
  if (Math.abs(value) >= 1000) {
    return `${(value / 1000).toFixed(value % 1000 === 0 ? 0 : 1)}k`;
  }
  return String(value);
}

export function formatTime(unixSeconds) {
  if (!unixSeconds) return '—';
  const d = new Date(Number(unixSeconds) * 1000);
  return d.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

// Schedule times print in UTC, the zone their cron is read in.
export function formatUtc(unixSeconds) {
  if (!unixSeconds) return '—';
  const iso = new Date(Number(unixSeconds) * 1000).toISOString();
  return `${iso.slice(0, 10)} ${iso.slice(11, 16)} UTC`;
}

export function formatDuration(ms) {
  const value = Number(ms) || 0;
  if (value >= 1000) return `${(value / 1000).toFixed(2)}s`;
  return `${Math.round(value)}ms`;
}

export function tokensInOut(input, output) {
  return `${compactNumber(input)}→${compactNumber(output)}`;
}

// Last segment of a composite id (workflow-run:default:<wf>:<token>-<n> is
// shown as <token>-<n> in tables). Ids without a separator pass through.
export function shortId(value) {
  const text = String(value ?? '');
  const cut = text.lastIndexOf(':');
  return cut >= 0 && cut < text.length - 1 ? text.slice(cut + 1) : text;
}
