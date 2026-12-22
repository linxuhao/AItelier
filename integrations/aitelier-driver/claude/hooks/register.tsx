// The adapter for Claude Code: engine events and timers around the core in ../src.
import { atom, read, update, type EngineInterface, type Register } from 'claude-code'

import { parseCommand, USAGE } from '../src/command'
import { backoffMs, isDue, waitSeconds, wakeText, type Held } from '../src/letters'
import { bind, countWake, isAlive, isBound, listen, pause, refuseListen, short, unbind, type Actor, type Session } from '../src/switch'
import { FIX, guideText, movedText, type Step } from '../src/setup'
import { briefText, claimLines, closedLine, dayOf, listText, modeText, statusText, timeOf, toView, type View } from '../src/text'
import { address, BackendError, claimsOf, heads, identityState, restore, tokenIds, tokenPath, unreadAfter, useBackend, waitForNews, whoami } from './backend'
import { allSessions, editControl, editSession, readControl, readSession } from './files'

type $ = EngineInterface

const HUMAN_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
const UNBOUND = 'This session is not bound to a driver. The human can type `/driver` to see what is needed.'
const BRIEFED = { plugin: 'aitelier-driver', key: 'briefed' } as const
const viewAtom = atom({ plugin: 'aitelier-driver', key: 'view' } as const, null as View | null, { shape: 'view-1' })
const REASON = { type: 'object', properties: { reason: { type: 'string', description: 'Why, in one sentence. The human sees it.' } }, required: ['reason'] }

// Module state: a reload starts it over, and nothing here has to outlive one.
const S = {
  /** The engine takes each load for idle, and raises `session.state` again if it is not. */
  isIdle: true,
  /** The session that was offered the tools. */
  toolsFor: '',
  /** The one loop that runs in this copy of the module. */
  loop: undefined as { id: string; session: string } | undefined,
  /** Why the loop is not receiving at the moment, for the band and the status. */
  trouble: '',
  /** The last line about letters that came while closed: the same one is not said twice. */
  told: '',
}

async function publish($: $, s: Session | undefined) {
  const note = !isBound(s) ? '' : movedText(s, address()) ? 'the backend changed: bind again' : s.mode === 'on' ? S.trouble : ''
  const view = isBound(s) ? toView(s, dayOf(await $.clock.now()), note) : null
  await update($, viewAtom, () => view)
}

/** This session as it stands, with the other sessions' commands applied and kept. */
async function current($: $): Promise<Session | undefined> {
  const s = await editSession($, await $.session.id())
  await publish($, s)
  return s
}

// ---- receiving ---------------------------------------------------------------------

/**
 * Starts this session's one loop, unless it runs already. One of an earlier copy of the module does
 * not wait on beside it: a reload cuts its request off (measured on 2.1.355).
 */
function startLoop($: $, session: string) {
  if (S.loop?.session === session) return
  const id = Math.random().toString(36).slice(2)
  S.loop = { id, session }
  $.clock.after(1, () => void receive($, session, id).catch(() => undefined))
}

async function receive($: $, session: string, loop: string) {
  let held: Held | undefined
  let failures = 0
  let isNamed = false
  const seenLeases = new Set<string>()
  /**
   * The session while this loop still acts for it. The first look puts the loop's name in the file,
   * at which one that an earlier copy of the module left ends. Cursors past mere noise are kept on the way.
   */
  const mine = async (): Promise<Session | undefined> => {
    if ((await $.session.id()) !== session) return undefined
    const now = await $.clock.now()
    const quiet = held && !held.news.length ? { cursor: held.cursor } : {}
    const s = await editSession($, session, old => (old?.mode === 'on' && (!isNamed || old.loop === loop) ? { ...old, ...quiet, loop, aliveAt: now } : old))
    if (s?.mode !== 'on' || s.loop !== loop) return undefined
    isNamed = true
    return s
  }
  for (;;) {
    try {
      const s = await mine()
      if (!s) break
      held ??= { news: [], since: 0, cursor: s.cursor }
      if (isDue(held, S.isIdle, await $.clock.now())) {
        // The plugin's own prompt does not pass its prompt.submit hook, so a due brief goes with it here.
        const due = (await $.state.get(BRIEFED)).value === session ? [] : [await brief($, s)]
        const entered = await $.prompt.submit({ text: [...due, wakeText(held.news, s.driver, s.project)].join('\n\n') })
        if (entered.drop !== undefined) {
          if (due.length) await $.state.set(BRIEFED, '')
          throw new BackendError(0, 'the wake did not enter the session')
        }
        // Only now: a crash before this line delivers again, and never loses a letter.
        const { cursor } = held
        const day = dayOf(await $.clock.now())
        held = undefined
        await publish($, await editSession($, session, old => old && countWake(old, cursor, day)))
        continue
      }
      // Closed or taken over while this waits: the next look ends the loop, and what came stays unread in State.
      const got = await waitForNews($, s, held.cursor, waitSeconds(held, S.isIdle, await $.clock.now()))
      const news = got.news.filter(n => {
        // A lease is reported expired, and later reclaimable: one wake is enough.
        if (n.kind !== 'lease') return true
        const term = `${n.id}@${n.expiresAt}`
        return !seenLeases.has(term) && Boolean(seenLeases.add(term))
      })
      const since = held.news.length ? held.since : await $.clock.now()
      held = { news: [...held.news, ...news], since, cursor: got.cursor }
      failures = 0
      if (S.trouble) {
        S.trouble = ''
        await publish($, s)
      }
    } catch (error) {
      failures += 1
      const ms = backoffMs(failures)
      S.trouble = `${error instanceof BackendError ? error.message : 'a local state file failed'}; next try in ${ms / 1000} s`
      await current($).catch(() => undefined)
      await $.clock.sleep(ms)
    }
  }
  if (S.loop?.id === loop) S.loop = undefined
  if ((await $.session.id()) !== session) return
  const s = await current($)
  // Opened again while this one was ending, perhaps after a new binding.
  if (s?.mode === 'on' && (s.loop === loop || !s.loop)) startLoop($, session)
}

// ---- opening and closing ------------------------------------------------------------

async function open($: $, actor: Actor, isTake: boolean, reason: string): Promise<{ text: string; isRefused: boolean }> {
  const s = await current($)
  if (!isBound(s)) return { text: UNBOUND, isRefused: true }
  const moved = movedText(s, address())
  if (moved) return { text: moved, isRefused: true }
  const now = await $.clock.now()
  if (isAlive(s, now) && S.loop?.session === s.session) return { text: 'Already receiving.', isRefused: false }
  const holderId = (await readControl($)).listener[s.driver]
  const holder = holderId && holderId !== s.session ? await readSession($, holderId) : undefined
  const refusal = refuseListen(s, actor, isTake, holder, now)
  if (refusal) return { text: refusal, isRefused: true }
  // The right first, then the switch: the session that had it closes itself when it sees the change.
  await editControl($, c => ({ ...c, listener: { ...c.listener, [s.driver]: s.session } }))
  await editSession($, s.session, old => old && listen(old, actor, reason, now))
  startLoop($, s.session)
  S.told = ''
  S.trouble = ''
  await current($)
  return { text: `Receiving for ${s.driver} · ${s.project}. New letters wake this session.`, isRefused: false }
}

async function close($: $, actor: Actor, reason: string): Promise<string> {
  const s = await current($)
  if (!isBound(s)) return UNBOUND
  const now = await $.clock.now()
  const closed = (await editSession($, s.session, old => old && pause(old, actor, reason, now)))!
  await current($)
  const claims = await claimsOf($, closed)
  const hasClaims = !claims.ok || claims.value.length > 0
  return [`Letters: ${modeText(closed)}. They stay in State and are not lost.`, ...(hasClaims ? [...claimLines(claims), 'Nothing was released: once a lease has expired, others can take that task over.'] : [])].join('\n')
}

// ---- the brief ---------------------------------------------------------------------

async function brief($: $, s: Session): Promise<string> {
  const text = briefText(s, await restore($, s))
  await $.state.set(BRIEFED, s.session)
  return text
}

/** At a start, a reopening and a /clear or resume: the tools, the band, and the loop if the switch was on. */
async function activate($: $) {
  S.toolsFor = ''
  const s = await current($)
  if (!isBound(s)) return
  await registerTools($, s.session)
  if (s.mode === 'on') startLoop($, s.session)
}

/** The conversation that comes may not hold the brief. A reload raises neither event that calls this: it brings none. */
async function forgetBrief($: $) {
  S.told = ''
  await $.state.set(BRIEFED, '')
}

async function registerTools($: $, session: string) {
  if (S.toolsFor === session) return
  await $.tool.register({
    name: 'driver_listen', isDeferred: false, inputSchema: REASON,
    description: 'Start receiving: new letters to you as this AItelier driver, attempts of yours that others ended and your expired leases then wake this session. Each wake costs the user quota, so open it only when you really wait for something. After the human closed it by hand you cannot open it.',
  })
  await $.tool.register({
    name: 'driver_pause', isDeferred: false, inputSchema: REASON,
    description: 'Pause the letters: nothing wakes you, they stay in State and are not lost, and you can open them again. Use it when you do not need to wait for now, so as not to waste quota.',
  })
  S.toolsFor = session
}

// ---- /driver -------------------------------------------------------------------------

/** What an unbound session still needs, in the order in which it has to be put right. */
async function guide($: $): Promise<string> {
  const { url, why } = address()
  const steps: Step[] = []
  let ids: string[] = []
  if (why) {
    steps.push({ ok: false, text: why, fix: FIX.address })
  } else {
    const identity = await identityState($).catch(error => { if (error instanceof BackendError) return error; throw error })
    const isError = identity instanceof BackendError
    if (isError && identity.fix !== FIX.off) steps.push({ ok: false, text: `${url}: ${identity.message}`, fix: identity.fix })
    else {
      steps.push({ ok: true, text: `the backend answers at ${url}` })
      steps.push(isError ? { ok: false, text: identity.message, fix: identity.fix }
        : identity ? { ok: true, text: 'driver identity is enabled on it' }
        : { ok: undefined, text: 'driver identity: this backend tells only those it knows; the bind command checks it' })
    }
    ids = await tokenIds($)
    steps.push(ids.length ? { ok: true, text: `a token on this machine for: ${ids.join(', ')}` }
      : { ok: false, text: 'a token file on this machine: there is none in ~/.aitelier-drivers', fix: FIX.token('<driver>') })
    const names = (await $.tool.list()).map(t => t.name)
    steps.push(['read', 'write'].every(verb => names.some(n => n.endsWith(`state_graph_${verb}`)))
      ? { ok: true, text: 'the model has AItelier\'s State DAG tools' }
      : { ok: false, text: 'AItelier\'s State DAG tools (state_graph_read, state_graph_write) are not among the model\'s tools', fix: FIX.tools(url, ids.length === 1 ? ids[0]! : '<driver>') })
  }
  // The tools are the last step, and binding does not need them.
  const canBind = steps.length === 4 && steps.slice(0, 3).every(s => s.ok !== false)
  return `${guideText(steps, canBind, ids)}\n\n${USAGE}`
}

async function bindSession($: $, driver: string, project: string, letters: string): Promise<{ text: string; context?: string[] }> {
  const backend = address()
  if (backend.why) throw new BackendError(0, backend.why)
  if (!(await $.fs.exists(await tokenPath($, driver)))) {
    throw new BackendError(0, `there is no token for ${driver} here (~/.aitelier-drivers/${driver}.token)`, FIX.token(driver))
  }
  const who = { driver, backend: backend.url }
  const actual = await whoami($, who)
  if (actual !== driver) {
    throw new BackendError(0, actual ? `this token belongs to ${actual}, not to ${driver}` : `the backend does not know the token of ${driver}`, actual ? '' : FIX.refused(driver))
  }
  const since = await heads($, who, project, letters)
  const session = await $.session.id()
  const cwd = await $.session.cwd()
  const now = await $.clock.now()
  const s = (await editSession($, session, old => bind(old, { session, cwd, backend: backend.url, driver, project, letters, since }, now)))!
  await registerTools($, session)
  S.told = ''
  await current($)
  const how = s.mode === 'manual' ? 'You closed the letters by hand before, and they stay closed; /driver listen opens them.' : 'Letters are off until you type /driver listen, or the model opens them when it needs to wait.'
  return { text: `Bound: ${driver} · ${project}${letters ? ` · mailbox of ${letters}` : ''}. ${how}`, context: [await brief($, s)] }
}

async function pauseOther($: $, target: string): Promise<string> {
  const self = await $.session.id()
  const bound = (await allSessions($)).filter(isBound)
  const now = await $.clock.now()
  if (target === 'all') {
    await editControl($, c => ({ ...c, pausedAll: now }))
    await current($)
    return `Closed by hand in every bound session (${bound.length}), those not running included. One that is waiting stops within about 50 seconds. To open again, type /driver listen in each session.`
  }
  const found = bound.filter(s => s.session.startsWith(target))
  if (found.length !== 1) return found.length ? `${found.length} sessions start with ${target}: type more of the id.` : `No bound session starts with ${target}; /driver list shows them.`
  const other = found[0]!
  if (other.session === self) return close($, 'human', '/driver pause')
  await editControl($, c => ({ ...c, paused: { ...c.paused, [other.session]: now } }))
  return `Closed by hand: session ${short(other.session)} (${other.driver} · ${other.project}). It stops within about 50 seconds.`
}

async function stop($: $): Promise<string> {
  const s = await current($)
  if (!isBound(s)) return UNBOUND
  const claims = await claimsOf($, s)
  const now = await $.clock.now()
  if (!s.stopAsked && (!claims.ok || claims.value.length)) {
    await editSession($, s.session, old => old && { ...pause(old, 'human', '/driver stop', now), stopAsked: true })
    await current($)
    return ['The letters are closed by hand. The session is still bound, because it may hold tasks:', ...claimLines(claims), 'Whether to release them or hand them over is yours to decide. Then, or to leave them as they are, type /driver stop once more to unbind.'].join('\n')
  }
  await editSession($, s.session, old => old && unbind(old, now))
  await current($)
  return `The letters are closed by hand and the session is no longer bound to ${s.driver} · ${s.project}.`
}

async function driverCommand($: $, args: string, isHuman: boolean): Promise<{ text: string; context?: string[] }> {
  const c = parseCommand(args)
  if (c.verb === 'usage') return { text: `${c.why}\n\n${USAGE}` }
  if (!isHuman && c.verb !== 'status' && c.verb !== 'list') return { text: 'Only the human can use this command. The model has driver_listen and driver_pause.' }
  const now = await $.clock.now()
  switch (c.verb) {
    case 'bind': return bindSession($, c.driver, c.project, c.letters)
    case 'listen': return { text: (await open($, 'human', c.isTake, '/driver listen')).text }
    case 'pause': return { text: c.target ? await pauseOther($, c.target) : await close($, 'human', '/driver pause') }
    case 'stop': return { text: await stop($) }
    case 'list': return { text: listText(await allSessions($), await $.session.id(), now, dayOf(now), timeOf) }
    case 'status': {
      const s = await current($)
      if (!isBound(s)) return { text: await guide($) }
      const [unread, claims] = await Promise.all([unreadAfter($, s, s.since), claimsOf($, s)])
      const status = statusText(s, dayOf(now), unread, claims, s.mode === 'on' ? S.trouble : '')
      return { text: [movedText(s, address()), status].filter(Boolean).join('\n\n') }
    }
  }
}

/** What went wrong, and for the backend what to do about it. */
const problem = (error: unknown): string =>
  error instanceof BackendError && error.fix ? `${error.message}\n\n${error.fix}` : error instanceof Error ? error.message : String(error)

async function runTool($: $, call: { agentId?: string }, run: (reason: string) => Promise<{ text: string; isRefused: boolean }>) {
  if (call.agentId) return { deny: 'The letter switch belongs to the main session: a subagent cannot use it.' }
  const { reason } = call as { reason?: unknown }
  const answer = await run(typeof reason === 'string' ? reason.slice(0, 200) : '').catch(error => ({ text: problem(error), isRefused: true }))
  return answer.isRefused ? { deny: answer.text } : { result: answer.text }
}

export const register: Register = (on, options) => {
  useBackend(options.backend_url)

  on('session.start', async ($, e, next) => {
    const ran = await next(e)
    await $.command.register({
      name: 'driver', immediate: true,
      description: 'AItelier driver: identity, letter switch, status',
      argumentHint: '[bind|listen|pause|stop|list]',
    })
    await activate($).catch(error => $.ui.toast(`aitelier-driver: ${problem(error)}`))
    return ran
  })

  on('session.end', async ($, e, next) => {
    await forgetBrief($).catch(() => undefined)
    return next(e)
  })

  on('session.load', async ($, e, next) => {
    const ran = await next(e)
    if (ran.skip !== undefined) return ran
    await forgetBrief($).catch(() => undefined)
    await activate($).catch(error => $.ui.toast(`aitelier-driver: ${problem(error)}`))
    return ran
  })

  on('session.state', async ($, e, next) => {
    S.isIdle = e.status === 'idle'
    return next(e)
  })

  on('prompt.submit', async ($, e, next) => {
    if (e.command || e.isMeta) return next(e)
    const isHuman = HUMAN_ORIGINS.has(e.origin?.kind)
    const extra: string[] = []
    try {
      const s = await current($)
      if (isBound(s)) {
        const moved = movedText(s, address())
        if (!moved && (await $.state.get(BRIEFED)).value !== s.session) extra.push(await brief($, s))
        if (isHuman) {
          const now = await $.clock.now()
          await editSession($, s.session, old => old && { ...old, lastHumanAt: now })
          const line = moved || s.mode === 'on' ? moved : closedLine(s, await unreadAfter($, s, s.cursor))
          if (line && line !== S.told) extra.push(line)
          S.told = line
        }
      }
    } catch (error) {
      if (isHuman) extra.push(`[driver] ${problem(error)}`)
    }
    return next(extra.length ? { ...e, context: [...(e.context ?? []), ...extra] } : e)
  })

  on('session.compact', async ($, e, next) => {
    const ran = await next(e)
    if (e.agentId || e.trigger === 'precompute' || !ran.messages) return ran
    try {
      const s = await current($)
      if (!isBound(s)) return ran
      // Until the brief is in, the conversation holds none: the next prompt carries it if this fails.
      await $.state.set(BRIEFED, '')
      const text = movedText(s, address()) || await brief($, s)
      return { ...ran, messages: [...ran.messages, { role: 'user' as const, text, toolUses: [] }] }
    } catch {
      return ran
    }
  })

  on('tool.run', { tool: 'mcp__aitelier-driver__driver_listen' }, ($, e) => runTool($, e, reason => open($, 'model', false, reason)))
  on('tool.run', { tool: 'mcp__aitelier-driver__driver_pause' }, ($, e) => runTool($, e, async reason => ({ text: await close($, 'model', reason), isRefused: false })))

  // The switch is the main session's: a subagent is not offered it.
  on('tool.offer', async (_, e, next) => {
    const name = String((e as { tool?: string }).tool ?? '')
    return e.agentId && name.startsWith('mcp__aitelier-driver__') ? { isOffered: false } : next(e)
  })

  on('command.run', { command: 'driver' }, async ($, e) =>
    driverCommand($, e.args, HUMAN_ORIGINS.has(e.origin?.kind)).catch(error => ({ text: problem(error) })))

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const view = await read($, viewAtom)
    if (!view || e.props.hasSurvey) return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    const press = async () => {
      const text = view.isOn ? await close($, 'human', 'the button') : (await open($, 'human', false, 'the button')).text
      $.ui.toast(text.split('\n')[0]!)
    }
    return (
      <Box gap={1}>
        <Text dimColor>{view.line}</Text>
        <Button key="switch" label={view.isOn ? 'Pause' : 'Receive'} plain onPress={press} />
      </Box>
    )
  })
}
