// GENERATED from core/text.ts by scripts/sync-core.mjs. Do not edit: edit core/text.ts and run npm run sync.
// The words the human and the model read: the restore brief, the status, the list, the band.
import { isAlive, isBound, short, type Session } from './switch'
import { NOT_INSTRUCTIONS, type Tally } from './letters'

/** A read from the backend: its value, or why there is none. A failed read is never shown as "none". */
export type Read<T> = { ok: true; value: T } | { ok: false; why: string }

export type Claim = { claim_id: string; node_key: string; purpose: string; fence: number; lease_expires_at: string; reclaimable_at?: string }
export type NoteIndex = { lines: string[]; isTruncated: boolean }

const failed = (what: string, why: string): string => `${what}: could not be read (${why}); this does not mean there are none`

/** The current entries of a driver note, one line each, whole. */
export function noteIndex(answer: any): NoteIndex {
  const current = (answer.entries as any[]).filter(e => (e.lifecycle ?? 'current') === 'current')
  return {
    lines: current.map(e => `${e.entry_id} ${String(e.assertion).replace(/\n/g, ' ')}${e.landed ? `  [landed: ${e.landed}]` : ''}`),
    isTruncated: answer.truncated === true,
  }
}

export function claimLines(claims: Read<Claim[]>): string[] {
  if (!claims.ok) return [failed('Tasks I hold', claims.why)]
  if (!claims.value.length) return ['Tasks I hold: none']
  return [
    `Tasks I hold (${claims.value.length}):`,
    ...claims.value.map(c => `- ${c.node_key} · ${c.purpose} · fence ${c.fence} · lease until ${c.lease_expires_at}${c.reclaimable_at ? `, others can take it over from ${c.reclaimable_at}` : ''} · ${c.claim_id}`),
  ]
}

export function modeText(s: Session): string {
  const why = s.reason ? `${s.by}: ${s.reason}` : ''
  if (s.mode === 'on') return `receiving${why ? ` (${why})` : ''}`
  if (s.mode === 'manual') return `closed by hand${why ? ` (${why})` : ''}; only the human can open them`
  return `off${why ? ` (${why})` : ''}`
}

const unreadLine = (unread: Read<number>): string => (unread.ok ? `Unread since the binding: ${unread.value}` : failed('Unread letters', unread.why))
const some = (n: number, what: string): string[] => (n ? [`${n} ${what}${n === 1 ? '' : 's'}`] : [])
/** In words, and empty for nothing. */
export const tallyText = (t: Tally): string => [...some(t.private, 'private letter'), ...some(t.public, 'public letter'), ...some(t.notices, 'notice')].join(', ')
/** What the loop has fetched, not yet given to the model, and not found dealt with; nothing once the loop has stopped. */
const heldNow = (s: Session, now: number): string => (s.mode === 'on' && isAlive(s, now) && s.holding ? tallyText(s.holding) : '')
const wakesToday = (s: Session, day: string): number => (s.wakes.day === day ? s.wakes.count : 0)

export type Restored = { claims: Read<Claim[]>; unread: Read<number>; index: Read<NoteIndex>; guidance: Read<string> }

/** Who keeps what, for a session that has a plan of its own as well. */
const BOOKS = 'State keeps the work: which tasks there are, who does them, and when one is done. If this session also keeps a plan of its own, the plan names a task\'s id and does not copy the task, and a letter does not move its focus.'

/** What a session needs to go on as the driver, at its start, its reopening and after a compaction. */
export function briefText(s: Session, r: Restored): string {
  const index = !r.index.ok ? [failed(`Driver note index of ${s.project}`, r.index.why)] : [
    `Driver note index of ${s.project} (${r.index.value.lines.length} current entries, one per line: entry_id assertion). Where one contradicts your plan, trust it first, then verify. get_driver_note_entry reads an entry whole:`,
    ...r.index.value.lines,
    ...(r.index.value.isTruncated ? ['(The backend gave the first 500 only and there are more: search_driver_note_entries reads the rest.)'] : []),
  ]
  return [
    '<driver-brief>',
    `You are the AItelier driver \`${s.driver}\` on project \`${s.project}\`${s.letters ? `, and also read the mailbox of project \`${s.letters}\`` : ''}. Session ${short(s.session)}.`,
    ...claimLines(r.claims),
    BOOKS,
    `Letters: ${modeText(s)}. ${s.mode === 'on' ? 'New ones wake you; pause them with driver_pause when you do not need them for now.' : s.mode === 'auto' ? 'Open them with driver_listen when you need to wait for one.' : ''}`.trim(),
    unreadLine(r.unread),
    `About letters: ${NOT_INSTRUCTIONS}`,
    ...index,
    r.guidance.ok ? `Standing guidance:\n${r.guidance.value || 'none'}` : failed('Standing guidance', r.guidance.why),
    '</driver-brief>',
  ].join('\n')
}

export function statusText(s: Session, now: number, unread: Read<number>, claims: Read<Claim[]>, trouble: string): string {
  return [
    `driver ${s.driver} · project ${s.project}${s.letters ? ` · mailbox of ${s.letters}` : ''} · session ${short(s.session)} · ${s.backend}`,
    `Letters: ${modeText(s)}${trouble ? ` · ${trouble}` : ''}`,
    ...(heldNow(s, now) ? [`Not dealt with yet: ${heldNow(s, now)}. They wake this session when its turn ends, without those dealt with by then. Private is what came to this driver, public what came to a project's mailbox; a notice is an ended attempt or an expired lease.`] : []),
    `Wakes today: ${wakesToday(s, dayOf(now))}`,
    unreadLine(unread),
    ...claimLines(claims),
  ].join('\n')
}

/** The line the human's next words carry while the switch is off; none when nothing came. */
export function closedLine(s: Session, news: Read<number>): string {
  const how = s.mode === 'manual' ? 'closed by hand' : 'off'
  if (!news.ok) return `[driver] Letters are ${how}. Whether new ones came could not be read: ${news.why}`
  return news.value ? `[driver] Letters are ${how}. New since then: ${news.value}` : ''
}

export function listText(sessions: readonly Session[], self: string, now: number, day: string, at: (ms: number) => string): string {
  const bound = sessions.filter(isBound).sort((a, b) => b.lastHumanAt - a.lastHumanAt)
  if (!bound.length) return 'No session on this machine is bound to a driver.'
  return bound.map(s => [
    `${short(s.session)}${s.session === self ? ' (this one)' : ''}`, `${s.driver} · ${s.project}`,
    modeText(s) + (s.mode === 'on' && !isAlive(s, now) ? ', but the session is not running' : ''),
    `human last spoke ${at(s.lastHumanAt)}`, `wakes today: ${wakesToday(s, day)}`, s.cwd,
  ].join(' · ')).join('\n')
}

/** What the band above the prompt draws. */
export type View = { line: string; isOn: boolean }

export function toView(s: Session, now: number, trouble: string): View {
  const held = heldNow(s, now)
  const mode = s.mode === 'on' ? `receiving${held ? `, not dealt with yet: ${held}` : ''}` : s.mode === 'manual' ? 'letters closed by hand' : 'letters off'
  return {
    line: ['driver ' + s.driver, s.project, trouble ? `${mode}, ${trouble}` : mode, `wakes today: ${wakesToday(s, dayOf(now))}`].join(' · '),
    isOn: s.mode === 'on',
  }
}

const two = (n: number): string => String(n).padStart(2, '0')
/** The local date, which "today" means. */
export const dayOf = (ms: number): string => { const d = new Date(ms); return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}` }
export const timeOf = (ms: number): string => { const d = new Date(ms); return `${dayOf(ms)} ${two(d.getHours())}:${two(d.getMinutes())}` }
