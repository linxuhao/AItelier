// The adapter for Claude Code: engine events and timers around the core in ../src.
import { atom, read, update, type EngineInterface, type Register } from 'claude-code'

import { parseCommand, USAGE } from '../src/command'
import { backoffMs, isDue, waitSeconds, wakeText, type Held } from '../src/letters'
import { bind, countWake, isAlive, isBound, listen, pause, refuseListen, short, unbind, type Actor, type Session } from '../src/switch'
import { briefText, claimLines, closedLine, dayOf, listText, modeText, statusText, timeOf, toView, type View } from '../src/text'
import { BackendError, claimsOf, heads, restore, tokenPath, unreadAfter, waitForNews, whoami } from './backend'
import { allSessions, editControl, editSession, readControl, readSession } from './files'

type $ = EngineInterface

const HUMAN_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
const UNBOUND = '这个会话没有绑定 driver。用户可以用 `/driver bind <driver> <project>` 绑定。'
const BRIEFED = { plugin: 'aitelier-driver', key: 'briefed' } as const
const viewAtom = atom({ plugin: 'aitelier-driver', key: 'view' } as const, null as View | null, { shape: 'view-1' })
const REASON = { type: 'object', properties: { reason: { type: 'string', description: '为什么，一句话；会显示给用户' } }, required: ['reason'] }

// Module state: a reload starts it over, and nothing here has to outlive one.
const S = {
  isIdle: true,
  hasTools: false,
  /** Why the loop is not receiving at the moment, for the band and the status. */
  trouble: '',
  /** The last line about letters that came while closed: the same one is not said twice. */
  told: '',
}

async function publish($: $, s: Session | undefined) {
  const view = isBound(s) ? toView(s, dayOf(await $.clock.now()), S.trouble) : null
  await update($, viewAtom, () => view)
}

/** This session as it stands, with the other sessions' commands applied and kept. */
async function current($: $): Promise<Session | undefined> {
  const s = await editSession($, await $.session.id())
  await publish($, s)
  return s
}

// ---- receiving ---------------------------------------------------------------------

/** Starts this session's one loop. An older one sees another name in the file and ends. */
async function startLoop($: $, session: string) {
  const loop = `${await $.clock.now()}-${Math.random().toString(36).slice(2)}`
  await editSession($, session, s => s && { ...s, loop })
  $.clock.after(1, () => void receive($, session, loop).catch(() => undefined))
}

async function receive($: $, session: string, loop: string) {
  let held: Held | undefined
  let failures = 0
  const seenLeases = new Set<string>()
  /** The session while this loop still acts for it. Cursors past mere noise are kept on the way. */
  const mine = async (): Promise<Session | undefined> => {
    if ((await $.session.id()) !== session) return undefined
    const now = await $.clock.now()
    const quiet = held && !held.news.length ? { cursor: held.cursor } : {}
    const s = await editSession($, session, old => (old?.mode === 'on' && old.loop === loop ? { ...old, ...quiet, aliveAt: now } : old))
    return s?.mode === 'on' && s.loop === loop ? s : undefined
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
          throw new BackendError(0, '唤醒没有进入会话')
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
      S.trouble = `${error instanceof BackendError ? error.message : '本地状态文件出错'}，${ms / 1000} 秒后重试`
      await current($).catch(() => undefined)
      await $.clock.sleep(ms)
    }
  }
  if ((await $.session.id()) === session) await current($)
}

// ---- opening and closing ------------------------------------------------------------

async function open($: $, actor: Actor, isTake: boolean, reason: string): Promise<{ text: string; isRefused: boolean }> {
  const s = await current($)
  if (!isBound(s)) return { text: UNBOUND, isRefused: true }
  const now = await $.clock.now()
  if (isAlive(s, now)) return { text: '已经在收信。', isRefused: false }
  const holderId = (await readControl($)).listener[s.driver]
  const holder = holderId && holderId !== s.session ? await readSession($, holderId) : undefined
  const refusal = refuseListen(s, actor, isTake, holder, now)
  if (refusal) return { text: refusal, isRefused: true }
  // The right first, then the switch: the session that had it closes itself when it sees the change.
  await editControl($, c => ({ ...c, listener: { ...c.listener, [s.driver]: s.session } }))
  await editSession($, s.session, old => old && listen(old, actor, reason, now))
  await startLoop($, s.session)
  S.told = ''
  S.trouble = ''
  await current($)
  return { text: `已打开收信：${s.driver} · ${s.project}。有新信会唤醒这个会话。`, isRefused: false }
}

async function close($: $, actor: Actor, reason: string): Promise<string> {
  const s = await current($)
  if (!isBound(s)) return UNBOUND
  const now = await $.clock.now()
  const closed = (await editSession($, s.session, old => old && pause(old, actor, reason, now)))!
  await current($)
  const claims = await claimsOf($, closed)
  const hasClaims = !claims.ok || claims.value.length > 0
  return [`收信：${modeText(closed)}。信留在 State 里，不会丢。`, ...(hasClaims ? [...claimLines(claims), '任务没有释放；租约到期后别人可以接管。'] : [])].join('\n')
}

// ---- the brief ---------------------------------------------------------------------

async function brief($: $, s: Session): Promise<string> {
  const text = briefText(s, await restore($, s))
  await $.state.set(BRIEFED, s.session)
  return text
}

/** At a start, a reopening and a /clear or resume: the tools, the band, and the loop if the switch was on. */
async function activate($: $) {
  const s = await current($)
  if (!isBound(s)) return
  await registerTools($)
  if (s.mode === 'on') await startLoop($, s.session)
}

async function registerTools($: $) {
  if (S.hasTools) return
  S.hasTools = true
  await $.tool.register({
    name: 'driver_listen', isDeferred: false, inputSchema: REASON,
    description: '打开收信：给你这个 AItelier driver 的新信、你的任务到终态、你的租约过期会唤醒本会话。每次唤醒都花用户的额度，只在确实要等消息时打开。用户手动关闭之后你打不开。',
  })
  await $.tool.register({
    name: 'driver_pause', isDeferred: false, inputSchema: REASON,
    description: '暂停收信：不再被唤醒，信留在 State 里不会丢，需要时可以再打开。暂时不需要等消息时用它，以免浪费额度。',
  })
}

// ---- /driver -------------------------------------------------------------------------

async function bindSession($: $, driver: string, project: string, letters: string): Promise<{ text: string; context?: string[] }> {
  if (!(await $.fs.exists(await tokenPath($, driver)))) {
    return { text: `没有 ${driver} 的 token（~/.aitelier-drivers/${driver}.token）。先在 AItelier 仓库里注册：\npython3 scripts/driver_token.py self-register ${driver} --display-name "<名字>"` }
  }
  const actual = await whoami($, driver)
  if (actual !== driver) return { text: `身份不符，没有绑定：后端认出这个 token 属于 ${actual || '未知身份'}，不是 ${driver}。` }
  const since = await heads($, driver, project, letters)
  const session = await $.session.id()
  const cwd = await $.session.cwd()
  const now = await $.clock.now()
  const s = (await editSession($, session, old => bind(old, { session, cwd, driver, project, letters, since }, now)))!
  await registerTools($)
  S.told = ''
  await current($)
  const how = s.mode === 'manual' ? '你之前手动关闭过收信，仍然关闭；用 /driver listen 打开。' : '收信默认关闭；用 /driver listen 打开，模型需要时也可以打开。'
  return { text: `已绑定：${driver} · ${project}${letters ? ` · 公共信箱 ${letters}` : ''}。${how}`, context: [await brief($, s)] }
}

async function pauseOther($: $, target: string): Promise<string> {
  const self = await $.session.id()
  const bound = (await allSessions($)).filter(isBound)
  const now = await $.clock.now()
  if (target === 'all') {
    await editControl($, c => ({ ...c, pausedAll: now }))
    await current($)
    return `已手动关闭全部 ${bound.length} 个绑定的会话，包括现在没打开的。正在等信的会话最晚约 50 秒后停下。之后要在各个会话里分别用 /driver listen 打开。`
  }
  const found = bound.filter(s => s.session.startsWith(target))
  if (found.length !== 1) return found.length ? `有 ${found.length} 个会话以 ${target} 开头，请多写几位。` : `没有以 ${target} 开头的绑定会话；用 /driver list 查看。`
  const other = found[0]!
  if (other.session === self) return close($, 'human', '/driver pause')
  await editControl($, c => ({ ...c, paused: { ...c.paused, [other.session]: now } }))
  return `已手动关闭会话 ${short(other.session)}（${other.driver} · ${other.project}）。它最晚约 50 秒后停下。`
}

async function stop($: $): Promise<string> {
  const s = await current($)
  if (!isBound(s)) return UNBOUND
  const claims = await claimsOf($, s)
  const now = await $.clock.now()
  if (!s.stopAsked && (!claims.ok || claims.value.length)) {
    await editSession($, s.session, old => old && { ...pause(old, 'human', '/driver stop', now), stopAsked: true })
    await current($)
    return ['已手动关闭收信，还没有解除绑定，因为手上可能还有任务：', ...claimLines(claims), '释放还是移交由你决定。处理完，或者就这样留着，再输入一次 /driver stop 解除绑定。'].join('\n')
  }
  await editSession($, s.session, old => old && unbind(old, now))
  await current($)
  return `已手动关闭收信，并解除绑定 ${s.driver} · ${s.project}。`
}

async function driverCommand($: $, args: string, isHuman: boolean): Promise<{ text: string; context?: string[] }> {
  const c = parseCommand(args)
  if (c.verb === 'usage') return { text: `${c.why}\n\n${USAGE}` }
  if (!isHuman && c.verb !== 'status' && c.verb !== 'list') return { text: '这个命令只有用户能用。模型用 driver_listen 和 driver_pause。' }
  const now = await $.clock.now()
  switch (c.verb) {
    case 'bind': return bindSession($, c.driver, c.project, c.letters)
    case 'listen': return { text: (await open($, 'human', c.isTake, '/driver listen')).text }
    case 'pause': return { text: c.target ? await pauseOther($, c.target) : await close($, 'human', '/driver pause') }
    case 'stop': return { text: await stop($) }
    case 'list': return { text: listText(await allSessions($), await $.session.id(), now, dayOf(now), timeOf) }
    case 'status': {
      const s = await current($)
      if (!isBound(s)) return { text: `${UNBOUND}\n\n${USAGE}` }
      const [unread, claims] = await Promise.all([unreadAfter($, s, s.since), claimsOf($, s)])
      return { text: statusText(s, dayOf(now), unread, claims, s.mode === 'on' ? S.trouble : '') }
    }
  }
}

const problem = (error: unknown): string => (error instanceof Error ? error.message : String(error))

async function runTool($: $, call: { agentId?: string }, run: (reason: string) => Promise<{ text: string; isRefused: boolean }>) {
  if (call.agentId) return { deny: '收信开关属于主会话，子代理不能用' }
  const { reason } = call as { reason?: unknown }
  const answer = await run(typeof reason === 'string' ? reason.slice(0, 200) : '').catch(error => ({ text: problem(error), isRefused: true }))
  return answer.isRefused ? { deny: answer.text } : { result: answer.text }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const ran = await next(e)
    await $.command.register({
      name: 'driver', immediate: true,
      description: 'AItelier driver：绑定身份、收信开关、状态',
      argumentHint: '[bind|listen|pause|stop|list]',
    })
    await activate($).catch(error => $.ui.toast(`aitelier-driver：${problem(error)}`))
    return ran
  })

  on('session.load', async ($, e, next) => {
    const ran = await next(e)
    await activate($).catch(error => $.ui.toast(`aitelier-driver：${problem(error)}`))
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
        if ((await $.state.get(BRIEFED)).value !== s.session) extra.push(await brief($, s))
        if (isHuman) {
          const now = await $.clock.now()
          await editSession($, s.session, old => old && { ...old, lastHumanAt: now })
          const line = s.mode === 'on' ? '' : closedLine(s, await unreadAfter($, s, s.cursor))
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
      return { ...ran, messages: [...ran.messages, { role: 'user' as const, text: await brief($, s), toolUses: [] }] }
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
    driverCommand($, e.args, HUMAN_ORIGINS.has(e.origin.kind)).catch(error => ({ text: `driver：${problem(error)}` })))

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const view = await read($, viewAtom)
    if (!view || e.props.hasSurvey) return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    const press = async () => {
      const text = view.isOn ? await close($, 'human', '按钮') : (await open($, 'human', false, '按钮')).text
      $.ui.toast(text.split('\n')[0]!)
    }
    return (
      <Box gap={1}>
        <Text dimColor>{view.line}</Text>
        <Button key="switch" label={view.isOn ? '暂停' : '收信'} plain onPress={press} />
      </Box>
    )
  })
}
