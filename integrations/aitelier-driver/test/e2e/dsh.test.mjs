// The DSH plugin in a real DSH process, with a stand-in backend and a home of its own:  npm run test:dsh
// A fixture plugin in the same process is the model and the human. DSH is found at $DSH_ENTRY, else
// where AItelier installs it; without one the test fails.
import assert from 'node:assert/strict'
import { execFileSync, spawn } from 'node:child_process'
import { once } from 'node:events'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { startBackend, TOKEN } from './backend.mjs'

const entryIn = dir => join(homedir(), '.local/share', dir, 'node_modules/@deepseek-ai/dsh/lib/bin.js')
const driverEntry = entryIn('aitelier-driver-dsh')
const ENTRY = process.env.DSH_ENTRY ?? (existsSync(driverEntry) ? driverEntry : entryIn('aitelier-dsh'))
const PLUGIN = fileURLToPath(new URL('../../dsh', import.meta.url))

const FIXTURE = String.raw`
import { createRequire } from 'node:module'
import { appendFileSync } from 'node:fs'
const require = createRequire(process.env.FIXTURE_ENTRY)
const { LlmAdapter, LlmError, createUserMessage } = await import(require.resolve('@deepseek-ai/dsh-llm'))
export const name = 'driver-fixture'
export const inject = ['llm', 'agents', 'compaction', 'commands', 'skills']
const tell = line => appendFileSync(process.env.FIXTURE_LOG, JSON.stringify(line) + '\n')
const opts = { provider: 'fixture', model: 'm' }
const wordsOf = m => m.content.map(b => b.text ?? '').join('')
export function apply(ctx) {
  class Model extends LlmAdapter {
    async resolveModel(provider, model) { return { provider, id: model, name: model, context: { contextWindow: 640000 }, defaultMaxTokens: 1024 } }
    async *stream(options) {
      const last = options.messages.at(-1)
      const words = options.messages.filter(m => m.role === 'user').map(wordsOf)
      // The plugin's own lines follow the human's words.
      const wish = words.findLast(w => !/^(<driver-brief>|\[driver\] )/.test(w))
      // The provider refuses the call until the conversation has been compacted.
      if (options.tools?.length && wish === 'too long now' && !words.some(w => w.includes('SUMMARY'))) {
        tell({ kind: 'refused' })
        throw new LlmError('the context is too long', 'CONTEXT_WINDOW_EXCEEDED')
      }
      const isAsked = last.role === 'user' && /^please (listen|pause)$/.test(wish)
      const block = !options.tools?.length ? { type: 'text', text: 'SUMMARY' }
        : isAsked ? { type: 'tool-call', id: 'c' + Math.random().toString(36).slice(2), name: wish === 'please listen' ? 'driver_listen' : 'driver_pause', arguments: JSON.stringify({ reason: 'the test' }) }
        : { type: 'text', text: 'SEEN' }
      tell({ kind: 'request', session: options.sessionId, tools: (options.tools ?? []).map(t => t.name), words, results: options.messages.filter(m => m.role === 'tool').map(m => JSON.stringify(m)) })
      yield { type: 'block-start', index: 0, blockType: block.type }
      if (block.type === 'text') yield { type: 'text-delta', index: 0, text: block.text }
      else yield { type: 'tool-call-delta', index: 0, id: block.id, name: block.name, argumentsDelta: block.arguments }
      yield { type: 'block-end', index: 0, block }
      yield { type: 'usage', usage: { inputTokens: 100, outputTokens: 20 } }
      yield { type: 'finish', reason: { kind: block.type === 'tool-call' ? 'tool-calls' : 'stop' } }
    }
  }
  ctx.llm.registerAdapter(['fixture'], new Model())
  let agent
  const steps = {
    create: async () => { agent = (await ctx.agents.create({ sessionId: 'root', agentOptions: opts, meta: { cwd: process.cwd() } })).agent },
    resume: async () => { agent = (await ctx.agents.resume({ resumeSessionId: 'root', agentOptions: opts })).agent },
    say: async text => { agent.followup(createUserMessage({ content: [{ type: 'text', text }], source: { kind: 'user' } })); await new Promise(r => setTimeout(r, 100)); await agent.whenIdle() },
    command: async text => (await ctx.commands.execute(agent, text, [], AbortSignal.timeout(10000)))?.result,
    compact: async () => Boolean(await ctx.compaction.compactNow(agent, AbortSignal.timeout(30000))),
    skills: async () => (await ctx.skills.list({ cwd: process.cwd() })).map(s => s.name),
  }
  process.stdin.setEncoding('utf8')
  let rest = ''
  process.stdin.on('data', async chunk => {
    rest += chunk
    for (let at; (at = rest.indexOf('\n')) >= 0;) {
      const { id, step, input } = JSON.parse(rest.slice(0, at))
      rest = rest.slice(at + 1)
      await steps[step](input).then(value => tell({ kind: 'done', id, value: value ?? null }), error => tell({ kind: 'done', id, error: String(error?.stack ?? error) }))
    }
  })
  void Promise.resolve(ctx.get('loader')?.await()).then(() => tell({ kind: 'done', id: 0, value: null }))
}
`

const sleep = ms => new Promise(done => setTimeout(done, ms))
console.log('DSH', execFileSync(process.execPath, [ENTRY, '--version'], { encoding: 'utf8' }).trim(), ENTRY)
const home = mkdtempSync(join(tmpdir(), 'aitelier-driver-dsh-'))
const backend = await startBackend()
const log = join(home, 'fixture.log')
const profile = join(home, '.dsh/profiles/e2e')
const plugin = join(profile, 'node_modules/aitelier-driver-dsh')
for (const dir of [profile, join(home, '.aitelier-drivers'), join(home, '.config/aitelier-driver'), join(plugin, 'dist'), join(home, 'work')]) mkdirSync(dir, { recursive: true })
writeFileSync(join(home, '.aitelier-drivers/d1.token'), `${TOKEN}\n`)
writeFileSync(join(home, '.config/aitelier-driver/backend_url'), `${backend.url}\n`)
writeFileSync(join(home, 'fixture.mjs'), FIXTURE)
// One wake gathers a minute of news; three seconds do for a test.
const built = readFileSync(join(PLUGIN, 'dist/index.mjs'), 'utf8')
assert.match(built, /QUIET_MS = 1e4/)
writeFileSync(join(plugin, 'dist/index.mjs'), built.replace('QUIET_MS = 1e4', 'QUIET_MS = 3e3'))
mkdirSync(join(plugin, 'skills/release-check'), { recursive: true })
writeFileSync(join(plugin, 'skills/release-check/SKILL.md'), readFileSync(join(PLUGIN, 'skills/release-check/SKILL.md')))
for (const file of ['package.json', 'cordis.patch.yml']) writeFileSync(join(plugin, file), readFileSync(join(PLUGIN, file)))
writeFileSync(join(profile, 'package.json'), JSON.stringify({ private: true, dsh: { profile: { bundles: ['@deepseek-ai/dsh-base', 'aitelier-driver-dsh'] } } }))
writeFileSync(join(profile, 'cordis.patch.yml'), JSON.stringify([
  { id: 'hmr', disabled: true },
  { insert: [{ id: 'driver-fixture', name: join(home, 'fixture.mjs') }] },
]))

let dsh
let output = ''
let count = 0
const lines = () => (existsSync(log) ? readFileSync(log, 'utf8').split('\n').filter(Boolean).map(l => JSON.parse(l)) : [])
async function until(what, check, seconds = 20) {
  for (const end = Date.now() + seconds * 1000; ;) {
    const found = check()
    if (found) return found
    if (Date.now() > end || dsh.exitCode !== null) throw new Error(`not within ${seconds} s: ${what}\n${output.slice(-3000)}`)
    await sleep(50)
  }
}
async function start() {
  const before = lines().filter(l => l.id === 0).length
  dsh = spawn(process.execPath, [ENTRY, '--profile', 'e2e'], {
    cwd: join(home, 'work'), stdio: ['pipe', 'pipe', 'pipe'],
    env: { PATH: process.env.PATH, HOME: home, DSH_HOME: join(home, '.dsh'), DSH_PERMISSION_MODE: 'danger-full-access', FIXTURE_ENTRY: ENTRY, FIXTURE_LOG: log },
  })
  for (const stream of [dsh.stdout, dsh.stderr]) stream.on('data', c => { output += c })
  await until('DSH runs', () => lines().filter(l => l.id === 0).length > before, 40)
}
async function end() {
  const old = dsh
  if (!old || old.exitCode !== null || old.signalCode) return
  const last = setTimeout(() => old.kill('SIGKILL'), 5000)
  old.kill('SIGTERM')
  await once(old, 'exit')
  clearTimeout(last)
}
async function step(name, input) {
  const id = ++count
  dsh.stdin.write(`${JSON.stringify({ id, step: name, input })}\n`)
  const { value, error } = await until(name, () => lines().find(l => l.kind === 'done' && l.id === id), 40)
  if (error) throw new Error(error)
  return value
}
/** The model's calls in the conversation, without those that write a summary. */
const requests = () => lines().filter(l => l.kind === 'request' && l.tools.length && !l.words.at(-1).includes('CONTEXT CHECKPOINT COMPACTION'))
const briefs = r => r.words.filter(w => w.includes('<driver-brief>')).length
const isWake = r => r.words.some((w, i) => i >= r.words.length - 2 && w.startsWith('[driver d1'))
const state = () => JSON.parse(readFileSync(join(home, '.local/state/aitelier-driver/sessions/root.json'), 'utf8'))
after(async () => {
  await end()
  backend.close()
  rmSync(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
})

test('/driver guides, then binds; the skill is there', async () => {
  await start()
  await step('create')
  assert.match((await step('command', '/driver')).text, /Bind this session: \/driver bind d1 <project>/)
  assert.deepEqual(await step('command', '/driver bind d1 p1').then(r => [r.kind, r.text.split('.')[0]]), ['success', 'Bound: d1 · p1'])
  assert.equal(state().mode, 'auto')
  assert.ok((await step('skills')).includes('release-check'))
})

test('the next prompt carries the brief, whole and once', async () => {
  await step('say', 'hello')
  await step('say', 'hello again')
  const [first, second] = requests()
  assert.ok(first.tools.includes('driver_listen') && first.tools.includes('driver_pause'))
  assert.match(first.words.join('\n'), /e341 rule 341 /)
  assert.deepEqual([briefs(first), briefs(second)], [1, 1])
})

test('the model opens the letters; two letters are one wake of the idle session', async () => {
  await step('say', 'please listen')
  assert.equal(state().mode, 'on')
  await until('one wait', () => backend.world.openWaits === 1)
  const before = requests().length
  backend.letter('first')
  await sleep(500)
  backend.letter('second')
  await until('the wake', () => requests().length > before)
  await sleep(1000)
  const woken = requests().slice(before)
  assert.equal(woken.length, 1)
  assert.match(woken[0].words.join('\n'), /New: 2\.[\s\S]*Subject: first[\s\S]*Subject: second/)
  assert.equal(backend.world.maxOpenWaits, 1)
})

test('a compaction in the middle of a step brings the brief back with the same step\'s next request', async () => {
  const before = requests().length
  await step('say', 'too long now')
  assert.equal(lines().filter(l => l.kind === 'refused').length, 1)
  const after = requests().slice(before)
  assert.equal(after.length, 1)
  assert.equal(briefs(after[0]), 1)
  assert.match(after[0].words.join('\n'), /e341 rule 341 /)
})

test('after a compaction the conversation holds the brief again', async () => {
  assert.ok(await step('compact'))
  await step('say', 'after it')
  assert.equal(briefs(requests().at(-1)), 1)
})

test('closed by hand, the model cannot open; the human can', async () => {
  assert.match((await step('command', '/driver pause')).text, /closed by hand/)
  await step('say', 'please listen')
  assert.match(requests().at(-1).results.at(-1), /Only the human can open them again/)
  assert.equal(state().mode, 'manual')
  backend.letter('while closed')
  await step('say', 'anything new?')
  assert.match(requests().at(-1).words.join('\n'), /New since then: 1/)
  assert.match((await step('command', '/driver listen')).text, /Receiving for d1/)
  await until('the wake', () => isWake(requests().at(-1)))
})

test('a session that is opened again goes on receiving and gets its brief', async () => {
  await end()
  await sleep(500)
  assert.equal(backend.world.openWaits, 0)
  await start()
  await step('resume')
  await until('one wait', () => backend.world.openWaits === 1)
  const before = requests().length
  backend.letter('third')
  await until('the wake', () => requests().length > before)
  assert.match(requests().at(-1).words.join('\n'), /Subject: third/)
  await step('say', 'please pause')
  assert.equal(state().mode, 'auto')
})

test('pause all from another program closes this session by hand', async () => {
  assert.match((await step('command', '/driver listen')).text, /Receiving for d1/)
  const answer = execFileSync(process.execPath, [fileURLToPath(new URL('../../codex/dist/hook.mjs', import.meta.url))], {
    env: { PATH: process.env.PATH, HOME: home }, encoding: 'utf8',
    input: JSON.stringify({ hook_event_name: 'UserPromptSubmit', session_id: 'a-codex-session', cwd: home, prompt: '$driver pause all' }),
  })
  assert.match(answer, /Closed by hand in every bound session \(1\)/)
  assert.match((await step('command', '/driver')).text, /closed by hand/)
  await step('say', 'please listen')
  assert.match(requests().at(-1).results.at(-1), /Only the human can open them again/)
})

test('the token is in no file but its own', async () => {
  await end()
  const holders = readdirSync(home, { recursive: true, withFileTypes: true }).filter(d => d.isFile()).map(d => join(d.parentPath, d.name)).filter(p => readFileSync(p).includes(TOKEN))
  assert.deepEqual(holders, [join(home, '.aitelier-drivers/d1.token')])
  assert.doesNotMatch(output, new RegExp(`${TOKEN}|aitelier-driver: `))
})
