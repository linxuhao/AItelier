// What the short-lived hook processes of one session have to remember between them.
import { readdir, readFile, rm, stat } from 'node:fs/promises'
import { join } from 'node:path'

import { replace, stateDir } from './host'

export type Memo = {
  session: string
  cwd: string
  /** The harness process the session is open in, by its id; the plugin's other processes are its children too. */
  owner: number
  /** The harness's own settings folder, for the commands sent to it. */
  home: string
  /** Whether the conversation holds the brief. */
  isBriefed: boolean
  /** The last line about letters that came while closed. */
  told: string
  /** The step of the human's last prompt that was looked at, where a hook sees the same one again. */
  step: number
  /** The last step there was when the brief went in, where only the transcript tells of a compaction. */
  briefStep: number
}

const dir = (harness: string): string => join(stateDir(), harness)
const pathOf = (harness: string, session: string): string => join(dir(harness), `${session}.json`)

export async function readMemo(harness: string, session: string): Promise<Memo | undefined> {
  // A memo that cannot be read costs one more brief: no reason to stop the human's work.
  return readFile(pathOf(harness, session), 'utf8').then(t => JSON.parse(t) as Memo, () => undefined)
}
export const writeMemo = (harness: string, memo: Memo): Promise<void> => replace(pathOf(harness, memo.session), `${JSON.stringify(memo)}\n`)
export const dropMemo = (harness: string, session: string): Promise<void> => rm(pathOf(harness, session), { force: true })

/** A wake that was sent and has not started its turn yet; its own file, because another process writes it. */
const sentPath = (harness: string, session: string): string => join(dir(harness), `${session}.sent`)
export const markSent = (harness: string, session: string): Promise<void> => replace(sentPath(harness, session), '')
export const clearSent = (harness: string, session: string): Promise<void> => rm(sentPath(harness, session), { force: true })
/** After half an hour one that never started is given up, and the next may go. */
export const isUnderWay = (harness: string, session: string): Promise<boolean> =>
  stat(sentPath(harness, session)).then(s => Date.now() - s.mtimeMs < 1_800_000, () => false)

export async function allMemos(harness: string): Promise<Memo[]> {
  const files = await readdir(dir(harness)).catch(() => [])
  return (await Promise.all(files.filter(f => f.endsWith('.json')).map(f => readMemo(harness, f.slice(0, -5))))).filter(m => m !== undefined)
}
