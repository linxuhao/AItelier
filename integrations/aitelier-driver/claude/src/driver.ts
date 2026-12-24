// GENERATED from core/driver.ts by scripts/sync-core.mjs. Do not edit: edit core/driver.ts and run npm run sync.
// A driver session in any harness: binding, the brief, the letter switch, the wait loop and the /driver command.
import { address, BackendError, claimsOf, heads, identityState, restore, tokenIds, tokenPath, stillNews, unreadAfter, waitForNews, whoami } from './backend'
import { parseCommand, usage } from './command'
import { allSessions, editControl, editSession, readControl, readSession } from './files'
import { names, type Harness, type Host } from './host'
import { backoffMs, isDue, RECHECK_MS, tally, waitSeconds, wakeText, type Held } from './letters'
import { FIX, guideText, movedText, type Step } from './setup'
import { bind, countWake, isAlive, isBound, listen, pause, refuseListen, short, unbind, type Actor, type Session } from './switch'
import { briefText, claimLines, closedLine, dayOf, listText, modeText, statusText, tallyText, timeOf } from './text'

const unbound = (): string => `This session is not bound to a driver. The human can type \`${names.command}\` to see what is needed.`

/** What the model may say about each of the two tools. */
export const TOOLS = {
  driver_listen: 'Start receiving: new letters to you as this AItelier driver, attempts of yours that others ended and your expired leases then wake this session. Each wake costs the user quota, so open it only when you really wait for something. After the human closed it by hand you cannot open it.',
  driver_pause: 'Pause the letters: nothing wakes you, they stay in State and are not lost, and you can open them again. Use it when you do not need to wait for now, so as not to waste quota.',
} as const
export const REASON = { type: 'object', properties: { reason: { type: 'string', description: 'Why, in one sentence. The human sees it.' } }, required: ['reason'] }

/** What a process remembers of the sessions in it. A restart loses it, and nothing here has to outlive one. */
export class Live {
  /** The sessions whose loop runs here: one that a process left goes on until its wait ends. */
  loops = new Set<string>()
  /** The last line about letters that came while closed: the same one is not said twice. */
  told = ''
  /** Why the loop here is not receiving at the moment. */
  trouble = ''
}

/** What went wrong, and for the backend what to do about it. */
export const problem = (error: unknown): string =>
  error instanceof BackendError && error.fix ? `${error.message}\n\n${error.fix}` : error instanceof Error ? error.message : String(error)

export type Answer = { text: string; isRefused: boolean }

export class Driver {
  private readonly io: Host
  private readonly h: Harness
  private readonly live: Live
  constructor(h: Harness, live: Live) {
    this.io = h.io
    this.h = h
    this.live = live
  }

  private async publish(s: Session | undefined): Promise<void> {
    const trouble = !isBound(s) ? '' : movedText(s, address()) ? 'the backend changed: bind again' : s.mode === 'on' ? this.live.trouble || (s.trouble ?? '') : ''
    await this.h.show(s, trouble)
  }

  /** This session as it stands, with the other sessions' commands applied and kept. */
  async current(): Promise<Session | undefined> {
    const s = await editSession(this.io, await this.io.session.id())
    await this.publish(s)
    return s
  }

  // ---- receiving ---------------------------------------------------------------------

  /**
   * Starts this session's one loop, unless it runs already. One of an earlier copy of the module does
   * not wait on beside it: a reload cuts its request off (measured on 2.1.355).
   */
  private startLoop(session: string): void {
    if (!this.h.isLoopHere) return
    if (this.live.loops.has(session)) return
    this.live.loops.add(session)
    const id = Math.random().toString(36).slice(2)
    this.io.clock.after(1, () => void this.receive(session, id).catch(() => undefined))
  }

  private async receive(session: string, loop: string) {
    let held: Held | undefined
    let failures = 0
    let isNamed = false
    /** When the backend last said which of the held letters are still open. */
    let checkedAt = 0
    /** The count on screen; an earlier loop may have left one there, so the first look draws it anew. */
    let shown: string | undefined
    const seenLeases = new Set<string>()
    /**
     * The session while this loop still acts for it. The first look puts the loop's name in the file,
     * at which one that an earlier copy of the module left ends. Cursors past mere noise are kept on the way.
     */
    const mine = async (): Promise<Session | undefined> => {
      if ((await this.io.session.id()) !== session) return undefined
      const now = await this.io.clock.now()
      const quiet = held && !held.news.length ? { cursor: held.cursor } : {}
      const holding = tally(held?.news ?? [])
      const s = await editSession(this.io, session, old => (old?.mode === 'on' && (!isNamed || old.loop === loop) ? { ...old, ...quiet, loop, aliveAt: now, holding } : old))
      if (s?.mode !== 'on' || s.loop !== loop) return undefined
      isNamed = true
      const count = tallyText(holding)
      if (count !== shown) await this.publish(s)
      shown = count
      return s
    }
    for (;;) {
      try {
        const s = await mine()
        if (!s) break
        held ??= { news: [], since: 0, last: 0, cursor: s.cursor }
        if (isDue(held, await this.h.isIdle(), await this.io.clock.now())) {
          held = { ...held, news: await stillNews(this.io, s, held.news) }
          // Another loop may have taken over, or the human closed, while that was asked.
          if (!held.news.length || !(await mine())) continue
          // Where a wake passes no hook for prompts, a due brief goes with it here.
          const due = (await this.h.briefed.get()) === session ? [] : [await this.brief(s)]
          await this.h.deliver([...due, wakeText(held.news, s.driver, s.project)].join('\n\n')).catch(async () => {
            if (due.length) await this.h.briefed.set('')
            throw new BackendError(0, 'the wake did not enter the session')
          })
          // Only now: a crash before this line delivers again, and never loses a letter.
          const { cursor } = held
          const day = dayOf(await this.io.clock.now())
          held = undefined
          await this.publish(await editSession(this.io, session, old => old && { ...countWake(old, cursor, day), holding: undefined }))
          shown = ''
          continue
        }
        if (held.news.length && (await this.io.clock.now()) - checkedAt >= RECHECK_MS) {
          held = { ...held, news: await stillNews(this.io, s, held.news) }
          checkedAt = await this.io.clock.now()
          continue
        }
        // Closed or taken over while this waits: the next look ends the loop, and what came stays unread in State.
        const got = await waitForNews(this.io, s, held.cursor, waitSeconds(held, await this.h.isIdle(), await this.io.clock.now()))
        const news = got.news.filter(n => {
          // A lease is reported expired, and later reclaimable: one wake is enough.
          if (n.kind !== 'lease') return true
          const term = `${n.id}@${n.expiresAt}`
          return !seenLeases.has(term) && Boolean(seenLeases.add(term))
        })
        const now = await this.io.clock.now()
        if (!held.news.length) checkedAt = now
        held = { news: [...held.news, ...news], since: held.news.length ? held.since : now, last: news.length ? now : held.last, cursor: got.cursor }
        failures = 0
        if (this.live.trouble) {
          this.live.trouble = ''
          await this.publish(await editSession(this.io, session, old => old && { ...old, trouble: '' }))
        }
      } catch (error) {
        failures += 1
        const ms = backoffMs(failures)
        this.live.trouble = `${error instanceof BackendError ? error.message : 'a local state file failed'}; next try in ${ms / 1000} s`
        await editSession(this.io, session, old => old && { ...old, trouble: this.live.trouble }).then(s => this.publish(s)).catch(() => undefined)
        await this.io.clock.sleep(ms)
      }
    }
    this.live.loops.delete(session)
    if ((await this.io.session.id()) !== session) return
    const s = await this.current()
    // Opened again while this one was ending, perhaps after a new binding.
    if (s?.mode === 'on' && (s.loop === loop || !s.loop)) this.startLoop(session)
  }

  // ---- opening and closing ------------------------------------------------------------

  async open(actor: Actor, isTake: boolean, reason: string): Promise<Answer> {
    const s = await this.current()
    if (!isBound(s)) return { text: unbound(), isRefused: true }
    const moved = movedText(s, address())
    if (moved) return { text: moved, isRefused: true }
    const now = await this.io.clock.now()
    if (isAlive(s, now) && (this.h.isLoopHere ? this.live.loops.has(s.session) : s.loop)) return { text: 'Already receiving.', isRefused: false }
    const holderId = (await readControl(this.io)).listener[s.driver]
    const holder = holderId && holderId !== s.session ? await readSession(this.io, holderId) : undefined
    const refusal = refuseListen(s, actor, isTake, holder, now)
    if (refusal) return { text: refusal, isRefused: true }
    // The right first, then the switch: the session that had it closes itself when it sees the change.
    await editControl(this.io, c => ({ ...c, listener: { ...c.listener, [s.driver]: s.session } }))
    // Judged once more on what the file holds now: the human may have closed by hand since the look above.
    let late: string | undefined
    await editSession(this.io, s.session, old => {
      late = old && refuseListen(old, actor, isTake, holder, now)
      return !old || late ? old : { ...listen(old, actor, reason, now), ...(this.h.isLoopHere ? {} : { loop: '' }) }
    })
    if (late) {
      await this.current()
      return { text: late, isRefused: true }
    }
    this.startLoop(s.session)
    this.live.told = ''
    this.live.trouble = ''
    await this.current()
    return { text: `Receiving for ${s.driver} · ${s.project}. New letters wake this session.`, isRefused: false }
  }

  async close(actor: Actor, reason: string): Promise<string> {
    const s = await this.current()
    if (!isBound(s)) return unbound()
    const now = await this.io.clock.now()
    const closed = (await editSession(this.io, s.session, old => old && pause(old, actor, reason, now)))!
    await this.current()
    const claims = await claimsOf(this.io, closed)
    const hasClaims = !claims.ok || claims.value.length > 0
    return [`Letters: ${modeText(closed)}. They stay in State and are not lost.`, ...(hasClaims ? [...claimLines(claims), 'Nothing was released: once a lease has expired, others can take that task over.'] : [])].join('\n')
  }

  // ---- the brief ---------------------------------------------------------------------

  async brief(s: Session): Promise<string> {
    const text = briefText(s, await restore(this.io, s))
    await this.h.briefed.set(s.session)
    return text
  }

  /** At a start, a reopening and a /clear or resume: the tools, the band, and the loop if the switch was on. */
  async activate(): Promise<void> {
    const s = await this.current()
    if (!isBound(s)) return
    await this.h.offerTools(s.session)
    if (s.mode !== 'on') return
    // The loop that is still named there belongs to a process that ended.
    if (!this.h.isLoopHere) await editSession(this.io, s.session, old => old && { ...old, loop: '' })
    this.startLoop(s.session)
  }

  /**
   * For the process that runs the loops of sessions opened elsewhere: starts this one's, unless another
   * process already runs it.
   */
  async adopt(): Promise<void> {
    const s = await this.current()
    if (s?.mode === 'on' && !(s.loop && isAlive(s, await this.io.clock.now()))) this.startLoop(s.session)
  }

  /** The conversation that comes may not hold the brief. A reload raises neither event that calls this: it brings none. */
  async forgetBrief(): Promise<void> {
    this.live.told = ''
    await this.h.briefed.set('')
  }

  /** What a prompt that enters the session takes along: a due brief, and for the human the line about letters that came while closed. */
  async withPrompt(isHuman: boolean): Promise<string[]> {
    const extra: string[] = []
    try {
      const s = await this.current()
      if (!isBound(s)) return extra
      const moved = movedText(s, address())
      if (!moved && (await this.h.briefed.get()) !== s.session) extra.push(await this.brief(s))
      if (!isHuman) return extra
      const now = await this.io.clock.now()
      await editSession(this.io, s.session, old => old && { ...old, lastHumanAt: now })
      const line = moved || s.mode === 'on' ? moved : closedLine(s, await unreadAfter(this.io, s, s.cursor))
      if (line && line !== this.live.told) extra.push(line)
      this.live.told = line
    } catch (error) {
      if (isHuman) extra.push(`[driver] ${problem(error)}`)
    }
    return extra
  }

  /** The brief for a conversation that was just compacted, or an empty string for a session without one. */
  async afterCompaction(): Promise<string> {
    const s = await this.current()
    if (!isBound(s)) return ''
    // Until the brief is in, the conversation holds none: the next prompt carries it if this fails.
    await this.h.briefed.set('')
    return movedText(s, address()) || this.brief(s)
  }

  /** One call of driver_listen or driver_pause by the model. */
  async tool(name: string, input: unknown): Promise<Answer> {
    const { reason } = (input ?? {}) as { reason?: unknown }
    const why = typeof reason === 'string' ? reason.slice(0, 200) : ''
    try {
      return name === 'driver_listen' ? await this.open('model', false, why) : { text: await this.close('model', why), isRefused: false }
    } catch (error) {
      return { text: problem(error), isRefused: true }
    }
  }

  // ---- /driver -------------------------------------------------------------------------

  /** What an unbound session still needs, in the order in which it has to be put right. */
  private async guide(): Promise<string> {
    const { url, why } = address()
    const steps: Step[] = []
    let ids: string[] = []
    if (why) {
      steps.push({ ok: false, text: why, fix: FIX.address() })
    } else {
      const identity = await identityState(this.io).catch(error => { if (error instanceof BackendError) return error; throw error })
      const isError = identity instanceof BackendError
      if (isError && identity.fix !== FIX.off) steps.push({ ok: false, text: `${url}: ${identity.message}`, fix: identity.fix })
      else {
        steps.push({ ok: true, text: `the backend answers at ${url}` })
        steps.push(isError ? { ok: false, text: identity.message, fix: identity.fix }
          : identity ? { ok: true, text: 'driver identity is enabled on it' }
          : { ok: undefined, text: 'driver identity: this backend tells only those it knows; the bind command checks it' })
      }
      ids = await tokenIds(this.io)
      steps.push(ids.length ? { ok: true, text: `a token on this machine for: ${ids.join(', ')}` }
        : { ok: false, text: 'a token file on this machine: there is none in ~/.aitelier-drivers', fix: FIX.token('<driver>') })
      const has = await this.h.hasStateTools()
      steps.push(has !== false
        ? { ok: has, text: has ? 'the model has AItelier\'s State DAG tools' : 'AItelier\'s State DAG tools (state_graph_read, state_graph_write): ask the model whether it has them' }
        : { ok: false, text: 'AItelier\'s State DAG tools (state_graph_read, state_graph_write) are not among the model\'s tools', fix: FIX.tools(url, ids.length === 1 ? ids[0]! : '<driver>') })
    }
    // The tools are the last step, and binding does not need them.
    const canBind = steps.length === 4 && steps.slice(0, 3).every(s => s.ok !== false)
    return `${guideText(steps, canBind, ids)}\n\n${usage()}`
  }

  private async bindSession(driver: string, project: string, letters: string): Promise<{ text: string; context?: string[] }> {
    const backend = address()
    if (backend.why) throw new BackendError(0, backend.why)
    if (!(await this.io.fs.exists(await tokenPath(this.io, driver)))) {
      throw new BackendError(0, `there is no token for ${driver} here (~/.aitelier-drivers/${driver}.token)`, FIX.token(driver))
    }
    const who = { driver, backend: backend.url }
    const actual = await whoami(this.io, who)
    if (actual !== driver) {
      throw new BackendError(0, actual ? `this token belongs to ${actual}, not to ${driver}` : `the backend does not know the token of ${driver}`, actual ? '' : FIX.refused(driver))
    }
    const since = await heads(this.io, who, project, letters)
    const session = await this.io.session.id()
    const cwd = await this.io.session.cwd()
    const now = await this.io.clock.now()
    const s = (await editSession(this.io, session, old => bind(old, { session, cwd, backend: backend.url, driver, project, letters, since }, now)))!
    await this.h.offerTools(session)
    this.live.told = ''
    await this.current()
    const how = s.mode === 'manual' ? `You closed the letters by hand before, and they stay closed; ${names.command} listen opens them.` : `Letters are off until you type ${names.command} listen, or the model opens them when it needs to wait.`
    return { text: `Bound: ${driver} · ${project}${letters ? ` · mailbox of ${letters}` : ''}. ${how}`, context: [await this.brief(s)] }
  }

  private async pauseOther(target: string): Promise<string> {
    const self = await this.io.session.id()
    const bound = (await allSessions(this.io)).filter(isBound)
    const now = await this.io.clock.now()
    if (target === 'all') {
      await editControl(this.io, c => ({ ...c, pausedAll: now }))
      await this.current()
      return `Closed by hand in every bound session (${bound.length}), those not running included. One that is waiting stops within about 50 seconds. To open again, type ${names.command} listen in each session.`
    }
    const found = bound.filter(s => s.session.startsWith(target))
    if (found.length !== 1) return found.length ? `${found.length} sessions start with ${target}: type more of the id.` : `No bound session starts with ${target}; ${names.command} list shows them.`
    const other = found[0]!
    if (other.session === self) return this.close('human', `${names.command} pause`)
    await editControl(this.io, c => ({ ...c, paused: { ...c.paused, [other.session]: now } }))
    return `Closed by hand: session ${short(other.session)} (${other.driver} · ${other.project}). It stops within about 50 seconds.`
  }

  private async stop(): Promise<string> {
    const s = await this.current()
    if (!isBound(s)) return unbound()
    const claims = await claimsOf(this.io, s)
    const now = await this.io.clock.now()
    if (!s.stopAsked && (!claims.ok || claims.value.length)) {
      await editSession(this.io, s.session, old => old && { ...pause(old, 'human', `${names.command} stop`, now), stopAsked: true })
      await this.current()
      return ['The letters are closed by hand. The session is still bound, because it may hold tasks:', ...claimLines(claims), `Whether to release them or hand them over is yours to decide. Then, or to leave them as they are, type ${names.command} stop once more to unbind.`].join('\n')
    }
    await editSession(this.io, s.session, old => old && unbind(old, now))
    await this.current()
    return `The letters are closed by hand and the session is no longer bound to ${s.driver} · ${s.project}.`
  }

  async command(args: string, isHuman: boolean): Promise<{ text: string; context?: string[] }> {
    const c = parseCommand(args)
    if (c.verb === 'usage') return { text: `${c.why}\n\n${usage()}` }
    if (!isHuman && c.verb !== 'status' && c.verb !== 'list') return { text: 'Only the human can use this command. The model has driver_listen and driver_pause.' }
    const now = await this.io.clock.now()
    switch (c.verb) {
      case 'bind': return this.bindSession(c.driver, c.project, c.letters)
      case 'listen': return { text: (await this.open('human', c.isTake, `${names.command} listen`)).text }
      case 'pause': return { text: c.target ? await this.pauseOther(c.target) : await this.close('human', `${names.command} pause`) }
      case 'stop': return { text: await this.stop() }
      case 'list': return { text: listText(await allSessions(this.io), await this.io.session.id(), now, dayOf(now), timeOf) }
      case 'status': {
        const s = await this.current()
        if (!isBound(s)) return { text: await this.guide() }
        const [unread, claims] = await Promise.all([unreadAfter(this.io, s, s.since), claimsOf(this.io, s)])
        const status = statusText(s, now, unread, claims, s.mode === 'on' ? this.live.trouble || (s.trouble ?? '') : '')
        return { text: [movedText(s, address()), status].filter(Boolean).join('\n\n') }
      }
    }
  }
}
