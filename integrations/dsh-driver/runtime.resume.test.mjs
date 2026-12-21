/** Plugin step 6 on the measured DSH pin: a worker a host restart interrupted is resumed
 *  in its own session. Three boots of DSH + dsh-director with the built-in local host:
 *  1. the director plans att-R and dispatches worker W; W begins item `write` and is
 *     killed with the host while its turn is open;
 *  2. the director resumes W (same session id) with the recovery note; W makes the
 *     change and passes `write`; the director is woken once naming W as resumed;
 *  3. nothing is resumed again, and the logs load.
 *  A root continued in a new session (host.d.ts previousSessions, rotateBytes) cannot resume
 *  a worker of the old one: it reports it with the worker's handoff, and from the drain limit
 *  on it starts no worker at all. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn, execFileSync } from 'node:child_process';
import { once } from 'node:events';
import { measuredEntryForTest, withoutHostWiring } from './dsh-entry.mjs';

const PROVIDER = String.raw`
import { createRequire } from 'node:module';
const require = createRequire(process.env.RES_TEST_DSH_ENTRY);
const { LlmAdapter } = await import(require.resolve('@deepseek-ai/dsh-llm'));
export const name = 'fixture-resume-provider';
export const inject = ['llm'];
const post = (path, body) => fetch(process.env.RES_TEST_URL + path, { method: 'POST', body: JSON.stringify(body) });
const tool = (id, name, args) => ({ type: 'tool-call', id, name, arguments: JSON.stringify(args) });
const MODE = process.env.RES_TEST_MODE, REPO = process.env.RES_TEST_REPO, BASE = process.env.RES_TEST_BASE;
const PLAN = { template: 'change_files', params: { paths: ['a.txt'], scope: ['a.txt'] }, goal: 'write a.txt', attempt_id: 'att-R',
  node_key: 'n-R', context_hash: 'ctx-R', base_sha: BASE, workspace: REPO };
export function apply(ctx) {
  const done = new Set();
  const once = (key, make) => done.has(key) ? undefined : (done.add(key), make());
  class FixtureAdapter extends LlmAdapter {
    async resolveModel(provider, model) { return { provider, id: model, name: model, context: { contextWindow: 64000 }, defaultMaxTokens: 1024 }; }
    async *stream(options) {
      const text = JSON.stringify(options.messages);
      const director = options.sessionId.startsWith('res-root');
      let block;
      if (!options.tools?.length) block = { type: 'text', text: 'Fixture session' };
      else if (director) block = MODE === 'b1' || MODE === 'd1'
        ? once('plan', () => tool('d-plan', 'todo_plan', PLAN))
          ?? once('spawn', () => tool('d-spawn', 'subagent', { description: 'worker R', prompt: 'RESUME_CHILD attempt_id: att-R item write' }))
          ?? (MODE === 'd1' ? once('dormant', () => tool('d-dormant', 'idle_dormant', { reason: 'session rotation pending', wake_after_minutes: 15 })) : undefined)
          ?? { type: 'text', text: 'DISPATCHED' }
        : { type: 'text', text: text.includes('Workers resumed after a restart') ? 'SAW_RESUME' : 'Director idle.' };
      else if (text.includes('RESUME_CHILD')) {
        if (MODE === 'b1') block = once('begin', () => tool('w-begin', 'todo_begin', { attempt_id: 'att-R', item_id: 'write' }))
          ?? (process.env.RES_TEST_MODEL_ERROR ? (() => { throw Object.assign(new Error('fixture model failure'), { status: 400 }); })()
            : (await post('/test/hold', { who: options.sessionId }), { type: 'text', text: 'never reached' }));
        else if (process.env.RES_TEST_STUBBORN && text.includes('You were interrupted')) block = (await post('/test/hold', { who: options.sessionId }), { type: 'text', text: 'never reached' });
        else if (text.includes('You were interrupted')) block = once('write', () => tool('w-write', 'bash', { description: 'make the change',
            command: 'cd ' + REPO + ' && echo resumed > a.txt && git -c user.name=t -c user.email=t@t add a.txt && git -c user.name=t -c user.email=t@t commit -qm resumed', run_in_background: false }))
          ?? once('done', () => tool('w-done', 'todo_done', { attempt_id: 'att-R', item_id: 'write' }))
          ?? { type: 'text', text: 'RESUMED_DONE' };
        else block = { type: 'text', text: 'Worker idle.' };
      } else block = { type: 'text', text: 'Fixture session' };
      yield { type: 'block-start', index: 0, blockType: block.type };
      if (block.type === 'text') yield { type: 'text-delta', index: 0, text: block.text };
      else yield { type: 'tool-call-delta', index: 0, id: block.id, name: block.name, argumentsDelta: block.arguments };
      yield { type: 'block-end', index: 0, block };
      yield { type: 'usage', usage: { inputTokens: 100, outputTokens: 20 } };
      yield { type: 'finish', reason: { kind: block.type === 'text' ? 'stop' : 'tool-calls' } };
    }
  }
  ctx.llm.registerAdapter(['fixture'], new FixtureAdapter());
  ctx.on('session/event', (session, event) => {
    if (['tool/result', 'user/message', 'assistant/message', 'turn/start', 'turn/end'].includes(event.type))
      void post('/test/event', { sid: session.id, boot: MODE, event }).catch(() => {});
  });
}
`;

async function world(t, run, { stubborn = false, modelError = false } = {}) {
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  const here = dirname(fileURLToPath(import.meta.url));
  const directory = await mkdtemp(join(homedir(), 'dsh-resume-'));
  const seen = [], holds = new Map();
  let output = '', proc;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    if (req.url === '/test/event') { seen.push(body); return res.end('{}'); }
    if (req.url === '/test/hold') { holds.set(body.who, res); return; }
    res.end('{}');
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const root = join(directory, 'director'), repo = join(directory, 'repo');
  const git = (...args) => execFileSync('git', ['-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@t', ...args], { encoding: 'utf8' }).trim();
  const until = async (what, met, ms = 60000) => {
    const deadline = Date.now() + ms;
    while (!met() && Date.now() < deadline && proc.exitCode === null) await new Promise(resolve => setTimeout(resolve, 100));
    assert.ok(met(), what + '\n' + JSON.stringify(seen.map(e => [e.boot, e.sid.slice(0, 8), e.event.type, e.event.data?.message?.toolCallId ?? e.event.data?.reason?.kind ?? ''])) + '\n' + output.slice(-3000));
  };
  const result = id => seen.find(e => e.event.type === 'tool/result' && e.event.data.message.toolCallId === id);
  const textOf = e => JSON.stringify(e.event.data);
  // A host restart: SIGTERM while the worker's model call is still in flight, as in
  // production. The held fixture requests are released only after the process is gone,
  // so the worker's turn is cut by the restart, not ended by a failed model call.
  const stop = async () => {
    if (proc && proc.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); }
    for (const res of holds.values()) res.destroy();
    holds.clear();
  };
  try {
    await mkdir(join(root, 'inbox'), { recursive: true }); await mkdir(repo);
    execFileSync('git', ['init', '-q', repo]); await writeFile(join(repo, 'README'), 'x\n'); git('add', 'README'); git('commit', '-qm', 'base');
    const base = git('rev-parse', 'HEAD');
    await writeFile(join(root, 'inbox', 'start.json'), JSON.stringify({ task: 'plan and dispatch att-R' }));
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(directory, 'fixture-resume-provider.mjs'), PROVIDER);
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    // The director's config for the next boot (a new root session, the drain limit).
    const reconfigure = (director = {}) => writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([
      { id: 'hmr', disabled: true },
      { id: 'tool-subagent', config: { provider: 'spawn', toolName: 'subagent', agentOptions: { provider: 'fixture', model: 'worker' } } },
      ...['tool-subagent-fork', 'tool-workflow', 'plan-mode', 'tool-todo'].map(id => ({ id, disabled: true })),
      { insert: [{ id: 'fixture', name: join(directory, 'fixture-resume-provider.mjs') },
        { id: 'dsh-director', name: join(here, '../dsh-director/index.mjs') },
        { id: 'director-local', name: join(here, '../dsh-director/hosts/local.mjs'), config: { root, sessionId: 'res-root',
          provider: 'fixture', model: 'fixture-model', dshEntry: entry, pollMs: 100, idleReviewMs: 600000, ...director } }] },
    ]));
    await reconfigure();
    const environment = withoutHostWiring(process.env);
    const launch = mode => {
      output = '';
      proc = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: { ...environment, ...(stubborn ? { RES_TEST_STUBBORN: '1' } : {}), ...(modelError ? { RES_TEST_MODEL_ERROR: '1' } : {}),
        DSH_HOME: join(directory, 'home'), DSH_PERMISSION_MODE: 'danger-full-access', RES_TEST_DSH_ENTRY: entry, RES_TEST_MODE: mode,
        RES_TEST_REPO: repo, RES_TEST_BASE: base, RES_TEST_URL: `http://127.0.0.1:${server.address().port}` } });
      proc.stdout.on('data', chunk => output += chunk); proc.stderr.on('data', chunk => output += chunk);
    };

    const reports = async () => (await readFile(join(root, 'progress.jsonl'), 'utf8')).split('\n').filter(Boolean).length;
    const booted = async mode => {
      const before = await reports();
      launch(mode);
      let after = before;
      const polling = (async () => { while (after === before && proc.exitCode === null) { after = await reports(); await new Promise(resolve => setTimeout(resolve, 100)); } })();
      await until(mode + ' never reported running', () => after > before);
      await polling;
    };
    await run({ launch, booted, stop, until, result, textOf, seen, holds, root, reconfigure, sessions: join(directory, 'home', 'sessions'),
      output: () => output, proc: () => proc });
  } finally {
    await stop();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
}

test('real pinned DSH: a worker the host restart interrupted is resumed in its own session, finishes its item, and is not resumed again', { timeout: 240000 }, async t => {
  await world(t, async ({ launch, booted, stop, until, result, textOf, seen, holds, root, output, proc }) => {
    // Boot 1: plan, dispatch, the worker begins `write` and is killed mid-turn.
    launch('b1');
    await until('the worker never began its item and held', () => result('w-begin') && holds.size === 1);
    assert.match(textOf(result('d-plan')), /att-R/, 'todo_plan failed: ' + textOf(result('d-plan')));
    assert.doesNotMatch(textOf(result('w-begin')), /refused/, textOf(result('w-begin')));
    const worker = result('w-begin').sid;
    await stop();

    // Boot 2: resumed in its own session; it passes `write`.
    launch('b2');
    await until('the worker was not resumed and did not finish', () => result('w-done') && seen.some(e => e.boot === 'b2' && e.sid === 'res-root' && e.event.type === 'assistant/message' && textOf(e).includes('SAW_RESUME')), 90000);
    assert.equal(result('w-done').sid, worker, 'the item was finished by another session');
    assert.match(textOf(result('w-done')), /"outcome\\?":\\?"pass/, textOf(result('w-done')));
    const notes = seen.filter(e => e.sid === worker && e.event.type === 'user/message' && textOf(e).includes('You were interrupted'));
    assert.equal(notes.length, 1, 'resumed once');
    assert.match(textOf(notes[0]), /re-read git status/);
    const wakes = seen.filter(e => e.sid === 'res-root' && e.event.type === 'user/message' && textOf(e).includes('Workers resumed after a restart'));
    assert.equal(wakes.length, 1, 'one wake');
    assert.match(textOf(wakes[0]), new RegExp(`att-R.*${worker}`));
    assert.equal(JSON.parse(await readFile(join(root, 'state', 'resume', encodeURIComponent(worker) + '.json'), 'utf8')).resumes.length, 1);
    await until('the resumed worker did not end its turn', () => seen.some(e => e.boot === 'b2' && e.sid === worker && e.event.type === 'assistant/message' && textOf(e).includes('RESUMED_DONE')));
    await stop();

    // Boot 3: nothing left to resume.
    await booted('b3');
    await new Promise(resolve => setTimeout(resolve, 4000));
    assert.equal(seen.filter(e => e.sid === worker && e.event.type === 'user/message' && textOf(e).includes('You were interrupted')).length, 1, 'resumed again on the third boot');
    assert.equal(seen.filter(e => e.sid === 'res-root' && e.event.type === 'user/message' && textOf(e).includes('Workers resumed after a restart')).length, 1, 'a second resume wake');
    assert.equal(proc().exitCode, null, output().slice(-2000));
    assert.doesNotMatch(output(), /resume: /, 'the resume scan failed: ' + output().slice(-2000));
  });
});

test('real pinned DSH: a worker interrupted again is resumed at most twice; the third restart reports it failed with the way on', { timeout: 300000 }, async t => {
  await world(t, async ({ launch, booted, stop, until, result, textOf, seen, holds, root, output, proc }) => {
    launch('b1');
    await until('the worker never began its item and held', () => result('w-begin') && holds.size === 1);
    const worker = result('w-begin').sid;
    const notes = () => seen.filter(e => e.sid === worker && e.event.type === 'user/message' && textOf(e).includes('You were interrupted'));
    const body = e => JSON.parse(e.event.data.content.map(b => b.text ?? '').join('').split('\n').slice(1).join('\n'));
    const wakes = () => seen.filter(e => e.sid === 'res-root' && e.event.type === 'user/message' && textOf(e).includes('Workers resumed after a restart'));
    for (const [boot, n] of [['b2', 1], ['b3', 2]]) {
      await stop();
      launch(boot);
      await until(boot + ': not resumed', () => notes().length === n && holds.size === 1 && wakes().length === n);
      assert.deepEqual(body(wakes().at(-1)).resumed.map(r => [r.attempt_id, r.child_session]), [['att-R', worker]]);
    }
    await stop();
    await booted('b4');
    await until('b4: no wake naming the refused resume', () => wakes().length === 3);
    await new Promise(resolve => setTimeout(resolve, 1500));
    assert.equal(notes().length, 2, 'resumed a third time');
    const last = body(wakes().at(-1));
    assert.deepEqual(last.resumed, []);
    assert.deepEqual(last.failed.map(f => [f.attempt_id, f.child_session, f.reason]), [['att-R', worker, 'resume_limit_reached']]);
    assert.match(last.failed_next, /todo_rebind/, 'the wake does not name the way on');
    assert.equal(JSON.parse(await readFile(join(root, 'state', 'resume', encodeURIComponent(worker) + '.json'), 'utf8')).resumes.length, 2);
    assert.equal(proc().exitCode, null, output().slice(-2000));
  }, { stubborn: true });
});

test('real pinned DSH: a worker whose turn ENDED (a model error) before the restart is not resumed - its end already handed the plan back', { timeout: 180000 }, async t => {
  await world(t, async ({ launch, booted, stop, until, result, textOf, seen, output, proc }) => {
    launch('b1');
    await until('the worker never began its item', () => result('w-begin'));
    const worker = result('w-begin').sid;
    await until('the worker turn did not end with the model error', () => seen.some(e => e.sid === worker && e.event.type === 'turn/end' && e.event.data?.reason?.kind === 'error'));
    await stop();
    await booted('b2');
    await new Promise(resolve => setTimeout(resolve, 4000));
    assert.equal(seen.filter(e => e.sid === worker && e.event.type === 'user/message' && textOf(e).includes('You were interrupted')).length, 0, 'resumed a worker whose turn had ended');
    assert.equal(seen.filter(e => e.sid === 'res-root' && e.event.type === 'user/message' && textOf(e).includes('Workers resumed after a restart')).length, 0, 'a resume wake for a worker whose turn had ended');
    assert.equal(proc().exitCode, null, output().slice(-2000));
  }, { modelError: true });
});

test('real pinned DSH: a resumed root with nothing queued reports itself waiting at boot, not stuck at the host\'s "starting"', { timeout: 180000 }, async t => {
  // A resumed session with no input never changes status, so no agent/status event
  // fires; before the boot report the row kept start()'s `starting` until the first
  // message (the steward showed 启动中 for four days, 2026-12-07..11).
  await world(t, async ({ launch, stop, until, seen, root, output, proc }) => {
    const phases = async () => (await readFile(join(root, 'progress.jsonl'), 'utf8').catch(() => '')).split('\n').filter(Boolean).map(line => JSON.parse(line).phase);
    let current = [];
    const poll = async (what, met) => { const deadline = Date.now() + 60000;
      while (Date.now() < deadline) { current = await phases(); if (met(current)) return; await new Promise(resolve => setTimeout(resolve, 100)); }
      assert.fail(what + ' ' + JSON.stringify(current) + '\n' + output().slice(-2000)); };
    launch('i1');
    await until('the first boot never answered its start task', () => seen.some(e => e.boot === 'i1' && e.sid === 'res-root' && e.event.type === 'assistant/message'));
    await poll('the first boot never reported waiting', list => list.at(-1) === 'waiting');
    await stop();
    const before = (await phases()).length;
    launch('i2');
    await poll('the second boot never reported its phase', list => list.length > before);
    await new Promise(resolve => setTimeout(resolve, 2000)); current = await phases();
    // The boot's own `running`, then the status the agent is really in.
    assert.equal(current.slice(before).at(-1), 'waiting', JSON.stringify(current.slice(before)));
    assert.equal(seen.filter(e => e.boot === 'i2' && e.sid === 'res-root' && e.event.type === 'turn/start').length, 0, 'the boot report needed a turn');
    assert.equal(proc().exitCode, null, output().slice(-2000));
  });
});

test('real pinned DSH: a worker of a root that continued in a new session is reported with its handoff, not resumed', { timeout: 240000 }, async t => {
  await world(t, async ({ launch, stop, until, result, textOf, seen, holds, reconfigure, sessions, output, proc }) => {
    launch('b1');
    await until('the worker never began its item and held', () => result('w-begin') && holds.size === 1);
    const worker = result('w-begin').sid;
    await stop();
    // The host moved the root to a new session while the worker's turn was open.
    await reconfigure({ sessionId: 'res-root-2', previousSessions: ['res-root'], sessionsRoot: sessions });
    launch('r2');
    const wake = () => seen.find(e => e.sid === 'res-root-2' && e.event.type === 'user/message' && textOf(e).includes('Workers resumed after a restart'));
    await until('the new root was never told about the worker', () => wake());
    const body = JSON.parse(wake().event.data.content.map(b => b.text ?? '').join('').split('\n').slice(1).join('\n'));
    assert.deepEqual(body.resumed, []);
    assert.deepEqual(body.failed.map(f => [f.attempt_id, f.child_session, f.reason]), [['att-R', worker, 'root_session_retired']]);
    // What the worker had done so far, for whoever takes the plan over.
    assert.match(body.failed[0].worker_handoff, /It recorded no compaction summary\.[\s\S]*\[user\] [^\n]*\nRESUME_CHILD attempt_id: att-R item write[\s\S]*\[tool call todo_begin\][\s\S]*\[tool result\] \{"begun":true/, body.failed[0].worker_handoff);
    assert.match(body.failed_next, /todo_rebind[\s\S]*worker_handoff/);
    await new Promise(resolve => setTimeout(resolve, 1500));
    assert.equal(seen.filter(e => e.sid === worker && e.event.type === 'user/message' && textOf(e).includes('You were interrupted')).length, 0,
      'a worker of the retired root was messaged');
    assert.equal(proc().exitCode, null, output().slice(-2000));
  });
});

test('real pinned DSH: from the drain limit on the root starts no worker, and goes dormant for the move though it holds an undispatched plan', { timeout: 180000 }, async t => {
  await world(t, async ({ launch, until, result, textOf, seen, reconfigure, sessions, output, proc }) => {
    await reconfigure({ sessionsRoot: sessions, rotateBytes: 1 });
    launch('d1');
    await until('the dispatch never answered', () => result('d-spawn'));
    const refused = textOf(result('d-spawn'));
    assert.match(refused, /session_rotation_pending/, refused);
    assert.match(refused, /idle_dormant/);
    assert.match(textOf(result('d-plan')), /att-R/, 'todo_plan failed: ' + textOf(result('d-plan')));
    // The plan it could not dispatch carries over: it does not keep the director from the dormancy the move needs.
    await until('idle_dormant never answered', () => result('d-dormant'));
    assert.doesNotMatch(textOf(result('d-dormant')), /refused/, textOf(result('d-dormant')));
    await new Promise(resolve => setTimeout(resolve, 1500));
    assert.equal(seen.some(e => e.sid !== 'res-root' && textOf(e).includes('RESUME_CHILD')), false, 'a worker started');
    assert.equal(proc().exitCode, null, output().slice(-2000));
  });
});
