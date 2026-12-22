// The local files: one per session, written by that session, and one the sessions share.
import type { EngineInterface } from 'claude-code'

import { EMPTY_CONTROL, settle, type Control, type Session } from '../src/switch'
import { ID } from '../src/command'
import { address, homeOf } from './backend'

async function dir($: EngineInterface): Promise<string> {
  return `${await homeOf($)}/.local/state/aitelier-driver`
}
async function sessionPath($: EngineInterface, session: string): Promise<string> {
  return `${await dir($)}/sessions/${session}.json`
}

/** The file's value and version. A file that cannot be read is an error, never "no file": it may hold a manual close. */
async function load<T>($: EngineInterface, path: string): Promise<{ value: T | undefined; version: number }> {
  for (let tries = 0; ; tries++) {
    if (!(await $.fs.exists(path))) return { value: undefined, version: 0 }
    const { version = 0 } = await $.fs.stat(path)
    try {
      return { value: JSON.parse(await $.fs.read(path)) as T, version }
    } catch {
      // A reader can meet a write half done.
      if (tries === 3) throw new Error(`the state file cannot be read: ${path}`)
      await $.clock.sleep(50)
    }
  }
}

/** Reads, changes and writes a file as one step; `change` returns what it was given to leave the file alone. */
async function edit<T>($: EngineInterface, path: string, change: (old: T | undefined) => T | undefined): Promise<T | undefined> {
  for (let tries = 0; tries < 10; tries++) {
    const { value, version } = await load<T>($, path)
    const next = change(value)
    if (next === value || next === undefined) return value
    if ((await $.fs.write(path, `${JSON.stringify(next, null, 1)}\n`, { ifVersion: version })).isSet) return next
  }
  throw new Error(`other sessions keep changing the state file: ${path}`)
}

export async function readControl($: EngineInterface): Promise<Control> {
  return (await load<Control>($, `${await dir($)}/control.json`)).value ?? EMPTY_CONTROL
}

export async function editControl($: EngineInterface, change: (old: Control) => Control): Promise<void> {
  await edit<Control>($, `${await dir($)}/control.json`, old => change(old ?? EMPTY_CONTROL))
}

/** Another session as it stands now, with the pauses it has not seen yet. Its file is only read. */
export async function readSession($: EngineInterface, session: string): Promise<Session | undefined> {
  const { value } = await load<Session>($, await sessionPath($, session))
  return value && settle(value, await readControl($), await $.clock.now())
}

/** Changes this session's own file; `change` sees it with the other sessions' commands applied. */
export async function editSession($: EngineInterface, session: string, change: (s: Session | undefined) => Session | undefined = s => s): Promise<Session | undefined> {
  const control = await readControl($)
  const now = await $.clock.now()
  return edit<Session>($, await sessionPath($, session), old => change(old && settle(old, control, now, address().url)))
}

export async function allSessions($: EngineInterface): Promise<Session[]> {
  const folder = `${await dir($)}/sessions`
  if (!(await $.fs.exists(folder))) return []
  const ids = (await $.fs.list(folder)).map(f => f.name).filter(n => n.endsWith('.json')).map(n => n.slice(0, -5)).filter(id => ID.test(id))
  return (await Promise.all(ids.map(id => readSession($, id).catch(() => undefined)))).filter(s => s !== undefined)
}
