import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { openSync, closeSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { zstdCompressSync } from 'node:zlib';
import { sessionLog, zstdFrames, frameEvents, logEvents, sessionHandoff, handoffText, grepSessions } from '../lib/session-log.mjs';
import { HistoryGrep, grepHistory, ContextInjection } from '../lib/core.mjs';

const message = (seq, text) => ({ type: 'assistant/message', seq, time: 1000 + seq, data: { message: { content: [{ type: 'text', text }] } } });
const frame = lines => zstdCompressSync(Buffer.from(lines.map(l => JSON.stringify(l)).join('\n') + '\n'));
// A zstd skippable frame (magic 0x184D2A50, 4-byte length, payload).
const skippable = payload => { const head = Buffer.alloc(8); head.writeUInt32LE(0x184D2A50, 0); head.writeUInt32LE(payload.length, 4); return Buffer.concat([head, payload]); };

async function sessions(t) {
  const root = await mkdtemp(join(tmpdir(), 'session-log-')); t.after(() => rm(root, { recursive: true, force: true }));
  return root;
}
async function log(root, session, events, { perFrame = 1, extra = [] } = {}) {
  const dir = join(root, '--workspace--', session); await mkdir(dir, { recursive: true });
  const file = join(dir, 'session.v4.jsonl.zstd');
  const parts = [frame([{ type: 'session/header', id: session }]), ...extra];
  for (let i = 0; i < events.length; i += perFrame) parts.push(frame(events.slice(i, i + perFrame)));
  await writeFile(file, Buffer.concat(parts));
  return file;
}
const collect = async iterable => { const out = []; for await (const item of iterable) out.push(item); return out; };

test('logEvents streams every event of a log in order, skipping skippable frames, one or several events per frame', async t => {
  const root = await sessions(t);
  const events = Array.from({ length: 50 }, (_, i) => message(i, 'm' + i));
  for (const perFrame of [1, 7]) {
    const file = await log(root, 's' + perFrame, events, { perFrame, extra: [skippable(Buffer.from('opaque'))] });
    assert.equal(sessionLog(root, 's' + perFrame), file);
    assert.deepEqual(await collect(logEvents(file)), events, `perFrame ${perFrame}`);
  }
  assert.equal(sessionLog(root, 'absent'), undefined);
  assert.equal(sessionLog(join(root, 'no-such-root'), 's1'), undefined);
});

test('logEvents stops at the last complete frame of a torn log, and agrees with the frame index', async t => {
  const root = await sessions(t);
  const events = Array.from({ length: 20 }, (_, i) => message(i, 'm' + i));
  const file = await log(root, 's', events);
  const torn = frame([message(20, 'late')]);
  await appendFile(file, torn.subarray(0, torn.length - 5));
  assert.deepEqual(await collect(logEvents(file)), events);
  const fd = openSync(file, 'r');
  try {
    const frames = zstdFrames(fd, statSync(file).size);
    assert.equal(frames.length, 21, 'header + 20 complete frames');
    assert.deepEqual(frames.flatMap(f => frameEvents(fd, f)), events);
  } finally { closeSync(fd); }
});

test('logEvents honours an abort between frames', async t => {
  const root = await sessions(t);
  const file = await log(root, 's', Array.from({ length: 10 }, (_, i) => message(i, 'm')));
  const controller = new AbortController();
  const seen = [];
  await assert.rejects(async () => { for await (const event of logEvents(file, { signal: controller.signal })) { seen.push(event.seq); if (event.seq === 2) controller.abort(); } },
    { name: 'AbortError' });
  assert.deepEqual(seen, [0, 1, 2]);
});

test('sessionHandoff: the newest summary and the conversation after it, oldest first, within its budget', async t => {
  const root = await sessions(t);
  const summary = (seq, text) => ({ type: 'compaction/summary', seq, data: { summary: [{ type: 'text', text }] } });
  const user = (seq, text, source) => ({ type: 'user/message', seq, data: { content: [{ type: 'text', text }], ...(source ? { source } : {}) } });
  const events = [message(0, 'a'), summary(1, 'old'), message(2, 'b'), summary(3, 'new'),
    user(4, 'repeats the summary', { kind: 'compact-checkpoint' }), user(5, '{"state":1}', { kind: 'driver-state', form: 'snapshot' }),
    user(5.1, '[system clock] now', { kind: 'clock', form: 'notice' }), user(5.2, '<goal_round>', { kind: 'goal', goalId: 'g' }),
    user(6, 'owner asks'), { type: 'step/start', seq: 7, data: {} },
    { type: 'assistant/message', seq: 8, data: { message: { content: [{ type: 'reasoning', text: 'hidden' }] } } },
    { type: 'tool/call', seq: 9, data: { name: 'bash', arguments: '{"command":"ls"}' } },
    { type: 'tool/result', seq: 10, data: { message: { content: [{ type: 'text', text: 'x'.repeat(50) }] } } },
    message(11, 'answer')];
  const file = await log(root, 's', events, { perFrame: 2 });
  const read = options => { const fd = openSync(file, 'r'); try { return sessionHandoff(fd, statSync(file).size, options); } finally { closeSync(fd); } };
  const all = read();
  assert.equal(all.summary.data.summary[0].text, 'new');
  assert.deepEqual(all.recent, ['[user] owner asks', '[tool call bash] {"command":"ls"}', `[tool result] ${'x'.repeat(50)}`, '[assistant] answer']);
  assert.equal(all.omitted, false);
  // A line is cut at `line`; what does not fit the budget is omitted from the oldest end.
  const cut = read({ line: 20, budget: 40 });
  assert.deepEqual(cut.recent, ['[tool result] xxxxxx …', '[assistant] answer']);
  assert.equal(cut.omitted, true);
  assert.equal(cut.summary.seq, 3, 'the summary is still found past a full budget');
  const none = await log(root, 'n', [message(0, 'only')]);
  const fd = openSync(none, 'r');
  try { assert.deepEqual(sessionHandoff(fd, statSync(none).size), { summary: undefined, recent: ['[assistant] only'], omitted: false }); } finally { closeSync(fd); }
});

test('handoffText: the summary (cut at summaryChars) and the newest conversation, or what is missing', () => {
  const summary = { type: 'compaction/summary', seq: 7, time: Date.UTC(2026, 11, 21), data: { summary: [{ type: 'text', text: 'abcdef' }, { type: 'reasoning', text: 'hidden' }] } };
  assert.equal(handoffText({ summary, recent: ['[user] hi'], omitted: true }),
    'Its last compaction summary (seq 7, 2026-12-21T00:00:00.000Z):\n\nabcdef\n\nIts newest conversation after that summary (older lines omitted):\n[user] hi');
  assert.equal(handoffText({ summary, recent: [], omitted: false }, { summaryChars: 3 }), 'Its last compaction summary (seq 7, 2026-12-21T00:00:00.000Z):\n\nabc …');
  assert.equal(handoffText({ summary: undefined, recent: ['[assistant] a', '[assistant] b'], omitted: false }),
    'It recorded no compaction summary.\n\nIts newest conversation after its start:\n[assistant] a\n[assistant] b');
});

test('grepSessions: after_seq alone is refused across several sessions, since it counts within one', async () => {
  const open = async () => ({ events: [message(0, 'needle')] });
  await assert.rejects(grepSessions(new HistoryGrep('needle'), ['a', 'live'], { after_seq: 3, open }), /pass after_session with it/);
  const page = await grepSessions(new HistoryGrep('needle'), ['live'], { after_seq: -1, open });
  assert.equal(page.matches.length, 1);
});

test('grepSessions: earlier sessions first, every match names its session, the cursor pages across sessions', async () => {
  const logs = {
    a: [message(0, 'needle one'), message(1, 'hay'), message(2, 'needle two')],
    b: [message(0, 'needle three')],
    live: [message(0, 'hay'), message(1, 'needle four')],
  };
  const closed = [];
  const open = async session => ({ events: logs[session], close: () => closed.push(session) });
  const names = ['a', 'b', 'live'];
  const first = await grepSessions(new HistoryGrep('needle', { limit: 2 }), names, { open });
  assert.deepEqual(first.matches.map(m => [m.session_id, m.seq]), [['a', 0], ['a', 2]]);
  assert.deepEqual([first.next_after_session, first.next_after_seq, first.has_more], ['a', 2, true]);
  assert.deepEqual(first.sessions, names);
  const second = await grepSessions(new HistoryGrep('needle', { limit: 2 }), names,
    { after_session: first.next_after_session, after_seq: first.next_after_seq, open });
  assert.deepEqual(second.matches.map(m => [m.session_id, m.seq]), [['b', 0], ['live', 1]]);
  assert.equal(second.has_more, false, 'exact: nothing after the last match');
  const empty = await grepSessions(new HistoryGrep('needle'), names, { after_session: 'live', after_seq: 1, open });
  assert.deepEqual([empty.matches, empty.next_after_session, empty.next_after_seq, empty.has_more], [[], 'live', 1, false]);
  assert.ok(closed.includes('a') && closed.includes('live'), 'every opened session is closed');
  await assert.rejects(grepSessions(new HistoryGrep('needle'), names, { after_session: 'other', open }), /not one of this conversation's sessions/);
});

test('grepSessions reports an earlier session it cannot read and still searches the rest', async () => {
  const open = async session => session === 'gone' ? { unreadable: 'no session log' } : { events: [message(0, 'needle')] };
  const page = await grepSessions(new HistoryGrep('needle'), ['gone', 'live'], { open });
  assert.deepEqual(page.matches.map(m => m.session_id), ['live']);
  assert.deepEqual(page.unreadable_sessions, [{ session_id: 'gone', reason: 'no session log' }]);
});

test('grepSessions reads earlier sessions from disk with logEvents', async t => {
  const root = await sessions(t);
  await log(root, 'old', [message(0, 'hay'), message(1, 'needle on disk')]);
  const open = async session => session === 'live' ? { events: [message(0, 'needle live')] } : { events: logEvents(sessionLog(root, session)) };
  const page = await grepSessions(new HistoryGrep('needle'), ['old', 'live'], { open });
  assert.deepEqual(page.matches.map(m => [m.session_id, m.seq]), [['old', 1], ['live', 0]]);
});

test('grepHistory over one session keeps its page shape: no session_id, cursor defaults to after_seq', () => {
  const events = [message(0, 'needle'), message(1, 'needle'), message(2, 'hay')];
  const page = grepHistory(events, 'needle', { limit: 1, after_seq: -1 });
  assert.deepEqual(page.matches.map(m => m.seq), [0]);
  assert.equal('session_id' in page.matches[0], false);
  assert.deepEqual([page.next_after_seq, page.has_more], [0, true]);
  assert.deepEqual(grepHistory(events, 'absent', { after_seq: 1 }), { matches: [], next_after_seq: 1, has_more: false });
});

test('ContextInjection adds bootstrap() to the first snapshot only, before any compaction', async () => {
  const log = [];
  const session = { snapshotEvents: () => log, append: () => {} };
  const runtime = { refresh: async () => {}, render: () => 'STATE' };
  const createMessage = input => input;
  let calls = 0;
  const injection = new ContextInjection(session, runtime, createMessage, { header: 'H:', bootstrap: async () => { calls++; return 'HANDOFF'; } });
  const first = await injection.prepare();
  assert.equal(first.content[0].text, 'H:STATE\n\nHANDOFF');
  injection.observe({ type: 'user/message', seq: 1, data: first });
  assert.equal(await injection.prepare(), undefined, 'injected once per epoch');
  injection.observe({ type: 'compaction/end', seq: 9, data: {} });
  const after = await injection.prepare();
  assert.equal(after.content[0].text, 'H:STATE', 'a post-compaction snapshot has no handoff');
  assert.equal(calls, 1);
  const plain = new ContextInjection({ snapshotEvents: () => [], append: () => {} }, runtime, createMessage, { header: 'H:' });
  assert.equal((await plain.prepare()).content[0].text, 'H:STATE');
});
