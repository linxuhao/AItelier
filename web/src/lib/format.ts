/**
 * AItelier Formatting Utilities — pure formatting functions.
 *
 * Ported from web/js/utils.js (IIFE → TypeScript ES module).
 * All functions are stateless, side-effect-free, and guarded against
 * null/undefined inputs.
 */

// ── Step label map ─────────────────────────────────────────────────

/** Step ID → human-readable label map. */
const _STEP_LABELS: Record<string, string> = {
  '1': 'Researcher',
  '1_review': 'Research Review',
  '2': 'Architect',
  '2_review': 'Architecture Review',
  '3': 'PM',
  '3_review': 'PM Review',
  '3_budget': 'Step Budget',
  '5': 'Final Verifier',
  '5_review': 'Final Review',
  '5_test': 'Unit Tests',
  t_plan: 'Task Planner',
  t_plan_review: 'Plan Review',
  t_impl: 'Implementer',
  t_impl_review: 'Impl Review',
  t_verify: 'Verifier',
  t_verify_review: 'Verify Review',
  task_loop: 'Task Loop',
  git_sync_pre: 'Git Sync',
};

// ── Status class map ───────────────────────────────────────────────

const _STATUS_CLASS_MAP: Record<string, string> = {
  completed: 'status-ok',
  running: 'status-warn',
  advancing: 'status-warn',
  failed: 'status-err',
  paused: '',
  planning: '',
  waiting_user_approval: '',
};


// ── Public functions ───────────────────────────────────────────────

/**
 * Convert a timestamp to a human-readable relative time string
 * (e.g. "just now", "2m ago", "1h ago", "3d ago").
 *
 * Accepts either:
 *   - number: Unix epoch seconds
 *   - string: ISO 8601 date string (legacy format)
 *
 * @param value — timestamp (number, string, null, or undefined)
 * @returns relative time string, or "" for invalid input
 */
/**
 * Parse any backend timestamp into Unix epoch SECONDS, or null.
 *
 * The API mixes number epochs, ISO strings, and SQLite "YYYY-MM-DD HH:MM:SS"
 * (UTC, no zone marker) — the last is unparseable by Date in Firefox/Safari
 * and off-by-timezone in Chrome. Doing arithmetic on the raw strings is what
 * made every duration render as NaN.
 */
export function toEpochSeconds(value: unknown): number | null {
  if (value == null || value === '') return null;
  if (typeof value === 'number') {
    if (isNaN(value)) return null;
    return value > 1e12 ? value / 1000 : value; // ms epoch → seconds
  }
  if (typeof value === 'string') {
    let s = value.trim().replace(' ', 'T');
    // SQLite datetimes are UTC without a zone marker — make it explicit.
    if (!/(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(s)) s += 'Z';
    const ms = Date.parse(s);
    return isNaN(ms) ? null : ms / 1000;
  }
  return null;
}

/**
 * Elapsed time between two backend timestamps, as "45s" / "12m 3s" /
 * "2h 07m" / "3d 4h".
 *
 * Anchor `now` on a SERVER timestamp (a payload's observed_at), not
 * Date.now(): the browser's clock is not the server's, and a skewed one ages
 * a run that started a minute ago by hours — or gives it a negative age. A
 * number that only moves when the server says so is also honest about being a
 * snapshot, which is what the rest of these panels already are.
 *
 * Returns "" when either end is unparseable, so a caller can omit the label
 * rather than print a fabricated zero.
 */
export function elapsedLabel(
  start: number | string | null | undefined,
  now: number | string | null | undefined,
): string {
  const from = toEpochSeconds(start);
  const to = toEpochSeconds(now);
  if (from == null || to == null) return '';
  // A clock that ran backwards between two server writes is still not a
  // negative duration; clamp rather than render "-3s".
  const secs = Math.floor(Math.max(0, to - from));
  if (secs < 60) return secs + 's';
  if (secs < 3600) return Math.floor(secs / 60) + 'm ' + (secs % 60) + 's';
  if (secs < 86400) return Math.floor(secs / 3600) + 'h ' + Math.floor((secs % 3600) / 60) + 'm';
  return Math.floor(secs / 86400) + 'd ' + Math.floor((secs % 86400) / 3600) + 'h';
}

export function formatTime(value: number | string | null | undefined): string {
  const epoch = toEpochSeconds(value);
  if (epoch == null) {
    return '';
  }
  const date = new Date(epoch * 1000);
  if (isNaN(date.getTime())) {
    return '';
  }

  const diffSeconds = Math.floor((Date.now() - date.getTime()) / 1000);

  if (diffSeconds < 10) {
    return 'just now';
  }
  if (diffSeconds < 60) {
    return diffSeconds + 's ago';
  }
  if (diffSeconds < 3600) {
    return Math.floor(diffSeconds / 60) + 'm ago';
  }
  if (diffSeconds < 86400) {
    return Math.floor(diffSeconds / 3600) + 'h ago';
  }
  return Math.floor(diffSeconds / 86400) + 'd ago';
}

// Formatters for message times, per locale and shape. Keyed on the current UTC
// offset like traceFormat's clock: Intl.DateTimeFormat freezes its zone at
// construction, so a zone change (a tz-pinned test, a DST switch) rebuilds them.
const _messageFmts = new Map<string, Intl.DateTimeFormat>();
let _messageFmtOffset: number | null = null;
function _messageFmt(locale: string, shape: string, options: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  const offset = new Date().getTimezoneOffset();
  if (_messageFmtOffset !== offset) { _messageFmts.clear(); _messageFmtOffset = offset; }
  const key = locale + '|' + shape;
  let fmt = _messageFmts.get(key);
  if (!fmt) {
    // The app language is stored text (navigator.language clipped to 10 characters can
    // cut a tag in half): a locale Intl refuses falls back to the default one.
    try { fmt = new Intl.DateTimeFormat(locale, options); } catch { fmt = new Intl.DateTimeFormat(undefined, options); }
    _messageFmts.set(key, fmt);
  }
  return fmt;
}

/**
 * A message's time in the viewer's zone: "11:14" on the viewer's local day
 * of `now`, with the date ("Nov 19, 18:49") on another day of the same local
 * year, and the year as well on another year. Days are compared in the
 * viewer's zone, never in UTC. Returns "" for a missing or unparseable value,
 * so a caller can omit the label rather than print "Invalid Date".
 */
export function formatMessageTime(value: number | string | null | undefined, locale: string,
                                  now: number = Date.now()): string {
  const epoch = toEpochSeconds(value);
  if (epoch == null) return '';
  const date = new Date(epoch * 1000), today = new Date(now);
  const sameYear = date.getFullYear() === today.getFullYear();
  const sameDay = sameYear && date.getMonth() === today.getMonth() && date.getDate() === today.getDate();
  const shape = sameDay ? 'day' : sameYear ? 'year' : 'full';
  const options: Intl.DateTimeFormatOptions = {hourCycle: 'h23', hour: '2-digit', minute: '2-digit',
    ...(sameDay ? {} : {month: 'short', day: 'numeric'}), ...(sameYear ? {} : {year: 'numeric'})};
  return _messageFmt(locale, shape, options).format(date);
}

/**
 * A message's full time for a tooltip: the viewer's local date and time with
 * its zone name, then the same instant in UTC (ISO, Z). "" when unparseable.
 */
export function formatFullTime(value: number | string | null | undefined, locale: string): string {
  const epoch = toEpochSeconds(value);
  if (epoch == null) return '';
  const date = new Date(epoch * 1000);
  return _messageFmt(locale, 'tooltip', {dateStyle: 'full', timeStyle: 'long'}).format(date) + '\n' + date.toISOString();
}

/**
 * Format a number as a human-readable token count.
 * E.g. 1234 → "1.2k", 3456789 → "3.4M".
 *
 * @param n — token count (number, null, or undefined)
 * @returns formatted string, or "" for invalid input
 */
export function formatTokens(n: number | null | undefined): string {
  if (n == null || isNaN(n)) {
    return '';
  }
  if (n < 1000) {
    return String(n);
  }
  if (n < 1_000_000) {
    const k = n / 1000;
    return (k % 1 === 0 ? k.toFixed(0) : k.toFixed(1).replace(/\.0$/, '')) + 'k';
  }
  if (n >= 1_000_000_000) {
    return (n / 1_000_000_000).toFixed(2).replace(/\.?0+$/, '') + 'B';
  }
  const m = n / 1_000_000;
  return (m % 1 === 0 ? m.toFixed(0) : m.toFixed(1).replace(/\.0$/, '')) + 'M';
}

/**
 * Format a byte count as a human-readable size.
 * E.g. 512 → "512 B", 2048 → "2 KB", 1572864 → "1.5 MB".
 *
 * @param n — size in bytes (number, null, or undefined)
 * @returns formatted string, or "" for invalid input
 */
export function formatBytes(n: number | null | undefined): string {
  if (n == null || isNaN(n)) {
    return '';
  }
  if (n < 1024) {
    return `${n} B`;
  }
  const units = ['KB', 'MB', 'GB'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return (v % 1 === 0 ? v.toFixed(0) : v.toFixed(1).replace(/\.0$/, '')) + ' ' + units[i];
}

/**
 * Map a pipeline status string to a CSS class name for badge colors.
 *
 * @param status — pipeline status string
 * @returns CSS class name, or "" for unknown/empty status
 */
export function statusClass(status: string | null | undefined): string {
  if (status == null || status === '') {
    return '';
  }
  return _STATUS_CLASS_MAP[status] ?? '';
}

/**
 * Map a prompt-cache hit ratio (0..1) to a colorization CSS class for
 * .cache-inline-badge elements (classes defined globally in app.css).
 *
 * @param hitRatio — cache hit ratio between 0 and 1, or null/undefined
 * @returns CSS class name, or "" when the ratio is unknown
 */
export function cacheBadgeClass(hitRatio: number | null | undefined): string {
  if (hitRatio == null || isNaN(hitRatio)) {
    return '';
  }
  if (hitRatio >= 0.7) return 'cache-badge-high';
  if (hitRatio >= 0.3) return 'cache-badge-mid';
  return 'cache-badge-low';
}

/**
 * Map a step ID to a human-readable label.
 *
 * @param id — step ID (e.g. "t_impl", "3")
 * @returns human-readable label, or the ID itself if unknown, or "" for null
 */
export function stepLabel(id: string | null | undefined): string {
  if (id == null) {
    return '';
  }
  return _STEP_LABELS[id] ?? id;
}

/**
 * Escape special HTML characters in a string, preventing XSS.
 * Replaces: & < > " '
 *
 * @param str — raw text (string, null, or undefined)
 * @returns HTML-escaped string, or "" for null/undefined
 */
export function escapeHtml(str: string | null | undefined): string {
  if (str == null) {
    return '';
  }
  const entityMap: Record<string, string> = {
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  };
  return String(str).replace(/[&<>"']/g, (m) => entityMap[m]);
}

/**
 * Map a pipeline status string to a Unicode icon character.
 *
 * @param status — pipeline status string
 * @returns Unicode icon character, or "?" for unknown/empty status
 */
export function statusIcon(status: string | null | undefined): string {
  if (status == null || status === '') {
    return '\u003F'; // ?
  }

  const map: Record<string, string> = {
    completed: '\u2713',             // ✓
    running: '\u25B6',               // ▶
    advancing: '\u25B6',             // ▶
    failed: '\u2717',                // ✗
    paused: '\u2717',                // ✗
    pending: '\u25CB',               // ○
    planning: '\u25CB',              // ○
    waiting_user_approval: '\u23F8', // ⏸
    checkpoint: '\u23F8',            // ⏸
  };

  return map[status] ?? '\u003F'; // ?
}

/**
 * Truncate a string to a maximum length, appending an ellipsis ("…")
 * if the original text exceeds the limit.
 *
 * @param text — input text (string, null, or undefined)
 * @param maxLen — maximum allowed length (non-negative)
 * @returns truncated string, or "" for null/undefined
 */
export function truncate(text: string | null | undefined, maxLen: number): string {
  if (text == null) {
    return '';
  }
  const safeMax = Math.max(0, maxLen);
  const str = String(text);
  if (str.length <= safeMax) {
    return str;
  }
  return str.slice(0, safeMax) + '\u2026'; // …
}

/**
 * Create a debounced version of a function.
 * The function is called after `ms` milliseconds have elapsed since
 * the last invocation (standard "trailing" debounce pattern).
 *
 * @param fn — function to debounce
 * @param ms — debounce delay in milliseconds
 * @returns debounced function (preserves `this` context)
 */
export function debounce<T extends (...args: any[]) => any>(
  fn: T,
  ms: number,
): (...args: Parameters<T>) => void {
  let timer: ReturnType<typeof setTimeout> | null = null;
  return function (this: unknown, ...args: Parameters<T>) {
    if (timer !== null) {
      clearTimeout(timer);
    }
    timer = setTimeout(() => {
      fn.apply(this, args);
      timer = null;
    }, ms);
  };
}

/**
 * Format task progress summary string for a project.
 * Produces strings like "3/5 ▶1" or "2/2" or "-" for zero tasks.
 *
 * @param project — project object with task_count, completed_count, running_count, failed_count
 * @returns formatted progress string
 */
export function formatTaskProgress(project: Record<string, unknown>): string {
  const total = (project.task_count as number) || 0;
  const completed = (project.completed_count as number) || 0;
  const running = (project.running_count as number) || 0;
  const failed = (project.failed_count as number) || 0;

  if (total === 0) return '-';

  const parts: string[] = [];
  parts.push(completed + '/' + total);
  if (running > 0) parts.push('\u25B6' + running);
  if (failed > 0) parts.push('\u2717' + failed);
  return parts.join(' ');
}

/**
 * Parse a compound status string into display-friendly parts.
 * Handles formats like "running:t_impl", "checkpoint:Review", "completed", null, etc.
 *
 * @param status — raw status string or null/undefined
 * @returns object with text, className (CSS class name), and icon (Unicode character)
 */
export function parseStatus(status: string | null | undefined): { text: string; className: string; icon: string } {
  if (!status) return { text: '', className: '', icon: '\u003F' };

  const colonIdx = status.indexOf(':');
  const baseStatus = colonIdx >= 0 ? status.slice(0, colonIdx) : status;
  const suffix = colonIdx >= 0 ? status.slice(colonIdx + 1) : '';

  const icon = statusIcon(baseStatus);
  const className = statusClass(baseStatus);

  let text = '';
  if (baseStatus === 'running' && suffix) {
    text = stepLabel(suffix) || suffix;
  } else if (baseStatus === 'checkpoint' && suffix) {
    text = suffix;
  } else if (baseStatus === 'failed' && suffix) {
    text = suffix;
  } else {
    text = baseStatus;
  }

  return { text, className, icon };
}

/**
 * Map a repo_type value to a human-readable label.
 *
 * @param repoType — 'new', 'existing', 'clone', or any other string
 * @returns display label, or the original value for unknown types
 */
export function repoTypeLabel(repoType: string | null | undefined): string {
  if (repoType == null) return '';
  switch (repoType) {
    case 'new':      return 'new';
    case 'existing': return 'existing';
    case 'clone':    return 'clone';
    default:         return repoType;
  }
}

/**
 * The one run a project view should open on its own, or null.
 *
 * Only a SOLE in-progress run qualifies. Zero means there is nothing live to
 * watch; two or more means picking one would be a guess, and guessing wrong
 * costs the reader the click it was meant to save. Terminal is the closed set
 * completed/failed/cancelled — every other base status (running, paused,
 * checkpoint:*, queued, ...) is still moving, so an unknown status errs toward
 * "live", which is the harmless direction here.
 *
 * @param runs — run rows as /api/projects/{id}/runs returns them
 * @returns the run's id, or null when it is not exactly one
 */
export function soleInProgressRunId(
  runs: Record<string, unknown>[] | null | undefined,
): string | null {
  if (!Array.isArray(runs)) return null;
  const live = runs.filter((run) => {
    const status = String(run?.status ?? '');
    const colonIdx = status.indexOf(':');
    const base = colonIdx >= 0 ? status.slice(0, colonIdx) : status;
    if (!base) return false;
    return base !== 'completed' && base !== 'failed' && base !== 'cancelled';
  });
  if (live.length !== 1) return null;
  const only = live[0];
  return (only.id as string) || (only.run_id as string) || null;
}
