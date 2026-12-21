/** Read the pinned DSH persistence seam without starting an agent or taking a write lease. */
import { createRequire } from 'node:module';
import { pathToFileURL } from 'node:url';
import { openSync, closeSync, fstatSync } from 'node:fs';
import { resolveDshEntry } from './dsh-entry.mjs';
import { historyPage, visibleTypes } from '../dsh-director/lib/core.mjs';
import { sessionLog, zstdFrames, frameEvents } from '../dsh-director/lib/session-log.mjs';

// historyPage and the visible event types are dsh-director's (lib/core.mjs); this
// file keeps the backend's readers and re-exports them for its callers.
export { historyPage, visibleTypes } from '../dsh-director/lib/core.mjs';
// The log reader is dsh-director's (lib/session-log.mjs): a full read of the aitelier
// director's 160 MB log peaked at ~2.5 GB RSS in the backend's cgroup (2026-11-15), so a
// page decompresses only the frames it needs.
export { sessionLog, zstdFrames } from '../dsh-director/lib/session-log.mjs';

/**
 * Which DSH owns the persistence package this reader imports.
 *
 * The backend that serves history spawns this file with AITELIER_DSH_ENTRY set to
 * the driver binary it launched, so that stays the first answer. Everything else
 * — a test, a checkout, a host install — asks the same resolver the test suite
 * asks, instead of trusting a hard-coded /opt path that only exists in one image.
 */
async function entryForReader(explicit) {
  if (explicit) return explicit;
  if (process.env.AITELIER_DSH_ENTRY) return process.env.AITELIER_DSH_ENTRY;
  const resolution = await resolveDshEntry();
  if (resolution.status !== 'measured')
    throw new Error(`cannot read DSH history: ${resolution.reason}`);
  return resolution.entry;
}

/** historyPage over the tail of a zstd log: the same page, decompressing only the
 *  frames it needs (a binary search on seq, then backwards until the page is full). */
export function tailHistory(file, { before_seq = Number.MAX_SAFE_INTEGER, limit = 50 } = {}) {
  const fd = openSync(file, 'r');
  try {
    const frames = zstdFrames(fd, fstatSync(fd).size);
    const firstSeq = k => { for (; k < frames.length; k++) { const e = frameEvents(fd, frames[k]); if (e.length) return e[0].seq; } return Infinity; };
    // The last frame whose first event is before before_seq.
    let lo = 0, hi = frames.length - 1, at = -1;
    while (lo <= hi) { const mid = (lo + hi) >> 1; if (firstSeq(mid) < before_seq) { at = mid; lo = mid + 1; } else hi = mid - 1; }
    const selected = [];
    for (let k = at; k >= 0 && selected.length <= limit; k--) {
      const events = frameEvents(fd, frames[k]).filter(e => e.seq < before_seq && visibleTypes.has(e.type));
      selected.unshift(...events);
    }
    return historyPage(selected.slice(-(limit + 1)), { before_seq, limit });
  } finally { closeSync(fd); }
}

export async function readHistory(root, session, { entry, ...options } = {}) {
  const log = sessionLog(root, session);
  if (log) return { session_id: session, ...tailHistory(log, options) };
  return fullReadHistory(root, session, { entry, ...options });
}

/** The whole-log read through DSH's persistence (the previous reader): kept for a
 *  session without a zstd log and as the reference the tail reader is tested against. */
export async function fullReadHistory(root, session, { entry, ...options } = {}) {
  const require = createRequire(await entryForReader(entry));
  const { Context } = await import(require.resolve('@deepseek-ai/cordis'));
  const storage = await import(require.resolve('@deepseek-ai/dsh-session-persistence-jsonl'));
  const ctx = new Context();
  const fork = ctx.plugin(storage, { root });
  let handle;
  try {
    await fork.await();
    handle = await ctx.sessionPersistence.open(session, 'read');
    const result = await handle.read();
    return { session_id: session, ...historyPage(result.events, options) };
  } finally {
    await handle?.close();
    await fork.dispose();
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  try {
    const [root, session, before, limit] = process.argv.slice(2);
    const result = await readHistory(root, session, { before_seq: Number(before), limit: Number(limit) });
    process.stdout.write(JSON.stringify(result));
  } catch (error) { console.error(String(error)); process.exitCode = 1; }
}
