/** Loading refuses a host that cannot work, naming every problem (design §9 MF3/MF4). */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { validateHost, OPTIONAL_OPS } from '../lib/host.mjs';
import { mkdtempSync, writeFileSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { wakeEventMessage, hostNotify } from '../index.mjs';
import { dormancyRefusal, settledAttempts, todoSummary, unfinishedWithoutChild } from '../lib/core.mjs';
import { Outbox } from '../lib/outbox.mjs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// A real role table with its two prompts, so the rolesFile check has something to accept.
const tableDir = mkdtempSync(join(tmpdir(), 'dsh-director-roles-'));
const role = (route, prompt) => ({ route, reasoning_effort: 'high', compaction: { thresholdRatio: 0.5 }, prompt, presented: ['bash'], forbidden: [] });
writeFileSync(join(tableDir, 'roles.json'), JSON.stringify({ version: 1, director: role('director', 'director.md'), worker: role('worker', 'worker.md') }));
writeFileSync(join(tableDir, 'director.md'), 'director'); writeFileSync(join(tableDir, 'worker.md'), 'worker');

const good = () => ({ version: '1.2.0', capabilities: ['progress'], progress: () => {},
  config: { sessionId: 's', provider: 'p', model: 'm', stateDir: '/tmp/x', dshEntry: '/x/dsh', rolesFile: join(tableDir, 'roles.json'),
    todo: { module: 'dsh_todo', stateDirEnv: 'DSH_TODO_STATE_DIR' } },
  context: async () => '', events: async () => ({ stop() {} }) });

test('a complete host loads; any 1.x version is accepted', () => {
  assert.ok(validateHost(good()));
  assert.ok(validateHost({ ...good(), version: '1.0.0' }));
});

test('a root continued in new sessions: previousSessions and rotateBytes need sessionsRoot, and are checked', () => {
  const withConfig = extra => ({ ...good(), config: { ...good().config, ...extra } });
  assert.ok(validateHost(withConfig({ previousSessions: ['s-1'], sessionsRoot: '/home/sessions', rotateBytes: 134217728 })));
  assert.throws(() => validateHost(withConfig({ previousSessions: ['s-1'] })), /sessionsRoot is required with previousSessions/);
  assert.throws(() => validateHost(withConfig({ previousSessions: ['s-1', ''], sessionsRoot: '/s' })), /previousSessions must be a list of session ids/);
  for (const rotateBytes of [0, -1, 1.5, '128', NaN])
    assert.throws(() => validateHost(withConfig({ sessionsRoot: '/s', rotateBytes })), /rotateBytes must be a positive integer/, String(rotateBytes));
  assert.throws(() => validateHost(withConfig({ rotateBytes: 1 })), /rotateBytes must be a positive integer, with sessionsRoot/);
});

test('no host at all is refused, not run empty', () => {
  assert.throws(() => validateHost(undefined), /directorHost missing/);
});

test('every problem is named in one refusal, never degraded to an empty host', () => {
  const host = { ...good(), version: '0.9.0', context: undefined, capabilities: ['progress', 'heldWork', 'telepathy'],
    workState: async () => 'unknown', config: { ...good().config, model: '', todo: { module: 'dsh_todo' } } };
  assert.throws(() => validateHost(host), error => {
    for (const part of ['expected directorHost ^1, host declares 0.9.0', 'missing required op: context', 'missing config: model',
      'missing config: todo.stateDirEnv', 'capability declared but not implemented: heldWork', 'unknown capability: telepathy',
      'implemented but not declared: workState']) assert.ok(error.message.includes(part), `${part} not named in: ${error.message}`);
    return true;
  });
});

test('the effective role table is validated: adapter extras are allowed, anything else is refused', async () => {
  const { validateEffectiveRoles } = await import('../lib/roles.mjs');
  const role = (route, prompt) => ({ route, reasoning_effort: 'high', compaction: { thresholdRatio: 0.5 }, prompt, presented: ['bash'], forbidden: [] });
  const table = { version: 1, director: role('director', 'director.md'), worker: role('worker', 'worker.md') };
  const extended = { ...table, worker: { ...table.worker, allowed_actions: { write_tool: ['report'] }, notes: { write_tool: 'why' } } };
  assert.equal(validateEffectiveRoles(extended), extended);
  assert.throws(() => validateEffectiveRoles({ ...table, worker: { ...table.worker, allowed_actions: { write_tool: 'report' } } }), /allowed_actions/);
  assert.throws(() => validateEffectiveRoles({ ...table, director: { ...table.director, presented: 'bash' } }), /presented/);
  assert.throws(() => validateEffectiveRoles(Promise.resolve(table)), /role|object|missing/);
});

test('a role table that is absent, or whose prompts are not next to it, is refused at load (not an ENOENT at boot)', () => {
  assert.throws(() => validateHost({ ...good(), config: { ...good().config, rolesFile: join(tableDir, 'missing.json') } }),
    /rolesFile .*missing\.json is not a readable role table/);
  const lonely = mkdtempSync(join(tmpdir(), 'dsh-director-roles-'));
  writeFileSync(join(lonely, 'roles.json'), JSON.stringify({ version: 1, director: role('director', 'director.md'), worker: role('worker', 'worker.md') }));
  assert.throws(() => validateHost({ ...good(), config: { ...good().config, rolesFile: join(lonely, 'roles.json') } }),
    /director prompt director\.md is not next to/);
});

test('the generic held-work refusal names no backend vocabulary', async () => {
  const { dormancyRefusal } = await import('../lib/core.mjs');
  assert.deepEqual(dormancyRefusal({ reason: 'quiet', claims: [{ node_key: 'w1' }] }),
    { refused: 'live_claims', reason: 'you hold work that is not finished', node_keys: ['w1'] });
});

test('remaining work refuses dormancy unless waiting_on is given; zero remaining work sleeps without waiting_on', async () => {
  const { dormancyRefusal } = await import('../lib/core.mjs');
  const remaining = { total: 2, by_status: { OPEN: 1, CANDIDATE: 1 }, sample: [{ id: 'a', status: 'OPEN' }, { id: 'b', status: 'CANDIDATE' }] };
  assert.deepEqual(dormancyRefusal({ reason: 'quiet', remaining }), {
    refused: 'waiting_on_required',
    reason: 'work items remain unfinished; finish them, or pass waiting_on naming specifically what you are waiting on',
    remaining_work: remaining,
  });
  assert.deepEqual(dormancyRefusal({ reason: 'quiet', remaining, waitingOn: '   ' }).refused, 'waiting_on_required');
  // Trust the director when waiting_on is explicitly stated.
  assert.equal(dormancyRefusal({ reason: 'quiet', remaining, waitingOn: 'owner approval for a' }), null);
  // All project work finished (or host does not track remaining work): no waiting_on needed.
  assert.equal(dormancyRefusal({ reason: 'done', remaining: { total: 0 } }), null);
  assert.equal(dormancyRefusal({ reason: 'done' }), null);
});

test('every config field is type-checked, not only checked for presence (review FAIL 2)', () => {
  const base = good();
  const refused = (config, pattern) => assert.throws(() => validateHost({ ...base, config: { ...base.config, ...config } }), pattern, JSON.stringify(config));
  refused({ todo: null }, /missing config: todo/);
  refused({ todo: 'core.todo_cli' }, /config: todo must be an object/);
  refused({ todo: [] }, /config: todo must be an object/);
  refused({ todo: { module: 42, stateDirEnv: 'X' } }, /config: todo\.module must be a non-empty string/);
  for (const key of ['sessionId', 'provider', 'model', 'stateDir', 'dshEntry', 'rolesFile']) {
    refused({ [key]: null }, new RegExp(`missing config: ${key}`));
    for (const bad of [42, {}, [], true]) refused({ [key]: bad }, new RegExp(`config: ${key} must be a non-empty string`));
  }
  for (const key of ['sessionEnv', 'projectId', 'permissionPreset']) refused({ [key]: 7 }, new RegExp(`config: ${key} must be a non-empty string when given`));
  for (const key of ['startupErrorDetail', 'planKeysOptional']) refused({ [key]: 'yes' }, new RegExp(`config: ${key} must be true or false when given`));
});

test('capabilities is required and must be an array of op names; a string is named as such', () => {
  const { capabilities, ...withoutCapabilities } = good();
  assert.throws(() => validateHost(withoutCapabilities), /missing capabilities/);
  assert.throws(() => validateHost({ ...good(), capabilities: 'progress' }), error =>
    /missing capabilities: an array/.test(error.message) && !/implemented but not declared/.test(error.message));
  assert.throws(() => validateHost({ ...good(), capabilities: [42] }), /every entry must be an op name string/);
});

test('a repeated capability is refused for that alone, and does not blame the ops the host does declare', () => {
  // The host implements every optional op and declares them all, one twice: a duplicate
  // list must not make the "implemented but not declared" check run against no list.
  const implemented = Object.fromEntries(OPTIONAL_OPS.map(op => [op, op === 'attention' ? { ask() {}, close() {}, list() {} } : op === 'memory' ? { ownerMessage() {} } : op === 'portfolio' ? { projects() {}, project() {}, conversation() {} } : op === 'proposals' ? { propose() {}, withdraw() {} } : op === 'channels' ? { relay() {}, bind() {}, sourceOf() {}, recordDelivery() {}, list() {} } : op === 'catalog' ? { connections() {}, resyncDue() {}, humanInput() {} } : op === 'media' ? { ingest() {}, resolve() {}, read() {}, fetch() {} } : op === 'groups' ? { list() {}, bind() {}, relay() {}, reply() {}, recent() {}, audience() {}, ownerSpokeSince() {}, familyNote() {}, familyShow() {} } : op === 'texts' || op === 'labels' ? {} : () => {}]));
  const allDeclared = [...OPTIONAL_OPS, 'progress'];
  const refusedProblems = host => {
    try { validateHost(host); }
    catch (error) {
      assert.ok(error.message.startsWith('directorHost refused: '), error.message);
      return error.message.slice('directorHost refused: '.length).split('; ');
    }
    throw new Error('the host was accepted');
  };
  assert.deepEqual(refusedProblems({ ...good(), ...implemented, capabilities: allDeclared }),
    ['capabilities: duplicate entries (progress)']);
  // The duplicate does not silence a genuinely undeclared, implemented op.
  assert.deepEqual(refusedProblems({ ...good(), ...implemented, capabilities: allDeclared.filter(op => op !== 'workState') }),
    ['capabilities: duplicate entries (progress)', 'implemented but not declared: workState']);
});

test('worker capacity config: positive maxActiveSubagents, reservedSlots below it', () => {
  const base = good();
  assert.ok(validateHost({ ...base, config: { ...base.config, maxActiveSubagents: 3, reservedSlots: 1 } }));
  for (const [config, pattern] of [[{ maxActiveSubagents: 0 }, /maxActiveSubagents must be a positive integer/],
    [{ maxActiveSubagents: 2.5 }, /maxActiveSubagents must be a positive integer/],
    [{ maxActiveSubagents: 3, reservedSlots: 3 }, /reservedSlots must be an integer from 1 to maxActiveSubagents - 1/],
    [{ reservedSlots: 0 }, /reservedSlots must be an integer from 1/],
    [{ reservedSlots: -1 }, /reservedSlots must be an integer/]])
    assert.throws(() => validateHost({ ...base, config: { ...base.config, ...config } }), pattern, JSON.stringify(config));
});

// ---- Step 24.2b (design-steward 7.8.12a "收图的路线" steps 1-2): a wake can carry images.

/** The director's notify as boot() wires it: api.notify = hostNotify(outbox, notify), where notify
 *  (and the outbox's deliver) steers eventMessage(text, images). createUserMessage like DSH's: it
 *  adds an id and the role and freezes the message. */
const wakeWorld = () => {
  const steered = [];
  let n = 0;
  const createUserMessage = input => Object.freeze({ ...input, id: 'msg-' + ++n, role: 'user' });
  const eventMessage = (text, images) => wakeEventMessage(createUserMessage, 'runtime-event', text, images);
  const notify = async (text, images) => { steered.push(eventMessage(text, images)); };
  const outbox = new Outbox({ dir: mkdtempSync(join(tmpdir(), 'dsh-director-wake-')), deliver: notify });
  return { steered, outbox, notify, api: () => hostNotify(outbox, notify) };
};
// What every wake was before 24.2b: one text block, the runtime-event source - in this key order.
const todays = text => JSON.stringify({ content: [{ type: 'text', text }], source: { kind: 'runtime-event' } });
const withoutIdentity = ({ id, role, ...message }) => (assert.equal(role, 'user'), JSON.stringify(message));

test('24.2b: notify(text, {id, images}) steers one user message whose content is the text, then one image block per ref', async () => {
  const world = wakeWorld();
  await world.outbox.load();
  const notify = world.api();
  const first = { attachmentId: 'att-1', mediaType: 'image/png', width: 960, height: 704 };
  const second = { attachmentId: 'att-2', mediaType: 'image/jpeg', width: 10, height: 10 };
  await notify('[图片 m_8c1d，image/png，原图已附]', { id: 'inbox:42', images: [first, second] });
  assert.equal(world.steered.length, 1);
  assert.deepEqual(world.steered[0].content, [{ type: 'text', text: '[图片 m_8c1d，image/png，原图已附]' },
    { type: 'image', attachment: first }, { type: 'image', attachment: second }]);
  assert.deepEqual(world.steered[0].source, { kind: 'runtime-event' });
  // Delivered once per id with text: the same wake again is held back, images or not.
  await notify('[图片 m_8c1d，image/png，原图已附]', { id: 'inbox:42', images: [first, second] });
  assert.equal(world.steered.length, 1);
  // Without an id the images still ride along.
  await notify('NO ID', { images: [second] });
  assert.deepEqual(world.steered[1].content, [{ type: 'text', text: 'NO ID' }, { type: 'image', attachment: second }]);
});

test('24.2b: without images every wake is byte-identical to today\'s one text block', async () => {
  const world = wakeWorld();
  await world.outbox.load();
  const notify = world.api();
  await notify('WITH ID', { id: 'inbox:1' });
  await notify('EMPTY LIST', { id: 'inbox:2', images: [] });
  await notify('NO OPTIONS');
  await notify('NO ID', {});
  assert.deepEqual(world.steered.map(withoutIdentity), ['WITH ID', 'EMPTY LIST', 'NO OPTIONS', 'NO ID'].map(todays));
  // The api's own eventMessage, called the way hosts call it today (text only).
  assert.equal(withoutIdentity(wakeEventMessage(input => ({ ...input, id: 'x', role: 'user' }), 'runtime-event', 'HOST')), todays('HOST'));
});

test('24.2b: boot() wires notify, the outbox deliver and api.notify through these helpers, images included', () => {
  // boot() needs a whole DSH; the wiring itself is read from the source, as group-turns.test does.
  const index = readFileSync(fileURLToPath(new URL('../index.mjs', import.meta.url)), 'utf8');
  for (const line of ['const eventMessage = (text, images) => wakeEventMessage(createUserMessage, labels.runtimeEvent, text, images);',
    'const notify = async (text, images) => {', 'agent.steer(eventMessage(text, images))',
    'const deliver = async (text, images) => {', 'await notify(text, images); };',
    'const notifyEvent = hostNotify(outbox, notify);', 'notify: notifyEvent, eventMessage,'])
    assert.ok(index.includes(line), `index.mjs no longer has: ${line}`);
});

// ---- iss-0f692f545a8348b5: the sweep's two answers are NOT the same answer.
//
// `settledAttempts` fails closed, so "the host answered: not settled" and "the read
// FAILED (abort / 5xx / timeout)" both left a plan out of `settled`. The views then
// reported the second kind as unfinished work, and for a plan whose items had all
// passed, as `ready_to_finish` - the director's instruction to run todo_finish,
// which on an attempt that already settled writes a candidate report and a full git
// bundle into the local todo store for nothing. Measured 2026-12-08T13:07Z: ten ids
// named, two of them ready_to_finish, all ten terminal in the host. The fix keeps the
// fail-closed blocking and carries the failed ids out of the sweep as `unread`.

/** The three plans every case below is about. `child_session` names a session that is
 *  not live (a host restart kills every child), so liveness hides nothing here. */
const sweepPlans = () => ([
  { attempt_id: 'attempt-open', node_key: 'execution.open', next: 'implement', remaining: ['implement'],
    finish_reported: false, child_session: 'child-dead' },
  { attempt_id: 'attempt-awaiting', node_key: 'execution.awaiting', next: null, remaining: [],
    finish_reported: false, child_session: 'child-dead' },
  { attempt_id: 'attempt-unread', node_key: 'execution.unread', next: null, remaining: [],
    finish_reported: false, child_session: 'child-dead' },
]);
const OPEN = 'attempt-open', ANSWERED = 'attempt-awaiting', UNREAD = 'attempt-unread';

/** The sweep as index.mjs's `planWork` runs it: first the recording `workSettled`
 *  wrapper (the ONE thing the fix adds on the reading side), then settledAttempts,
 *  whose own contract and return value do not change. */
async function sweep(plans, read) {
  const failed = new Set();
  const settled = await settledAttempts(plans, async (id, signal) => {
    try { return read(id, signal) === true; }
    catch (error) { failed.add(id); throw error; }
  });
  const unread = new Set(plans.filter(plan => failed.has(plan.batch ?? plan.attempt_id)).map(plan => plan.attempt_id));
  return { settled, unread };
}

/** The host's answers: it ANSWERED for two plans (one still has work, one is
 *  all-passed and live) and the read for the third THREW - the shape a 503, an abort
 *  or a timeout takes on the way out of the backend. */
const answersOneFails = id => {
  if (id === UNREAD) throw Object.assign(new Error('the work item could not be read: HTTP 503'), { status: 503 });
  return { attempt_id: id, status: 'running' };
};

test('iss-0f69: a work-item read that FAILED is not ready to finish and not a certain blocker; one ANSWERED "not settled" is both', async () => {
  const plans = sweepPlans();
  const { settled, unread } = await sweep(plans, answersOneFails);
  // The sweep still fails closed: nothing the host did not prove is settled, and the
  // failed read is a fact of its own.
  assert.deepEqual([...settled], []);
  assert.deepEqual([...unread], [UNREAD]);

  const work = unfinishedWithoutChild(plans, new Set(), settled, unread);
  // (a) The failed read keeps blocking - and says which of the two it is. Delete the
  // `&& !unread.has(...)` in unfinishedWithoutChild and `ready_to_finish` here becomes
  // true, i.e. the director is told to finish an attempt nobody has read.
  assert.deepEqual(work.find(p => p.attempt_id === UNREAD), {
    attempt_id: UNREAD, node_key: 'execution.unread', next: null, remaining: [],
    ready_to_finish: false, state_unread: true },
  'a plan whose read threw was reported as work the host measured: ' + JSON.stringify(work));

  // (b) The plan the host DID answer for is a certain blocker, items left or not, and
  // (c) the readable all-passed plan with no candidate report is still exactly the
  // todo_finish the director is owed. Delete `awaitingFinish` from that branch and both
  // redden; make every row `state_unread` and the refusal below loses `attempts`.
  assert.deepEqual(work.find(p => p.attempt_id === ANSWERED), {
    attempt_id: ANSWERED, node_key: 'execution.awaiting', next: null, remaining: [], ready_to_finish: true },
  'the plan the host answered for lost its ready_to_finish: ' + JSON.stringify(work));
  const refusal = dormancyRefusal({ reason: 'nothing authorized is available', liveChildren: 0, childSessions: [], plans: work });
  assert.deepEqual(refusal, {
    refused: 'unfinished_plans', reason: 'finish, report or hand back these plans first',
    attempts: [OPEN, ANSWERED], ready_to_finish: [ANSWERED], unverified: [UNREAD] },
  'the refusal mixed up what it measured with what it could not read: ' + JSON.stringify(refusal));

  // The unread plan is the ONLY blocker: the refusal says so, and says retry. Name it
  // a certain blocker instead (drop the split) and this reddens; drop unread plans from
  // the refusal altogether and this becomes null, i.e. dormancy granted over an
  // unverified attempt.
  const unreadOnly = dormancyRefusal({ reason: 'nothing authorized is available', liveChildren: 0, childSessions: [],
    plans: work.filter(p => p.attempt_id === UNREAD) });
  assert.deepEqual(unreadOnly, { refused: 'unverified_plans',
    reason: 'could not read the work item for these plans; retry rather than finishing them', attempts: [UNREAD] });

  // `ready_to_finish` is the todo_finish instruction, so it must rest on a read that
  // ANSWERED even when a row claims both markers: compute it from every row again
  // (instead of from the certain ones) and this reddens.
  const claimed = dormancyRefusal({ reason: 'nothing authorized is available', liveChildren: 0, childSessions: [],
    plans: [work.find(p => p.attempt_id === OPEN), { ...work.find(p => p.attempt_id === UNREAD), ready_to_finish: true }] });
  assert.deepEqual(claimed, { refused: 'unfinished_plans', reason: 'finish, report or hand back these plans first',
    attempts: [OPEN], unverified: [UNREAD] });

  // The snapshot's PLAN view (todoSummary) makes the same promise for the same reason:
  // an unread plan keeps its row and its counts, but never the todo_finish marker.
  // Delete `&& !unread.has(...)` there and `ready_to_finish` here becomes true again.
  assert.deepEqual(todoSummary(plans, new Set(), settled, unread).find(p => p.attempt_id === UNREAD), {
    attempt_id: UNREAD, node_key: 'execution.unread', next: null, remaining_count: 0,
    ready_to_finish: false, child_alive: false, state_unread: true },
  'the plan view told the director to finish an attempt nobody had read');
  // The plan the host answered for is untouched by the unread set.
  assert.deepEqual(todoSummary(plans, new Set(), settled, unread).find(p => p.attempt_id === ANSWERED), {
    attempt_id: ANSWERED, node_key: 'execution.awaiting', next: null, remaining_count: 0,
    ready_to_finish: true, child_alive: false });
});

test('iss-0f69: the default arguments leave every row and every refusal byte-identical', () => {
  const plans = sweepPlans();
  // Today's call (three arguments: settled only) produces exactly today's rows - no
  // extra key, same key order - so a caller that never passes `unread` is untouched.
  assert.equal(JSON.stringify(unfinishedWithoutChild(plans, new Set(), new Set([UNREAD]))), JSON.stringify([
    { attempt_id: OPEN, node_key: 'execution.open', next: 'implement', remaining: ['implement'], ready_to_finish: false },
    { attempt_id: ANSWERED, node_key: 'execution.awaiting', next: null, remaining: [], ready_to_finish: true },
  ]));
  // With nothing known at all an unread plan is still an ordinary row: the default is
  // additive, it never invents a state.
  const rows = unfinishedWithoutChild(plans, new Set());
  assert.deepEqual(rows.find(p => p.attempt_id === UNREAD), {
    attempt_id: UNREAD, node_key: 'execution.unread', next: null, remaining: [], ready_to_finish: true });
  // The plan view is additive in the same way: with three arguments an unread plan is
  // an ordinary row, marking nothing and claiming nothing new.
  assert.deepEqual(todoSummary(plans, new Set()).find(p => p.attempt_id === UNREAD), {
    attempt_id: UNREAD, node_key: 'execution.unread', next: null, remaining_count: 0,
    ready_to_finish: true, child_alive: false });
  // And an unmarked row list refuses exactly as it did before `unverified` existed.
  assert.deepEqual(dormancyRefusal({ reason: 'quiet', plans: rows }), {
    refused: 'unfinished_plans', reason: 'finish, report or hand back these plans first',
    attempts: [OPEN, ANSWERED, UNREAD], ready_to_finish: [ANSWERED, UNREAD] });
});

test('iss-0f69: index.mjs carries the failed reads out of the sweep, and both views pass them', () => {
  // boot() needs a whole DSH; the wiring is read from the source, as the 24.2b wiring
  // test above does. Each line is load-bearing: delete the recording catch and `unread`
  // stays empty; return without it and every view lies again; drop the fourth argument
  // at either call site and the snapshot / the refusal name failed reads as work.
  const index = readFileSync(fileURLToPath(new URL('../index.mjs', import.meta.url)), 'utf8');
  for (const line of [
    'const failed = new Set();',
    'catch (error) { failed.add(id); throw error; }',
    'const settled = await settledAttempts(plans, workSettled, signal);',
    'const unread = new Set(plans.filter(plan => failed.has(plan.batch ?? plan.attempt_id)).map(plan => plan.attempt_id));',
    'return { plans, settled, unread };',
    // the idle path (idle_dormant's refusal) ...
    'const plans = unfinishedWithoutChild(work.plans, new Set(liveAfter), work.settled, work.unread);',
    // ... and the snapshot's todo_unfinished.
    'const { plans, settled, unread } = await planWork();',
    'todoView = { todo_unfinished: unfinishedWithoutChild(plans, children.sessionSet(), settled, unread) };',
    // ... and the snapshot's plan view, which takes the same set.
    'const todoPlans = async () => { const { plans, settled, unread } = await planWork();',
    'return todoSummary(plans, children.sessionSet(), settled, unread); };',
  ]) assert.ok(index.includes(line), `index.mjs no longer has: ${line}`);
});
