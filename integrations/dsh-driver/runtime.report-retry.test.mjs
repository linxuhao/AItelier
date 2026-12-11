/** A phase report the backend refuses is sent again until it lands. An idle driver may
 *  say nothing else for days, so a lost report left its row on the host's `starting`
 *  (the steward showed 启动中 2026-12-07..11). Real pinned DSH + dsh-director + the
 *  default AItelier host adapter against a fixture backend that accepts the boot's
 *  report (a refused one is a failed start), refuses every later /activity post
 *  until the driver has gone idle, then accepts again. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { measuredEntryForTest, withoutHostWiring } from './dsh-entry.mjs';

test('real pinned DSH: a refused phase report is retried until the row says waiting, with no new turn', { timeout: 120000 }, async t => {
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  const directory = await mkdtemp(join(tmpdir(), 'dsh-report-retry-'));
  const here = dirname(fileURLToPath(import.meta.url));
  const refused = [], accepted = [], completions = [], held = [];
  let output = '', proc, refusing = false;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    const send = (value, status = 200) => { res.statusCode = status; res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(value)); };
    if (req.url === '/api/drivers/me') return send({ driver_id: 'retry-fixture' });
    if (req.url === '/api/state/schema') return send({ operations: {} });
    if (req.url.endsWith('/context')) return send({ nodes: [], project_note: {}, private_note: {}, event_seq: 1 });
    if (req.url.endsWith('/activity')) {
      if (refusing) { refused.push(body); return send({ detail: 'driver is stopped' }, 409); }
      accepted.push(body); if (accepted.length === 1) refusing = true; return send({ ok: true });
    }
    if (req.url.endsWith('/heartbeat')) return send({ ok: true });
    if (req.url.endsWith('/list_director_messages')) return send({ items: [] });
    // Nothing ever arrives: the driver stays idle, so only a retry can report again.
    if (req.url.endsWith('/wait_for_state_change')) { held.push(res); return; }
    if (req.url.endsWith('/completion')) {
      completions.push(body);
      return send({ text: body.tools?.length ? 'Idle director.' : 'Fixture title', reasoning_content: '', truncated: false,
        tool_calls: [], usage: { prompt_tokens: 100, completion_tokens: 10 } });
    }
    send({ error: req.url }, 404);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const until = async (what, met, ms = 60000) => {
    const deadline = Date.now() + ms;
    while (!met() && Date.now() < deadline && proc.exitCode === null) await new Promise(resolve => setTimeout(resolve, 100));
    assert.ok(met(), what + '\nrefused ' + JSON.stringify(refused.map(a => a.phase)) + ' accepted ' + JSON.stringify(accepted.map(a => a.phase)) + '\n' + output.slice(-3000));
  };
  try {
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    await writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([{ id: 'hmr', disabled: true }, { insert: [
      { id: 'director', name: join(here, '../dsh-director/index.mjs') }, { id: 'driver', name: join(here, 'runtime.mjs') }] }]));
    const token = join(directory, 'token'); await writeFile(token, 'fixture-only', { mode: 0o600 });
    proc = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: { ...withoutHostWiring(process.env),
      DSH_HOME: join(directory, 'home'), AITELIER_DSH_ENTRY: entry, AITELIER_DRIVER_TOKEN_FILE: token,
      AITELIER_DRIVER_ID: 'retry-fixture', AITELIER_DSH_PROJECT: 'alpha', AITELIER_DSH_SESSION: 'retry-root',
      AITELIER_DSH_PROVIDER: 'aitelier', AITELIER_DSH_MODEL: 'driver', AITELIER_URL: `http://127.0.0.1:${server.address().port}`,
      AITELIER_DSH_STATE_DIR: directory, AITELIER_SECRETS_DIR: join(directory, 'absent'), AITELIER_HOME: join(directory, 'aitelier-home') } });
    proc.stdout.on('data', c => output += c); proc.stderr.on('data', c => output += c);

    await until('the driver never tried to report itself waiting', () => refused.some(a => a.phase === 'waiting') && held.length > 0);
    await new Promise(resolve => setTimeout(resolve, 500));
    const turns = completions.length, before = accepted.length;
    refusing = false;
    await until('the refused waiting report was never sent again', () => accepted.slice(before).some(a => a.phase === 'waiting'), 30000);
    assert.equal(accepted.at(-1).phase, 'waiting', JSON.stringify(accepted));
    assert.equal(accepted.at(-1).event, undefined, 'a retry pushed a history entry again');
    assert.equal(completions.length, turns, 'the report needed a new turn');
    assert.equal(proc.exitCode, null, output.slice(-2000));
  } finally {
    if (proc && proc.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); }
    for (const res of held) res.destroy();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});
