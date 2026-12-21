/** A root conversation that continues in a new session (core/dsh_driver.py SESSION_ROTATE_BYTES).
 *  Real pinned DSH + dsh-director + the AItelier host adapter against a fixture backend, twice:
 *  the first process writes a real session log whose reply carries a marker; the second starts
 *  a new session with the first as AITELIER_DSH_PREVIOUS_SESSIONS. Its first request opens with
 *  the handoff (which quotes that reply), grep_chat_history finds the marker in the earlier
 *  session's log, and that log is byte for byte what the first process left. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { measuredEntryForTest, withoutHostWiring } from './dsh-entry.mjs';
import { sessionLog } from '../dsh-director/lib/session-log.mjs';

const FIRST = 'segment-root-1', SECOND = 'segment-root-2', MARKER = 'MARKER-OF-THE-FIRST-SESSION', CALL = 'grep-earlier';

test('real pinned DSH: a new root session opens with the handoff and greps the earlier session on disk', { timeout: 240000 }, async t => {
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  const directory = await mkdtemp(join(tmpdir(), 'dsh-session-segments-'));
  const here = dirname(fileURLToPath(import.meta.url));
  const seen = { [FIRST]: [], [SECOND]: [] }, held = [];
  let output = '', proc, grepResult;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    const send = value => { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(value)); };
    if (req.url === '/api/drivers/me') return send({ driver_id: 'segments-fixture' });
    if (req.url === '/api/state/schema') return send({ operations: {} });
    if (req.url.endsWith('/context')) return send({ nodes: [], project_note: {}, private_note: {}, event_seq: 1 });
    if (req.url.endsWith('/activity') || req.url.endsWith('/heartbeat')) return send({ ok: true });
    if (req.url.endsWith('/list_director_messages')) return send({ items: [] });
    if (req.url.endsWith('/wait_for_state_change')) { held.push(res); return; }
    if (req.url.endsWith('/completion')) {
      const reply = (extra = {}) => send({ text: '', reasoning_content: '', truncated: false, tool_calls: [],
        usage: { prompt_tokens: 100, completion_tokens: 10 }, ...extra });
      if (!body.tools?.length || !(body.session_id in seen)) return reply({ text: 'Fixture title' });
      seen[body.session_id].push(body);
      if (body.session_id === FIRST) return reply({ text: `Noted: ${MARKER}.` });
      const last = body.messages.at(-1);
      if (last?.role === 'tool' && last.tool_call_id === CALL) { grepResult = JSON.stringify(last.content); return reply({ text: 'Idle director.' }); }
      if (seen[SECOND].length === 1)
        return reply({ tool_calls: [{ id: CALL, type: 'function', function: { name: 'grep_chat_history', arguments: JSON.stringify({ pattern: MARKER }) } }] });
      return reply({ text: 'Idle director.' });
    }
    send({ error: req.url }, 404);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const until = async (what, met, ms = 90000) => {
    const deadline = Date.now() + ms;
    while (!met() && Date.now() < deadline && proc.exitCode === null) await new Promise(resolve => setTimeout(resolve, 100));
    assert.ok(met(), what + '\n' + output.slice(-3000));
  };
  const token = join(directory, 'token');
  const run = (session, previous) => {
    proc = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: { ...withoutHostWiring(process.env),
      DSH_HOME: join(directory, 'home'), AITELIER_DSH_ENTRY: entry, AITELIER_DRIVER_TOKEN_FILE: token,
      AITELIER_DRIVER_ID: 'segments-fixture', AITELIER_DSH_PROJECT: 'alpha', AITELIER_DSH_SESSION: session,
      AITELIER_DSH_PREVIOUS_SESSIONS: JSON.stringify(previous),
      AITELIER_DSH_PROVIDER: 'aitelier', AITELIER_DSH_MODEL: 'driver', AITELIER_URL: `http://127.0.0.1:${server.address().port}`,
      AITELIER_DSH_STATE_DIR: directory, AITELIER_SECRETS_DIR: join(directory, 'absent'), AITELIER_HOME: join(directory, 'aitelier-home') } });
    proc.stdout.on('data', c => output += c); proc.stderr.on('data', c => output += c);
  };
  const stop = async () => { if (proc && proc.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); } };
  const sessions = join(directory, 'home', 'sessions');
  try {
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    await writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([{ id: 'hmr', disabled: true }, { insert: [
      { id: 'director', name: join(here, '../dsh-director/index.mjs') }, { id: 'driver', name: join(here, 'runtime.mjs') }] }]));
    await writeFile(token, 'fixture-only', { mode: 0o600 });

    run(FIRST, []);
    await until('the first session never answered', () => seen[FIRST].length > 0);
    // Idle (parked on the state wait) means the turn ended and its reply is in the log.
    await until('the first session never went idle', () => held.length > 0 && Boolean(sessionLog(sessions, FIRST)));
    await stop();
    const earlier = sessionLog(sessions, FIRST);
    assert.ok(earlier, 'the first session left no log');
    const before = await readFile(earlier);
    assert.equal(seen[FIRST].some(b => JSON.stringify(b.messages).includes('continues your earlier session')), false,
      'a session with no earlier one carries no handoff');

    run(SECOND, [FIRST]);
    await until('the new session never asked the model', () => seen[SECOND].length > 0);
    const opening = JSON.stringify(seen[SECOND][0].messages);
    assert.ok(opening.includes(`continues your earlier session ${FIRST}`), opening.slice(-3000));
    assert.ok(opening.includes('It recorded no compaction summary.'), 'the handoff says what the earlier log holds');
    const handoff = opening.slice(opening.indexOf('continues your earlier session'));
    assert.ok(handoff.includes('Its newest conversation after its start:') && handoff.includes(`[assistant] Noted: ${MARKER}.`), handoff.slice(0, 2000));
    assert.equal(/\[user\] (\[system clock\]|<goal_round>)/.test(handoff), false, 'notices and the goal round are given anew, not quoted');
    assert.equal(seen[SECOND][0].messages.some(m => m.role === 'assistant'), false, 'the earlier session is not resumed into the new one');
    await until('grep_chat_history never answered', () => grepResult !== undefined);
    assert.ok(grepResult.includes(`\\"session_id\\":\\"${FIRST}\\"`) && grepResult.includes(MARKER), grepResult);
    assert.ok(grepResult.includes(`\\"sessions\\":[\\"${FIRST}\\",\\"${SECOND}\\"]`), grepResult);
    assert.ok(sessionLog(sessions, SECOND), 'the new session writes its own log');
    assert.deepEqual(await readFile(earlier), before, 'the earlier log is left exactly as it was');
    assert.equal(proc.exitCode, null, output.slice(-2000));
  } finally {
    await stop();
    for (const res of held) res.destroy();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});
