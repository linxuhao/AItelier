/** Step 24.2 (design-steward 7.8.12, 7.8.12a, 7.8.18 "媒体"): the steward host's media library
 *  (lib/media.mjs), ownerChannels' storeMedia / attachments / sendFile (lib/channels.mjs) with a
 *  fake channel end to end, and media_call / send_media (lib/media-tools.mjs). No DSH. */
import { test, mock } from 'node:test';
import assert from 'node:assert/strict';
import fs, { mkdtempSync, readFileSync, statSync, writeFileSync, chmodSync, existsSync, readdirSync, mkdirSync } from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createMediaLibrary, sniff, imageSize, covers, audienceLabel, placeholder, attachmentLine, withAttachmentLines, limitsFor, MEDIA_LIMITS,
  DIRECTOR_TOTAL_BYTES, REF_PATTERN, GONE_WINDOW_MS } from '../lib/media.mjs';
import { createOwnerChannels } from '../lib/channels.mjs';
import { registerMediaTools, UrlLedger } from '../lib/media-tools.mjs';
import { GROUP_TOOLS } from '../lib/group-turns.mjs';

const MiB = 1024 * 1024;
const png = (width = 640, height = 480, extra = 0) => {
  const head = Buffer.alloc(33 + extra);
  Buffer.from('89504e470d0a1a0a0000000d49484452', 'hex').copy(head, 0);
  head.writeUInt32BE(width, 16); head.writeUInt32BE(height, 20);
  return head;
};
const jpeg = (width, height) => Buffer.concat([Buffer.from('ffd8ffe000104a46494600010100000100010000', 'hex'),
  Buffer.from([0xff, 0xc0, 0x00, 0x11, 0x08, height >> 8, height & 255, width >> 8, width & 255, 0x03]), Buffer.alloc(64)]);
const pdf = size => Buffer.concat([Buffer.from('%PDF-1.7\n'), Buffer.alloc(size)]);
const wav = () => Buffer.concat([Buffer.from('RIFF\x24\x00\x00\x00WAVEfmt ', 'latin1'), Buffer.alloc(100)]);
const zip = () => Buffer.concat([Buffer.from('504b030414000600', 'hex'), Buffer.alloc(100)]);
const exe = () => Buffer.concat([Buffer.from('MZ'), Buffer.alloc(100)]);
const root = () => mkdtempSync(join(tmpdir(), 'media-'));
// Every stored file of a world's library (its month directories; the index left out).
const files = t => existsSync(t.library.home) ? readdirSync(t.library.home, { recursive: true })
  .filter(name => name.includes('/') && statSync(join(t.library.home, name)).isFile()).sort() : [];

/** A source that hands out `total` bytes in `chunk`-sized pieces, counting what was pulled. */
function counted(head, total, chunk = MiB) {
  const state = { pulled: 0 };
  state.open = async () => (async function* () {
    let sent = 0;
    while (sent < total) {
      const size = Math.min(chunk, total - sent);
      const piece = sent === 0 ? Buffer.concat([head, Buffer.alloc(Math.max(0, size - head.length))]) : Buffer.alloc(size);
      sent += piece.length; state.pulled = sent;
      yield piece;
    }
  })();
  return state;
}
/** An ffprobe that answers like `-show_entries format=duration:stream=codec_type:
 *  stream_disposition=attached_pic -of json` would: one audio stream, plus `streams`. */
const fakeProbe = (dir, seconds, streams = []) => {
  const path = join(dir, `ffprobe-${String(seconds).replace(/[^0-9a-z.]/gi, '_')}-${streams.length}-${Math.random().toString(16).slice(2, 8)}`);
  const answer = JSON.stringify({ streams: [{ codec_type: 'audio', disposition: { attached_pic: 0 } }, ...streams], format: { duration: String(seconds) } });
  writeFileSync(path, `#!/bin/sh\ncat <<'EOF'\n${answer}\nEOF\n`); chmodSync(path, 0o755);
  return path;
};
const VIDEO = { codec_type: 'video', disposition: { attached_pic: 0 } };
const COVER = { codec_type: 'video', disposition: { attached_pic: 1 } };
/** The first bytes of an ordinary MP4 video (ftyp isom, as ffmpeg/x264 writes it), an MP4 one
 *  (mp42), a Matroska/WebM one, and an M4A. */
const mp4Video = () => Buffer.concat([Buffer.from('000000206674797069736f6d0000020069736f6d69736f32617663316d703431', 'hex'), Buffer.alloc(100)]);
const mp42 = () => Buffer.concat([Buffer.from('00000018667479706d703432000000006d70343269736f6d', 'hex'), Buffer.alloc(100)]);
const mkv = () => Buffer.concat([Buffer.from('1a45dfa3a34286810142f7810142f2810442f381084282886d6174726f736b61', 'hex'), Buffer.alloc(100)]);
const m4a = () => Buffer.concat([Buffer.from('0000001c667479704d344120000002004d34412069736f6d69736f32', 'hex'), Buffer.alloc(100)]);
const owner = { channel: 'wechat', audience: 'owner', source: 'in' };

// --- the library ------------------------------------------------------------------------

test('library: files 0600 under 0700 directories, random m_ refs, an index row with file, sha256 dedupe', async () => {
  const r = root();
  const lib = createMediaLibrary({ root: r, userId: 'owner', now: () => Date.parse('2026-11-22T10:00:00Z') });
  const a = await lib.ingest({ ...owner, messageRef: 'w1', index: 0 }, async () => png());
  assert.match(a.ref, REF_PATTERN);
  assert.equal(a.kind, 'image'); assert.equal(a.mime, 'image/png');
  const row = lib.rows[0];
  assert.deepEqual(Object.keys(row).sort(), ['at', 'audience', 'channel', 'file', 'index', 'messageRef', 'mime', 'ref', 'sha256', 'size', 'source']);
  assert.equal(row.file, `owner/2026-11/${row.sha256}.png`, 'file is relative to the media root');
  assert.equal(statSync(join(r, row.file)).mode & 0o777, 0o600);
  for (const dir of [join(r, 'owner'), join(r, 'owner', '2026-11')]) assert.equal(statSync(dir).mode & 0o777, 0o700, dir);
  assert.equal(statSync(lib.indexFile).mode & 0o777, 0o600);
  // The same bytes again (another message): a new row and ref, the same file.
  const b = await lib.ingest({ ...owner, messageRef: 'w2', index: 0 }, async () => png());
  assert.notEqual(b.ref, a.ref);
  assert.equal(lib.rows[1].file, row.file);
  assert.equal(readdirSync(join(r, 'owner', '2026-11')).length, 1);
  // The ref is not the hash: it says nothing about the bytes.
  assert.ok(!row.sha256.includes(a.ref.slice(2)));
  // A restart reads the index back.
  const again = createMediaLibrary({ root: r, userId: 'owner' });
  assert.equal(again.lookup(a.ref).path, join(r, row.file));
  assert.equal(again.lookup('m_' + 'f'.repeat(16)), undefined);
});

test('library: a root is required and the writer\'s subdirectory is a plain name', () => {
  assert.throws(() => createMediaLibrary({ userId: 'owner' }), /root is required/);
  assert.throws(() => createMediaLibrary({ root: root(), userId: '../x' }), /bad userId/);
});

test('library: idempotent by (channel, messageRef, index) without calling open; a channel\'s 21st inbound file an hour is refused before open', async () => {
  const lib = createMediaLibrary({ root: root() });
  let opened = 0;
  const open = async () => { opened += 1; return png(10 + opened, 10); };
  const first = await lib.ingest({ ...owner, messageRef: 'm', index: 0 }, open);
  const replay = await lib.ingest({ ...owner, messageRef: 'm', index: 0 }, open);
  assert.equal(replay.ref, first.ref); assert.equal(replay.duplicate, true); assert.equal(opened, 1);
  for (let i = 1; i < MEDIA_LIMITS.inbound_per_channel_hour; i += 1) assert.ok((await lib.ingest({ ...owner, messageRef: 'm', index: i }, open)).ref);
  const before = opened;
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'm2', index: 0 }, open), { refused: 'too_large' });
  assert.equal(opened, before, 'the 21st was not fetched');
  // Another channel and generated files are not that channel's count.
  assert.ok((await lib.ingest({ channel: 'slack', audience: 'owner', source: 'in', messageRef: 's', index: 0 }, open)).ref);
  assert.ok((await lib.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, open)).ref);
});

test('library limits: counted as they come and cut at the bound (a declared size is never read)', async () => {
  const lib = createMediaLibrary({ root: root() });
  const image = counted(png(), 100 * MiB);
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'i', index: 0 }, image.open), { refused: 'too_large' });
  assert.ok(image.pulled <= 20 * MiB + MiB, `pulled ${image.pulled}`);
  const file = counted(pdf(0), 100 * MiB);
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'f', index: 0 }, file.open), { refused: 'too_large' });
  assert.ok(file.pulled <= 25 * MiB + MiB);
  assert.ok((await lib.ingest({ ...owner, messageRef: 'f2', index: 0 }, async () => pdf(24 * MiB))).ref, 'a 24 MiB PDF is a file');
  // A 24 MiB PNG is an image (20 MiB), whatever a name says.
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'f3', index: 0 }, async () => png(100, 100, 24 * MiB)), { refused: 'too_large' });
  assert.equal(lib.rows.length, 1, 'nothing over a bound was stored');
  assert.deepEqual(readdirSync(lib.home).filter(n => n.startsWith('.incoming')), [], 'no partial file is left');
});

test('library limits: the type is the first bytes\' (zip, .docm, an executable renamed .png: type)', async () => {
  const lib = createMediaLibrary({ root: root() });
  for (const [ref, bytes] of [['z', zip()], ['d', zip()], ['e', exe()], ['t', Buffer.from('just text, not media at all - and long enough to sniff past sixty-four bytes')]])
    assert.deepEqual(await lib.ingest({ ...owner, messageRef: ref, index: 0 }, async () => bytes), { refused: 'type' }, ref);
  assert.equal(lib.rows.length, 0);
  assert.equal(sniff(jpeg(10, 10))?.mime, 'image/jpeg');
  assert.equal(sniff(wav())?.mime, 'audio/wav');
});

test('library limits: an image over 40 MP is too_large, read from its header; an unreadable header is unsupported', async () => {
  const lib = createMediaLibrary({ root: root() });
  assert.deepEqual(imageSize(png(8000, 6000), 'image/png'), { width: 8000, height: 6000 });
  assert.deepEqual(imageSize(jpeg(7000, 6000), 'image/jpeg'), { width: 7000, height: 6000 });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png(8000, 6000)), { refused: 'too_large' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'j', index: 0 }, async () => jpeg(7000, 6000)), { refused: 'too_large' });
  assert.ok((await lib.ingest({ ...owner, messageRef: 'ok', index: 0 }, async () => jpeg(4000, 3000))).ref);
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'z', index: 0 }, async () => png(0, 0)), { refused: 'unsupported' });
});

test('library limits: a voice\'s length is measured with ffprobe (configurable); no ffprobe is unsupported (fail closed)', async () => {
  const dir = root();
  const missing = createMediaLibrary({ root: dir, ffprobe: join(dir, 'no-such-ffprobe') });
  assert.deepEqual(await missing.ingest({ ...owner, messageRef: 'v', index: 0 }, async () => wav()), { refused: 'unsupported' });
  const short = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '23.4') });
  const voice = await short.ingest({ ...owner, messageRef: 'v', index: 0 }, async () => wav());
  assert.equal(voice.kind, 'voice'); assert.equal(voice.durationMs, 23400);
  assert.equal(short.rows[0].durationMs, 23400);
  const long = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '130.0') });
  assert.deepEqual(await long.ingest({ ...owner, messageRef: 'v', index: 0 }, async () => wav()), { refused: 'too_large' });
  const broken = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, 'N/A') });
  assert.deepEqual(await broken.ingest({ ...owner, messageRef: 'v', index: 0 }, async () => wav()), { refused: 'unsupported' });
});

test('library limits: a container holding a video stream is type, whatever its first bytes (isom, mp42, webm/matroska, ogg); cover art is not video', async () => {
  const dir = root();
  // The first bytes alone take these for audio (the table is shared with audio-only files) ...
  for (const bytes of [mp4Video(), mp42(), mkv(), m4a()]) assert.equal(sniff(bytes)?.kind, 'voice');
  // ... so ffprobe's streams decide: a video stream is refused `type`, inbound or generated.
  const video = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '12.0', [VIDEO]) });
  for (const [i, bytes] of [mp4Video(), mp42(), mkv(), Buffer.concat([Buffer.from('4f67675300020000', 'hex'), Buffer.alloc(100)])].entries())
    assert.deepEqual(await video.ingest({ ...owner, messageRef: 'v', index: i }, async () => bytes), { refused: 'type' }, String(i));
  assert.deepEqual(await video.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => mp4Video()), { refused: 'type' });
  assert.equal(video.rows.length, 0, 'no video was stored');
  assert.deepEqual(readdirSync(video.home).filter(n => n.startsWith('.incoming')), [], 'no partial file is left');
  // Audio in the same containers, or audio with an attached cover picture, is a voice.
  const audio = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '12.0') });
  assert.equal((await audio.ingest({ ...owner, messageRef: 'a', index: 0 }, async () => m4a())).kind, 'voice');
  assert.equal((await audio.ingest({ ...owner, messageRef: 'a', index: 1 }, async () => mkv())).kind, 'voice');
  const cover = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '12.0', [COVER]) });
  assert.equal((await cover.ingest({ ...owner, messageRef: 'c', index: 0 }, async () => mp4Video())).kind, 'voice');
});

test('library: a refusal is the attachment\'s answer for good - a replay (an hour later, after a restart) answers it again without open; unavailable is not kept', async () => {
  let clock = Date.parse('2026-11-22T10:00:00Z');
  const r = root();
  const limits = { ...MEDIA_LIMITS, inbound_per_channel_hour: 1 };
  const lib = createMediaLibrary({ root: r, limits, now: () => clock });
  let opened = 0;
  const open = async () => { opened += 1; return png(10, 10 + opened); };
  assert.ok((await lib.ingest({ ...owner, messageRef: 'a', index: 0 }, open)).ref);
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'b', index: 0 }, open), { refused: 'too_large' }, 'over the hourly limit');
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'b', index: 1 }, async () => zip()), { refused: 'too_large' }, 'over the hourly limit');
  clock += 3601 * 1000;
  const before = opened;
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'b', index: 0 }, open), { refused: 'too_large', duplicate: true },
    'the hour has passed, and the replay still gets the first answer');
  assert.equal(opened, before, 'open() was not called');
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 't', index: 0 }, async () => zip()), { refused: 'type' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'u', index: 0 }, async () => { throw new Error('ECONNRESET'); }), { refused: 'unavailable' });
  // A restart reads the refusals back with the rows; a transient failure was never kept.
  const again = createMediaLibrary({ root: r, limits, now: () => clock });
  assert.equal(again.rows.length, 1, 'refusals are not rows');
  assert.deepEqual(await again.ingest({ ...owner, messageRef: 't', index: 0 }, async () => { throw new Error('not called'); }), { refused: 'type', duplicate: true });
  assert.deepEqual(await again.ingest({ ...owner, messageRef: 'b', index: 0 }, async () => { throw new Error('not called'); }), { refused: 'too_large', duplicate: true });
  assert.ok((await again.ingest({ ...owner, messageRef: 'u', index: 0 }, open)).ref, 'unavailable is asked again');
  // Kept as long as the files are (retention), then gone with the index's other old lines.
  clock += (MEDIA_LIMITS.retention_days + 1) * 24 * 3600 * 1000;
  again.cleanup();
  assert.ok(!readFileSync(again.indexFile, 'utf8').includes('"refused"'));
});

test('library: a keyed gone refusal lapses after an hour - a replay then fetches once and stores the bytes; inside the hour nothing is fetched', async () => {
  assert.equal(GONE_WINDOW_MS, 60 * 60 * 1000, 'the window is one hour');
  const t0 = Date.parse('2026-11-23T19:08:43Z');
  let now = t0;
  const r = root();
  const lib = createMediaLibrary({ root: r, now: () => now });
  const meta = { ...owner, messageRef: 'cdn', index: 0 };
  let fetched = 0;
  const timedOut = async () => { fetched += 1; throw Object.assign(new Error('410'), { refused: 'gone' }); };
  const bytes = png(64, 64);
  const reachable = async () => { fetched += 1; return bytes; };
  assert.deepEqual(await lib.ingest(meta, timedOut), { refused: 'gone' });
  assert.equal(fetched, 1);
  now = t0 + 59 * 60 * 1000 + 59 * 1000;
  assert.deepEqual(await lib.ingest(meta, reachable), { refused: 'gone', duplicate: true }, 'still inside the window');
  assert.equal(fetched, 1, 'not one byte fetched inside the window');
  now = t0 + GONE_WINDOW_MS;   // exactly an hour: the row is no longer younger than the window
  const answer = await lib.ingest(meta, reachable);
  assert.match(answer.ref, REF_PATTERN);
  assert.equal(fetched, 2, 'one re-fetch past the window');
  assert.equal(lib.rows.length, 1);
  assert.deepEqual(readFileSync(lib.lookup(answer.ref).path), bytes);
  // The refusal row was never deleted or rewritten: the index stays append-only.
  const lines = readFileSync(lib.indexFile, 'utf8').trim().split('\n').map(line => JSON.parse(line));
  assert.equal(lines.length, 2);
  assert.deepEqual(lines[0], { refused: 'gone', channel: 'wechat', messageRef: 'cdn', index: 0, at: new Date(t0).toISOString() });
  assert.equal(lines[1].ref, answer.ref);
  // A restart reads the same: the stored row (not the old refusal) answers without a fetch.
  const replay = await createMediaLibrary({ root: r, now: () => now }).ingest(meta, reachable);
  assert.equal(replay.ref, answer.ref); assert.equal(replay.duplicate, true);
  assert.equal(fetched, 2);
});

test('library: type, too_large and unsupported answer from the row however old it is - the byte source is never called', async () => {
  const t0 = Date.parse('2026-11-23T19:08:43Z');
  let now = t0;
  const r = root();
  const lib = createMediaLibrary({ root: r, now: () => now });
  const first = [['t', 'type', async () => zip()], ['l', 'too_large', async () => png(8000, 8000)], ['u', 'unsupported', async () => png(0, 0)]];
  for (const [key, expected, open] of first)
    assert.equal((await lib.ingest({ ...owner, messageRef: key, index: 0 }, open)).refused, expected, key);
  assert.equal(lib.rows.length, 0);
  now = t0 + 7 * 24 * 60 * 60 * 1000;   // well past the window, the hourly count and the kept day
  let fetched = 0;
  const never = async () => { fetched += 1; throw new Error('the byte source must not be called'); };
  const again = createMediaLibrary({ root: r, now: () => now });
  for (const [key, expected] of first)
    assert.deepEqual(await again.ingest({ ...owner, messageRef: key, index: 0 }, never), { refused: expected, duplicate: true }, key);
  assert.equal(fetched, 0, 'not one byte fetched, however old the rows are');
  assert.equal(again.rows.length, 0);
  assert.equal(readFileSync(again.indexFile, 'utf8').trim().split('\n').length, 3, 'the three refusals are still in the index');
});

test('library: a re-fetch after the window that fails gone again writes a new row - the newest one, not the first, restarts the window', async () => {
  const t0 = Date.parse('2026-11-23T19:08:43Z');
  let now = t0;
  const lib = createMediaLibrary({ root: root(), now: () => now });
  const meta = { ...owner, messageRef: 'cdn', index: 0 };
  let fetched = 0;
  const timedOut = async () => { fetched += 1; throw Object.assign(new Error('410'), { refused: 'gone' }); };
  assert.deepEqual(await lib.ingest(meta, timedOut), { refused: 'gone' });
  assert.equal(fetched, 1);
  now = t0 + GONE_WINDOW_MS + 60 * 1000;
  assert.deepEqual(await lib.ingest(meta, timedOut), { refused: 'gone' }, 'the old row lapsed: the source was asked again');
  assert.equal(fetched, 2);
  const lines = readFileSync(lib.indexFile, 'utf8').trim().split('\n').map(line => JSON.parse(line));
  assert.deepEqual(lines.map(row => row.refused), ['gone', 'gone'], 'both rows stay, append-only');
  assert.equal(lines[1].at, new Date(now).toISOString(), 'the fresh row carries the later time');
  const bytes = png(32, 32);
  const reachable = async () => { fetched += 1; return bytes; };
  now += 59 * 60 * 1000;   // the first row is long lapsed, the fresh one is still inside its window
  assert.deepEqual(await lib.ingest(meta, reachable), { refused: 'gone', duplicate: true }, 'the newest row answers');
  assert.equal(fetched, 2, 'nothing fetched inside the new window');
  now += 2 * 60 * 1000;    // an hour past the fresh row
  assert.match((await lib.ingest(meta, reachable)).ref, REF_PATTERN);
  assert.equal(fetched, 3, 'one re-fetch past the new window');
});

test('library: a source that stalls is cut by its deadline (unavailable, transient), and the ingests behind it still complete', async () => {
  const lib = createMediaLibrary({ root: root(), deadlines: { firstByteMs: 200, totalMs: 400 } });
  let signalled;
  const stalled = async ({ signal }) => { signalled = signal; return (async function* () { yield png(); await new Promise(() => {}); })(); };
  const silent = async () => (async function* () { await new Promise(() => {}); })();
  const hanging = () => new Promise(() => {});
  const started = Date.now();
  const a = lib.ingest({ ...owner, messageRef: 'a', index: 0 }, stalled);
  const b = lib.ingest({ channel: 'slack', audience: 'owner', source: 'in', messageRef: 'b', index: 0 }, async () => png(7, 7));
  const c = lib.ingest({ ...owner, messageRef: 'c', index: 0 }, silent);
  const d = lib.ingest({ ...owner, messageRef: 'd', index: 0 }, hanging);
  const e = lib.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => png(9, 9));
  assert.deepEqual(await a, { refused: 'unavailable' }, 'the stalled body: the total deadline');
  assert.equal(signalled.aborted, true, 'open() was told to stop');
  assert.ok((await b).ref, 'the next ingest completes');
  assert.deepEqual(await c, { refused: 'unavailable' }, 'no first byte');
  assert.deepEqual(await d, { refused: 'unavailable' }, 'open() itself never answers');
  assert.ok((await e).ref);
  assert.ok(Date.now() - started < 5000, `${Date.now() - started} ms`);
  // A deadline is transient: the replay fetches again.
  assert.ok((await lib.ingest({ ...owner, messageRef: 'a', index: 0 }, async () => png(3, 3))).ref);
  // A caller that gives up stops waiting for the lane, and its turn fetches nothing.
  const slow = createMediaLibrary({ root: root(), deadlines: { firstByteMs: 300, totalMs: 300 } });
  const first = slow.ingest({ ...owner, messageRef: 'x', index: 0 }, silent);
  const controller = new AbortController();
  let fetched = false;
  const queued = slow.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => { fetched = true; return png(); }, { signal: controller.signal });
  controller.abort();
  assert.deepEqual(await queued, { refused: 'unavailable' });
  await first;
  await slow.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => png(4, 4));
  assert.equal(fetched, false);
});

test('library: a generated file (send_media) is held to the outbound limit, not the inbound per-kind ones', async () => {
  const dir = root();
  const lib = createMediaLibrary({ root: root(), ffprobe: fakeProbe(dir, '130.0') });
  const generated = { channel: 'generated', audience: 'owner', source: 'generated' };
  assert.ok((await lib.ingest(generated, async () => png(100, 100, 22 * MiB))).ref, 'a 22 MiB generated image');
  assert.equal((await lib.ingest(generated, async () => wav())).durationMs, 130000, 'a generated voice over 2 minutes');
  assert.deepEqual(await lib.ingest(generated, async () => pdf(26 * MiB)), { refused: 'too_large' }, 'over 25 MiB');
  // The same bytes inbound are still held to the inbound limits (also when deduplicated).
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'i', index: 0 }, async () => png(100, 100, 22 * MiB)), { refused: 'too_large' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'v', index: 0 }, async () => wav()), { refused: 'too_large' });
});

test('library: the audiences are owner, a group and (a director\'s subdirectory, 24.2b) a project; anything else is invalid', async () => {
  const lib = createMediaLibrary({ root: root(), userId: 'd-drv1' });
  const stored = await lib.ingest({ channel: 'director', audience: 'project:p-1', source: 'in' }, async () => png());
  assert.match(stored.ref, REF_PATTERN);
  assert.equal(lib.lookup(stored.ref).audience, 'project:p-1');
  assert.equal(covers({ kind: 'group', channel: 'wechat', group_ref: 'r1' }, lib.lookup(stored.ref)), false, 'a group turn never covers it');
  for (const audience of ['project:', 'group:', 'everyone', '', undefined])
    assert.deepEqual(await lib.ingest({ channel: 'director', audience, source: 'in' }, async () => png()), { refused: 'invalid_media' }, String(audience));
});

test('library: open() refusals pass on (gone, too_large); any other failure is unavailable (transient)', async () => {
  const lib = createMediaLibrary({ root: root() });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'g', index: 0 }, async () => { throw Object.assign(new Error('410'), { refused: 'gone' }); }), { refused: 'gone' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'g', index: 1 }, async () => { throw Object.assign(new Error('413'), { refused: 'too_large' }); }), { refused: 'too_large' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'g', index: 2 }, async () => { throw new Error('ECONNRESET'); }), { refused: 'unavailable' });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'g', index: 3 }, async () => (async function* () { yield png(); throw new Error('cut'); })()), { refused: 'unavailable' });
});

test('library: 30 days kept, then the row and (once no row points at it) the file; the total bound evicts oldest first; protected refs stay', async () => {
  let now = Date.parse('2026-10-01T00:00:00Z');
  const r = root();
  const lib = createMediaLibrary({ root: r, now: () => now, limits: { ...MEDIA_LIMITS, total_bytes: 3000 } });
  const old = await lib.ingest({ ...owner, messageRef: 'a', index: 0 }, async () => png(1, 1, 1000));
  now += 24 * 3600 * 1000;
  const kept = await lib.ingest({ ...owner, messageRef: 'b', index: 0 }, async () => png(2, 2, 1000));
  const oldFile = lib.lookup(old.ref).path;
  now = Date.parse('2026-11-01T12:00:00Z');   // 31 days after the first, 30 after the second
  lib.setProtected(() => [kept.ref]);
  const { removed } = lib.cleanup();
  assert.equal(removed, 1);
  assert.equal(lib.lookup(old.ref), undefined); assert.ok(!existsSync(oldFile));
  assert.ok(lib.lookup(kept.ref), 'a protected ref outlives its 30 days');
  // Over the total: the oldest unprotected go first.
  const c = await lib.ingest({ ...owner, messageRef: 'c', index: 0 }, async () => png(3, 3, 1000));
  now += 1000;
  const d = await lib.ingest({ ...owner, messageRef: 'd', index: 0 }, async () => png(4, 4, 1000));
  assert.ok(lib.totalBytes() <= 3000);
  assert.ok(lib.lookup(kept.ref) && lib.lookup(d.ref));
  assert.equal(lib.lookup(c.ref), undefined, 'the oldest unprotected file went');
  // The index file says the same after a restart.
  assert.deepEqual(createMediaLibrary({ root: r }).rows.map(x => x.ref).sort(), [kept.ref, d.ref].sort());
  assert.equal((await lib.clear()).removed, 2);
  assert.ok(!existsSync(lib.home));
});

test('清空媒体 (design-steward 7.8.12): clear() deletes this writer\'s whole subdirectory - kept media and refusals too - after the ingest in flight, never a sibling', async () => {
  const r = root();
  const lines = [];
  const director = createMediaLibrary({ root: r, userId: 'd-drv1' });
  const theirs = await director.ingest({ channel: 'dashboard', audience: 'project:p1', source: 'in' }, async () => png(9, 9));
  const lib = createMediaLibrary({ root: r, log: (event, fields) => lines.push([event, fields]) });
  await lib.ingest({ ...owner, messageRef: 'a', index: 0, name: 'secret-plan.png' }, async () => png(1, 1));
  await lib.ingest({ channel: 'wechat', audience: 'group:wechat:r1', source: 'in', kept: true, messageRef: 'k', index: 0 }, async () => png(2, 2));
  assert.equal((await lib.ingest({ ...owner, messageRef: 'x', index: 0 }, async () => exe())).refused, 'type');
  // An ingest still reading when the owner clicks finishes first; the clear takes it too.
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const slow = lib.ingest({ ...owner, messageRef: 'b', index: 0 }, async () => { await gate; return png(3, 3); });
  const cleared = lib.clear();
  release();
  assert.ok((await slow).ref);
  assert.deepEqual(await cleared, { removed: 3 });
  assert.ok(!existsSync(lib.home)); assert.deepEqual(lib.rows, []);
  assert.deepEqual(createMediaLibrary({ root: r }).rows, [], 'the index is gone too');
  // The refusal went with it: the same key is fetched again.
  assert.equal((await lib.ingest({ ...owner, messageRef: 'x', index: 0 }, async () => png(4, 4))).refused, undefined);
  assert.ok(director.lookup(theirs.ref), 'a director\'s subdirectory is another writer\'s');
  assert.deepEqual(lines.filter(([event]) => event === 'media_cleared'), [['media_cleared', { rows: 3 }]]);
  assert.ok(!JSON.stringify(lines).includes('secret-plan'), 'no file name is logged');
});

test('library: logs carry a mime and a size, never a name or a byte', async () => {
  const lines = [];
  const lib = createMediaLibrary({ root: root(), log: (event, fields) => lines.push([event, fields]) });
  await lib.ingest({ ...owner, messageRef: 'x', index: 0 }, async () => png());
  await lib.ingest({ ...owner, messageRef: 'y', index: 0 }, async () => zip());
  for (const [, fields] of lines) for (const key of Object.keys(fields)) assert.ok(['mime', 'size', 'reason', 'rows', 'error'].includes(key), key);
  assert.deepEqual(lines[0], ['media_stored', { mime: 'image/png', size: 33 }]);
});

// --- a director's subdirectory (24.2b, design-steward 7.8.12a) -------------------------

const GiB = 1024 * MiB;
const sha = buffer => createHash('sha256').update(buffer).digest('hex');
/** An index of `entries` ({at, size} each) written by hand into <root>/<userId>/, each row's file a
 *  tiny one of its own: the sizes the library sums are the index's, so 1 GiB needs no 1 GiB disk. */
function seed(r, userId, entries) {
  mkdirSync(join(r, userId, '2026-11'), { recursive: true, mode: 0o700 });
  const rows = entries.map(({ at, size }, i) => {
    const file = `${userId}/2026-11/seed${i}.png`;
    writeFileSync(join(r, file), png(i + 1, 1), { mode: 0o600 });
    return { ref: `m_${String(i).padStart(16, '0')}`, sha256: sha(png(i + 1, 1)), mime: 'image/png', size, audience: 'project:p1',
      source: 'in', channel: 'dashboard', messageRef: `seed${i}`, index: 0, file, at };
  });
  writeFileSync(join(r, userId, 'index.jsonl'), rows.map(row => JSON.stringify(row) + '\n').join(''), { mode: 0o600 });
  return rows;
}

test('director library: a d-<id> subdirectory is held to 1 GiB in all, oldest first; the steward\'s stays at the table\'s 5 GiB', async () => {
  assert.equal(DIRECTOR_TOTAL_BYTES, GiB);
  assert.equal(limitsFor('d-drv1').total_bytes, GiB);
  assert.equal(limitsFor('owner').total_bytes, MEDIA_LIMITS.total_bytes);
  assert.equal(MEDIA_LIMITS.total_bytes, 5 * GiB);
  assert.equal(createMediaLibrary({ root: root(), userId: 'd-drv1' }).limits.total_bytes, GiB);
  // An override is key by key: the rest stay this writer's.
  const scaled = createMediaLibrary({ root: root(), userId: 'd-drv1', limits: { total_bytes: 3000 } }).limits;
  assert.equal(scaled.total_bytes, 3000); assert.equal(scaled.image_bytes, MEDIA_LIMITS.image_bytes); assert.equal(scaled.director_per_hour, 20);
  const entries = [{ at: '2026-11-20T10:00:00.000Z', size: 400 * MiB }, { at: '2026-11-21T10:00:00.000Z', size: 400 * MiB },
    { at: '2026-11-22T09:00:00.000Z', size: 400 * MiB }];
  const now = () => Date.parse('2026-11-22T10:00:00Z');
  const director = root();
  const seeded = seed(director, 'd-drv1', entries);
  const lib = createMediaLibrary({ root: director, userId: 'd-drv1', now });
  const added = await lib.ingest({ channel: 'dashboard', messageRef: 'msg-1', index: 0, audience: 'project:p1', source: 'in' }, async () => png());
  assert.match(added.ref, REF_PATTERN);
  assert.equal(lib.lookup(seeded[0].ref), undefined, 'the oldest went: 1200 MiB is past 1 GiB');
  assert.ok(!existsSync(join(director, seeded[0].file)));
  for (const kept of [seeded[1], seeded[2]]) assert.ok(lib.lookup(kept.ref), kept.ref);
  assert.ok(lib.totalBytes() <= GiB);
  // The same rows in the steward's subdirectory are under its 5 GiB: nothing goes.
  const steward = root();
  const ownRows = seed(steward, 'owner', entries);
  const own = createMediaLibrary({ root: steward, userId: 'owner', now });
  assert.ok((await own.ingest({ ...owner, messageRef: 'w', index: 0 }, async () => png())).ref);
  for (const kept of ownRows) assert.ok(own.lookup(kept.ref), kept.ref);
});

const directorMeta = (key, bytes, index = 0) => ({ channel: 'director', messageRef: key, index, audience: 'project:p1', source: 'generated', sha256: sha(bytes) });

test('director library: the 21st \'director\' file in an hour is rate_limited with retry_after, counted from the index (a restart keeps it); a replay adds no row', async () => {
  const r = root();
  const t0 = Date.parse('2026-11-22T10:00:00Z');
  let now = t0;
  const lib = createMediaLibrary({ root: r, userId: 'd-drv1', now: () => now });
  let opened = 0;
  for (let i = 0; i < 20; i += 1) {
    now = t0 + i * 60000;
    const bytes = png(10 + i, 10);
    assert.match((await lib.ingest(directorMeta(`req-${i}`, bytes), async () => { opened += 1; return bytes; })).ref, REF_PATTERN, `file ${i}`);
  }
  now = t0 + 20 * 60000;
  const late = png(99, 99);
  const before = opened;
  assert.deepEqual(await lib.ingest(directorMeta('req-20', late), async () => { opened += 1; return late; }),
    { refused: 'rate_limited', retry_after: 2400 }, 'the first of the hour leaves it 40 minutes from now');
  assert.equal(opened, before, 'nothing was read');
  // A retry of a request already stored answers its ref and is not a new file.
  const replay = await lib.ingest(directorMeta('req-0', png(10, 10)), async () => { opened += 1; return png(10, 10); });
  assert.equal(replay.duplicate, true); assert.equal(opened, before);
  // The count is the index's: a new library on the same subdirectory still refuses.
  const again = createMediaLibrary({ root: r, userId: 'd-drv1', now: () => now });
  assert.deepEqual(await again.ingest(directorMeta('req-20', late), async () => late), { refused: 'rate_limited', retry_after: 2400 });
  assert.equal(again.rows.filter(row => row.channel === 'director').length, 20, 'the refusal was not recorded');
  // Once the first one is an hour old, one more fits.
  now = t0 + 3600 * 1000 + 1;
  assert.match((await again.ingest(directorMeta('req-20', late), async () => late)).ref, REF_PATTERN);
  assert.equal((await again.ingest(directorMeta('req-21', png(98, 98)), async () => png(98, 98))).refused, 'rate_limited');
});

test('director library: dashboard ingests are never rate-refused, and never count against the director\'s 20', async () => {
  const lib = createMediaLibrary({ root: root(), userId: 'd-drv1', now: () => Date.parse('2026-11-22T10:00:00Z') });
  for (let i = 0; i < 25; i += 1)
    assert.match((await lib.ingest({ channel: 'dashboard', messageRef: `msg-${i}`, index: 0, audience: 'project:p1', source: 'in' },
      async () => png(20 + i, 10))).ref, REF_PATTERN, `upload ${i}`);
  for (let i = 0; i < 20; i += 1) assert.match((await lib.ingest(directorMeta(`req-${i}`, png(60 + i, 10)), async () => png(60 + i, 10))).ref, REF_PATTERN);
  assert.equal((await lib.ingest(directorMeta('req-20', png(90, 10)), async () => png(90, 10))).refused, 'rate_limited');
  assert.match((await lib.ingest({ channel: 'dashboard', messageRef: 'msg-25', index: 0, audience: 'project:p1', source: 'in' },
    async () => png(91, 10))).ref, REF_PATTERN, 'a dashboard upload past the director\'s 20');
});

test('director library: the same (director, key, index) with the same bytes is the same ref; other bytes are idempotency_conflict, before anything is read', async () => {
  const r = root();
  const lib = createMediaLibrary({ root: r, userId: 'd-drv1' });
  const first = png(30, 30), second = png(31, 31);
  let opened = 0;
  const stored = await lib.ingest(directorMeta('req-a', first), async () => { opened += 1; return first; });
  const same = await lib.ingest(directorMeta('req-a', first), async () => { opened += 1; return first; });
  assert.equal(same.ref, stored.ref); assert.equal(same.duplicate, true); assert.equal(opened, 1);
  assert.deepEqual(await lib.ingest(directorMeta('req-a', second), async () => { opened += 1; return second; }), { refused: 'idempotency_conflict' });
  assert.equal(opened, 1, 'the other file was not read');
  assert.deepEqual(await createMediaLibrary({ root: r, userId: 'd-drv1' }).ingest(directorMeta('req-a', second), async () => second),
    { refused: 'idempotency_conflict' }, 'after a restart too');
  // Another index of the same key is another file.
  assert.match((await lib.ingest(directorMeta('req-a', second, 1), async () => second)).ref, REF_PATTERN);
  // A refusal kept by its key is the same: its bytes again answer it, other bytes conflict.
  const big = png(8000, 8000);
  assert.deepEqual(await lib.ingest(directorMeta('req-b', big), async () => big), { refused: 'too_large' });
  assert.deepEqual(await lib.ingest(directorMeta('req-b', big), async () => big), { refused: 'too_large', duplicate: true });
  assert.deepEqual(await lib.ingest(directorMeta('req-b', first), async () => first), { refused: 'idempotency_conflict' });
  // A sha256 that is not one is invalid.
  assert.deepEqual(await lib.ingest({ ...directorMeta('req-c', first), sha256: 'abc' }, async () => first), { refused: 'invalid_media' });
});

test('director library: a director\'s voice is held to 2 minutes like an inbound one; send_media\'s generated voice is not (24.2b P16)', async () => {
  const dir = root();
  const long = createMediaLibrary({ root: root(), userId: 'd-drv1', ffprobe: fakeProbe(dir, '130.0') });
  assert.deepEqual(await long.ingest(directorMeta('req-v', wav()), async () => wav()), { refused: 'too_large' });
  assert.equal((await long.ingest({ channel: 'generated', audience: 'project:p1', source: 'generated' }, async () => wav())).durationMs, 130000);
  const short = createMediaLibrary({ root: root(), userId: 'd-drv1', ffprobe: fakeProbe(dir, '119.0') });
  assert.equal((await short.ingest(directorMeta('req-v', wav()), async () => wav())).durationMs, 119000);
});

test('director library: a write the disk cannot take is store_failed for a director\'s file, unavailable for the dashboard\'s; nothing is kept', async () => {
  const r = root();
  const lib = createMediaLibrary({ root: r, userId: 'd-drv1' });
  const realWrite = fs.writeFileSync, realAppend = fs.appendFileSync;
  const failing = (real, match, code) => function (path, ...rest) {
    if (String(path).includes(match)) throw Object.assign(new Error(code), { code });
    return real.call(this, path, ...rest);
  };
  const withFs = async (name, fn, run) => {
    mock.method(fs, name, fn); syncBuiltinESMExports();
    try { return await run(); } finally { mock.restoreAll(); syncBuiltinESMExports(); }
  };
  const bytes = png(40, 40);
  for (const code of ['ENOSPC', 'EDQUOT']) {
    assert.deepEqual(await withFs('writeFileSync', failing(realWrite, '.incoming-', code), () => lib.ingest(directorMeta('req-1', bytes), async () => bytes)),
      { refused: 'store_failed' }, code);
  }
  assert.deepEqual(await withFs('writeFileSync', failing(realWrite, '.incoming-', 'ENOSPC'),
    () => lib.ingest({ channel: 'dashboard', messageRef: 'msg-1', index: 0, audience: 'project:p1', source: 'in' }, async () => bytes)),
  { refused: 'unavailable' }, 'the dashboard\'s ingest throws and is asked again');
  assert.deepEqual(await withFs('writeFileSync', failing(realWrite, '.incoming-', 'EBUSY'), () => lib.ingest(directorMeta('req-1', bytes), async () => bytes)),
    { refused: 'unavailable' }, 'not a full disk');
  // The index cannot take the row: no ref, and the file this call wrote is gone again.
  assert.deepEqual(await withFs('appendFileSync', failing(realAppend, 'index.jsonl', 'ENOSPC'), () => lib.ingest(directorMeta('req-1', bytes), async () => bytes)),
    { refused: 'store_failed' });
  assert.deepEqual(lib.rows, []);
  assert.deepEqual(files({ library: lib }), [], 'no file left behind');
  // None of it was recorded: the same request now goes through.
  assert.match((await lib.ingest(directorMeta('req-1', bytes), async () => bytes)).ref, REF_PATTERN);
  assert.equal(createMediaLibrary({ root: r, userId: 'd-drv1' }).rows.length, 1);
});

test('audience: a director\'s project turn covers only its own project\'s rows', () => {
  const p1 = { kind: 'project', project_id: 'p1' };
  assert.equal(audienceLabel(p1), 'project:p1');
  assert.ok(covers(p1, { audience: 'project:p1' }));
  for (const audience of ['project:p2', 'project:p10', 'owner', 'group:wechat:r1', undefined])
    assert.ok(!covers(p1, { audience }), String(audience));
  for (const turn of [{ kind: 'project' }, { kind: 'project', project_id: '' }, { kind: 'project', project_id: 7 }])
    assert.ok(!covers(turn, { audience: 'project:' }) && !covers(turn, { audience: 'project:7' }), JSON.stringify(turn));
  // A group turn still never covers a project's row.
  assert.ok(!covers({ kind: 'group', channel: 'wechat', group_ref: 'r1' }, { audience: 'project:p1' }));
});

test('audience: an owner turn covers every ref, a group turn only its own group\'s, anything unreadable nothing', () => {
  const ownerRow = { audience: 'owner' }, groupRow = { audience: 'group:wechat:r1' };
  assert.ok(covers({ kind: 'owner' }, ownerRow) && covers({ kind: 'owner' }, groupRow));
  assert.ok(covers({ kind: 'group', channel: 'wechat', group_ref: 'r1' }, groupRow));
  assert.ok(!covers({ kind: 'group', channel: 'wechat', group_ref: 'r1' }, ownerRow));
  assert.ok(!covers({ kind: 'group', channel: 'wechat', group_ref: 'r2' }, groupRow));
  assert.ok(!covers({ kind: 'group', unknown: true }, groupRow));
  assert.ok(!covers(undefined, ownerRow));
});

test('audience (24.2c, group-media switch §8 R4): a kept row is its own group\'s alone - no owner turn, no other group, no project', () => {
  // Synthetic kept rows: the 24.2b library never writes `kept` (the switch increment does).
  const kept = { audience: 'group:wechat:r1', kept: true };
  const r1 = { kind: 'group', channel: 'wechat', group_ref: 'r1' };
  assert.ok(covers(r1, kept), 'its own group\'s turn covers it');
  assert.ok(!covers({ kind: 'owner' }, kept), 'an owner turn does not (R4)');
  assert.ok(!covers({ kind: 'group', channel: 'wechat', group_ref: 'r2' }, kept));
  assert.ok(!covers({ kind: 'group', channel: 'slack', group_ref: 'r1' }, kept));
  assert.ok(!covers({ kind: 'group', unknown: true }, kept));
  // A kept row labelled for a project (never written) is nobody's.
  assert.ok(!covers({ kind: 'project', project_id: 'p1' }, { audience: 'project:p1', kept: true }));
  // Only `kept: true` counts; everything else is as before (R5): the owner covers a group's @ row.
  for (const flag of [false, 'true', 1, undefined]) assert.ok(covers({ kind: 'owner' }, { audience: 'group:wechat:r1', kept: flag }), String(flag));
  // 24.2b regression: a director's project turn still covers its own project's rows.
  assert.ok(covers({ kind: 'project', project_id: 'p1' }, { audience: 'project:p1' }));
});

test('placeholders and wake lines', () => {
  assert.equal(placeholder({ kind: 'image', ref: 'm_1' }), '[图片]');
  assert.equal(placeholder({ kind: 'voice', ref: 'm_1', durationMs: 23000 }), '[语音 0:23]');
  assert.equal(placeholder({ kind: 'file', ref: 'm_1' }), '[文件]');
  assert.equal(placeholder({ kind: 'file', refused: 'too_large' }), '[文件 过大未收]');
  assert.equal(placeholder({ kind: 'file', refused: 'type' }), '[文件 类型不收]');
  assert.equal(placeholder({ kind: 'file', refused: 'unsupported' }), '[文件 未收：渠道不支持]');
  assert.equal(placeholder({ kind: 'image', refused: 'gone' }), '[图片 未收：已取不到]');
  const ref = 'm_3f9a000000000000';
  assert.equal(attachmentLine({ kind: 'voice', ref, durationMs: 23000 }), `[语音 ${ref}，0:23]`);
  assert.equal(attachmentLine({ kind: 'image', ref, mime: 'image/jpeg', size: 1258291 }), `[图片 ${ref}，image/jpeg，1.2 MB]`);
  assert.equal(attachmentLine({ kind: 'image', refused: 'too_large' }), '[图片 过大未收]');
});

test('a group wake\'s recent: a kept medium names its ref, a pair without attachments is untouched', () => {
  const ref = 'm_3f9a000000000000';
  const pair = { at: '2026-11-22T10:00:00+00:00', sender: '爸爸', q: '问一句', a: '答一句' };
  const kept = { at: '2026-11-22T10:01:00+00:00', sender: '妈妈', q: '[图片]',
    attachments: [{ kind: 'image', ref, mime: 'image/jpeg', size: 1258291 },
      { kind: 'voice', ref: 'm_0123456789abcdef', durationMs: 23000 }] };
  const recent = withAttachmentLines([pair, kept]);
  assert.equal(recent[0], pair, 'an entry without attachments is the very object it was');
  assert.deepEqual(recent[1].attachments, [`[图片 ${ref}，image/jpeg，1.2 MB]`, '[语音 m_0123456789abcdef，0:23]']);
  assert.equal(recent[1].q, '[图片]', 'the body the relay kept stays as it was');
  assert.deepEqual(kept.attachments[0], { kind: 'image', ref, mime: 'image/jpeg', size: 1258291 },
    'the metadata the backend returned is not rewritten');
  assert.deepEqual(withAttachmentLines([]), []); assert.equal(withAttachmentLines(undefined), undefined);
});

// --- ownerChannels: storeMedia, attachments, sendFile, with a fake channel ------------------

function channelWorld({ bound = 'wxid_owner', senderBound, owedFile, now, mediaKinds = ['image', 'file'], sendFile = true } = {}) {
  const dir = root();
  const library = createMediaLibrary({ root: join(dir, 'media'), ...(now ? { now } : {}) });
  const media = { ingest: (m, o) => library.ingest(m, o), resolve: async ref => library.lookup(ref), read: ref => library.read(ref),
    setProtected: fn => library.setProtected(fn), withdraw: ref => library.withdraw(ref) };
  const calls = { relay: [], senderBound: [], sent: [], files: [] };
  const sources = new Map();
  const host = {
    relay: async message => { calls.relay.push(message); const id = `msg-${calls.relay.length}`; sources.set(id, { direction: 'in', channel: message.channel, sender_ref: message.senderRef, channel_message_ref: message.messageRef }); return { message_id: id, duplicate: false, approval: null }; },
    bind: async () => ({ bound: false }),
    sourceOf: async id => sources.get(id) ?? null,
    recordDelivery: async () => ({}),
    list: async () => ({ channels: [{ channel: 'wechat', bound: true, sender_ref: bound, revoked_at: null }], default_channel: 'wechat' }),
    codeCheck: async () => ({ store_text: true }),
    senderBound: senderBound ?? (async ({ senderRef }) => { calls.senderBound.push(senderRef); return { bound: senderRef === bound }; }),
  };
  const handle = createOwnerChannels({ host, media, ...(owedFile ? { owedFile } : {}) });
  const unregister = handle.service.register({ name: 'wechat', send: async (text, options) => { calls.sent.push([text, options]); return { ref: 'out' }; },
    status: () => ({ connected: true }),
    ...(sendFile ? { sendFile: async file => { calls.files.push(file); return { ref: 'file-out' }; }, mediaKinds } : {}) });
  handle.ready();
  return { dir, library, media, calls, host, handle, sources, unregister, service: handle.service };
}

test('storeMedia: (1) the binding first - a stranger\'s open() is never called; unreachable is unavailable; (2) a stored key answers without open; (3) then the bytes', async () => {
  const w = channelWorld();
  let opened = 0;
  const open = async () => { opened += 1; return png(); };
  assert.deepEqual(await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_stranger', messageRef: 's1', index: 0, kind: 'file' },
    async () => { opened += 1; return pdf(25 * MiB); }), { refused: 'channel_sender_not_bound' });
  assert.equal(opened, 0, 'not one byte of a stranger\'s was fetched');
  assert.deepEqual(w.library.rows, []);
  const stored = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'o1', index: 0, kind: 'image' }, open);
  assert.match(stored.ref, REF_PATTERN);
  const replay = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'o1', index: 0, kind: 'image' }, open);
  assert.equal(replay.ref, stored.ref); assert.equal(opened, 1, 'a replay does not fetch again');
  const down = channelWorld({ senderBound: async () => { throw new Error('ECONNREFUSED'); } });
  let touched = false;
  assert.deepEqual(await down.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'o1', index: 0, kind: 'image' },
    async () => { touched = true; return png(); }), { refused: 'unavailable' });
  assert.equal(touched, false);
  assert.deepEqual(await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'o1', index: -1, kind: 'image' }, open), { refused: 'invalid_media' });
  assert.deepEqual(await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'g', index: 0, kind: 'image', conversationRef: 'room' }, open),
    { refused: 'unsupported' }, 'no group media in 24.2');
});

test('storeMedia: a group\'s file (conversationRef, declared in host.d.ts) is unsupported before the binding check - bound or stranger, nothing opened or stored', async () => {
  // Review T1: the marker the refusal keys on is part of the published storeMedia contract.
  const declared = readFileSync(new URL('../host.d.ts', import.meta.url), 'utf8');
  const meta = declared.match(/storeMedia\(meta: \{([^}]*)\}/);
  assert.ok(meta, 'host.d.ts declares storeMedia(meta: {...})');
  assert.match(meta[1], /\bconversationRef\?: string\b/, 'storeMedia\'s meta declares conversationRef');
  const w = channelWorld();
  let opened = 0;
  const open = async () => { opened += 1; return png(); };
  for (const senderRef of ['wxid_owner', 'wxid_stranger']) {
    assert.deepEqual(await w.service.storeMedia({ channel: 'wechat', senderRef, messageRef: `g-${senderRef}`, index: 0, kind: 'image',
      conversationRef: 'room-1' }, open), { refused: 'unsupported' }, senderRef);
  }
  assert.equal(opened, 0, 'nothing fetched');
  assert.deepEqual(w.calls.senderBound, [], 'refused before the binding check');
  assert.deepEqual(w.library.rows, [], 'nothing stored');
});

test('storeMedia without a media library (the local host) or without the host\'s binding read is unsupported', async () => {
  const host = { relay: async () => ({}), bind: async () => ({}), sourceOf: async () => null, recordDelivery: async () => ({}), list: async () => ({ channels: [] }) };
  const handle = createOwnerChannels({ host });
  handle.ready();
  assert.deepEqual(await handle.service.storeMedia({ channel: 'wechat', senderRef: 'a', messageRef: 'b', index: 0, kind: 'image' }, async () => png()),
    { refused: 'unsupported' });
});

test('inbound with attachments: the closed set, placeholders written here, the metadata (never a name) to the host', async () => {
  const w = channelWorld();
  const { ref } = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm1', index: 0, kind: 'image' }, async () => png());
  const answer = await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm1', text: '', at: new Date().toISOString(),
    attachments: [{ kind: 'image', ref, name: 'IMG_1.jpg', size: 999999999 }, { kind: 'file', refused: 'type', name: 'a.docm' }] });
  assert.deepEqual(answer, { accepted: true });
  const relayed = w.calls.relay.at(-1);
  assert.equal(relayed.text, '[图片]\n[文件 类型不收]', 'the placeholder body for a message that is only attachments');
  assert.deepEqual(relayed.attachments, [{ kind: 'image', ref, mime: 'image/png', size: 33 }, { kind: 'file', refused: 'type' }],
    'the library\'s own size, not the channel\'s; no name');
  // With text, the lines follow it.
  const { ref: r2 } = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm2', index: 0, kind: 'image' }, async () => png(5, 5));
  await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm2', text: '看这个', attachments: [{ kind: 'image', ref: r2 }] });
  assert.equal(w.calls.relay.at(-1).text, '看这个\n[图片]');
  // Without attachments a message is relayed exactly as before (no attachments key).
  await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm3', text: '你好' });
  assert.ok(!('attachments' in w.calls.relay.at(-1)));
});

test('inbound: a ring replay of a media message the host already relayed is its duplicate - nothing is said on the channel', async () => {
  // 2026-11-22: relayed as [图片 未收：渠道不支持] with no media library, then replayed after a
  // restart with the file gone. The host answers the first relay as a duplicate (never
  // idempotency_conflict); the owner is told nothing - no receipt, no refusal line.
  const w = channelWorld();
  w.host.relay = async message => { w.calls.relay.push(message); return { message_id: 'msg-first', duplicate: true, approval: null }; };
  const answer = await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm-img', text: '', at: new Date().toISOString(),
    attachments: [{ kind: 'image', refused: 'gone' }] });
  assert.deepEqual(answer, { accepted: true, duplicate: true });
  assert.equal(w.calls.relay.at(-1).text, '[图片 未收：已取不到]');
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.deepEqual(w.calls.sent, [], 'not one line for a duplicate');
  w.unregister();
});

test('inbound: anything outside the closed set refuses the message and the host is not asked', async () => {
  const w = channelWorld();
  const { ref } = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm1', index: 0, kind: 'image' }, async () => png());
  const bad = [
    [{ kind: 'image', ref, refused: 'type' }], [{ kind: 'image' }], [{ kind: 'image', refused: 'channel_sender_not_bound' }],
    [{ kind: 'image', ref: 'media-123' }], [{ kind: 'image', ref: 'm_' + 'a'.repeat(16) }], [{ kind: 'video', ref }],
    'not-a-list', Array(11).fill({ kind: 'image', refused: 'gone' }),
  ];
  for (const attachments of bad) {
    const answer = await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'x', text: '', attachments });
    assert.deepEqual(answer, { accepted: false, reason: 'invalid_inbound' }, JSON.stringify(attachments));
  }
  assert.equal(w.calls.relay.length, 0);
});

test('inbound: a group message takes only its own group\'s refs - an owner\'s file never becomes a group attachment', async () => {
  const w = channelWorld();
  const { ref: ownerRef } = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'm1', index: 0, kind: 'image' }, async () => png());
  const { ref: otherGroup } = await w.library.ingest({ channel: 'wechat', audience: 'group:wechat:room-2', source: 'in' }, async () => png(6, 6));
  const { ref: ownGroup } = await w.library.ingest({ channel: 'wechat', audience: 'group:wechat:room-1', source: 'in' }, async () => png(8, 8));
  const group = attachments => w.service.inbound({ channel: 'wechat', senderRef: 'wxid_member', messageRef: 'g1', text: '',
    conversationRef: 'room-1', attachments });
  assert.deepEqual(await group([{ kind: 'image', ref: ownerRef }]), { accepted: false, reason: 'invalid_inbound' });
  assert.deepEqual(await group([{ kind: 'image', ref: otherGroup }]), { accepted: false, reason: 'invalid_inbound' });
  // Its own group's ref, and a refused item, pass the check (this world has no groups service).
  assert.deepEqual(await group([{ kind: 'image', ref: ownGroup }]), { accepted: false, reason: 'no_groups' });
  assert.deepEqual(await group([{ kind: 'image', refused: 'unsupported' }]), { accepted: false, reason: 'no_groups' });
  assert.equal(w.calls.relay.length, 0);
});

test('inbound: a held message keeps its refs in the owed store, and the library does not clean them', async () => {
  const dir = root();
  const owedFile = join(dir, 'owed.json');
  const clock = { now: Date.now() };
  const w = channelWorld({ owedFile, now: () => clock.now });
  w.host.relay = async () => { throw new Error('backend down'); };
  const { ref } = await w.service.storeMedia({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'h1', index: 0, kind: 'image' }, async () => png());
  const answer = await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'h1', text: '', attachments: [{ kind: 'image', ref }] });
  assert.deepEqual(answer, { accepted: false, reason: 'unavailable' });
  const owed = Object.values(JSON.parse(readFileSync(owedFile, 'utf8')));
  assert.deepEqual(owed[0].attachments, [{ kind: 'image', ref, mime: 'image/png', size: 33 }]);
  // Even far past 30 days, the owed ref is kept: ownerChannels protects what it still owes.
  clock.now += 40 * 24 * 3600 * 1000;
  assert.equal(w.library.cleanup().removed, 0);
  assert.ok(w.library.lookup(ref));
  // Once the relay commits, the record goes and the ref is an ordinary one again.
  w.host.relay = async () => ({ message_id: 'm-late', duplicate: false, approval: null });
  await w.handle.pollOwed();
  assert.equal(w.library.cleanup().removed, 1);
});

test('register: sendFile must be a function and mediaKinds a subset of image, voice, file', () => {
  const handle = createOwnerChannels({ host: { relay() {}, bind() {}, sourceOf() {}, recordDelivery() {}, list() {} } });
  const base = { name: 'slack', send: async () => ({}), status: () => ({ connected: true }) };
  assert.throws(() => handle.service.register({ ...base, sendFile: 'no' }), /sendFile, when given, must be a function/);
  assert.throws(() => handle.service.register({ ...base, sendFile: async () => ({}), mediaKinds: ['video'] }), /mediaKinds/);
  assert.doesNotThrow(() => handle.service.register({ ...base, sendFile: async () => ({}), mediaKinds: ['image'] }));
  assert.equal(handle.canSendFile('slack', 'image'), true);
  assert.equal(handle.canSendFile('slack', 'voice'), false);
});

test('sendFile target: a dashboard message is dashboard_no_media; a channel without the kind is channel_no_media; else the bound account', async () => {
  const w = channelWorld();
  assert.deepEqual(await w.handle.ownerMediaTarget('dash-msg'), { refused: 'dashboard_no_media' });
  await w.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'q1', text: '画一只猫' });
  assert.deepEqual(await w.handle.ownerMediaTarget('msg-1'), { channel: 'wechat', to: 'wxid_owner', replyToRef: 'q1' });
  assert.deepEqual(await w.handle.sendFile('wechat', { kind: 'voice', mime: 'audio/wav', name: 'x.wav', path: '/x' }), { refused: 'channel_no_media' });
  w.unregister();
  assert.deepEqual(await w.handle.ownerMediaTarget('msg-1'), { refused: 'channel_not_connected' });
});

// --- media_call and send_media ----------------------------------------------------------------

const OCR = 'mcp__sw__media__ocr_image', DRAW = 'mcp__sw__media__generate_image', SEND = 'mcp__sw__mailpub__send_message';

function toolWorld({ audience = { kind: 'owner' }, requester = 'msg-1', channels, mediaKinds, sendFile } = {}) {
  const w = channelWorld({ ...(mediaKinds ? { mediaKinds } : {}), ...(sendFile === false ? { sendFile } : {}) });
  const turn = { audience, turn: 't1' };
  const executed = [], fetched = [], posted = [], checked = [], messages = [], ownerPosts = [];
  let out;
  const ledger = new UrlLedger();
  const catalog = { rootSession: 'root', requester,
    catalog: () => new Set([OCR, DRAW, SEND]), outward: name => name === SEND };
  const media = { ...w.media,
    fetch: async request => { fetched.push(request); return w.library.ingest({ channel: 'generated', audience: request.audience, source: 'generated' }, async () => png(64, 64)); },
    postGroup: async request => {
      if (request.checkOnly) { checked.push(request); return out?.postAnswer?.refused ? out.postAnswer : { may_post: true }; }
      posted.push(request); return out?.postAnswer ?? { posted: true, message_id: 'gm1', channel: 'wechat', group_ref: 'r1', ...(request.caption ? { caption: request.caption } : {}) }; },
    // Owner 2026-11-29: the host's post_owner_group_media (the backend consumes the confirmation).
    postOwnerGroup: async request => { ownerPosts.push(request); return out?.ownerGroupAnswer
      ?? { posted: true, message_id: 'gm9', channel: 'wechat', group_ref: 'r1', group: request.group, code: 'K7Q2A',
        ...(request.caption ? { caption: request.caption } : {}) }; },
    // Step 24.2b: the steward host's half (steward-host.mjs sendMediaToOwner) - one message with
    // the ref, then the plugin's own mirror with the file. ownerAnswer: the backend refused it.
    sendToOwner: async request => {
      if (out?.ownerAnswer) return out.ownerAnswer;
      const row = w.library.lookup(request.ref), message_id = `sm-${messages.length + 1}`;
      messages.push({ ...request, message_id });
      const mirror = await w.handle.ownerMessageSent(message_id, request.caption ?? '', request.replyTo,
        { attachments: [{ kind: row.kind, mime: row.mime, name: `${row.kind}.${row.ext}`, path: row.path }] });
      return { message_id, mirror };
    } };
  const tools = new Map();
  const ctx = { tools: { execute: async request => { executed.push(request); return { value: { text: 'OCR: 你好' }, content: [{ type: 'text', text: 'OCR: 你好' }] }; } } };
  class HarnessError extends Error {}
  registerMediaTools({ tools: { register: t => tools.set(t.name, t) } }, { ctx, defineTool: t => t, jsonOutput: {}, HarnessError,
    media, catalog, turns: { audience: () => turn.audience, open: () => turn }, channels: channels ?? w.handle, ledger });
  const run = (name, args, session = 'root') => tools.get(name).execute(args, { agent: { session: { id: session } }, callId: 'c1', rootCallId: 'r1', token: 'tok' });
  out = { ...w, media, turn, executed, fetched, posted, checked, messages, ownerPosts, ledger, tools, run };
  return out;
}

test('media_call: the host fills the base64 in, the call goes through ctx.tools.execute as a nested call, and the base64 never comes back', async () => {
  const t = toolWorld();
  const { ref } = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const args = { name: OCR, arguments: { lang: 'zh' }, media: { image_base64: ref } };
  const answer = await t.run('media_call', args);
  assert.deepEqual(answer, { text: 'OCR: 你好' });
  const call = t.executed[0];
  assert.equal(call.name, OCR); assert.equal(call.parent, 'tok', 'nested: the guard does not count it again');
  assert.equal(call.arguments.lang, 'zh');
  assert.equal(call.arguments.image_base64, png().toString('base64'));
  assert.deepEqual(args.media, { image_base64: ref }, 'the model\'s own arguments carry the ref only');
  assert.ok(!JSON.stringify(answer).includes(png().toString('base64').slice(0, 20)));
  assert.deepEqual(t.tools.get('media_call').projectContent({ token: 'tok' }), [{ type: 'text', text: 'OCR: 你好' }]);
});

test('media_call refusals: not this turn\'s tool, an outward tool, an unknown ref, a group turn using an owner ref, another session', async () => {
  const t = toolWorld({ audience: { kind: 'group', channel: 'wechat', group_ref: 'r1' } });
  const mine = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const theirs = await t.library.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated' }, async () => png(9, 9));
  assert.equal((await t.run('media_call', { name: 'mcp__sw__mailme__read', media: { image_base64: theirs.ref } })).refused, 'not_visible_in_this_turn');
  assert.equal((await t.run('media_call', { name: SEND, media: { attachment: theirs.ref } })).refused, 'outward_media_not_supported');
  assert.equal((await t.run('media_call', { name: OCR, media: { image_base64: 'm_' + '0'.repeat(16) } })).refused, 'unknown_ref');
  assert.equal((await t.run('media_call', { name: OCR, media: { image_base64: mine.ref } })).refused, 'not_visible_in_this_turn', 'a group turn cannot use the owner\'s ref');
  assert.equal((await t.run('media_call', { name: OCR, media: {} })).refused, 'invalid_media');
  assert.equal((await t.run('media_call', { name: OCR, media: { image_base64: theirs.ref } }, 'child')).refused, 'not_available');
  assert.equal(t.executed.length, 0);
  assert.deepEqual(await t.run('media_call', { name: OCR, media: { image_base64: theirs.ref } }), { text: 'OCR: 你好' }, 'its own group\'s ref');
});

test('media_call: files whose base64 would not fit one gateway call are refused before any call; just under the bound goes through', async () => {
  // Review F4: two legal files can make a body over the gateway's 40 MiB bound (a bare 413 there).
  // The plugin counts arguments + base64 + envelope against the same limit (media-types.json).
  assert.equal(MEDIA_LIMITS.call_body_bytes, 40 * MiB);
  const t = toolWorld();
  const pair = async (each, tag) => {
    const refs = [];
    for (const index of [0, 1]) refs.push((await t.library.ingest({ ...owner, messageRef: tag, index }, async () => pdf(each))).ref);
    return { a: refs[0], b: refs[1] };
  };
  const big = await pair(Math.ceil(41 * MiB * 3 / 8), 'big');      // 2 x 15.4 MiB: 41 MiB once encoded
  const refused = await t.run('media_call', { name: OCR, media: big });
  assert.equal(refused.refused, 'media_too_large_for_one_call');
  assert.match(refused.reason, /fewer refs per call/);
  assert.equal(t.executed.length, 0, 'no call was made');
  const fits = await pair(Math.floor(39 * MiB * 3 / 8), 'fits');   // 2 x 14.6 MiB: 39 MiB once encoded
  assert.deepEqual(await t.run('media_call', { name: OCR, media: fits }), { text: 'OCR: 你好' });
  assert.equal(t.executed.length, 1);
  const sent = Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: OCR, arguments: t.executed[0].arguments } }));
  assert.ok(sent > 38 * MiB && sent < MEDIA_LIMITS.call_body_bytes, `${sent}`);
});

test('media_call: the bound counts the other arguments as JSON (escaping included) and the envelope, not the files alone', async () => {
  // Review round 2 (V2): two cases the files' base64 alone would let through.
  const bound = MEDIA_LIMITS.call_body_bytes, envelope = 64 * 1024;
  const t = toolWorld();
  const pair = async (base64Each, tag) => {
    const each = base64Each / 4 * 3;
    assert.ok(Number.isInteger(each / 3), 'whole base64 quanta');
    const refs = [];
    for (const index of [0, 1]) refs.push((await t.library.ingest({ ...owner, messageRef: tag, index }, async () => pdf(each - 9))).ref);
    return { a: refs[0], b: refs[1] };
  };
  // (1) The envelope: the files' base64 is 32 KiB under the bound, the 64 KiB envelope is not.
  const close = await pair((bound - 32 * 1024) / 2, 'close');
  assert.equal((await t.run('media_call', { name: OCR, media: close })).refused, 'media_too_large_for_one_call');
  // (2) The arguments' JSON: files + envelope leave 512 KiB; a 300 KiB string of quotes is
  // 300 KiB as text but 600 KiB once JSON-escaped, so the call no longer fits.
  const roomy = await pair((bound - envelope - 512 * 1024) / 2, 'roomy');
  const quotes = '"'.repeat(300 * 1024);
  assert.equal((await t.run('media_call', { name: OCR, arguments: { note: quotes }, media: roomy })).refused, 'media_too_large_for_one_call');
  assert.equal(t.executed.length, 0, 'no call was made');
  // The same files with a short argument fit: it was the argument that did not.
  assert.deepEqual(await t.run('media_call', { name: OCR, arguments: { note: 'x' }, media: roomy }), { text: 'OCR: 你好' });
  assert.equal(t.executed.length, 1);
});

test('send_media(url): only a url a connection tool returned in this turn, fetched through that connection, sent as a reply to this turn\'s requester', async () => {
  const t = toolWorld();
  await t.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'q1', text: '画一只猫' });
  const url = 'http://mcp_server:9003/files/cat.png?sig=1&exp=2';
  assert.equal((await t.run('send_media', { url })).refused, 'url_not_seen');
  assert.equal(t.fetched.length, 0);
  t.ledger.record(DRAW, { value: { url }, content: [{ type: 'text', text: `done: ${url}\n` }] });
  t.ledger.record('search_tools', { value: { url: 'http://elsewhere/x.png' } });
  assert.equal(t.ledger.lookup('http://elsewhere/x.png'), undefined, 'only connection tools\' results count');
  const sent = await t.run('send_media', { url, caption: '一只猫' });
  assert.equal(sent.sent, true);
  assert.deepEqual(t.fetched, [{ connId: 'media', url, audience: 'owner' }]);
  // 24.2b: one message replying to the turn's owner message, the caption its body; the mirror
  // sends that text, then the file, to the same person.
  assert.deepEqual(t.messages.map(({ caption, replyTo }) => ({ caption, replyTo })), [{ caption: '一只猫', replyTo: 'msg-1' }]);
  assert.deepEqual(t.calls.sent.at(-1), ['一只猫', { replyToRef: 'q1', to: 'wxid_owner' }]);
  const file = t.calls.files.at(-1);
  assert.equal(file.to, 'wxid_owner'); assert.equal(file.replyToRef, 'q1'); assert.equal(file.kind, 'image');
  assert.equal(file.caption, undefined, 'the caption went as the message\'s text');
  assert.deepEqual(readFileSync(file.path), png(64, 64));
  assert.equal(t.library.rows.at(-1).source, 'generated');
  t.ledger.reset();
  assert.equal((await t.run('send_media', { url })).refused, 'url_not_seen', 'a new turn forgets the last turn\'s urls');
});

test('send_media in an owner turn (24.2b): a channel that cannot send the file is no refusal - the message stands, the mirror records the failure', async () => {
  // Superseded 24.2 review F3 (the owner's channel judged before the fetch): the file is a
  // message the dashboard shows whatever the channel can take; only the mirror's record fails.
  const url = 'http://mcp_server:9003/files/cat.png?sig=1';
  for (const shape of [{ sendFile: false }, { mediaKinds: [] }, { mediaKinds: ['file'] }]) {
    const t = toolWorld(shape);
    await t.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'q1', text: '画一只猫' });
    t.ledger.record(DRAW, { value: { url } });
    const sent = await t.run('send_media', { url });
    assert.equal(sent.sent, true, JSON.stringify(shape));
    assert.deepEqual(sent.mirror, { mirrored: false, reason: 'send_failed', channel: 'wechat' }, JSON.stringify(shape));
    assert.equal(t.messages.length, 1);
    assert.equal(t.fetched.length, 1);
    assert.equal(t.library.rows.length, 1, 'kept: the message carries it');
    assert.equal(t.calls.files.length, 0);
  }
});

test('send_media(url) refused after its fetch takes back only what that call stored: a row stored before (same bytes) and its file stay', async () => {
  // Review MF3: the owner's message refused by the backend (24.2b; was: a file-only channel), and a
  // group's post refused at send time (its dry run allowed it) - each leaves the library as it was.
  const unnamed = 'http://mcp_server:9003/files/7f3a?sig=1';
  const mine = toolWorld();
  mine.ownerAnswer = { refused: 'invalid_attachment' };
  await mine.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'q1', text: '画一只猫' });
  const before = await mine.library.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => png(64, 64));
  const rows = mine.library.rows, stored = files(mine);
  mine.ledger.record(DRAW, { value: { unnamed } });
  assert.deepEqual(await mine.run('send_media', { url: unnamed }), { refused: 'invalid_attachment' });
  assert.equal(mine.fetched.length, 1);
  assert.deepEqual(mine.library.rows, rows, 'the earlier row (same sha256) is untouched');
  assert.deepEqual(files(mine), stored, 'and so is the file it shares');
  assert.deepEqual(readFileSync(mine.library.lookup(before.ref).path), png(64, 64));
  const group = { kind: 'group', channel: 'wechat', group_ref: 'r1' };
  for (const shape of [{ mediaKinds: ['file'], url: unnamed, refused: 'channel_no_media' },
    { url: 'http://mcp_server:9003/files/cat.png?sig=1', refused: 'group_send_budget' }]) {
    const t = toolWorld({ audience: group, ...(shape.mediaKinds ? { mediaKinds: shape.mediaKinds } : {}) });
    const real = t.media.postGroup;
    t.media.postGroup = async (request, signal) => request.checkOnly ? real(request, signal) : { refused: 'group_send_budget' };
    t.ledger.record(DRAW, { value: { url: shape.url } });
    assert.deepEqual(await t.run('send_media', { url: shape.url }), { refused: shape.refused }, shape.url);
    assert.equal(t.fetched.length, 1, 'fetched once (only its bytes could decide)');
    assert.deepEqual(t.library.rows, [], `nothing left stored: ${shape.refused}`);
    assert.deepEqual(files(t), []);
    assert.equal(t.calls.files.length, 0);
  }
  // A fetch answering a row the library already held (a duplicate) did not create it: kept.
  const held = toolWorld();
  held.ownerAnswer = { refused: 'invalid_attachment' };
  await held.service.inbound({ channel: 'wechat', senderRef: 'wxid_owner', messageRef: 'q1', text: '画一只猫' });
  const earlier = await held.library.ingest({ channel: 'generated', audience: 'owner', source: 'generated' }, async () => png(64, 64));
  held.media.fetch = async request => { held.fetched.push(request); return { ...earlier, duplicate: true }; };
  held.ledger.record(DRAW, { value: { unnamed } });
  assert.deepEqual(await held.run('send_media', { url: unnamed }), { refused: 'invalid_attachment' });
  assert.equal(held.fetched.length, 1);
  assert.ok(held.library.lookup(earlier.ref), 'a duplicate answer is never withdrawn');
  // The library's withdraw leaves an inbound row alone.
  const kept = await mine.library.ingest({ ...owner, messageRef: 'in-1', index: 0 }, async () => png(5, 5));
  assert.deepEqual(mine.library.withdraw(kept.ref), { removed: 0 });
  assert.ok(mine.library.lookup(kept.ref));
});

test('send_media (24.2b): a dashboard turn is a message the mirror keeps on the dashboard; no requester goes to the default channel; exactly one of ref and url', async () => {
  const t = toolWorld({ requester: 'dash-msg' });
  const { ref } = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const dashboard = await t.run('send_media', { ref });
  assert.equal(dashboard.sent, true);
  assert.deepEqual(dashboard.mirror, { mirrored: false, reason: 'dashboard' });
  assert.deepEqual(t.messages.map(m => m.replyTo), ['dash-msg']);
  assert.equal(t.calls.files.length + t.calls.sent.length, 0, 'nothing on a channel');
  assert.equal((await t.run('send_media', { ref, url: 'http://x/y' })).refused, 'invalid_request');
  assert.equal((await t.run('send_media', {})).refused, 'invalid_request');
  const none = toolWorld({ requester: null });
  const { ref: theirs } = await none.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const unprompted = await none.run('send_media', { ref: theirs });
  assert.equal(unprompted.sent, true);
  assert.deepEqual(none.messages.map(m => 'replyTo' in m), [false]);
  assert.equal(none.calls.files.length, 1, 'the default channel gets the file');
  assert.equal(none.calls.files[0].to, 'wxid_owner'); assert.equal(none.calls.files[0].replyToRef, undefined);
});

test('send_media in a group turn: only this group, through the backend\'s budget, and never the owner\'s ref', async () => {
  const t = toolWorld({ audience: { kind: 'group', channel: 'wechat', group_ref: 'r1' } });
  const mine = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  assert.equal((await t.run('send_media', { ref: mine.ref })).refused, 'not_visible_in_this_turn');
  const theirs = await t.library.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated' }, async () => png(7, 7));
  const sent = await t.run('send_media', { ref: theirs.ref, caption: '猫' });
  assert.equal(sent.sent, true);
  assert.deepEqual(t.posted, [{ turn: 't1', kind: 'image', caption: '猫' }]);
  const file = t.calls.files.at(-1);
  assert.equal(file.groupRef, 'r1'); assert.equal(file.to, undefined); assert.equal(file.caption, '猫');
  t.postAnswer = { refused: 'group_send_budget' };
  assert.deepEqual(await t.run('send_media', { ref: theirs.ref }), { refused: 'group_send_budget' });
  assert.equal(t.calls.files.length, 1, 'nothing goes out over the budget');
  // A kind the group's channel cannot send is refused before the budget is touched.
  const voice = createMediaLibrary({ root: root(), ffprobe: fakeProbe(root(), '3') });
  const v = await voice.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated' }, async () => wav());
  t.media.resolve = async ref => voice.lookup(ref);
  const before = t.posted.length;
  const refused = await t.run('send_media', { ref: v.ref });
  assert.equal(refused.refused, 'channel_no_media');
  assert.equal(t.posted.length, before);
});

test('send_media(url) in a group turn: a kind the channel cannot send and an exhausted budget refuse before anything is fetched or stored', async () => {
  // Review F2: the turn is judged first - the channel's kinds (a url's guessed from its name),
  // then the backend's budget and caption check as a dry run - and only then is the url fetched.
  const group = { kind: 'group', channel: 'wechat', group_ref: 'r1' };
  const url = 'http://mcp_server:9003/files/cat.png?sig=1';
  const fileOnly = toolWorld({ audience: group, mediaKinds: ['file'] });
  fileOnly.ledger.record(DRAW, { value: { url } });
  assert.deepEqual(await fileOnly.run('send_media', { url }), { refused: 'channel_no_media' });
  assert.equal(fileOnly.fetched.length, 0, 'nothing fetched');
  assert.equal(fileOnly.library.rows.length, 0, 'nothing stored');
  assert.equal(fileOnly.checked.length + fileOnly.posted.length, 0, 'the backend is not asked either');
  const spent = toolWorld({ audience: group });
  spent.ledger.record(DRAW, { value: { url } });
  spent.postAnswer = { refused: 'group_send_budget' };
  assert.deepEqual(await spent.run('send_media', { url, caption: '猫' }), { refused: 'group_send_budget' });
  assert.equal(spent.fetched.length, 0, 'nothing fetched');
  assert.equal(spent.library.rows.length, 0, 'nothing stored');
  assert.deepEqual(spent.checked, [{ turn: 't1', kind: 'image', caption: '猫', checkOnly: true }]);
  assert.equal(spent.posted.length, 0, 'the dry run is all the backend was asked');
  // Allowed: checked, fetched, then posted for real (the authoritative record) and sent.
  spent.postAnswer = undefined;
  assert.equal((await spent.run('send_media', { url })).sent, true);
  assert.equal(spent.fetched.length, 1);
  assert.deepEqual(spent.posted, [{ turn: 't1', kind: 'image', caption: undefined }]);
});

test('GROUP_TOOLS holds media_call and send_media (7.8.8)', () => {
  assert.ok(GROUP_TOOLS.has('media_call') && GROUP_TOOLS.has('send_media'));
});

test('a fake channel end to end: storeMedia for each file, then inbound with the refs; the steward\'s file goes back as a message mirrored through sendFile', async () => {
  // A channel plugin as 24.2 wants one (WeChat's, once its bridge can fetch media): it reports
  // a message with two files, stores each BEFORE inbound, writes `refused` itself for what it
  // knows it cannot take, and registers sendFile for what it can send.
  const t = toolWorld();
  const incoming = { from: 'wxid_owner', ref: 'wx-77', text: '', files: [
    { kind: 'image', bytes: jpeg(800, 600) }, { kind: 'file', declaredSize: 30 * MiB } ] };
  const attachments = [];
  for (const [index, f] of incoming.files.entries()) {
    if (f.declaredSize > 25 * MiB) { attachments.push({ kind: f.kind, refused: 'too_large' }); continue; }
    const stored = await t.service.storeMedia({ channel: 'wechat', senderRef: incoming.from, messageRef: incoming.ref, index, kind: f.kind },
      async () => f.bytes);
    attachments.push(stored.ref ? { kind: f.kind, ref: stored.ref } : { kind: f.kind, refused: stored.refused });
  }
  assert.deepEqual(await t.service.inbound({ channel: 'wechat', senderRef: incoming.from, messageRef: incoming.ref, text: incoming.text, attachments }),
    { accepted: true });
  const relayed = t.calls.relay.at(-1);
  assert.equal(relayed.text, '[图片]\n[文件 过大未收]');
  assert.equal(relayed.attachments[0].mime, 'image/jpeg');
  // The steward reads the photo and sends a generated picture back into this chat.
  const ref = relayed.attachments[0].ref;
  assert.deepEqual(await t.run('media_call', { name: OCR, media: { image_base64: ref } }), { text: 'OCR: 你好' });
  assert.equal(t.executed[0].arguments.image_base64, jpeg(800, 600).toString('base64'));
  const sent = await t.run('send_media', { ref });
  assert.equal(sent.sent, true);
  assert.deepEqual(t.messages.map(m => [m.ref, m.replyTo]), [[ref, 'msg-1']]);
  assert.deepEqual(readFileSync(t.calls.files.at(-1).path), jpeg(800, 600));
  assert.equal(t.calls.files.at(-1).replyToRef, 'wx-77');
});

test('step 23.1 (7.7.16, review P5): group B\'s turn refuses group A\'s media refs - media_call and send_media - and uses its own', async () => {
  const t = toolWorld({ audience: { kind: 'group', channel: 'wechat', group_ref: 'r2' } });
  const fromA = await t.library.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated' }, async () => png(11, 11));
  assert.equal((await t.run('media_call', { name: OCR, media: { image_base64: fromA.ref } })).refused, 'not_visible_in_this_turn');
  assert.equal((await t.run('send_media', { ref: fromA.ref })).refused, 'not_visible_in_this_turn');
  assert.deepEqual([t.executed.length, t.posted.length, t.calls.files.length], [0, 0, 0], 'nothing ran, nothing was budgeted or sent');
  const fromB = await t.library.ingest({ channel: 'generated', audience: 'group:wechat:r2', source: 'generated' }, async () => png(12, 12));
  assert.deepEqual(await t.run('media_call', { name: OCR, media: { image_base64: fromB.ref } }), { text: 'OCR: 你好' });
});

test('24.2b C1: an index row keeps the display name ingest was given (1-255 characters, no control character), nothing else', async () => {
  const library = createMediaLibrary({ root: root(), userId: 'd-drv' });
  const meta = (index, name) => ({ channel: 'director', messageRef: 'req-1', index, audience: 'project:alpha', source: 'generated',
    ...(name === undefined ? {} : { name }) });
  const kept = await library.ingest(meta(0, 'report final.pdf'), async () => pdf(10));
  const rows = () => readFileSync(join(library.home, 'index.jsonl'), 'utf8').trim().split('\n').map(line => JSON.parse(line));
  assert.equal(rows().find(r => r.ref === kept.ref).name, 'report final.pdf');
  assert.equal(library.lookup(kept.ref).name, 'report final.pdf');
  for (const [index, name] of [[1, undefined], [2, ''], [3, 'a\nb.pdf'], [4, 'x'.repeat(256)], [5, 42]]) {
    const other = await library.ingest(meta(index, name), async () => pdf(10 + index));
    assert.equal(typeof other.ref, 'string', JSON.stringify(other));
    assert.ok(!('name' in rows().find(r => r.ref === other.ref)), `not kept: ${JSON.stringify(name)}`);
  }
});

// --- design/steward-group-media.md, owner rulings 2026-11-23: kept media (a group's files sent
// without mentioning the steward, while that group's switch is on) ------------------------------

const HOUR = 3600 * 1000;
const keptIn = (room, messageRef, extra = {}) => ({ channel: 'wechat', messageRef, index: 0, audience: `group:wechat:${room}`,
  source: 'in', kept: true, ...extra });

test('covers (R4): a kept medium is its own group\'s alone - not an owner turn\'s, not another group\'s; addressed and owner rows as before', () => {
  const r1 = { kind: 'group', channel: 'wechat', group_ref: 'r1' }, r2 = { kind: 'group', channel: 'wechat', group_ref: 'r2' };
  const kept = { audience: 'group:wechat:r1', kept: true }, addressed = { audience: 'group:wechat:r1' }, own = { audience: 'owner' };
  assert.ok(covers(r1, kept), 'its group\'s turn uses it');
  assert.ok(!covers({ kind: 'owner' }, kept), 'the owner\'s private turn does not');
  assert.ok(!covers(r2, kept), 'another group\'s turn does not');
  assert.ok(covers({ kind: 'owner' }, addressed), 'an addressed group medium is still the owner\'s to use (R5)');
  assert.ok(covers({ kind: 'owner' }, own) && !covers(r1, own));
});

test('kept: only with a group audience and source in; the row carries kept, an addressed one never', async () => {
  const lib = createMediaLibrary({ root: root() });
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'o', index: 0, kept: true }, async () => png()), { refused: 'invalid_media' });
  assert.deepEqual(await lib.ingest({ channel: 'wechat', audience: 'project:alpha', source: 'in', kept: true }, async () => png()),
    { refused: 'invalid_media' });
  assert.deepEqual(await lib.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated', kept: true }, async () => png()),
    { refused: 'invalid_media' });
  assert.deepEqual(await lib.ingest(keptIn('r1', 'k', { kept: 'yes' }), async () => png()), { refused: 'invalid_media' });
  const kept = await lib.ingest(keptIn('r1', 'k1'), async () => png());
  const addressed = await lib.ingest({ ...keptIn('r1', 'a1'), kept: undefined }, async () => png(2, 2));
  assert.equal(lib.lookup(kept.ref).kept, true);
  assert.equal(lib.lookup(addressed.ref).kept, undefined);
  assert.deepEqual(lib.keptAudiences(), ['group:wechat:r1']);
});

test('F2 (section 11): kept media never spend the owner\'s hour - each group has its own kept_per_group_hour', async () => {
  const lib = createMediaLibrary({ root: root(), limits: { ...MEDIA_LIMITS, inbound_per_channel_hour: 2, kept_per_group_hour: 3 } });
  let n = 0;
  const open = async () => { n += 1; return png(10 + n, 10); };
  for (let i = 0; i < 3; i += 1) assert.ok((await lib.ingest(keptIn('r1', `k${i}`), open)).ref, 'r1 kept within its bound');
  const before = n;
  assert.deepEqual(await lib.ingest(keptIn('r1', 'k3'), open), { refused: 'too_large' }, 'r1\'s fourth kept file this hour');
  assert.equal(n, before, 'not fetched');
  assert.ok((await lib.ingest(keptIn('r2', 'j0'), open)).ref, 'another group counts its own');
  // The owner's own hour is untouched by four kept files.
  assert.ok((await lib.ingest({ ...owner, messageRef: 'dm1', index: 0 }, open)).ref, 'the owner\'s DM after the kept ones');
  assert.ok((await lib.ingest({ ...owner, messageRef: 'dm2', index: 0 }, open)).ref);
  assert.deepEqual(await lib.ingest({ ...owner, messageRef: 'dm3', index: 0 }, open), { refused: 'too_large' }, 'the owner\'s own bound still holds');
  // ...and the owner's hour spent does not close a group's kept bound.
  assert.ok((await lib.ingest(keptIn('r2', 'j1'), open)).ref);
  assert.equal(MEDIA_LIMITS.kept_per_group_hour, 30);
});

test('kept (R3): one day, exact at read time - resolves at 23h59m, not at 24h+1s before any sweep; cleanup drops it and keeps an addressed row of the same age', async () => {
  let now = Date.parse('2026-11-23T00:00:00Z');
  const lib = createMediaLibrary({ root: root(), now: () => now });
  const kept = await lib.ingest(keptIn('r1', 'k1'), async () => png());
  const addressed = await lib.ingest({ ...keptIn('r1', 'a1'), kept: undefined }, async () => png(3, 3));
  const file = lib.lookup(kept.ref).path;
  now += 23 * HOUR + 59 * 60 * 1000;
  assert.ok(lib.lookup(kept.ref), 'still there at 23h59m');
  now += 61 * 1000;
  assert.equal(lib.lookup(kept.ref), undefined, 'gone from the first second past the day, whatever the sweep did');
  assert.ok(existsSync(file), 'the sweep has not run yet');
  assert.equal(lib.cleanup().removed, 1);
  assert.ok(!existsSync(file));
  assert.ok(lib.lookup(addressed.ref), 'an addressed medium keeps its 30 days');
  assert.equal(MEDIA_LIMITS.kept_hours, 24);
});

test('(b)(i) the same bytes in two groups and the owner\'s chat: one file, one row each; A\'s day leaves B\'s and the owner\'s, the file goes with the last row', async () => {
  let now = Date.parse('2026-11-23T00:00:00Z');
  const lib = createMediaLibrary({ root: root(), now: () => now });
  const a = await lib.ingest(keptIn('A', 'a'), async () => png());
  now += 2 * HOUR;
  const b = await lib.ingest(keptIn('B', 'b'), async () => png());
  const mine = await lib.ingest({ ...owner, messageRef: 'o', index: 0 }, async () => png());
  const file = lib.lookup(a.ref).path;
  assert.equal(new Set([a, b, mine].map(x => lib.lookup(x.ref).path)).size, 1, 'one file');
  assert.equal(lib.rows.length, 3, 'three rows');
  now = Date.parse('2026-11-23T00:00:00Z') + 24 * HOUR + 1000;
  lib.cleanup();
  assert.equal(lib.lookup(a.ref), undefined, 'A\'s ref answers nothing');
  assert.ok(existsSync(file), 'the file stays while other rows name it');
  assert.ok(lib.lookup(b.ref) && lib.lookup(mine.ref), 'B\'s and the owner\'s still resolve');
  now += 31 * 24 * HOUR;
  lib.cleanup();
  assert.deepEqual(lib.rows, []);
  assert.ok(!existsSync(file), 'unlinked once no row names it');
});

test('(b)(ii) purgeKept: only that audience\'s kept rows go; the receipt closes and counts shared and unlinked files; withdraw takes a kept row, never an addressed one', async () => {
  const r = root();
  const lib = createMediaLibrary({ root: r });
  const k1 = await lib.ingest(keptIn('A', 'k1'), async () => png());
  const k2 = await lib.ingest(keptIn('A', 'k2'), async () => png(5, 5, 100));
  const addressedA = await lib.ingest({ ...keptIn('A', 'aa'), kept: undefined }, async () => png(6, 6));
  const keptB = await lib.ingest(keptIn('B', 'kb'), async () => png());
  const receipt = await lib.purgeKept('group:wechat:A');
  assert.deepEqual(receipt, { rows_before: 2, rows_after: 0, files_unlinked: 1, files_shared: 1, bytes_freed: 133 });
  assert.equal(lib.lookup(k1.ref), undefined); assert.equal(lib.lookup(k2.ref), undefined);
  assert.ok(lib.lookup(addressedA.ref), 'A\'s addressed medium stays (R5)');
  assert.ok(lib.lookup(keptB.ref), 'B\'s kept copy of the same bytes stays, and so does its file');
  assert.deepEqual(await lib.purgeKept('group:wechat:A'), { rows_before: 0, rows_after: 0, files_unlinked: 0, files_shared: 0, bytes_freed: 0 },
    'idempotent');
  assert.deepEqual(createMediaLibrary({ root: r }).rows.map(x => x.ref).sort(), [addressedA.ref, keptB.ref].sort(), 'the index says the same');
  assert.deepEqual(lib.withdraw(addressedA.ref), { removed: 0 }, 'an addressed inbound row is never withdrawn');
  assert.deepEqual(lib.withdraw(keptB.ref), { removed: 1 }, 'a kept row is');
});

test('(b)(ii) purgeKept: a file whose unlink fails throws purge_incomplete and keeps its rows for the next purge', { skip: process.getuid?.() === 0 && 'root ignores directory modes' }, async () => {
  const lib = createMediaLibrary({ root: root() });
  const kept = await lib.ingest(keptIn('A', 'k1'), async () => png());
  const month = join(lib.lookup(kept.ref).path, '..');
  chmodSync(month, 0o500);
  try {
    await assert.rejects(lib.purgeKept('group:wechat:A'), error => error.code === 'purge_incomplete' && error.receipt.rows_after === 1);
    assert.ok(existsSync(lib.lookup(kept.ref).path), 'the file is still there, and so is its row');
  } finally { chmodSync(month, 0o700); }
  assert.deepEqual(await lib.purgeKept('group:wechat:A'), { rows_before: 1, rows_after: 0, files_unlinked: 1, files_shared: 0, bytes_freed: 33 });
});

// Owner 2026-11-29 (design owner-group-send r3 section 4): send_media with group - only run_confirmed's
// call (it carries the code), only in an owner turn, only an owner file; the backend consumes.
test('send_media with group: an owner file goes to the named group through the backend, with the code run_confirmed set', async () => {
  const t = toolWorld();
  const { ref } = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const answer = await t.run('send_media', { ref, group: '家', caption: '销户信', confirmation_code: 'K7Q2A' });
  assert.equal(answer.sent, true);
  assert.equal(answer.group, '家');
  assert.match(answer.receipt, /K7Q2A/);
  assert.deepEqual(t.ownerPosts, [{ turn: 't1', kind: 'image', group: '家', ref, caption: '销户信' }]);
  assert.equal(t.calls.files.length, 1);
  assert.equal(t.calls.files[0].groupRef, 'r1');
  assert.equal(t.messages.length, 0, 'nothing went to the owner\'s own chat');
});

test('send_media with group refusals: no code, a group turn, a group\'s file, a url', async () => {
  const t = toolWorld();
  const mine = await t.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  const theirs = await t.library.ingest({ channel: 'generated', audience: 'group:wechat:r1', source: 'generated' }, async () => png(9, 9));
  assert.equal((await t.run('send_media', { ref: mine.ref, group: '家' })).refused, 'confirmation_required');
  assert.equal((await t.run('send_media', { ref: theirs.ref, group: '家', confirmation_code: 'K7Q2A' })).refused, 'not_owner_file');
  assert.equal((await t.run('send_media', { url: 'https://x.example/a.png', group: '家', confirmation_code: 'K7Q2A' })).refused, 'invalid_request');
  const g = toolWorld({ audience: { kind: 'group', channel: 'wechat', group_ref: 'r1' } });
  const gmine = await g.library.ingest({ ...owner, messageRef: 'p', index: 0 }, async () => png());
  assert.equal((await g.run('send_media', { ref: gmine.ref, group: '家', confirmation_code: 'K7Q2A' })).refused, 'group_param_owner_turn_only');
  assert.equal(t.ownerPosts.length + g.ownerPosts.length, 0);
  // The backend's refusal reaches the model as it is, and nothing is sent.
  t.ownerGroupAnswer = { refused: 'confirmation_required', reason: 'not armed' };
  assert.deepEqual(await t.run('send_media', { ref: mine.ref, group: '家', confirmation_code: 'K7Q2A' }),
    { refused: 'confirmation_required', reason: 'not armed' });
  assert.equal(t.calls.files.length, 0);
});
