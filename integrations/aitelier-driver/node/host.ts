// The core's Host on plain node, for the harnesses whose plugins run there.
import { createHash } from 'node:crypto'
import { access, mkdir, open, readdir, readFile, rename, rm, stat, writeFile } from 'node:fs/promises'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'

import type { Host } from '../core/host'

/** The state directory that all harnesses share. */
export const stateDir = (): string => join(homedir(), '.local/state/aitelier-driver')

const sleep = (ms: number): Promise<void> => new Promise(done => setTimeout(done, ms))
const isMissing = (error: unknown): boolean => (error as NodeJS.ErrnoException).code === 'ENOENT'

/** What the file holds, as a number: 0 for no file. */
async function versionOf(path: string): Promise<number> {
  try {
    return createHash('sha256').update(await readFile(path)).digest().readUIntBE(0, 6) + 1
  } catch (error) {
    if (isMissing(error)) return 0
    throw error
  }
}

const LOCK_STALE_MS = 10_000

/** Runs with the file's lock held; a lock whose owner died is taken after ten seconds. */
export async function locked<T>(path: string, run: () => Promise<T>): Promise<T> {
  const lock = `${path}.lock`
  await mkdir(dirname(path), { recursive: true, mode: 0o700 })
  for (;;) {
    try {
      await (await open(lock, 'wx')).close()
      break
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
      const age = await stat(lock).then(s => Date.now() - s.mtimeMs, () => 0)
      if (age > LOCK_STALE_MS) await rm(lock, { force: true })
      else await sleep(20)
    }
  }
  try {
    return await run()
  } finally {
    await rm(lock, { force: true })
  }
}

/** Replaces the file in one step, so that no reader meets half of it. */
export async function replace(path: string, text: string): Promise<void> {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 })
  const temporary = `${path}.${process.pid}.${Math.random().toString(36).slice(2)}`
  await writeFile(temporary, text, { mode: 0o600 })
  await rename(temporary, path)
}

export const nodeHost = (session: Host['session']): Host => ({
  home: async () => homedir(),
  clock: { now: async () => Date.now(), sleep, after: (ms, run) => setTimeout(run, ms) },
  fs: {
    exists: path => access(path).then(() => true, () => false),
    list: async path => (await readdir(path)).map(name => ({ name })),
    read: path => readFile(path, 'utf8'),
    stat: async path => ({ version: await versionOf(path) }),
    write: (path, text, { ifVersion }) => locked(path, async () => {
      if ((await versionOf(path)) !== ifVersion) return { isSet: false }
      await replace(path, text)
      return { isSet: true }
    }),
  },
  http: {
    async fetch(url, { timeoutMs, ...init }) {
      const answer = await fetch(url, { ...init, signal: AbortSignal.timeout(timeoutMs) })
      return { ok: answer.ok, status: answer.status, text: await answer.text() }
    },
  },
  session,
})

/** The backend's address for the harnesses without a settings form of their own: the first line of a file. */
export const BACKEND_FILE = '~/.config/aitelier-driver/backend_url'
export const backendSetting = (): Promise<string> =>
  readFile(join(homedir(), BACKEND_FILE.slice(2)), 'utf8').then(t => t.split('\n')[0]!.trim(), error => { if (isMissing(error)) return ''; throw error })
export const SETTING_TEXT = `the address in ${BACKEND_FILE} (mkdir -p ~/.config/aitelier-driver && echo <address> > ${BACKEND_FILE})`
