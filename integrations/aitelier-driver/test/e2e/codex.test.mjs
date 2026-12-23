// The Codex plugin on the real codex binary, in a terminal, with a scripted model, a stand-in backend
// and a home of its own:  npm run test:codex   (needs codex, tmux and git; about a minute)
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { startBackend, TOKEN } from './backend.mjs'
import { call, isCompaction, messages, msg, startMock } from './openai-model.mjs'
import { sleep, terminal, until } from './tmux.mjs'

const PLUGIN = fileURLToPath(new URL('../../codex', import.meta.url))
// Codex refuses parts of its work under the system's temporary folder.
mkdirSync(join(homedir(), '.cache'), { recursive: true })
const home = mkdtempSync(join(homedir(), '.cache/aitelier-driver-codex-'))
const backend = await startBackend()

const lastWords = body => messages(body).filter(m => m.role === 'user').at(-1)?.text ?? ''
const model = await startMock(({ body }) => {
  if (isCompaction(body)) return msg('SUMMARY')
  const words = lastWords(body)
  if (body.input.at(-1).type === 'function_call_output') return msg(`TOOL ${JSON.stringify(body.input.at(-1).output)}`)
  if (words === 'please listen') return call(body, 'driver_listen', { reason: 'I wait' })
  if (words === 'please pause') return call(body, 'driver_pause', { reason: 'nothing to wait for' })
  return msg('SEEN')
})
const wakes = () => model.requests.filter(r => lastWords(r.body).startsWith('[driver d1') && r.body.input.at(-1).type === 'message' && !isCompaction(r.body))

mkdirSync(join(home, 'work'))
mkdirSync(join(home, 'market/.agents/plugins'), { recursive: true })
cpSync(PLUGIN, join(home, 'market/codex'), { recursive: true })
// One wake gathers a minute of news; five seconds do for a test.
const mcp = join(home, 'market/codex/dist/mcp.mjs')
const built = readFileSync(mcp, 'utf8')
assert.match(built, /QUIET_MS = 1e4/)
writeFileSync(mcp, built.replace('QUIET_MS = 1e4', 'QUIET_MS = 5e3'))
writeFileSync(join(home, 'market/.agents/plugins/marketplace.json'), JSON.stringify({
  name: 'aitelier', plugins: [{ name: 'aitelier-driver', source: { source: 'local', path: './codex' }, policy: { installation: 'AVAILABLE' }, category: 'Productivity' }],
}))
mkdirSync(join(home, '.aitelier-drivers'))
writeFileSync(join(home, '.aitelier-drivers/d1.token'), `${TOKEN}\n`)
mkdirSync(join(home, '.config/aitelier-driver'), { recursive: true })
writeFileSync(join(home, '.config/aitelier-driver/backend_url'), `${backend.url}\n`)
mkdirSync(join(home, '.codex'))
writeFileSync(join(home, '.codex/config.toml'), `model = "mock"
model_provider = "mock"
approval_policy = "never"
sandbox_mode = "read-only"
check_for_update_on_startup = false
[model_providers.mock]
name = "mock"
base_url = "http://127.0.0.1:${model.port}/v1"
wire_api = "responses"
[projects."${home}/work"]
trust_level = "trusted"
`)
const env = { HOME: home, PATH: process.env.PATH, TERM: 'xterm-256color' }
execFileSync('git', ['init', '-q', join(home, 'work')])
for (const args of [['marketplace', 'add', join(home, 'market')], ['add', 'aitelier-driver@aitelier']]) {
  execFileSync('codex', ['plugin', ...args], { env, stdio: 'ignore', timeout: 40_000 })
}
const codex = terminal(`aitelier-driver-codex-${process.pid}`, join(home, 'work'), env, ['codex', '--dangerously-bypass-hook-trust'])
after(async () => {
  codex.stop()
  backend.close()
  await model.close()
  rmSync(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
})

const screenHas = (text, seconds = 15) => until(`"${text}" on the screen`, () => codex.screen().includes(text), seconds)
  .catch(error => { throw new Error(`${error.message}; it shows:\n${codex.screen()}`) })
/** The prompt is drawn before the start is over, and what is typed until then can be lost. */
const isReady = () => until('Codex is ready', () => codex.screen().includes('Ask Codex') && !/^\s+loading\s*$/m.test(codex.screen()), 30)
const request = async (words, from = model.requests.length) => {
  await codex.type(words)
  return until(`the model gets "${words}"`, () => model.requests.slice(from).find(r => lastWords(r.body) === words))
}
const state = () => {
  const dir = join(home, '.local/state/aitelier-driver/sessions')
  return readdirSync(dir).filter(f => f.endsWith('.json')).map(f => JSON.parse(readFileSync(join(dir, f), 'utf8')))[0]
}

test('$driver answers by itself: the guide, then the binding, and no model is called', async () => {
  codex.start()
  await isReady()
  // The space closes the list of completions, in which the first Enter would only choose one.
  await codex.type('$driver ')
  await screenHas('Bind this session: $driver bind d1 <project>')
  await codex.type('$driver bind d1 p1')
  await screenHas('Bound: d1 · p1')
  assert.equal(model.requests.length, 0)
  assert.equal(state().mode, 'auto')
})

test('the next prompt carries the brief, and only that one', async () => {
  const first = await request('hello')
  const text = JSON.stringify(first.body.input)
  assert.match(text, /<driver-brief>/)
  assert.match(text, /e1 rule 1 /)
  assert.match(text, /e341 rule 341 /)
  const second = await request('hello again')
  assert.equal(JSON.stringify(second.body.input).split('<driver-brief>').length, 2)
})

test('the model opens the letters; two letters are one wake of the idle session', async () => {
  await codex.type('please listen')
  await screenHas('Receiving for d1')
  await until('one wait', () => backend.world.openWaits === 1)
  backend.letter('first')
  await sleep(1000)
  backend.letter('second')
  await until('the wake', () => wakes().length === 1, 25)
  const text = lastWords(wakes()[0].body)
  assert.match(text, /New: 2\./)
  assert.match(text, /Subject: first[\s\S]*Subject: second/)
  assert.match(text, /driver_pause/)
  assert.equal(backend.world.maxOpenWaits, 1)
})

test('a session that is opened again goes on receiving', async () => {
  const { session } = state()
  codex.key('C-c')
  await sleep(500)
  codex.stop()
  await until('no wait is left', () => backend.world.openWaits === 0)
  codex.start('resume', session)
  await isReady()
  await codex.type('back again')
  await until('one wait', () => backend.world.openWaits === 1)
  const before = wakes().length
  backend.letter('third')
  await until('the wake', () => wakes().length > before, 25)
  assert.match(lastWords(wakes().at(-1).body), /New: 1\.[\s\S]*Subject: third/)
})

test('after a compaction the conversation holds the brief again', async () => {
  const from = model.requests.length
  await codex.type('/compact')
  await until('the compaction', () => model.requests.slice(from).some(r => isCompaction(r.body)))
  await sleep(1500)
  const next = await request('after it', model.requests.length)
  assert.equal(JSON.stringify(next.body.input).split('<driver-brief>').length, 2)
})

test('closed by hand, the model cannot open; the human can', async () => {
  await codex.type('$driver pause')
  await screenHas('Letters: closed by hand')
  await codex.type('please listen')
  await screenHas('Only the human can open them again')
  assert.equal(state().mode, 'manual')
  const before = wakes().length
  backend.letter('while closed')
  const next = await request('anything new?')
  assert.match(JSON.stringify(next.body.input), /New since then: 1/)
  assert.equal(wakes().length, before)
  await codex.type('$driver listen')
  await until('the wake', () => wakes().length > before, 30)
  await codex.type('please pause')
  await until('the pause', () => state().mode === 'auto')
})

test('the token is in no file but its own', () => {
  const holders = []
  const look = dir => {
    for (const d of readdirSync(dir, { withFileTypes: true })) {
      const path = join(dir, d.name)
      if (d.isDirectory()) look(path)
      else if (d.isFile() && statSync(path).size < 50_000_000 && readFileSync(path).includes(TOKEN)) holders.push(path)
    }
  }
  look(home)
  assert.deepEqual(holders, [join(home, '.aitelier-drivers/d1.token')])
  assert.ok(!existsSync(join(home, '.local/state/aitelier-driver/errors.log')))
})
