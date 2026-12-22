// The State API, called as the bound driver. The token is read for each call and goes into its
// header alone: no error, log, file or message carries it.
import type { EngineInterface } from 'claude-code'

import type { Cursor, Session } from '../src/switch'
import { endedAttempts, expiredLeases, privateLetters, projectLetters, type News } from '../src/letters'
import { noteIndex, type Claim, type NoteIndex, type Read, type Restored } from '../src/text'

const BASE = 'http://127.0.0.1:4444'

/** `status` is 0 when the backend did not answer at all. */
export class BackendError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

export async function homeOf($: EngineInterface): Promise<string> {
  const home = await $.env.get('HOME')
  if (!home) throw new Error('HOME 没有设置')
  return home
}

export async function tokenPath($: EngineInterface, driver: string): Promise<string> {
  return `${await homeOf($)}/.aitelier-drivers/${driver}.token`
}

async function send($: EngineInterface, driver: string, path: string, body: object | undefined, timeoutMs: number): Promise<any> {
  const token = await $.fs.read(await tokenPath($, driver)).then(t => t.trim(), () => '')
  if (!token) throw new BackendError(0, `${driver} 的 token 文件读不到`)
  const headers = { 'content-type': 'application/json', 'X-AItelier-Driver-Token': token }
  const r = await $.http.fetch(BASE + path, body ? { method: 'POST', headers, body: JSON.stringify(body), timeoutMs } : { headers, timeoutMs })
    .catch(() => { throw new BackendError(0, '后端连不上') })
  if (!r.ok) throw new BackendError(r.status, `后端返回 HTTP ${r.status}`)
  try {
    return JSON.parse(r.text)
  } catch {
    throw new BackendError(r.status, '后端的回答不是 JSON')
  }
}

async function query($: EngineInterface, driver: string, action: string, body: object, timeoutMs = 15_000): Promise<any> {
  return send($, driver, `/api/state/query/${action}`, body, timeoutMs)
}

async function projectMail($: EngineInterface, driver: string, body: object, timeoutMs?: number): Promise<any> {
  const answer = await query($, driver, 'list_director_messages', body, timeoutMs)
  if (!answer.result) throw new BackendError(200, '公共信箱读不到')
  return answer.result
}

/** The driver the backend takes this token for. */
export async function whoami($: EngineInterface, driver: string): Promise<string> {
  return String((await send($, driver, '/api/drivers/me', undefined, 15_000)).driver_id ?? '')
}

/** Where the two mailboxes and the project's events stand now: a binding starts from here. */
export async function heads($: EngineInterface, driver: string, project: string, letters: string): Promise<Cursor> {
  const inbox = (await query($, driver, 'list_driver_messages', { newest: true, limit: 1 })).next_after
  // Neither read has a "newest" form: a filter that matches next to nothing walks to the end in a few pages.
  let mail = 0
  for (let more = Boolean(letters); more;) {
    const page = await projectMail($, driver, { project_id: letters, after: mail, limit: 100, delivery_mode: 'standing', statuses: ['resolved'] })
    mail = page.next_after
    more = page.has_more
  }
  let events = 0
  for (let more = true; more;) {
    const page = await query($, driver, 'wait_for_state_change', {
      project_id: project, after: events, attempt_ids: ['none'], include_driver_inbox: false, timeout_seconds: 0, limit: 500,
    })
    events = page.next_after
    more = page.events.length === 500
  }
  return { inbox, letters: mail, events }
}

/** One wait: the news in it for this driver, and where the next one starts. */
export async function waitForNews($: EngineInterface, s: Session, from: Cursor, seconds: number): Promise<{ news: News[]; cursor: Cursor }> {
  const r = await query($, s.driver, 'wait_for_state_change', {
    project_id: s.project, after: from.events, inbox_after: from.inbox, include_driver_inbox: true, timeout_seconds: seconds, limit: 500,
  }, (seconds + 15) * 1000)
  const mail = s.letters
    ? await projectMail($, s.driver, { project_id: s.letters, after: from.letters, limit: 100, statuses: ['unread'] })
    : { items: [], next_after: from.letters }
  const ended = []
  for (const o of endedAttempts(r.events, s.driver)) {
    const attempt = await query($, s.driver, 'get_attempt', { attempt_id: o.attempt }).catch(error => {
      // An attempt the backend will not show is not this driver's; an outage is tried again.
      if (error.status >= 400 && error.status < 500) return {}
      throw error
    })
    if (attempt.owner_driver_id === s.driver) ended.push(o)
  }
  return {
    news: [
      ...privateLetters(r.driver_inbox ?? [], s.driver), ...projectLetters(mail.items, s.letters, s.driver),
      ...ended, ...expiredLeases(r.events, s.driver),
    ],
    cursor: { inbox: r.next_inbox_after, letters: mail.next_after, events: r.next_after },
  }
}

function read<T>(value: Promise<T>): Promise<Read<T>> {
  return value.then(v => ({ ok: true as const, value: v }), error => ({ ok: false as const, why: error instanceof BackendError ? error.message : '回答的格式不对' }))
}

export async function claimsOf($: EngineInterface, s: Session): Promise<Read<Claim[]>> {
  return read(query($, s.driver, 'list_claims', { project_id: s.project, driver_id: s.driver, statuses: ['live'], limit: 100 }).then(a => a.claims as Claim[]))
}

/** The human's words wait for this one, so a slow backend may not hold them for long. */
const UNREAD_MS = 4000

async function countUnread($: EngineInterface, s: Session, from: Cursor): Promise<number> {
  const own = await query($, s.driver, 'list_driver_messages', { after: from.inbox, limit: 1, statuses: ['unread'] }, UNREAD_MS)
  const mail = s.letters ? await projectMail($, s.driver, { project_id: s.letters, after: from.letters, limit: 1, statuses: ['unread'] }, UNREAD_MS) : { matched_total: 0 }
  return own.matched_total + mail.matched_total
}

/** How many unread letters came after `from`. */
export async function unreadAfter($: EngineInterface, s: Session, from: Cursor): Promise<Read<number>> {
  return read(countUnread($, s, from))
}

export async function restore($: EngineInterface, s: Session): Promise<Restored> {
  const [claims, unread, index, guidance] = await Promise.all([
    claimsOf($, s), unreadAfter($, s, s.since),
    read<NoteIndex>(query($, s.driver, 'driver_note_index', { project_id: s.project, limit: 500 }).then(noteIndex)),
    read<string>(query($, s.driver, 'driver_postcompact_guidance', { project_id: s.project, standing_only: true }).then(a => String(a.projection ?? ''))),
  ])
  return { claims, unread, index, guidance }
}
