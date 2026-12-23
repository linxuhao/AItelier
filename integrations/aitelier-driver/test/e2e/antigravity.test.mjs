// The Antigravity plugin on the real agy binary, in a terminal, with a stand-in backend:
//   npm run test:antigravity   (needs agy signed in, tmux and git; two minutes, about ten short calls of a small model)
// agy itself keeps its own home, where its login is; the plugin's processes get one of their own.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { startBackend, TOKEN } from './backend.mjs'
import { sleep, terminal, until } from './tmux.mjs'

const PLUGIN = fileURLToPath(new URL('../../antigravity', import.meta.url))
mkdirSync(join(homedir(), '.cache'), { recursive: true })
const home = mkdtempSync(join(homedir(), '.cache/aitelier-driver-agy-'))
const work = join(home, 'work')
const plugin = join(work, '.agents/plugins/aitelier-driver')
const backend = await startBackend()
mkdirSync(join(work, '.agents/plugins'), { recursive: true })
cpSync(PLUGIN, plugin, { recursive: true })
const edit = (path, from, to) => {
  const text = readFileSync(join(plugin, path), 'utf8')
  assert.ok(text.includes(from), `${path} has no ${from}`)
  writeFileSync(join(plugin, path), text.replace(from, to))
}
// One wake gathers a minute of news; five seconds do for a test.
edit('dist/listen.mjs', 'QUIET_MS = 1e4', 'QUIET_MS = 5e3')
edit('hooks.json', 'node ', `HOME=${home} node `)
edit('mcp_config.json', '"command"', `"env": {"HOME": "${home}"}, "command"`)
for (const file of ['dist/hook.mjs', 'dist/mcp.mjs']) edit(file, '`node "', `\`HOME=${home} node "`)
mkdirSync(join(home, '.aitelier-drivers'))
writeFileSync(join(home, '.aitelier-drivers/d1.token'), `${TOKEN}\n`)
mkdirSync(join(home, '.config/aitelier-driver'), { recursive: true })
writeFileSync(join(home, '.config/aitelier-driver/backend_url'), `${backend.url}\n`)
execFileSync('git', ['init', '-q', work])

// agy gets a home of its own, with the real login linked in: from the real one it would also load an
// installed aitelier-driver, whose tools have the same names and would answer in place of these.
mkdirSync(join(home, '.gemini'))
symlinkSync(join(homedir(), '.gemini/antigravity-cli'), join(home, '.gemini/antigravity-cli'))
const env = { HOME: home, PATH: process.env.PATH, TERM: 'xterm-256color' }
const agy = terminal(`aitelier-driver-agy-${process.pid}`, work, env, ['agy', '--model', 'gemini-helium-low', '--dangerously-skip-permissions'])
after(async () => {
  agy.stop()
  backend.close()
  if (process.env.E2E_KEEP) return console.log(`kept ${home}`)
  await sleep(500)
  rmSync(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 })
})

const stateDir = join(home, '.local/state/aitelier-driver')
const state = () => {
  const dir = join(stateDir, 'sessions')
  return readdirSync(dir).filter(f => f.endsWith('.json')).map(f => JSON.parse(readFileSync(join(dir, f), 'utf8')))[0]
}
const screenHas = (text, seconds = 30) => until(`"${text}" on the screen`, () => agy.screen().includes(text), seconds)
  .catch(error => { throw new Error(`${error.message}; it shows:\n${agy.screen().replace(/\n\s*\n+/g, '\n')}`) })
const transcript = () => {
  const dir = join(homedir(), '.gemini/antigravity-cli/brain', state().session, '.system_generated/logs')
  const file = ['transcript_full.jsonl', 'transcript.jsonl'].map(f => join(dir, f)).find(existsSync)
  return readFileSync(file, 'utf8').split('\n').filter(Boolean).map(l => JSON.parse(l))
}
const said = text => transcript().filter(s => JSON.stringify(s).includes(text)).length
const isReady = () => until('agy is ready', () => {
  const screen = agy.screen()
  if (/trust/i.test(screen) && /enter|yes/i.test(screen) && !screen.includes('for shortcuts')) agy.key('Enter')
  return screen.includes('for shortcuts')
}, 40)

test('/driver answers by itself: the guide, then the binding, and no model is called', async () => {
  agy.start()
  await isReady()
  // agy knows the command once its plugins are loaded. The first Enter takes it from the menu.
  await until('the command is known', async () => {
    agy.key('C-u')
    await agy.type('/driver')
    await sleep(1500)
    return agy.screen().includes('> /aitelier-driver:driver')
  }, 40)
  agy.key('Enter')
  await screenHas('Bind this session: /driver bind d1 <project>')
  await agy.type('/driver bind d1 p1')
  await screenHas('Bound: d1 · p1')
  assert.equal(state().mode, 'auto')
  assert.equal(transcript().filter(s => s.type === 'PLANNER_RESPONSE').length, 0)
})

test('the next prompt carries the brief, whole and once', async () => {
  await agy.type('Which driver are you, and what is the number of the last rule in your driver note index? Answer from the brief as ID/NUMBER, without tools.')
  await screenHas('d1/341')
  await agy.type('Answer only with the word SECOND.')
  await until('the second answer', () => transcript().filter(s => s.type === 'PLANNER_RESPONSE').length >= 2, 30)
  await sleep(1000)
  assert.equal(readdirSync(join(stateDir, 'antigravity')).filter(f => f.endsWith('.json')).length, 1)
  assert.equal(backend.world.requests.filter(r => r.action === 'driver_note_index').length, 2, 'the binding and the one brief')
})

test('after a compaction the conversation holds the brief again', async () => {
  const before = transcript().length
  await agy.type('/compact')
  await until('the summary', () => transcript().slice(before).some(s => s.type === 'CHECKPOINT'), 40)
  await until('agy is ready', () => agy.screen().trimEnd().split('\n').at(-1).includes('for shortcuts'))
  await agy.type('Which driver are you now, and what is the number of the last rule in your driver note index? Answer from the brief as NUMBER/ID, without tools.')
  await screenHas('341/d1')
  assert.equal(backend.world.requests.filter(r => r.action === 'driver_note_index').length, 3)
})

test('the model opens the letters and starts the listener; two letters are one wake', async () => {
  await agy.type('Call the tool driver_listen with the reason "the test", and do what its answer says. Then stop.')
  await until('one wait', () => backend.world.openWaits === 1, 60)
  assert.equal(state().mode, 'on')
  await sleep(4000)
  backend.letter('first')
  await sleep(1000)
  backend.letter('second')
  await until('the wake', () => state().wakes.count === 1, 30)
  await until('the wake is in the conversation', () => said('Subject: second') >= 1)
  assert.ok(said('New: 2.') >= 1)
  assert.equal(backend.world.maxOpenWaits, 1)
})

test('closed by hand, the model cannot open; the human can', async () => {
  await sleep(5000)
  await agy.type('/driver pause')
  await screenHas('Letters: closed by hand')
  await agy.type('Call the tool driver_listen with the reason "again" once, and tell me its answer word for word.')
  await screenHas('Only the human can open them again')
  assert.equal(state().mode, 'manual')
  backend.letter('while closed')
  await sleep(3000)
  assert.equal(state().wakes.count, 1)
  await agy.type('/driver listen')
  await screenHas('Receiving for d1')
  await until('the wake', () => state().wakes.count === 2, 60)
})

test('a session that is opened again receives once its model has started the listener', async () => {
  const { session } = state()
  agy.stop()
  await until('no wait is left', () => backend.world.openWaits === 0, 60)
  agy.start('--conversation', session)
  await isReady()
  await agy.type('Do what the system message says about letters, then stop.')
  await until('one wait', () => backend.world.openWaits === 1, 60)
  const { count } = state().wakes
  await sleep(4000)
  backend.letter('after the reopening')
  await until('the wake', () => state().wakes.count > count, 30)
  await until('the wake is in the conversation', () => said('Subject: after the reopening') >= 1)
})

test('the token is in no file but its own, and no hook failed', () => {
  const holders = readdirSync(home, { recursive: true, withFileTypes: true }).filter(d => d.isFile()).map(d => join(d.parentPath, d.name)).filter(p => readFileSync(p).includes(TOKEN))
  assert.deepEqual(holders, [join(home, '.aitelier-drivers/d1.token')])
  const errors = join(stateDir, 'errors.log')
  assert.ok(!existsSync(errors), existsSync(errors) ? readFileSync(errors, 'utf8') : '')
})
