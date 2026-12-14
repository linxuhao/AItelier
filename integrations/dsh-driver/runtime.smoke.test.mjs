import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { mkdtemp, mkdir, writeFile, readFile, realpath, rm } from 'node:fs/promises';
import { tmpdir, userInfo } from 'node:os';
import { join, dirname, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { loadRoles } from './roles.mjs';
import { roles as aitelierRoles } from './aitelier-roles.mjs';
import { measuredEntryForTest, withoutHostWiring } from './dsh-entry.mjs';
import { readHistory, fullReadHistory } from './history.mjs';
import { stateInjectionSource } from './runtime.mjs';
import { DIRECTOR_ATTACHMENTS_SENTENCE } from './steward-host.mjs';
import { watchProgress } from './progress.mjs';

const effective = aitelierRoles(loadRoles());

/** What each role REGISTERS in this fixture, per execution mode (D1(b)): measured on
 *  the pinned DSH 2026-11-15 with the production switch-offs; re-measured on 0.2.2-rc.5
 *  (2026-11-27): dsh-base no longer registers interrupt_agent (its tool-subagent-control row
 *  sets interrupt: false), adds wait_agent, and loads the Team task tools, which no model
 *  step admits while the session's Team mode is off (the default; only DSH's web UI turns it on). Host mode has no
 *  project_work; workspace mode adds it for both roles. A lost MCP handshake or plugin
 *  shrinks these sets and reds here even when the presented lists still match. */
const shared = ['apply_patch', 'bash', 'call_tool', 'create_goal', 'edit', 'get_goal', 'glob', 'grep', 'job_kill', 'job_list',
  'job_output', 'list_agents', 'list_mcp_resource_templates', 'list_mcp_resources', 'mcp__aitelier__list_pipelines',
  'mcp__aitelier__state_graph_write', 'read', 'read_image', 'read_mcp_resource', 'search_tools', 'send_message', 'skill', 'subagent',
  'todo_begin', 'todo_done', 'todo_report', 'todo_status', 'update_goal', 'wait_agent', 'web_fetch', 'write'];
const hostRegistered = {
  director: [...shared, 'ask_owner', 'close_question', 'grep_chat_history', 'idle_dormant', 'media_call', 'send_user_message', 'state_read', 'todo_batch_plan', 'usage_status', 'todo_batch_status',
    'todo_finish', 'todo_plan', 'todo_rebind', 'todo_templates', 'watch_process'].sort(),
  worker: [...shared, 'mcp__aitelier__state_graph_read', 'mcp__aitelier__wait_for_driver_inbox', 'mcp__aitelier__wait_for_run'].sort(),
};
const expectedRegistered = (role, host) => host ? hostRegistered[role] : [...hostRegistered[role], 'project_work'].sort();
function assertRegistered(registered, host) {
  for (const role of ['director', 'worker']) {
    const seen = registered.filter(x => x.host === host && x.root === (role === 'director'));
    assert.ok(seen.length > 0, `no ${role} assembly observed in ${host ? 'host' : 'workspace'} mode`);
    for (const x of seen) assert.deepEqual(x.names, expectedRegistered(role, host), `${role} registered set (${host ? 'host' : 'workspace'} mode)`);
  }
}

function assertInjectionCadence(events) {
  let epoch = 0;
  const injected = new Set();
  for (const event of events) {
    if (event.type === 'compaction/end' && !event.data.error) epoch = event.seq;
    if (event.type !== 'user/message') continue;
    if (event.data.source?.kind === stateInjectionSource) {
      assert.equal(event.data.source.compaction_seq, epoch);
      assert.ok(!injected.has(epoch), `State was injected twice in compaction epoch ${epoch}`);
      injected.add(epoch);
      // Header, the snapshot's system clock line (message time 3.4), then the State JSON.
      const [, clock, ...rest] = event.data.content[0].text.split('\n');
      assert.match(clock, /^\[system clock\] now \d{4}-\d\d-\d\dT\d\d:\d\dZ \(context snapshot\)$/);
      const state = JSON.parse(rest.join('\n'));
      assert.deepEqual(Object.keys(state).sort(), ['driver_id','nodes','private_note','project_id','project_note']);
    }
    assert.ok(!event.data.source?.sections?.some(s => s.name === 'aitelier:state') || event.data.source.kind === stateInjectionSource,
      'State was repeated through dynamic native runtime context');
  }
  assert.ok(injected.has(0), 'first request never received State');
  assert.ok(injected.has(epoch), 'latest successful compaction was not followed by fresh State');
}

/** Canonical spelling of a path that may not exist (including its parent). */
async function canonical(path) {
  try { return await realpath(path); } catch { return resolve(path); }
}

/**
 * A writable scratch root that the workspace-write policy actually denies.
 *
 * A workspace-write child may modify its session workspace and the platform
 * temporary area — `/tmp` and `tmpdir()`, which `dsh-sandbox`'s `writableRoots`
 * grants unconditionally — and nothing else. So both fixture roots must live
 * outside the temporary area: with `HOME=/tmp`, the shape the repository gate
 * runs every container in, a root built from `homedir()` sat under that
 * unconditional grant, the "outside" write landed in `/tmp`, and the denial
 * this test exists to prove was never exercised. The base is therefore the
 * account's home directory as the OS records it (never `HOME`, which is
 * exactly the variable the gate overrides) or `/var/tmp`; a base the policy
 * would let the child write anyway is refused, and no usable base is reported
 * as unmeasured rather than answered with a green that proves nothing.
 */
async function deniedScratchRoot(t) {
  const candidates = [];
  try { candidates.push(userInfo().homedir); } catch {}
  candidates.push(join(sep, 'var', 'tmp'));
  const granted = [...new Set([await canonical(join(sep, 'tmp')), await canonical(tmpdir())])];
  const rejected = [];
  for (const candidate of candidates) {
    const base = await canonical(candidate);
    if (granted.some(root => base === root || base.startsWith(root + sep))) {
      rejected.push(`${candidate} (inside the temporary grant)`);
      continue;
    }
    try { return await mkdtemp(join(base, 'dsh-native-smoke-')); }
    catch (error) { rejected.push(`${candidate} (${error.code ?? error.message})`); }
  }
  t.skip(`no writable root outside the temporary grant to prove the outside-write denial from: ${rejected.join(', ')}`);
  return null;
}

// This scenario is bounded by the progress it observes, not by the clock (see
// progress.mjs): every wait below is a watch over the child's own milestones, so
// a runtime that is merely slow finishes and passes whatever the host is doing,
// while a runtime whose watched progress stops arriving still fails - and says
// which watch expired. A harness timeout on the whole scenario would be a second,
// silent wall budget on exactly the thing this replaces.
test('real pinned DSH: native child, auto compact, fresh injection, raw history grep and automatic notifications', { timeout: Infinity }, async (t) => {
  // Measure the pinned harness or report this run unmeasured; never invent one.
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  // One scratch root outside the temporary grant, two sibling trees: the
  // workspace the native child owns, and the outside directory the same policy
  // must deny. Created explicitly, so the denial is about the file and not
  // about a directory this test never made.
  const scratch = await deniedScratchRoot(t);
  if (!scratch) return;
  const directory = join(scratch, 'workspace');
  const outsideDirectory = join(scratch, 'outside');
  const childDirectory = join(directory, 'work', 'child');
  await mkdir(childDirectory, {recursive:true});
  await mkdir(outsideDirectory, {recursive:true});
  const here = dirname(fileURLToPath(import.meta.url));
  const registered = [], requests = [], activity = [], events = [], workCalls = [], dispatches = [], parked = new Set(), childWaits = new Set();
  let changed = false, overflowChanged = false, contextReads = 0, output = '', proc;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const raw = Buffer.concat(chunks).toString();
    const body = raw ? JSON.parse(raw) : {};
    const send = value => { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(value)); };
    if (req.url === '/mcp') {
      if (req.method === 'GET') { res.statusCode = 405; return res.end(); }
      if (req.method === 'DELETE') { res.statusCode = 200; return res.end(); }
      if (!Object.hasOwn(body, 'id')) { res.statusCode = 202; return res.end(); }
      let result;
      if (body.method === 'initialize') result = { protocolVersion: body.params.protocolVersion,
        capabilities: { tools: {} }, serverInfo: { name: 'fixture-aitelier', version: '1' } };
      else if (body.method === 'tools/list') result = { tools: ['list_pipelines', 'state_graph_read', 'state_graph_write', 'wait_for_run', 'wait_for_driver_inbox'].map(name => ({ name, description: name,
        inputSchema: { type: 'object', properties: {}, additionalProperties: true } })) };
      else result = { content: [{ type: 'text', text: 'fixture_pipeline' }] };
      return send({ jsonrpc: '2.0', id: body.id, result });
    }
    if (req.url === '/api/drivers/me') return send({ driver_id: 'dsh-fixture' });
    if (req.url === '/api/state/schema') return send({ operations: {} });
    if (req.url === '/api/state/query/list_director_messages') return send({ result: { project_id: 'alpha', matched_total: 1, has_more: false, next_after: 1, items: [{ message: { message_id: 'dm_fixture', thread_id: 'thr_fixture', sender_project_id: 'beta', subject: 'BOOT_PROJECT_INBOX', body: 'fixture body, not a real message', created_at: '2026-11-05T00:00:00+00:00' }, delivery: { delivery_id: 'dlv_fixture', delivery_seq: 1, status: 'unread', version: 1 }, acked_by_me: false }] } });
    if (req.url.endsWith('/context')) { contextReads++; return send({ project_id: 'alpha', driver_id: 'dsh-fixture', event_seq: 10,
      nodes: [{ name: 'n', status: changed ? 'VERIFIED' : 'PENDING' }], project_note: { index: ['project rule'] },
      private_note: { index: [overflowChanged ? 'overflow fresh private rule' : changed ? 'fresh private rule' : 'original private rule'] }, driver_skill: 'fixture driver skill', runtime_skill: 'Automatic notifications.' }); }
    if (req.url.endsWith('/activity')) {
      activity.push(body);
      if (body.phase === 'waiting') for (const target of childWaits) { target.setHeader('content-type','application/json'); target.end('{}'); childWaits.delete(target); }
      return send({ ok: true });
    }
    if (req.url.endsWith('/heartbeat')) return send({ ok: true });
    if (req.url.endsWith('/work')) { workCalls.push(body); return send({status:'fixture-'+body.action,workspace:'/fixture/owned-child'}); }
    if (req.url === '/api/state/query/wait_for_state_change') {
      if (changed && body.after < 11) return send({ timed_out: false, next_after: 11, next_inbox_after: 1, events: [{ type: 'node_changed' }] });
      parked.add(res); res.on('close', () => parked.delete(res)); return;
    }
    if (req.url === '/test/parent-waiting') {
      if (activity.some(a => a.phase === 'waiting')) return send({ok:true});
      childWaits.add(res); return;
    }
    if (req.url === '/test/request') { requests.push(body); return send({ ok: true }); }
    if (req.url === '/test/registered') { registered.push(body); return send({ ok: true }); }
    if (req.url === '/test/dispatch') { dispatches.push(body); return send({ok:true}); }
    if (req.url === '/test/event') { events.push(body); return send({ ok: true }); }
    if (req.url === '/test/overflow') { overflowChanged = true; return send({ok:true}); }
    if (req.url === '/test/change') {
      changed = true;
      for (const target of parked) { target.setHeader('content-type', 'application/json'); target.end(JSON.stringify({ timed_out: false, next_after: 11, next_inbox_after: 1, events: [{ type: 'node_changed' }] })); }
      parked.clear(); return send({ ok: true });
    }
    res.statusCode = 404; send({ error: req.url });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  try {
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    await writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([
      { id: 'hmr', disabled: true }, { id: 'compaction-basic', config: { thresholdRatio: 0.8, retainTokens: 128, headroomTokens: 512 } },
      { id: 'tool-subagent', config: { provider: 'spawn', toolName: 'subagent', agentOptions: { provider: 'fixture', model: 'worker' } } },
      // The production profile's switch-offs (core/dsh_driver.py UNUSED_BUILTIN_TOOL_PLUGINS).
      ...['tool-subagent-fork', 'tool-workflow', 'plan-mode', 'tool-todo'].map(id => ({ id, disabled: true })),
      { insert: [{ id: 'fixture', name: join(here, 'fixture-provider.mjs') }, { id: 'director', name: join(here, '../dsh-director/index.mjs') }, { id: 'driver', name: join(here, 'runtime.mjs') },
        { id: 'mcp-aitelier', name: '@deepseek-ai/dsh-mcp-client', config: { serverName: 'aitelier', transport: 'streamable-http', url: base + '/mcp', failOnStartupError: true } }] },
    ]));
    const token = join(directory, 'token'); await writeFile(token, 'fixture-only-driver-token', { mode: 0o600 });
    // The execution mode is this test's decision, never the invoking shell's:
    // an inherited AITELIER_DSH_EXECUTION=host would boot the host branch here
    // and silently stop exercising the workspace-write path.
    const environment = { ...withoutHostWiring(process.env),
      DSH_HOME: join(directory, 'home'), AITELIER_DSH_ENTRY: entry, AITELIER_DRIVER_TOKEN_FILE: token,
      AITELIER_DRIVER_ID: 'dsh-fixture', AITELIER_DSH_PROJECT: 'alpha', AITELIER_DSH_SESSION: 'fixture-root',
      AITELIER_DSH_PROVIDER: 'fixture', AITELIER_DSH_MODEL: 'fixture-model', AITELIER_URL: base,
      AITELIER_DSH_STATE_DIR: directory, AITELIER_SECRETS_DIR: join(directory, 'no-secrets'),
      AITELIER_TEST_CHILD_CWD: childDirectory,
      AITELIER_TEST_OUTSIDE_CWD: outsideDirectory,
      // Step 24.2b: the DSH host gives every driver a media root; the director then has its own
      // library, media_call and send_user_message's attachments (presented by roles.json).
      AITELIER_MEDIA_ROOT: join(scratch, 'media'),
      // The deployment's data root (goal.mjs goalOverrideFile): without it the director would
      // read the invoking account's ~/.AItelier/director-goal.md, not the default this test pins.
      AITELIER_HOME: join(directory, 'aitelier-home'),
    };
    const launch = () => {
      const child = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: environment });
      child.stdout.on('data', chunk => output += chunk); child.stderr.on('data', chunk => output += chunk);
      return child;
    };
    proc = launch();
    // Wait for the child's OBSERVED PROGRESS, not for the wall clock. Every
    // milestone below is a step this scenario then asserts on, so the wait covers
    // the assertions instead of racing them (the old 35 s deadline stopped at the
    // first four signals and left the second compaction, the post-compaction State
    // and the live history to whatever the host had managed by then - which is how
    // a loaded box turned "still working" into an assertion failure). Only forward
    // signals are listed: the idle director's own turns, activity heartbeats and
    // the periodic idle review advance none of them, so a runtime that stops
    // making progress still reds, after `quietMs` and with the expired watch named.
    const compactions = () => events.filter(e => e.type === 'compaction/end' && !e.data.error).length;
    const injections = () => events.filter(e => e.type === 'user/message' && e.data.source?.kind === stateInjectionSource);
    const booted = await watchProgress({
      what: 'the smoke scenario to complete (native child walks its own checkout, the director compacts twice and re-reads State, the child completion is notified)',
      running: () => proc.exitCode === null,
      failed: () => activity.some(a => a.phase === 'failed'),
      milestones: [
        { name: 'State snapshot read on boot', met: () => contextReads >= 1 },
        { name: 'first native root tool result', met: () => events.some(e => e.type === 'tool/result') },
        { name: 'pipeline tool answered through the call_tool bridge', met: () => events.some(e => e.type === 'tool/result' && JSON.stringify(e.data).includes('fixture_pipeline')) },
        { name: 'native child spawned (live child in activity)', met: () => activity.some(a => a.subagents.length > 0) },
        { name: 'native child ran its own tool loop', met: () => requests.filter(r => r.child && !r.summary).length > 1 },
        { name: 'native child dispatched MCP under its own identity', met: () => dispatches.some(d => d.nested && !d.isError) },
        { name: 'native child shell result published', met: () => events.some(e => e.data?.message?.toolCallId === 'fixture-child-shell') },
        { name: 'native child owned-work calls (open, write, bash, deliver)', met: () => workCalls.length >= 4 },
        { name: 'native child messaged the idle parent', met: () => requests.some(r => !r.child && JSON.stringify(r.options.messages).includes('CHILD_MESSAGE_MARKER')) },
        { name: 'goal history grep answered from before the compaction', met: () => events.some(e => e.type === 'tool/result' && JSON.stringify(e.data).includes('next_after_seq') && JSON.stringify(e.data).includes('goal_round')) },
        { name: 'automatic compaction ended', met: () => compactions() >= 1 },
        { name: 'context-window overflow recovered by a second compaction', met: () => compactions() >= 2 },
        { name: 'fresh State re-injected after a compaction', met: () => injections().length >= 2 },
        { name: 'overflow retry got fresh private State', met: () => injections().some(e => JSON.stringify(e.data).includes('overflow fresh private rule')) },
        { name: 'State re-read after compaction', met: () => contextReads >= 2 },
        { name: 'child completion notified the idle parent', met: () => requests.some(r => !r.child && !r.summary && JSON.stringify(r.options.messages).includes('Native child completed.')) },
        { name: 'parent waited with no live child', met: () => activity.some(a => a.phase === 'waiting' && a.subagents.length === 0) },
        { name: 'native history published live on activity', met: () => activity.some(a => a.event?.type === 'tool/result') },
      ],
    });
    assert.equal(proc.exitCode, null, output);
    // A red names the watch that expired and the last progress it saw, plus the
    // driver's own output - the old "scenario did not finish" named neither.
    assert.ok(booted.done, `${booted.message}\n` + output);
    // The fixture reports the mode it really booted in, so an inherited
    // execution mode fails here instead of corrupting a later filesystem claim.
    assert.ok(requests.length > 0 && requests.every(r => r.host === false),
      'the driver booted in the caller\'s execution mode instead of this test\'s\n' + output);
    assert.ok(activity.some(a => a.subagents.length > 0), 'native child activity missing\n' + output + JSON.stringify({contextReads,activity,requests:requests.map(r=>({summary:r.summary,child:r.child})),events:events.map(e=>e.type),directory}));
    assert.ok(events.some(e => e.type === 'compaction/end' && !e.data.error), 'automatic compaction missing\n' + output + JSON.stringify({requests:requests.map(r=>({summary:r.summary,child:r.child,size:JSON.stringify(r.options).length})),events:events.map(e=>({type:e.type,data:e.type==='compaction/end'?e.data:undefined}))}));
    assert.ok(contextReads >= 2, 'context was not refreshed\n' + output);
    assert.ok(requests.some(r => !r.summary && !r.child && JSON.stringify(r.options).includes('You are the standing director of the alpha project')), 'project director goal missing at startup');
    const after = requests.filter(r => !r.summary && !r.child).slice(2);
    assert.ok(after.some(r => JSON.stringify(r.options.messages).includes('fresh private rule')), 'fresh private note missing\n' + output);
    assert.ok(after.some(r => JSON.stringify(r.options.messages).includes('VERIFIED')), 'fresh node status missing');
    assert.ok(after.some(r => JSON.stringify(r.options).includes('You are the standing director of the alpha project')), 'standing director goal missing after compact');
    assert.equal(await readFile(join(childDirectory, 'worker-proof.txt'), 'utf8'), 'WORKER_SHELL_OK', 'native child could not write in its owned checkout under the parent workspace');
    assert.match(await readFile(join(childDirectory, 'commit-proof.txt'), 'utf8'), /^[0-9a-f]{40}\n$/, 'native child could not commit using its own git metadata');
    await assert.rejects(readFile(join(outsideDirectory, 'outside-probe.txt')), {code:'ENOENT'},
      'the workspace-write child wrote outside its workspace');
    assert.ok(events.some(e => e.data?.message?.toolCallId === 'fixture-child-shell' && JSON.stringify(e.data).includes('OUTSIDE_WRITE_DENIED')), 'child cwd was incorrectly treated as a new write grant');
    assert.ok(events.some(e => e.type === 'tool/result' && JSON.stringify(e.data).includes('next_after_seq') && JSON.stringify(e.data).includes('goal_round')), 'precompact goal history grep missing\n' + output);
    assert.ok(activity.some(a => a.phase === 'waiting' && a.subagents.length > 0), 'parent never waited while the native child was active');
    assert.ok(activity.some(a => a.phase === 'waiting' && a.subagents.length === 0), output);
    assertInjectionCadence(events);
    assert.ok(events.filter(e => e.type === 'compaction/end' && !e.data.error).length >= 2, 'pressure and overflow recovery were not both exercised');
    assert.ok(events.some(e => e.type === 'user/message' && e.data.source?.kind === stateInjectionSource && JSON.stringify(e.data).includes('overflow fresh private rule')), 'overflow retry did not get fresh State');
    const created = events.filter(e => e.type === 'goal/change' && e.data.operation === 'create');
    assert.equal(created.length, 1, 'bootstrap must create exactly one native goal');
    assert.match(created[0].data.goal.objective, /standing director/);
    assert.equal(events.filter(e => e.type === 'user/message' && e.data.source?.kind === 'goal').length, 1,
      'idle director immediately spun another native goal round');
    assert.ok(!events.some(e=>e.type==='user/message'&&e.data.source?.kind==='user'), 'bootstrap manufactured a human input');
    const rootRequests=requests.filter(r=>!r.child&&!r.summary&&r.options.tools?.length);
    assert.match(JSON.stringify(rootRequests[0].options.messages), /<goal_round>/,
      'a pending project inbox displaced the initial native goal round');
    assert.ok(rootRequests.some(r=>JSON.stringify(r.options.messages).includes('BOOT_PROJECT_INBOX')),
      'native goal bootstrap lost the pending project inbox\n'+output);
    assert.ok(rootRequests.every(r=>JSON.stringify(r.options).includes('Native DSH driver goal (') && JSON.stringify(r.options).includes('fixture driver skill')),
      'goal or operating protocol disappeared after compact/overflow');
    assert.ok(!requests.filter(r=>r.child&&!r.summary).some(r=>JSON.stringify(r.options).includes('Native DSH driver goal (')),
      'native child inherited the director goal');
    const workerRequests = requests.filter(r=>r.child&&!r.summary);
    assert.ok(workerRequests.length > 1, 'worker tool loop was not exercised');
    assert.ok(workerRequests.every(r=>r.options.provider==='fixture'&&r.options.model==='worker'),
      'native child inherited the director model instead of worker');
    assert.ok(rootRequests.every(r=>r.options.model==='fixture-model'), 'worker selection changed the director model');
    assert.deepEqual(workCalls.map(c => c.action), ['open', 'write', 'bash', 'deliver']);
    assert.ok(workCalls.every(c => c.session_id && c.session_id !== 'fixture-root'), 'child work used the root session identity');
    assert.equal(new Set(workCalls.map(c => c.session_id)).size, 1);
    assert.ok(!activity.some(a => a.phase === 'failed'), JSON.stringify(activity) + output);
    const tools = requests.find(r => r.options.tools?.some(t => t.name === 'state_read')).options.tools.map(t => t.name);
    for (const hidden of ['state_graph_read', 'wait_for_run', 'wait_for_driver_inbox']) assert.ok(!tools.includes('mcp__aitelier__' + hidden));
    assert.ok(tools.includes('search_tools') && tools.includes('call_tool'));
    assert.ok(!tools.includes('wait'), 'manual wait tool is still exposed');
    // Tiers: the director's requests carry exactly one MCP schema (its most-used
    // write), a child's none; nobody gets a deferred built-in or a switched-off one,
    // and every listed tool is on the presented list.
    const listed = requests.filter(r=>!r.summary && r.options.tools?.length);
    for (const r of listed) {
      const names = r.options.tools.map(t => t.name);
      assert.deepEqual(names.filter(n => n.startsWith('mcp__')), r.child ? [] : ['mcp__aitelier__state_graph_write'],
        (r.child ? 'child' : 'root') + ' MCP schemas: ' + names.join(','));
      for (const gone of ['subagent_fork', 'workflow', 'exit_plan_mode', 'todo_write', 'glob', 'web_fetch', 'web_search',
        'interrupt_agent', 'team_task_create', 'wait_agent', 'create_goal', 'get_goal', 'update_goal', 'skill', 'working_directory', 'list_mcp_resources'])
        assert.ok(!names.includes(gone), gone + ' is still listed');
      // Equality, not intersection (D1/MF7): a presented name the role never
      // registered is printed, so a misspelling or a missing plugin reds.
      const role = r.child ? effective.worker : effective.director;
      assert.deepEqual(names.filter(n => !role.presented.includes(n)), [], 'unlisted tool presented');
      // The fixture runs no dev-mcp server, so the director's presented dev-mcp tools are absent here.
      assert.deepEqual(role.presented.filter(n => !names.includes(n) && !n.startsWith('mcp__devmcp__')), [],
        (r.child ? 'worker' : 'director') + ' presented names missing from the request');
      if (r.child) for (const name of ['subagent', 'workflow', 'todo_plan']) assert.ok(!names.includes(name), 'child request lists ' + name);
    }
    assert.ok(listed.some(r => !r.child) && listed.some(r => r.child), 'tiers were not observed for both root and child');
    // Step 24.2b (7.8.12a "导演给业主发媒体" item 1): the director's send_user_message, as the pinned
    // DSH sends it to the model, has `attachments` (absolute paths) and the one sentence about them.
    const userMessage = listed.find(r => !r.child && r.options.tools.some(t => t.name === 'send_user_message'))
      .options.tools.find(t => t.name === 'send_user_message');
    assert.ok(userMessage.description.endsWith(DIRECTOR_ATTACHMENTS_SENTENCE), userMessage.description);
    assert.deepEqual(userMessage.parameters.properties?.attachments, { type: 'array', items: { type: 'string' } }, JSON.stringify(userMessage.parameters));
    assert.ok(!userMessage.parameters.required?.includes('attachments'), 'attachments is optional');
    for (const child of [false,true]) {
      const relevant = requests.filter(r=>r.child===child && !r.summary);
      assert.ok(relevant.some(r=>JSON.stringify(r.options).includes('agentmcp image')), 'root or child did not receive tool-search usage instructions');
      assert.ok(relevant.some(r=>r.options.messages.some(m=>m.role==='tool' && m.content.some(b=>b.type==='text' && b.text.includes('"parameters"') && b.text.includes('mcp__aitelier__list_pipelines')))), 'search did not return the full matching schema');
      assert.ok(dispatches.some(d=>(d.session_id!=='fixture-root')===child && d.nested && !d.isError), 'MCP dispatch used the wrong caller');
    }
    assert.ok(requests.some(r => !r.child && JSON.stringify(r.options.messages).includes('CHILD_MESSAGE_MARKER')), 'native child messaging missing');
    assert.ok(requests.some(r=>!r.child&&!r.summary&&JSON.stringify(r.options.messages).includes('Native child completed.')),'worker completion did not notify the idle parent');
    assert.ok(events.some(e => e.type === 'tool/result' && e.data.message.toolCallId === 'fixture-child-shell' && !e.data.message.isError && JSON.stringify(e.data.message.content).includes('WORKER_SHELL_OK')), 'native worker shell failed\n' + JSON.stringify(events.filter(e => e.data?.message?.toolCallId === 'fixture-child-shell')));
    assert.ok(events.some(e => e.type === 'tool/result' && JSON.stringify(e.data).includes('fixture_pipeline')), 'pipeline bridge missing');
    const before = requests.length;
    assert.ok(activity.some(a => a.event?.type === 'tool/result'), 'native history events were not published live');
    proc.kill('SIGTERM'); await once(proc, 'exit');
    const archive = await readHistory(join(directory, 'home/sessions'), 'fixture-root', { limit: 100 });
    assert.ok(archive.entries.some(e => e.text.includes('HISTORY_BEFORE_COMPACT_ANCHOR')), 'precompact history lost');
    assert.ok(archive.entries.some(e => e.type === 'compaction/end'));
    assert.ok(archive.entries.every(e => e.timestamp > 0));
    const older = await readHistory(join(directory, 'home/sessions'), 'fixture-root', { before_seq: archive.entries.at(-1).seq, limit: 2 });
    // The tail reader (frames from the end) answers exactly what the whole-log read answers.
    assert.deepEqual(archive, await fullReadHistory(join(directory, 'home/sessions'), 'fixture-root', { limit: 100 }));
    assert.deepEqual(older, await fullReadHistory(join(directory, 'home/sessions'), 'fixture-root', { before_seq: archive.entries.at(-1).seq, limit: 2 }));
    for (const before_seq of [1, 5, archive.entries[0].seq, archive.entries.at(-1).seq + 1])
      assert.deepEqual(await readHistory(join(directory, 'home/sessions'), 'fixture-root', { before_seq, limit: 3 }),
        await fullReadHistory(join(directory, 'home/sessions'), 'fixture-root', { before_seq, limit: 3 }), 'page before ' + before_seq);
    assert.equal(older.entries.length, 2);
    assert.ok(older.entries.at(-1).seq < archive.entries.at(-1).seq);
    // Migrate this exact persisted workspace-write session, not a fresh root.
    // The host mode is chosen here, on top of the stripped caller environment.
    environment.AITELIER_DSH_EXECUTION = 'host';
    environment.DSH_PERMISSION_MODE = 'danger-full-access';
    proc = launch();
    // The resumed session is watched the same way: its own forward milestones
    // bound the wait, so a host-mode child that is merely slow is not indicted by
    // a 20 s wall budget, while one that never gets the outside write still reds.
    const resumedFrom = events.length;
    const resumedProgress = await watchProgress({
      what: 'the resumed host-mode session to rearm its goal and drive its native child to the outside-write proof',
      running: () => proc.exitCode === null,
      failed: () => activity.some(a => a.phase === 'failed'),
      milestones: [
        { name: 'resumed driver served a host turn', met: () => requests.slice(before).some(r => r.host && !r.summary && r.options.tools?.length) },
        { name: 'persisted goal was rearmed, not recreated', met: () => events.slice(resumedFrom).some(e => e.type === 'goal/change' && e.data.operation === 'resume') },
        { name: 'root host shell result published', met: () => events.slice(resumedFrom).some(e => e.data?.message?.toolCallId === 'fixture-root-host-shell') },
        { name: 'resumed child ran its own tool loop', met: () => requests.slice(before).filter(r => r.child && !r.summary).length > 1 },
        { name: 'resumed child allowed the outside write', met: () => events.slice(resumedFrom).some(e => e.data?.message?.toolCallId === 'fixture-child-shell' && JSON.stringify(e.data).includes('OUTSIDE_WRITE_ALLOWED')) },
      ],
    });
    assert.equal(proc.exitCode, null, output);
    assert.ok(resumedProgress.done, `${resumedProgress.message}\n` + output);
    const resumed = requests.slice(before).find(r => r.host && !r.summary && r.options.tools?.some(t => t.name === 'state_read'));
    assert.ok(resumed, 'persisted driver did not resume\n' + output);
    assert.match(JSON.stringify(resumed.options.messages), /earlier details can be searched/);
    assert.match(JSON.stringify(resumed.options), /You are the standing director of the alpha project/);
    assert.equal(events.filter(e=>e.type==='goal/change'&&e.data.operation==='create').length,1,'restart replaced the persisted goal');
    const rearmed=events.find(e=>e.type==='goal/change'&&e.data.operation==='resume');
    assert.equal(rearmed?.data.goal.id,created[0].data.goal.id,'active goal was not rearmed after restart');
    // The driver's own requests never carry the obsolete bridge (the registry
    // decides them). A compaction summary may replay the recorded envelope as cache
    // prefix; the runtime no longer rewrites that record (see runtime.mjs).
    assert.ok(requests.slice(before).filter(r => !r.summary && r.options.tools?.length)
      .every(r => !r.options.tools.some(t => t.name === 'project_work')), 'host kept obsolete coding bridge\n'
      + JSON.stringify(requests.slice(before).map(r => ({ summary: r.summary, child: r.child, host: r.host,
        tools: r.options.tools?.length, codingBridge: r.options.tools?.some(t => t.name === 'project_work') }))));
    assert.equal(await readFile(join(outsideDirectory, 'root-host-proof.txt'), 'utf8'), 'ROOT_HOST_OK');
    assert.equal(await readFile(join(outsideDirectory, 'outside-probe.txt'), 'utf8'), 'allowed');
    assert.match(await readFile(join(outsideDirectory, 'host-git-proof.txt'), 'utf8'), /^[0-9a-f]{40}\n$/);
    if (process.env.AITELIER_TEST_DOCKER) assert.match(await readFile(join(outsideDirectory, 'docker-proof.txt'), 'utf8'), /^\d+\./);
    const childRequest = requests.slice(before).find(r => r.host && r.child && r.options.tools?.some(t=>t.name==='bash'));
    assert.match(JSON.stringify(childRequest.options), /danger-full-access/);
    assert.doesNotMatch(JSON.stringify(childRequest.options), /Current DSH file policy: workspace-write/);
    // A THIRD boot must load what the second one persisted. The mode change above
    // is exactly the case that once made the runtime append a request/header
    // outside an open turn at boot, which DSH accepted then and refused to load on
    // the next start (both production drivers, 2026-11-15 00:39Z).
    proc.kill('SIGTERM'); await once(proc, 'exit');
    assertRegistered(registered, false); assertRegistered(registered, true);
    const third = requests.length;
    proc = launch();
    const deadline = Date.now() + 60000;
    while (Date.now() < deadline && proc.exitCode === null && !/SessionPersistenceCorruptionError|stored log is corrupt/.test(output)
      && !requests.slice(third).some(r => !r.summary && r.options.tools?.length)) await new Promise(resolve => setTimeout(resolve, 100));
    assert.doesNotMatch(output, /SessionPersistenceCorruptionError|stored log is corrupt/, 'the third boot could not load the session the second persisted\n' + output.slice(-2000));
    assert.equal(proc.exitCode, null, output.slice(-2000));
    assert.ok(requests.slice(third).some(r => !r.summary && r.options.tools?.length), 'the third boot never served a turn\n' + output.slice(-2000));
    // Request-body recording for the dsh-director split (plugin design, D5): every
    // model request of the three boots, as the provider received it. Off unless asked.
    if (process.env.DSH_DIRECTOR_RECORD_DIR) await writeFile(join(process.env.DSH_DIRECTOR_RECORD_DIR, 'smoke-requests.json'),
      JSON.stringify({ scratch, boots: [requests.slice(0, before), requests.slice(before, third), requests.slice(third)] }));
  } finally {
    if (proc && proc.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); }
    for (const response of [...parked, ...childWaits]) response.destroy();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    if (!process.env.DSH_TEST_KEEP) await rm(scratch, { recursive: true, force: true });
  }
});

// This scenario is bounded by the progress it observes, not by the clock either
// (see progress.mjs): the waits below watch the signals the child itself
// produces - the activity phases it posts, the completions that reach this
// server, the inbox cursor it persists - so a loaded host cannot red a runtime
// that is still moving, while a runtime whose watched progress stops (or one
// that dies) still reds, naming the milestone that never arrived. There is
// deliberately no harness timeout: a second wall budget over the whole scenario
// would re-create exactly the hazard the watches remove.
test('real pinned DSH default host adapter calls the authenticated completion bridge', async (t) => {
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  const directory = await mkdtemp(join(tmpdir(), 'dsh-host-model-'));
  const here = dirname(fileURLToPath(import.meta.url));
  const completions = [], activity = [];
  let output = '', proc, inboxWait, replied = false, call = 0, heldCompletion, waitRequests = 0, failNext = false;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    const send = value => { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(value)); };
    if (req.url === '/api/drivers/me') return send({ driver_id: 'host-fixture' });
    if (req.url === '/api/state/schema') return send({ operations: {} });
    if (req.url.endsWith('/context')) return send({ nodes: [], project_note: {}, private_note: {}, event_seq: 1 });
    if (req.url.endsWith('/activity')) { activity.push(body); return send({ ok: true }); }
    if (req.url.endsWith('/heartbeat')) return send({ ok: true });
    if (req.url.endsWith('/list_director_messages')) return send({ items: [] });
    if (req.url.endsWith('/wait_for_state_change')) {
      assert.equal(body.timeout_seconds, 240);
      if (++waitRequests === 1) { res.destroy(); return; }
      if (waitRequests === 2) return send({timed_out:true,next_after:1,next_inbox_after:0});
      inboxWait = res; return;
    }
    if (req.url.endsWith('/completion')) {
      assert.equal(req.headers['x-aitelier-driver-token'], 'fixture-only');
      completions.push(body);
      if(failNext){failNext=false;res.statusCode=400;return send({detail:'fixture completion failure'});}
      const hasDriver = body.tools?.some(t => t.function.name === 'state_read');
      assert.ok(!body.tools?.some(t=>t.function.name==='wait'),'manual wait schema leaked');
      const human = hasDriver && JSON.stringify(body.messages).includes('HUMAN_MESSAGE_MARKER');
      const second = hasDriver && JSON.stringify(body.messages).includes('HUMAN_SECOND_MESSAGE');
      const issue = hasDriver && JSON.stringify(body.messages).includes('ISSUE_NOTIFICATION_MARKER');
      const recovered = hasDriver && JSON.stringify(body.messages).includes('RECOVERY_NOTIFICATION_MARKER');
      if (human) replied = true;
      const reply = { text: recovered ? 'RECOVERED_REPLY_MARKER' : issue ? 'ISSUE_HANDLED_MARKER' : second ? 'HUMAN_SECOND_REPLY' : human ? 'HUMAN_REPLY_MARKER' : hasDriver ? 'Idle director.' : 'Fixture title', reasoning_content: 'ready', truncated: false,
        tool_calls: [],
        usage: { prompt_tokens: 100, completion_tokens: 10 } };
      if (human && !second) { heldCompletion = () => send(reply); return; }
      return send(reply);
    }
    res.statusCode = 404; send({ error: req.url });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    await writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([{ id: 'hmr', disabled: true }, { insert: [{ id: 'director', name: join(here, '../dsh-director/index.mjs') }, { id: 'driver', name: join(here, 'runtime.mjs') }] }]));
    const token = join(directory, 'token'); await writeFile(token, 'fixture-only', { mode: 0o600 });
    proc = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: { ...withoutHostWiring(process.env),
      DSH_HOME: join(directory, 'home'), AITELIER_DSH_ENTRY: entry, AITELIER_DRIVER_TOKEN_FILE: token,
      AITELIER_DRIVER_ID: 'host-fixture', AITELIER_DSH_PROJECT: 'alpha', AITELIER_DSH_SESSION: 'host-root',
      AITELIER_DSH_PROVIDER: 'aitelier', AITELIER_DSH_MODEL: 'driver', AITELIER_URL: `http://127.0.0.1:${server.address().port}`,
      AITELIER_DSH_STATE_DIR: directory, AITELIER_SECRETS_DIR: join(directory, 'absent'), AITELIER_HOME: join(directory, 'aitelier-home'),
    } });
    proc.stdout.on('data', c => output += c); proc.stderr.on('data', c => output += c);
    // The watched signals, all of them the child's own: the activity phases it
    // posts, the completions that reach this server, the cursor it persists for
    // itself. A model failure is a MILESTONE in this scenario (the fixture fails
    // one completion on purpose), so `failed` is deliberately never passed - a
    // reported failure must not cut a watch short.
    const watch = (what, milestones) => watchProgress({ what, milestones, running: () => proc.exitCode === null });
    const says = text => activity.some(a => a.event?.text.includes(text));
    const connectionErrorAt = () => activity.findIndex(a => a.error?.includes('AItelier event subscription: fetch failed'));
    const driverTurns = () => completions.filter(c => c.tools?.some(t => t.function.name === 'state_read')).length;
    const persistedInbox = () => { try { return JSON.parse(readFileSync(join(directory, 'cursor.json'), 'utf8')).inboxAfter; } catch { return null; } };
    // A red names the milestone that never arrived, the last progress observed,
    // and what the driver itself printed - never merely how long it waited.
    const red = watched => `${watched.message}\n` + output + JSON.stringify(activity.slice(-6));

    const booted = await watch('the host adapter to boot onto the completion bridge and arm its subscription', [
      { name: 'the driver reported itself waiting on activity', met: () => activity.some(a => a.phase === 'waiting') },
      { name: 'the root model call carried the driver toolset', met: () => completions.some(c => c.session_id === 'host-root' && c.tools?.some(t => t.function.name === 'state_read')) },
      { name: 'the dropped subscription was diagnosed', met: () => connectionErrorAt() >= 0 },
      { name: 'a successful empty subscription reply cleared the connection error', met: () => connectionErrorAt() >= 0 && activity.slice(connectionErrorAt() + 1).some(a => !a.error && a.phase === 'waiting') },
      { name: 'the runtime parked its combined State and inbox wait', met: () => Boolean(inboxWait) },
    ]);
    // A red names the watch that expired and the last progress it saw, so a
    // child that DIED says that rather than only printing its output.
    assert.ok(booted.done, red(booted));
    assert.equal(proc.exitCode, null, output);
    assert.ok(completions.filter(c => c.session_id === 'host-root').every(c => c.reasoning_effort === 'max'), 'root completions must ask for max: ' + JSON.stringify(completions.map(c => [c.session_id, c.reasoning_effort])));
    // Not a bound on progress: a quiescence window, so an idle active goal that
    // WOULD have spun an immediate continuation has the chance to do it.
    await new Promise(resolve => setTimeout(resolve, 400));
    assert.equal(driverTurns(), 1, 'idle active goal must not generate an immediate continuation');
    assert.ok(inboxWait, 'combined runtime wait missing');
    const firstWait = inboxWait;
    inboxWait.setHeader('content-type', 'application/json');
    inboxWait.end(JSON.stringify({timed_out: false, next_after: 1, next_inbox_after: 1,
      driver_inbox: [{body: 'HUMAN_MESSAGE_MARKER', status: 'unread'}]}));
    // Two signals, both inside the runtime: the human turn reached the model, and
    // the subscription was re-armed WHILE that completion is still held. The 4 s
    // clock that used to bound this expired on a loaded host doing exactly this.
    const heldOpen = await watch('the held human turn to re-arm the subscription while its completion is in flight', [
      { name: 'the human message reached the model and its reply was held', met: () => Boolean(heldCompletion) },
      { name: 'the runtime re-armed its combined wait during the held completion', met: () => inboxWait !== firstWait },
    ]);
    assert.ok(heldOpen.done, red(heldOpen));
    assert.equal(proc.exitCode, null, output);
    inboxWait.setHeader('content-type', 'application/json');
    inboxWait.end(JSON.stringify({timed_out: false, next_after: 1, next_inbox_after: 2,
      driver_inbox: [{body: 'HUMAN_SECOND_MESSAGE', status: 'unread'}]}));
    // The runtime persists the queued message for itself before it can act on it;
    // that persisted cursor is the signal, not a 4 s poll window.
    const persisted = await watch('the busy-time inbox message to be persisted during the active generation', [
      { name: 'the runtime persisted the queued inbox message in its cursor', met: () => persistedInbox() >= 2 },
    ]);
    assert.ok(persisted.done, red(persisted));
    heldCompletion();
    const consumed = await watch('the queued busy-time message to be consumed on the next step', [
      { name: 'the first human reply landed on activity', met: () => says('HUMAN_REPLY_MARKER') },
      { name: 'the busy-time message was consumed on the next step', met: () => says('HUMAN_SECOND_REPLY') },
    ]);
    assert.ok(consumed.done, red(consumed));
    assert.ok(replied, 'inbox message never reached the native model');
    // Quiescence window again, never a bound: it exists so a model turn the
    // runtime should NOT have taken has time to show up in the count below.
    await new Promise(resolve => setTimeout(resolve, 400));
    assert.equal(driverTurns(), 3, 'ordinary transport timeouts caused extra model turns');
    // A new project issue wakes an agent that has ALREADY finished its turn.
    const issueWait = inboxWait;
    issueWait.setHeader('content-type', 'application/json');
    issueWait.end(JSON.stringify({timed_out:false,next_after:2,next_inbox_after:2,
      events:[{seq:2,project_id:'alpha',event_type:'issue_reported',payload:{issue_id:'iss-new',kind:'defect',title:'ISSUE_NOTIFICATION_MARKER'}}]}));
    const woken = await watch('a project issue to wake the finished driver', [
      { name: 'the issue notification produced a handled reply', met: () => says('ISSUE_HANDLED_MARKER') },
    ]);
    assert.ok(woken.done, red(woken));
    assert.equal(proc.exitCode, null, output);
    await new Promise(resolve=>setTimeout(resolve,100));
    assert.equal(driverTurns(), 4, 'issue notification caused an idle spin');
    const stateEvents = activity.filter(a => a.event?.type === 'user/message' && JSON.parse(a.event.text).source?.kind === stateInjectionSource);
    assert.equal(stateEvents.length, 1, 'ordinary inbox messages duplicated the initial State snapshot');
    assert.ok(!activity.some(a => a.phase === 'failed'), JSON.stringify(activity));
    // Model failures must stay visible across successful empty subscription
    // replies, then recover when a later notification starts a successful turn.
    failNext=true;
    inboxWait.setHeader('content-type','application/json');
    inboxWait.end(JSON.stringify({timed_out:false,next_after:3,next_inbox_after:2,
      events:[{seq:3,event_type:'node_revised',payload:{reason:'trigger one failed completion'}}]}));
    const reported = await watch('the failed completion to be reported instead of hidden', [
      { name: 'the runtime reported the model failure on activity', met: () => activity.some(a => a.phase === 'failed' && a.error?.includes('fixture completion failure')) },
    ]);
    assert.ok(reported.done, red(reported));
    await new Promise(resolve=>setTimeout(resolve,100));
    assert.equal(activity.at(-1).phase,'failed','idle event hid a model failure');
    const oldWait=inboxWait;
    oldWait.setHeader('content-type','application/json');oldWait.end(JSON.stringify({timed_out:true,next_after:3,next_inbox_after:2}));
    const rearmed = await watch('the runtime to re-arm after an empty subscription reply', [
      { name: 'an empty subscription reply re-armed the combined wait', met: () => inboxWait !== oldWait },
    ]);
    assert.ok(rearmed.done, red(rearmed));
    assert.equal(activity.at(-1).phase,'failed','an empty subscription reply hid the model failure');
    inboxWait.setHeader('content-type','application/json');
    inboxWait.end(JSON.stringify({timed_out:false,next_after:4,next_inbox_after:2,
      events:[{seq:4,event_type:'issue_reported',payload:{issue_id:'iss-recover',title:'RECOVERY_NOTIFICATION_MARKER'}}]}));
    const recovered = await watch('a later notification to recover the idle failed agent', [
      { name: 'the recovery notification produced a reply from the previously failed agent', met: () => says('RECOVERED_REPLY_MARKER') },
    ]);
    assert.ok(recovered.done, red(recovered));
    await new Promise(resolve=>setTimeout(resolve,100));
    assert.ok(activity.some(a=>a.phase==='running'&&a.error?.includes('fixture completion failure')),'retry was not shown as running with its previous failure');
    assert.equal(activity.at(-1).phase,'waiting');assert.equal(activity.at(-1).error,'');
    // The bridge bodies (model route, reasoning effort, tools) for the same D5 recording.
    if (process.env.DSH_DIRECTOR_RECORD_DIR) await writeFile(join(process.env.DSH_DIRECTOR_RECORD_DIR, 'bridge-completions.json'),
      JSON.stringify({ scratch: directory, completions, activity }));
  } finally {
    if (proc?.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); }
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
});

// Step 24.2b (design-steward 7.8.12a "路线能力"; 7.8.18 适配器与插件): the real pinned DSH, the
// real host adapter and its file tool. DSH's read_image asks the adapter's resolveModel, whose
// inputModalities is the intersection of the backend's route-input {root, child}: a root route
// that takes images under a text-only child route refuses read_image; both image routes let it
// through, and the next completion carries the picture as image_url.
const ONE_PIXEL_PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==';

async function readImageThroughRoutes(t, routes) {
  const entry = await measuredEntryForTest(t);
  if (!entry) return null;
  const directory = await mkdtemp(join(tmpdir(), 'dsh-route-input-'));
  const here = dirname(fileURLToPath(import.meta.url));
  const picture = join(directory, 'shot.png');
  await writeFile(picture, Buffer.from(ONE_PIXEL_PNG, 'base64'));
  const completions = [], routeReads = [], parked = [];
  let output = '', proc;
  const server = createServer(async (req, res) => {
    const chunks = []; for await (const chunk of req) chunks.push(chunk);
    const body = chunks.length ? JSON.parse(Buffer.concat(chunks)) : {};
    const send = value => { res.setHeader('content-type', 'application/json'); res.end(JSON.stringify(value)); };
    if (req.url === '/api/drivers/me') return send({ driver_id: 'route-fixture' });
    if (req.url === '/api/state/schema') return send({ operations: {} });
    if (req.url === '/api/dsh-drivers/alpha/route-input') {
      routeReads.push({ method: req.method, token: req.headers['x-aitelier-driver-token'] });
      return send(routes);
    }
    if (req.url.endsWith('/context')) return send({ nodes: [], project_note: {}, private_note: {}, event_seq: 1 });
    if (req.url.endsWith('/activity') || req.url.endsWith('/heartbeat')) return send({ ok: true });
    if (req.url.endsWith('/list_director_messages')) return send({ items: [] });
    if (req.url.endsWith('/wait_for_state_change')) { parked.push(res); return; }
    if (req.url.endsWith('/completion')) {
      completions.push(body);
      const root = body.tools?.some(tool => tool.function.name === 'state_read');
      const answered = body.messages.some(message => message.role === 'tool' && message.tool_call_id === 'img-call');
      const usage = { prompt_tokens: 100, completion_tokens: 10 };
      if (root && !answered) return send({ text: '', reasoning_content: 'look', truncated: false, usage,
        tool_calls: [{ id: 'img-call', function: { name: 'read_image', arguments: JSON.stringify({ file_path: picture }) } }] });
      return send({ text: root ? 'Idle director.' : 'Fixture title', reasoning_content: '', truncated: false, tool_calls: [], usage });
    }
    res.statusCode = 404; send({ error: req.url });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  try {
    const profile = join(directory, 'home/profiles/driver'); await mkdir(profile, { recursive: true });
    await writeFile(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base'] } } }));
    await writeFile(join(profile, 'cordis.patch.yml'), JSON.stringify([{ id: 'hmr', disabled: true }, { insert: [{ id: 'director', name: join(here, '../dsh-director/index.mjs') }, { id: 'driver', name: join(here, 'runtime.mjs') }] }]));
    const token = join(directory, 'token'); await writeFile(token, 'fixture-only', { mode: 0o600 });
    proc = spawn(process.execPath, [entry, '--profile', 'driver'], { cwd: directory, env: { ...withoutHostWiring(process.env),
      DSH_HOME: join(directory, 'home'), AITELIER_DSH_ENTRY: entry, AITELIER_DRIVER_TOKEN_FILE: token,
      AITELIER_DRIVER_ID: 'route-fixture', AITELIER_DSH_PROJECT: 'alpha', AITELIER_DSH_SESSION: 'route-root',
      AITELIER_DSH_PROVIDER: 'aitelier', AITELIER_DSH_MODEL: 'driver', AITELIER_URL: `http://127.0.0.1:${server.address().port}`,
      AITELIER_DSH_STATE_DIR: directory, AITELIER_SECRETS_DIR: join(directory, 'absent'), AITELIER_HOME: join(directory, 'aitelier-home'),
    } });
    proc.stdout.on('data', c => output += c); proc.stderr.on('data', c => output += c);
    const toolMessage = () => completions.map(c => c.messages.find(m => m.role === 'tool' && m.tool_call_id === 'img-call')).find(Boolean);
    const watched = await watchProgress({ what: 'the director to call read_image and send its result back', running: () => proc.exitCode === null, milestones: [
      { name: 'the root completion offered read_image', met: () => completions.some(c => c.tools?.some(tool => tool.function.name === 'read_image')) },
      { name: 'the read_image result reached the next completion', met: () => Boolean(toolMessage()) },
    ] });
    assert.ok(watched.done, `${watched.message}\n${output}`);
    return { tool: toolMessage(), completions, routeReads, output };
  } finally {
    if (proc?.exitCode === null) { proc.kill('SIGTERM'); await once(proc, 'exit'); }
    for (const response of parked) response.destroy();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    await rm(directory, { recursive: true, force: true });
  }
}

test('real pinned DSH: read_image is refused when the child route is text-only, even though the root route takes images', async (t) => {
  const seen = await readImageThroughRoutes(t, { root: ['text', 'image'], child: ['text'] });
  if (!seen) return;
  const text = JSON.stringify(seen.tool.content);
  assert.match(text, /does not declare image input/, 'the file tool refused the call: ' + text);
  assert.ok(!seen.completions.some(c => JSON.stringify(c.messages).includes('image_url')), 'no image reached the provider');
  assert.ok(seen.routeReads.length >= 1 && seen.routeReads.every(r => r.method === 'GET' && r.token === 'fixture-only'),
    'route-input was read with the driver token: ' + JSON.stringify(seen.routeReads));
});

test('real pinned DSH: a table with no `_input` (measured: false) keeps read_image as before 24.2b', async (t) => {
  const seen = await readImageThroughRoutes(t, { root: ['text'], child: ['text'], measured: false });
  if (!seen) return;
  assert.ok(Array.isArray(seen.tool.content) && seen.tool.content.some(part => part.type === 'image_url'),
    'not refused, and the picture went out as image_url: ' + JSON.stringify(seen.tool.content).slice(0, 600));
});

test('real pinned DSH: with image routes for root and child, read_image succeeds and the next completion carries image_url', async (t) => {
  const seen = await readImageThroughRoutes(t, { root: ['text', 'image'], child: ['text', 'image'] });
  if (!seen) return;
  assert.ok(Array.isArray(seen.tool.content) && seen.tool.content.some(part => part.type === 'image_url'
    && part.image_url.url.startsWith('data:image/png;base64,')), 'the picture went out as image_url: ' + JSON.stringify(seen.tool.content).slice(0, 600));
});
