// GENERATED from core/backend.ts by scripts/sync-core.mjs. Do not edit: edit core/backend.ts and run npm run sync.
// The State API, called as the bound driver. The token is read for each call and goes into its
// header alone: no error, log, file or message carries it.
import type { Host } from './host'

import type { Cursor, Session } from './switch'
import { ID } from './command'
import { endedAttempts, expiredLeases, privateLetters, projectLetters, type News } from './letters'
import { checkAddress, FIX, type Address } from './setup'
import { noteIndex, type Claim, type NoteIndex, type Read, type Restored } from './text'

/** The backend_url setting, as `register` last got it. */
let backend: Address = checkAddress('')
export const useBackend = (setting: unknown): void => { backend = checkAddress(typeof setting === 'string' ? setting : '') }
export const address = (): Address => backend

/** Whom a request speaks for, and the backend that knows them. A session is one. */
export type Who = { driver: string; backend: string }

/** `status` is 0 when the backend did not answer at all. `fix` is what the human can do about it. */
export class BackendError extends Error {
  readonly status: number
  readonly fix: string
  constructor(status: number, message: string, fix = '') {
    super(message)
    this.status = status
    this.fix = fix
  }
}

export async function homeOf($: Host): Promise<string> {
  const home = await $.home()
  if (!home) throw new Error('neither HOME nor USERPROFILE is set, so there is no place for the token and the state')
  return home
}

async function tokenDir($: Host): Promise<string> {
  return `${await homeOf($)}/.aitelier-drivers`
}

export async function tokenPath($: Host, driver: string): Promise<string> {
  return `${await tokenDir($)}/${driver}.token`
}

/** The drivers whose token file is on this machine, by name: no file is read. */
export async function tokenIds($: Host): Promise<string[]> {
  const folder = await tokenDir($)
  if (!(await $.fs.exists(folder))) return []
  return (await $.fs.list(folder)).map(f => f.name).filter(n => n.endsWith('.token')).map(n => n.slice(0, -6)).filter(id => ID.test(id)).sort()
}

/** What an answer that is not a success means. Its text is looked at and never repeated: it might hold the token. */
function refusal(status: number, text: string, driver: string): BackendError {
  if (status >= 300 && status < 400) return new BackendError(status, 'the backend answers with a redirect, perhaps to a sign-in page', FIX.address())
  if (text.includes('driver identity is not enabled')) return new BackendError(status, 'driver identity is not enabled on the backend', FIX.off)
  if (status === 401 || status === 403) return new BackendError(status, `the backend refused the token of ${driver} (HTTP ${status})`, FIX.refused(driver))
  if (status === 404 && /state project .* not found/.test(text)) return new BackendError(status, 'the backend has no such project')
  if (status === 404 || status === 422) return new BackendError(status, `the backend does not know this request (HTTP ${status}); it may be older than this plugin needs`, FIX.old)
  return new BackendError(status, `the backend answered HTTP ${status}`)
}

async function fetchJson($: Host, path: string, driver: string, init: { method?: string; headers?: Record<string, string>; body?: string; timeoutMs: number }): Promise<any> {
  if (backend.why) throw new BackendError(0, backend.why)
  // A redirect would carry the token to an address nobody checked.
  const r = await $.http.fetch(backend.url + path, { ...init, redirect: 'manual' })
    .catch(() => { throw new BackendError(0, 'the backend does not answer', FIX.down(backend.url)) })
  if (!r.ok) throw refusal(r.status, r.text, driver)
  try {
    return JSON.parse(r.text)
  } catch {
    throw new BackendError(r.status, 'the backend\'s answer is not JSON', FIX.old)
  }
}

async function send($: Host, who: Who, path: string, body: object | undefined, timeoutMs: number): Promise<any> {
  if (!backend.why && who.backend !== backend.url) throw new BackendError(0, 'the backend setting changed')
  const token = await $.fs.read(await tokenPath($, who.driver)).then(t => t.trim(), () => '')
  if (!token) throw new BackendError(0, `the token file of ${who.driver} cannot be read`, FIX.token(who.driver))
  const headers = { 'content-type': 'application/json', 'X-AItelier-Driver-Token': token }
  return fetchJson($, path, who.driver, body ? { method: 'POST', headers, body: JSON.stringify(body), timeoutMs } : { headers, timeoutMs })
}

/**
 * Whether driver identity is on, asked without a token; undefined when the backend tells
 * that only to those it knows. A backend that is not there, or has it off, is an error with its fix.
 */
export async function identityState($: Host): Promise<true | undefined> {
  try {
    const me = await fetchJson($, '/api/drivers/me', '', { timeoutMs: 10_000 })
    if (me?.enabled === false) throw new BackendError(200, 'driver identity is not enabled on the backend', FIX.off)
    if (me?.enabled !== true) throw new BackendError(200, 'what answers there is not an AItelier backend with drivers', FIX.old)
    return true
  } catch (error) {
    if (error instanceof BackendError && (error.status === 401 || error.status === 403)) return undefined
    throw error
  }
}

async function query($: Host, who: Who, action: string, body: object, timeoutMs = 15_000): Promise<any> {
  return send($, who, `/api/state/query/${action}`, body, timeoutMs)
}

async function projectMail($: Host, who: Who, body: object, timeoutMs?: number): Promise<any> {
  const answer = await query($, who, 'list_director_messages', body, timeoutMs)
  if (!answer.result) throw new BackendError(200, 'the project mailbox cannot be read, or there is no such project')
  return answer.result
}

/** The driver the backend takes this token for. */
export async function whoami($: Host, who: Who): Promise<string> {
  const me = await send($, who, '/api/drivers/me', undefined, 15_000)
  if (me.enabled === false) throw new BackendError(200, 'driver identity is not enabled on the backend', FIX.off)
  return String(me.driver_id ?? '')
}

/** Where the two mailboxes and the project's events stand now: a binding starts from here. */
export async function heads($: Host, who: Who, project: string, letters: string): Promise<Cursor> {
  const inbox = (await query($, who, 'list_driver_messages', { newest: true, limit: 1 })).next_after
  // Neither read has a "newest" form: a filter that matches next to nothing walks to the end in a few pages.
  let mail = 0
  for (let more = Boolean(letters); more;) {
    const page = await projectMail($, who, { project_id: letters, after: mail, limit: 100, delivery_mode: 'standing', statuses: ['resolved'] })
    mail = page.next_after
    more = page.has_more
  }
  let events = 0
  for (let more = true; more;) {
    const page = await query($, who, 'wait_for_state_change', {
      project_id: project, after: events, attempt_ids: ['none'], include_driver_inbox: false, timeout_seconds: 0, limit: 500,
    })
    events = page.next_after
    more = page.events.length === 500
  }
  return { inbox, letters: mail, events }
}

/** One wait: the news in it for this driver, and where the next one starts. */
export async function waitForNews($: Host, s: Session, from: Cursor, seconds: number): Promise<{ news: News[]; cursor: Cursor }> {
  const r = await query($, s, 'wait_for_state_change', {
    project_id: s.project, after: from.events, inbox_after: from.inbox, include_driver_inbox: true, timeout_seconds: seconds, limit: 500,
  }, (seconds + 15) * 1000)
  const mail = s.letters
    ? await projectMail($, s, { project_id: s.letters, after: from.letters, limit: 100, statuses: ['unread'] })
    : { items: [], next_after: from.letters }
  const ended = []
  for (const o of endedAttempts(r.events, s.driver)) {
    const attempt = await query($, s, 'get_attempt', { attempt_id: o.attempt }).catch(error => {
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

/**
 * The held news without the letters that were dealt with meanwhile: a busy session may have read and
 * acknowledged them by itself.
 */
export async function stillNews($: Host, s: Session, news: News[]): Promise<News[]> {
  const unread = async (mailbox: string): Promise<Set<string> | undefined> => {
    const seqs = news.flatMap(n => (n.kind === 'letter' && n.mailbox === mailbox ? [n.seq] : []))
    if (!seqs.length) return undefined
    const last = Math.max(...seqs)
    const ids = new Set<string>()
    for (let after = Math.min(...seqs) - 1, more = true; more;) {
      const body = { after, limit: 100, statuses: ['unread'] }
      const page = mailbox ? await projectMail($, s, { project_id: mailbox, ...body }) : await query($, s, 'list_driver_messages', body)
      const rows: any[] = mailbox ? page.items : page.messages
      for (const row of rows) if (!row.acked_by_me) ids.add(String((row.delivery ?? row).delivery_id))
      after = page.next_after
      more = page.matched_total > rows.length && after < last
    }
    return ids
  }
  const inbox = await unread('')
  const mail = s.letters ? await unread(s.letters) : undefined
  return news.filter(n => n.kind !== 'letter' || ((n.mailbox ? mail : inbox)?.has(n.id) ?? true))
}

function read<T>(value: Promise<T>): Promise<Read<T>> {
  return value.then(v => ({ ok: true as const, value: v }), error => ({ ok: false as const, why: error instanceof BackendError ? error.message : 'the answer has another form than expected' }))
}

export async function claimsOf($: Host, s: Session): Promise<Read<Claim[]>> {
  return read(query($, s, 'list_claims', { project_id: s.project, driver_id: s.driver, statuses: ['live'], limit: 100 }).then(a => a.claims as Claim[]))
}

/** The human's words wait for this one, so a slow backend may not hold them for long. */
const UNREAD_MS = 4000

/** Without the driver's own letters, which wake nobody either; past the first hundred they are not told apart. */
async function countUnread($: Host, s: Session, from: Cursor): Promise<number> {
  const inbox = await query($, s, 'list_driver_messages', { after: from.inbox, limit: 100, statuses: ['unread'] }, UNREAD_MS)
  const count = inbox.matched_total - inbox.messages.length + privateLetters(inbox.messages, s.driver).length
  if (!s.letters) return count
  const mail = await projectMail($, s, { project_id: s.letters, after: from.letters, limit: 100, statuses: ['unread'] }, UNREAD_MS)
  return count + mail.matched_total - mail.items.length + projectLetters(mail.items, s.letters, s.driver).length
}

/** How many unread letters came after `from`. */
export async function unreadAfter($: Host, s: Session, from: Cursor): Promise<Read<number>> {
  return read(countUnread($, s, from))
}

export async function restore($: Host, s: Session): Promise<Restored> {
  const [claims, unread, index, guidance] = await Promise.all([
    claimsOf($, s), unreadAfter($, s, s.since),
    read<NoteIndex>(query($, s, 'driver_note_index', { project_id: s.project, limit: 500 }).then(noteIndex)),
    read<string>(query($, s, 'driver_postcompact_guidance', { project_id: s.project, standing_only: true }).then(a => String(a.projection ?? ''))),
  ])
  return { claims, unread, index, guidance }
}
