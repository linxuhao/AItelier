/** A DSH v4 session log read straight from disk: `<root>/<workspace>/<session>/session.v4.jsonl.zstd`,
 *  zstd with about one frame per event. Nothing here goes through DSH's persistence or holds a
 *  whole log in memory, so a log too large for DSH to load (a driver's earlier root sessions,
 *  host.d.ts `config.previousSessions`) can still be paged, searched and summarized. */
import { readSync, readdirSync, existsSync } from 'node:fs';
import { open } from 'node:fs/promises';
import { join } from 'node:path';
import { zstdDecompress, zstdDecompressSync } from 'node:zlib';
import { promisify } from 'node:util';

/** The v4 log of `session` under a sessions root, or undefined. */
export function sessionLog(root, session) {
  if (!root || !existsSync(root)) return undefined;
  for (const dir of readdirSync(root)) {
    const file = join(root, dir, session, 'session.v4.jsonl.zstd');
    if (existsSync(file)) return file;
  }
  return undefined;
}

/** The zstd frame starting at `start`, from its frame and block headers only: `{end, skippable}`,
 *  or undefined when the bytes known to exist (`limit`) stop before the frame does - a frame
 *  still being appended by a live driver. `peek(pos, n)` returns up to n bytes at pos. */
export function frameAt(peek, start, limit) {
  if (limit - start < 8) return undefined;
  const head = Buffer.alloc(18);
  peek(start, Math.min(18, limit - start)).copy(head);
  const magic = head.readUInt32LE(0);
  if (magic >= 0x184D2A50 && magic <= 0x184D2A5F) {
    const end = start + 8 + head.readUInt32LE(4);
    return end <= limit ? { end, skippable: true } : undefined;
  }
  if (magic !== 0xFD2FB528) throw new Error(`not a zstd frame at ${start}`);
  const fhd = head[4], fcs = fhd >> 6, single = (fhd >> 5) & 1, checksum = (fhd >> 2) & 1, did = fhd & 3;
  let pos = start + 5 + (single ? 0 : 1) + [0, 1, 2, 4][did] + [single ? 1 : 0, 2, 4, 8][fcs];
  for (;;) {
    if (pos + 3 > limit) return undefined;
    const bh = peek(pos, 3), v = bh[0] | (bh[1] << 8) | (bh[2] << 16), last = v & 1, type = (v >> 1) & 3, bsize = v >>> 3;
    if (type === 3) throw new Error(`reserved zstd block at ${pos}`);
    pos += 3 + (type === 1 ? 1 : bsize);
    if (last) break;
  }
  if (checksum) pos += 4;
  return pos <= limit ? { end: pos, skippable: false } : undefined;
}

/** Byte ranges of the complete frames of an open log, read from headers only: [start, end,
 *  skippable] triples. A page of history then decompresses a handful of frames, not the log. */
export function zstdFrames(fd, size) {
  const peek = (pos, n) => { const bytes = Buffer.alloc(n); return bytes.subarray(0, readSync(fd, bytes, 0, n, pos)); };
  const frames = [];
  for (let pos = 0, frame; pos < size && (frame = frameAt(peek, pos, size)); pos = frame.end)
    frames.push([pos, frame.end, frame.skippable]);
  return frames;
}

function parseEvents(text) {
  const events = [];
  for (const line of text.split('\n')) {
    if (!line) continue;
    const event = JSON.parse(line);
    if (Number.isInteger(event?.seq)) events.push(event);
  }
  return events;
}

/** The events of one frame's bytes (Node's zstd decodes one frame per call). */
const decodeFrame = raw => parseEvents(zstdDecompressSync(raw).toString('utf8'));
// A whole log goes through the asynchronous decoder: one zstdDecompressSync per frame kept
// 2.2 GB resident over 200k frames of wuxia-myth's log, the asynchronous one 0.3 GB (2026-12-21).
const decompress = promisify(zstdDecompress);

/** The events of frame `[start, end, skippable]` of an open log. */
export function frameEvents(fd, [start, end, skip]) {
  if (skip) return [];
  const raw = Buffer.alloc(end - start);
  readSync(fd, raw, 0, raw.length, start);
  return decodeFrame(raw);
}

const CHUNK_BYTES = 4 * 1024 * 1024;

/** Every event of a log, oldest first, read in chunks with awaits between them: a long log
 *  costs time, never memory, and never holds the event loop. Stops at the last complete
 *  frame; `signal` aborts between frames. */
export async function* logEvents(file, { signal } = {}) {
  const handle = await open(file, 'r');
  try {
    const { size } = await handle.stat();
    let buffer = Buffer.alloc(0), read = 0;
    const peek = (pos, n) => buffer.subarray(pos, pos + n);
    for (;;) {
      signal?.throwIfAborted();
      let frame = frameAt(peek, 0, buffer.length);
      while (frame === undefined && read < size) {
        const chunk = Buffer.alloc(Math.min(CHUNK_BYTES, size - read));
        const { bytesRead } = await handle.read(chunk, 0, chunk.length, read);
        if (!bytesRead) break;
        read += bytesRead;
        buffer = Buffer.concat([buffer, chunk.subarray(0, bytesRead)]);
        frame = frameAt(peek, 0, buffer.length);
      }
      if (frame === undefined) return;
      if (!frame.skippable) yield* parseEvents((await decompress(buffer.subarray(0, frame.end))).toString('utf8'));
      buffer = buffer.subarray(frame.end);
    }
  } finally { await handle.close(); }
}

/** Feed a HistoryGrep (lib/core.mjs) the sessions of one conversation, oldest first, from the
 *  cursor `after_session` / `after_seq` (default: the first session, from its start).
 *  `open(session)` gives `{events, close?}` - events as an iterable or an async iterable - or
 *  `{unreadable: reason}`. Returns grep_chat_history's page. */
export async function grepSessions(grep, sessions, { after_session, after_seq = -1, open }) {
  if (after_session === undefined && after_seq >= 0 && sessions.length > 1)
    throw new Error(`after_seq counts within one session: pass after_session with it (next_after_session of the page it came from); sessions: ${sessions.join(', ')}`);
  const from = after_session === undefined ? 0 : sessions.indexOf(after_session);
  if (from < 0) throw new Error(`after_session ${after_session} is not one of this conversation's sessions: ${sessions.join(', ')}`);
  const unreadable = [];
  const page = () => ({ sessions, matches: grep.matches,
    next_after_session: grep.last?.session ?? sessions[from], next_after_seq: grep.last?.seq ?? after_seq,
    has_more: grep.more, ...(unreadable.length ? { unreadable_sessions: unreadable } : {}) });
  for (let k = from; k < sessions.length; k++) {
    const session = sessions[k], after = k === from ? after_seq : -1;
    const source = await open(session);
    if (source.unreadable !== undefined) { unreadable.push({ session_id: session, reason: source.unreadable }); continue; }
    try {
      for await (const event of source.events) if (event.seq > after && !grep.feed(event, session)) return page();
    } finally { source.close?.(); }
  }
  return page();
}

const blocksText = content => (Array.isArray(content) ? content : []).filter(b => b?.type === 'text').map(b => b.text).join('\n');

/** One event of the conversation as a line of at most `max` characters, or undefined for an
 *  event that is not conversation: bookkeeping, and what a new session is given anew or already
 *  has - a context snapshot or notice (clock, jobs), a goal round, the checkpoint that repeats a
 *  compaction summary. */
function conversationLine(event, max) {
  const data = event.data ?? {}, source = data.source;
  const [label, body] = event.type === 'user/message'
    ? (['snapshot', 'notice'].includes(source?.form) || ['compact-checkpoint', 'goal'].includes(source?.kind) ? [] : ['user', blocksText(data.content)])
    : event.type === 'assistant/message' ? ['assistant', blocksText(data.message?.content)]
    : event.type === 'tool/call' ? [`tool call ${data.name}`, String(data.arguments ?? '')]
    : event.type === 'tool/result' ? ['tool result', blocksText(data.message?.content)] : [];
  if (!body?.trim()) return undefined;
  const text = `[${label}] ${body}`;
  return text.length > max ? text.slice(0, max) + ' …' : text;
}

/** A sessionHandoff as the text a reader gets: the summary (its first `summaryChars`) and the
 *  newest conversation after it. */
export function handoffText({ summary, recent, omitted }, { summaryChars = Infinity } = {}) {
  const text = summary ? (summary.data?.summary ?? []).filter(block => block.type === 'text').map(block => block.text).join('\n\n') : '';
  return [
    summary ? `Its last compaction summary (seq ${summary.seq}${summary.time ? ', ' + new Date(summary.time).toISOString() : ''}):\n\n${text.length > summaryChars ? text.slice(0, summaryChars) + ' …' : text}`
      : 'It recorded no compaction summary.',
    ...(recent.length ? [`Its newest conversation after ${summary ? 'that summary' : 'its start'}${omitted ? ' (older lines omitted)' : ''}:\n${recent.join('\n')}`] : []),
  ].join('\n\n');
}

/** What a session that continues this log needs from it: the last `compaction/summary` event
 *  and the newest conversation after it, oldest first, in lines of at most `line` characters
 *  and `budget` in all (`omitted`: older lines after the summary did not fit). One backward
 *  pass over the frames. */
export function sessionHandoff(fd, size, { budget = 24000, line = 1500 } = {}) {
  const frames = zstdFrames(fd, size), recent = [];
  let used = 0, omitted = false;
  for (let k = frames.length - 1; k >= 0; k--) {
    const events = frameEvents(fd, frames[k]);
    for (let i = events.length - 1; i >= 0; i--) {
      if (events[i].type === 'compaction/summary') return { summary: events[i], recent, omitted };
      const text = omitted ? undefined : conversationLine(events[i], line);
      if (text === undefined) continue;
      if (used + text.length > budget) { omitted = true; continue; }
      recent.unshift(text); used += text.length;
    }
  }
  return { summary: undefined, recent, omitted };
}
