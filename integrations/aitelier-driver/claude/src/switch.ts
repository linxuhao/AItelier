// GENERATED from core/switch.ts by scripts/sync-core.mjs. Do not edit: edit core/switch.ts and run npm run sync.
// The letter switch: who may open and close it, and what another session's command does to it.
// No I/O here: files.ts reads and writes, these functions say what goes in the files.
import { names } from './host'
import type { Tally } from './letters'

/** auto: off, the human or the model may open. on: receiving. manual: off, only the human may open. */
export type Mode = 'auto' | 'on' | 'manual'
export type Actor = 'human' | 'model'

export type Cursor = { inbox: number; letters: number; events: number }

/** One session's file, written by that session alone. */
export type Session = {
  v: 1
  session: string
  cwd: string
  /** Empty strings once unbound: the file stays, so a manual close survives a new binding. */
  driver: string
  project: string
  /** The address it was bound at: the cursors mean nothing to another backend. */
  backend: string
  /** A project whose public mailbox this session reads as well. */
  letters: string
  mode: Mode
  modeAt: number
  /** Who set the mode and why, for the status text. */
  by: Actor | 'system'
  reason: string
  /** Where the letters began at the binding: older unread ones are not counted. */
  since: Cursor
  /** What was already delivered to the model. */
  cursor: Cursor
  /** The one wait loop that may act for this session; a newer one replaces it. */
  loop: string
  /** Why the loop is not receiving at the moment. */
  trouble?: string
  /** When the loop last ran: a receiver that stopped running holds nothing. */
  aliveAt: number
  /** What the loop holds until the session's turn ends. */
  holding?: Tally
  wakes: { day: string; count: number }
  lastHumanAt: number
  /** Set by a first /driver stop that found claims; the second one unbinds. */
  stopAsked: boolean
}

/** The file every session reads: what one session tells the others. */
export type Control = {
  v: 1
  /** When /driver pause all last ran. */
  pausedAll: number
  /** When a session was last paused from another one. */
  paused: Record<string, number>
  /** Which session receives for a driver. */
  listener: Record<string, string>
}

export const EMPTY_CONTROL: Control = { v: 1, pausedAll: 0, paused: {}, listener: {} }
export const NO_CURSOR: Cursor = { inbox: 0, letters: 0, events: 0 }

/** A receiver whose loop has not run for this long is not open any more. A cycle is at most about two minutes. */
export const ALIVE_MS = 180_000

export const isBound = (s: Session | undefined): s is Session => Boolean(s?.driver)
export const isAlive = (s: Session, now: number): boolean => s.mode === 'on' && now - s.aliveAt < ALIVE_MS

const set = (s: Session, mode: Mode, by: Session['by'], reason: string, now: number): Session =>
  ({ ...s, mode, by, reason, modeAt: now, aliveAt: now, stopAsked: false, trouble: '' })

export type Binding = { session: string; cwd: string; backend: string; driver: string; project: string; letters: string; since: Cursor }

/** A binding never opens the switch, and never softens a manual close. */
export function bind(old: Session | undefined, b: Binding, now: number): Session {
  const manual = old?.mode === 'manual'
  return {
    v: 1, ...b, cursor: b.since,
    mode: manual ? 'manual' : 'auto',
    modeAt: manual ? old.modeAt : now,
    by: manual ? old.by : 'system',
    reason: manual ? old.reason : '',
    loop: '', aliveAt: 0, stopAsked: false,
    wakes: old?.wakes ?? { day: '', count: 0 },
    lastHumanAt: old?.lastHumanAt ?? now,
  }
}

export const unbind = (s: Session, now: number): Session =>
  ({ ...set(s, 'manual', 'human', `${names.command} stop`, now), driver: '', project: '', letters: '', loop: '' })

/**
 * The session as the other sessions' commands leave it: read this, never the file alone.
 * `backend` is the address set now, given for the reader's own session: a switch that is on
 * does not stay on under another one.
 */
export function settle(s: Session, control: Control, now: number, backend = s.backend): Session {
  if (!isBound(s)) return s
  const pausedAt = Math.max(control.pausedAll, control.paused[s.session] ?? 0)
  if (pausedAt > s.modeAt) {
    const reason = pausedAt === control.pausedAll ? `${names.command} pause all` : 'closed from another session'
    return { ...set(s, 'manual', 'human', reason, now), modeAt: pausedAt }
  }
  if (s.mode === 'on' && s.backend !== backend) return set(s, 'auto', 'system', 'the backend setting changed', now)
  if (s.mode === 'on' && control.listener[s.driver] !== s.session) {
    return set(s, 'auto', 'system', `session ${short(control.listener[s.driver] ?? '?')} took over`, now)
  }
  return s
}

export const refusedManual = (): string => `The human closed the letters by hand. Only the human can open them again, with \`${names.command} listen\`.`

/**
 * Why this session may not open now, or undefined. `holder` is the settled session that
 * holds the driver's receiving right, when it is another one.
 */
export function refuseListen(s: Session, actor: Actor, isTake: boolean, holder: Session | undefined, now: number): string | undefined {
  if (s.mode === 'manual' && actor !== 'human') return refusedManual()
  // The holder may have been bound to another driver since: it receives for that one, and this right is free.
  if (!holder || holder.session === s.session || holder.driver !== s.driver || !isAlive(holder, now)) return undefined
  if (isTake && actor === 'human') return undefined
  return `Session ${short(holder.session)} (${holder.cwd}) is receiving for ${s.driver}, and only one session may receive for a driver. The human can take over with \`${names.command} listen --take\`.`
}

export const listen = (s: Session, actor: Actor, reason: string, now: number): Session => set(s, 'on', actor, reason, now)

/** The human's close is manual. The model's is automatic, and never softens a manual one. */
export function pause(s: Session, actor: Actor, reason: string, now: number): Session {
  if (actor === 'human') return set(s, 'manual', 'human', reason, now)
  return s.mode === 'on' ? set(s, 'auto', 'model', reason, now) : s
}

/** The first eight characters: enough to tell sessions apart and to name one in a command. */
export const short = (session: string): string => session.slice(0, 8)

export function countWake(s: Session, cursor: Cursor, day: string): Session {
  return { ...s, cursor, wakes: { day, count: (s.wakes.day === day ? s.wakes.count : 0) + 1 } }
}
