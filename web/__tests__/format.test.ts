/**
 * Tests for web/src/lib/format.ts — pure formatting utilities.
 *
 * Migrated from web/js/__tests__/utils.test.js (IIFE → ES module import).
 * All functions are pure; no jsdom needed.
 */
import { describe, it, expect, vi } from 'vitest';
import {
  escapeHtml,
  formatTime,
  formatTokens,
  formatBytes,
  statusClass,
  statusIcon,
  stepLabel,
  truncate,
  debounce,
  formatTaskProgress,
  parseStatus,
  elapsedLabel,
} from '../src/lib/format';

// ── escapeHtml ──────────────────────────────────────────────────────

describe('escapeHtml', () => {
  it('escapes all five HTML-significant characters', () => {
    expect(escapeHtml(`<a href="x" on=''>&`)).toBe(
      '&lt;a href=&quot;x&quot; on=&#39;&#39;&gt;&amp;',
    );
  });

  it('neutralises a script-injection payload', () => {
    const out = escapeHtml('<script>alert(1)</script>');
    expect(out).not.toContain('<script>');
    expect(out).toContain('&lt;script&gt;');
  });

  it("returns '' for null/undefined and coerces non-strings", () => {
    expect(escapeHtml(null)).toBe('');
    expect(escapeHtml(undefined)).toBe('');
    expect(escapeHtml(42 as unknown as string)).toBe('42');
  });
});

// ── formatTime ──────────────────────────────────────────────────────

describe('formatTime', () => {
  it('buckets recent ISO timestamps', () => {
    const ago = (s: number) => new Date(Date.now() - s * 1000).toISOString();
    expect(formatTime(ago(1))).toBe('just now');
    expect(formatTime(ago(30))).toBe('30s ago');
    expect(formatTime(ago(120))).toBe('2m ago');
    expect(formatTime(ago(2 * 3600))).toBe('2h ago');
    expect(formatTime(ago(3 * 86400))).toBe('3d ago');
  });

  it('handles epoch integer (seconds)', () => {
    const epochNow = Math.floor(Date.now() / 1000);
    expect(formatTime(epochNow)).toBe('just now');
    expect(formatTime(epochNow - 30)).toBe('30s ago');
    expect(formatTime(epochNow - 120)).toBe('2m ago');
    expect(formatTime(epochNow - 7200)).toBe('2h ago');
    expect(formatTime(epochNow - 259200)).toBe('3d ago');
  });

  it("returns '' for empty or invalid input", () => {
    expect(formatTime(null)).toBe('');
    expect(formatTime('')).toBe('');
    expect(formatTime('not-a-date')).toBe('');
  });
});

// ── formatTokens ────────────────────────────────────────────────────

describe('formatTokens', () => {
  it('handles small numbers verbatim', () => {
    expect(formatTokens(0)).toBe('0');
    expect(formatTokens(1)).toBe('1');
    expect(formatTokens(999)).toBe('999');
  });

  it('formats thousands as k', () => {
    expect(formatTokens(1000)).toBe('1k');
    expect(formatTokens(1234)).toBe('1.2k');
    expect(formatTokens(999999)).toBe('1000k');
  });

  it('formats millions as M', () => {
    expect(formatTokens(1_000_000)).toBe('1M');
    // Rounding (not truncation) is the spec: the thousands case above
    // requires 999999 → '1000k', which only rounding produces.
    expect(formatTokens(3_456_789)).toBe('3.5M');
  });

  it('formats billions as B', () => {
    expect(formatTokens(1_000_000_000)).toBe('1B');
    expect(formatTokens(10_000_000_000)).toBe('10B');
    expect(formatTokens(46_534_000_000)).toBe('46.53B');
  });

  it("returns '' for null/undefined/NaN", () => {
    expect(formatTokens(null)).toBe('');
    expect(formatTokens(undefined)).toBe('');
    expect(formatTokens(NaN)).toBe('');
  });
});

// ── statusClass ─────────────────────────────────────────────────────

describe('statusClass', () => {
  it('maps known statuses', () => {
    expect(statusClass('completed')).toBe('status-ok');
    expect(statusClass('running')).toBe('status-warn');
    expect(statusClass('advancing')).toBe('status-warn');
    expect(statusClass('failed')).toBe('status-err');
  });

  it('falls back for unknown/empty', () => {
    expect(statusClass('nonsense')).toBe('');
    expect(statusClass('')).toBe('');
    expect(statusClass(null)).toBe('');
  });
});

// ── statusIcon ──────────────────────────────────────────────────────

describe('statusIcon', () => {
  it('maps known statuses to icons', () => {
    expect(statusIcon('completed')).toBe('✓');
    expect(statusIcon('running')).toBe('▶');
    expect(statusIcon('failed')).toBe('✗');
    expect(statusIcon('waiting_user_approval')).toBe('⏸');
  });

  it('falls back for unknown/null', () => {
    expect(statusIcon('nonsense')).toBe('?');
    expect(statusIcon(null)).toBe('?');
    expect(statusIcon('')).toBe('?');
  });
});

// ── stepLabel ───────────────────────────────────────────────────────

describe('stepLabel', () => {
  it('maps known step IDs', () => {
    expect(stepLabel('t_impl')).toBe('Implementer');
    expect(stepLabel('1')).toBe('Researcher');
    expect(stepLabel('3')).toBe('PM');
  });

  it('returns ID itself for unknown', () => {
    expect(stepLabel('xyz')).toBe('xyz');
  });

  it("returns '' for null", () => {
    expect(stepLabel(null)).toBe('');
    expect(stepLabel(undefined)).toBe('');
  });
});

// ── truncate ────────────────────────────────────────────────────────

describe('truncate', () => {
  it('leaves short strings untouched', () => {
    expect(truncate('hello', 10)).toBe('hello');
    expect(truncate('hello', 5)).toBe('hello'); // boundary: len == max
  });

  it('appends an ellipsis when over the limit', () => {
    expect(truncate('hello world', 5)).toBe('hello…');
  });

  it('handles null and negative/zero max', () => {
    expect(truncate(null, 5)).toBe('');
    expect(truncate('abc', 0)).toBe('…');
    expect(truncate('abc', -3)).toBe('…');
  });
});

// ── debounce ────────────────────────────────────────────────────────

describe('debounce', () => {
  it('collapses rapid calls into one trailing invocation', () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    const d = debounce(fn, 100);
    d();
    d();
    d();
    expect(fn).not.toHaveBeenCalled();
    vi.advanceTimersByTime(100);
    expect(fn).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });

  it('preserves args and this-context of the last call', () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    const ctx = { tag: 'ctx' };
    const d = debounce(fn, 50);
    d.call(ctx, 'a');
    d.call(ctx, 'b');
    vi.advanceTimersByTime(50);
    expect(fn).toHaveBeenCalledTimes(1);
    expect(fn.mock.calls[0]).toEqual(['b']);
    expect(fn.mock.instances[0]).toBe(ctx);
    vi.useRealTimers();
  });
});

// ── formatTaskProgress ──────────────────────────────────────────────

describe('formatTaskProgress', () => {
  it("returns '-' for zero tasks", () => {
    expect(formatTaskProgress({})).toBe('-');
    expect(formatTaskProgress({ task_count: 0 })).toBe('-');
  });

  it('shows completed/total', () => {
    expect(
      formatTaskProgress({ task_count: 5, completed_count: 3 }),
    ).toBe('3/5');
  });

  it('includes running indicator', () => {
    expect(
      formatTaskProgress({
        task_count: 5,
        completed_count: 2,
        running_count: 1,
      }),
    ).toBe('2/5 ▶1');
  });

  it('includes failed indicator', () => {
    expect(
      formatTaskProgress({
        task_count: 5,
        completed_count: 2,
        running_count: 1,
        failed_count: 1,
      }),
    ).toBe('2/5 ▶1 ✗1');
  });
});

// ── parseStatus ─────────────────────────────────────────────────────

describe('parseStatus', () => {
  it('parses compound status with step suffix', () => {
    const r = parseStatus('running:t_impl');
    expect(r.text).toBe('Implementer');
    expect(r.className).toBe('status-warn');
    expect(r.icon).toBe('▶');
  });

  it('parses checkpoint status', () => {
    const r = parseStatus('checkpoint:Review');
    expect(r.text).toBe('Review');
    expect(r.className).toBe('');
    expect(r.icon).toBe('⏸');
  });

  it('handles plain status', () => {
    const r = parseStatus('completed');
    expect(r.text).toBe('completed');
    expect(r.className).toBe('status-ok');
    expect(r.icon).toBe('✓');
  });

  it("returns defaults for null/empty", () => {
    const r = parseStatus(null);
    expect(r.text).toBe('');
    expect(r.className).toBe('');
    expect(r.icon).toBe('?');
  });
});

// ── formatBytes ─────────────────────────────────────────────────────
// Added with the pipeline-state viewer: the catalog rendered raw `524288 B`
// because the size formatter lived inline in the view instead of here.
describe('formatBytes', () => {
  it('shows plain bytes under 1 KB', () => {
    expect(formatBytes(0)).toBe('0 B');
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(1023)).toBe('1023 B');
  });

  it('scales to KB/MB/GB', () => {
    expect(formatBytes(1024)).toBe('1 KB');
    expect(formatBytes(1536)).toBe('1.5 KB');
    expect(formatBytes(524288)).toBe('512 KB');
    expect(formatBytes(1024 * 1024)).toBe('1 MB');
    expect(formatBytes(1572864)).toBe('1.5 MB');
    expect(formatBytes(1024 ** 3)).toBe('1 GB');
  });

  it('returns "" for invalid input', () => {
    expect(formatBytes(null)).toBe('');
    expect(formatBytes(undefined)).toBe('');
    expect(formatBytes(NaN)).toBe('');
  });
});

describe('elapsedLabel', () => {
  const now = '2026-09-09T12:00:00Z';
  it('formats each magnitude', () => {
    expect(elapsedLabel('2026-09-09T11:59:15Z', now)).toBe('45s');
    expect(elapsedLabel('2026-09-09T11:47:57Z', now)).toBe('12m 3s');
    expect(elapsedLabel('2026-09-09T09:53:00Z', now)).toBe('2h 7m');
    expect(elapsedLabel('2026-09-06T08:00:00Z', now)).toBe('3d 4h');
  });
  it('is anchored on the given server time, not the browser clock', () => {
    const realNow = Date.now();
    // Both ends are years away from the machine clock and the answer stands.
    expect(elapsedLabel('2019-01-01T00:00:00Z', '2019-01-01T00:05:00Z')).toBe('5m 0s');
    expect(Date.now()).toBeGreaterThanOrEqual(realNow);
  });
  it('accepts SQLite naive-UTC strings and epoch numbers', () => {
    expect(elapsedLabel('2026-09-09 11:58:00', now)).toBe('2m 0s');
    expect(elapsedLabel(1757416800, 1757416860)).toBe('1m 0s');
  });
  it('never renders a negative age and never fabricates one', () => {
    expect(elapsedLabel('2026-09-09T12:05:00Z', now)).toBe('0s');
    expect(elapsedLabel(null, now)).toBe('');
    expect(elapsedLabel('2026-09-09T12:00:00Z', undefined)).toBe('');
    expect(elapsedLabel('not a time', now)).toBe('');
  });
});
