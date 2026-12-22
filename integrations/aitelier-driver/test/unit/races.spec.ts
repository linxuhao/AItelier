// Two acts at the same moment: the human's close, and two listeners of one Antigravity session.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { Driver, Live } from '../../core/driver'
import type { Harness, Host } from '../../core/host'
import { DEFAULT_BACKEND } from '../../core/setup'
import { bind, pause, refusedManual, type Session } from '../../core/switch'

const PATH = '/h/.local/state/aitelier-driver/sessions/s1.json'

test('the human closes while the model opens: the letters stay closed', async () => {
  const files = new Map<string, string>()
  const versions = new Map<string, number>()
  const put = (path: string, text: string) => { files.set(path, text); versions.set(path, (versions.get(path) ?? 0) + 1) }
  put(PATH, JSON.stringify(bind(undefined, { session: 's1', cwd: '/w', backend: DEFAULT_BACKEND, driver: 'd1', project: 'p1', letters: '', since: { inbox: 0, letters: 0, events: 0 } }, 100)))
  let loops = 0
  const io: Host = {
    home: async () => '/h',
    clock: { now: async () => 1000, sleep: async () => undefined, after: () => { loops += 1 } },
    fs: {
      exists: async path => files.has(path),
      list: async () => [{ name: 's1.json' }],
      read: async path => files.get(path)!,
      stat: async path => ({ version: versions.get(path) ?? 0 }),
      async write(path, text, { ifVersion }) {
        if ((versions.get(path) ?? 0) !== ifVersion) return { isSet: false }
        put(path, text)
        // The model has been let through and takes the right to receive. Now the human closes.
        if (path.endsWith('control.json')) put(PATH, JSON.stringify(pause(JSON.parse(files.get(PATH)!) as Session, 'human', '/driver pause', 1000)))
        return { isSet: true }
      },
    },
    http: { fetch: async () => { throw new Error('nothing is asked of the backend') } },
    session: { id: async () => 's1', cwd: async () => '/w' },
  }
  const harness = { io, isLoopHere: true, isIdle: async () => true, show: async () => undefined } as unknown as Harness
  assert.deepEqual(await new Driver(harness, new Live()).tool('driver_listen', { reason: 'r' }), { text: refusedManual(), isRefused: true })
  assert.equal((JSON.parse(files.get(PATH)!) as Session).mode, 'manual')
  assert.equal(loops, 0)
})

test('of the listeners started for one Antigravity session at once one stays, because each looks and claims under a lock', async () => {
  const home = mkdtempSync(join(tmpdir(), 'aitelier-driver-listeners-'))
  const dir = join(home, '.local/state/aitelier-driver/antigravity')
  const file = join(dir, 's1.listener')
  const script = fileURLToPath(new URL('../../antigravity/dist/listen.mjs', import.meta.url))
  mkdirSync(dir, { recursive: true })
  // The lock is taken: all of them come to it, and none may claim yet.
  writeFileSync(`${file}.lock`, '')
  const all = [1, 2, 3, 4].map(() => spawn(process.execPath, [script, 's1'], { env: { HOME: home, ANTIGRAVITY_AGENTAPI_EXE: '/bin/false' }, stdio: 'ignore' }))
  const left = () => all.filter(p => p.exitCode === null)
  try {
    await new Promise(done => setTimeout(done, 1500))
    assert.equal(existsSync(file), false)
    assert.equal(left().length, 4)
    rmSync(`${file}.lock`)
    for (const end = Date.now() + 5000; left().length > 1 && Date.now() < end;) await new Promise(done => setTimeout(done, 50))
    assert.equal(left().length, 1)
    assert.equal(Number(readFileSync(file, 'utf8')), left()[0]!.pid)
  } finally {
    for (const p of all) p.kill('SIGKILL')
    rmSync(home, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
  }
})
