/** usage_status (usage-status.mjs): the provider quota tool of the steward and the directors
 *  (design usage-status r3; owner 2026-12-14). It reads GET /api/usage/status and answers the
 *  backend's own lines and summary; it is presented to both roles and is not a group-turn tool. */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { USAGE_STATUS_DESCRIPTION, USAGE_STATUS_UNAVAILABLE, readUsageStatus } from './usage-status.mjs';
import { roles as aitelierRoles } from './aitelier-roles.mjs';
import { measuredEntryForTest } from './dsh-entry.mjs';

const table = JSON.parse(readFileSync(new URL('../dsh-director/roles.json', import.meta.url), 'utf8'));

function recorder(answer) {
  const calls = [];
  const request = async (path, body, signal, options) => {
    calls.push({ path, body, signal, options });
    if (answer instanceof Error) throw answer;
    return answer;
  };
  return { calls, request };
}

test('the tool answers the backend\'s lines and summary as one text, with checked_at, through one GET', async () => {
  const snapshot = { checked_at: '2026-12-14T14:00:00Z', providers: [{ id: 'opencodego', windows: [] }],
    lines_zh: ['Go 账号1：5小时 0%，本周 1%，本月 90%（偏高，01/03重置）', 'DeepSeek：余额 $13.47，可用'],
    summary_zh: '总括：最紧的是 Go 账号1 本月 90%，01/03重置。' };
  const { calls, request } = recorder(snapshot);
  const signal = new AbortController().signal;
  assert.deepEqual(await readUsageStatus(request, signal), {
    text: 'Go 账号1：5小时 0%，本周 1%，本月 90%（偏高，01/03重置）\nDeepSeek：余额 $13.47，可用\n总括：最紧的是 Go 账号1 本月 90%，01/03重置。',
    checked_at: '2026-12-14T14:00:00Z' });
  assert.deepEqual(calls.map(c => [c.path, c.body, c.signal]), [['/api/usage/status', undefined, signal]], 'a GET, the caller\'s signal');
  // Before the first poll the backend has only its summary.
  assert.deepEqual(await readUsageStatus(recorder({ checked_at: null, providers: [], lines_zh: [], summary_zh: '额度尚未检查，几分钟后再问。' }).request),
    { text: '额度尚未检查，几分钟后再问。', checked_at: null });
});

test('a backend without the endpoint says so; any other failure is an error', async () => {
  const missing = Object.assign(new Error('AItelier /api/usage/status: HTTP 404'), { status: 404 });
  assert.deepEqual(await readUsageStatus(recorder(missing).request), { text: USAGE_STATUS_UNAVAILABLE, checked_at: null });
  const refused = Object.assign(new Error('AItelier /api/usage/status: HTTP 403'), { status: 403 });
  await assert.rejects(readUsageStatus(recorder(refused).request), /HTTP 403/);
  await assert.rejects(readUsageStatus(recorder(new Error('network down')).request), /network down/);
});

test('presented to the steward, registered but unlisted for the director, never a group-turn tool, registered once for both roles', async () => {
  const effective = aitelierRoles(table);
  // 2026-12-14 (owner): the steward reports the quota; a director finds it with search_tools.
  assert.ok(!effective.director.presented.includes('usage_status'));
  assert.ok(effective.steward.presented.includes('usage_status'));
  assert.ok(!effective.worker.forbidden.includes('usage_status') && !effective.worker.presented.includes('usage_status'));
  const { GROUP_TOOLS } = await import('../dsh-director/lib/group-turns.mjs');
  assert.ok(!GROUP_TOOLS.has('usage_status'), 'the owner\'s quota never reaches a family group');
  // One registration in the director scope's setup, outside both the `if (!steward)` and `if (steward)` branches.
  const source = readFileSync(new URL('./runtime.mjs', import.meta.url), 'utf8');
  const at = source.indexOf("defineTool({ name: 'usage_status'");
  assert.ok(at > 0 && source.indexOf("defineTool({ name: 'usage_status'", at + 1) === -1);
  const line = source.slice(source.lastIndexOf('\n', at) + 1, at);
  assert.equal(line.trim(), 'scope.tools.register(', 'not behind a role condition');
  assert.ok(at > source.indexOf("name: 'state_read'") && at < source.indexOf('if (steward) {', source.indexOf("name: 'state_read'")));
  assert.ok(source.includes('execute: (_args, exec) => readUsageStatus(toolRequest, exec.signal)'),
    'the tool request: a group turn would read as the public reader');
  // The text the model reads: never one overall percent.
  assert.match(USAGE_STATUS_DESCRIPTION, /never add accounts up into one overall percent/);
});

test('the pinned DSH defineTool accepts the tool', async t => {
  const entry = await measuredEntryForTest(t);
  if (!entry) return;
  const { defineTool } = await import(createRequire(entry).resolve('@deepseek-ai/dsh-tools'));
  const tool = defineTool({ name: 'usage_status', description: USAGE_STATUS_DESCRIPTION, parameters: {},
    output: { schema: { type: 'json' }, render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    execute: (_args, exec) => readUsageStatus(async () => ({ lines_zh: ['a'], summary_zh: 'b', checked_at: 'c' }), exec?.signal) });
  assert.equal(tool.name, 'usage_status');
});
