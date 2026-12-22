// GENERATED from core/text.ts by scripts/sync-core.mjs. Do not edit: edit core/text.ts and run npm run sync.
// The words the human and the model read: the restore brief, the status, the list, the band.
import { isAlive, isBound, short, type Session } from './switch'
import { NOT_INSTRUCTIONS } from './letters'

/** A read from the backend: its value, or why there is none. A failed read is never shown as "none". */
export type Read<T> = { ok: true; value: T } | { ok: false; why: string }

export type Claim = { claim_id: string; node_key: string; purpose: string; fence: number; lease_expires_at: string; reclaimable_at?: string }
export type NoteIndex = { lines: string[]; isTruncated: boolean }

const failed = (what: string, why: string): string => `${what}：读不到（${why}），不代表没有`

/** The current entries of a driver note, one line each, whole. */
export function noteIndex(answer: any): NoteIndex {
  const current = (answer.entries as any[]).filter(e => (e.lifecycle ?? 'current') === 'current')
  return {
    lines: current.map(e => `${e.entry_id} ${String(e.assertion).replace(/\n/g, ' ')}${e.landed ? `  [landed: ${e.landed}]` : ''}`),
    isTruncated: answer.truncated === true,
  }
}

export function claimLines(claims: Read<Claim[]>): string[] {
  if (!claims.ok) return [failed('我持有的任务', claims.why)]
  if (!claims.value.length) return ['我持有的任务：无']
  return [
    `我持有的任务（${claims.value.length}）：`,
    ...claims.value.map(c => `- ${c.node_key} · ${c.purpose} · fence ${c.fence} · 租约到 ${c.lease_expires_at}${c.reclaimable_at ? `，${c.reclaimable_at} 起别人可以接管` : ''} · ${c.claim_id}`),
  ]
}

const WHO = { human: '用户', model: '模型', system: '系统' } as const

export function modeText(s: Session): string {
  const why = s.reason ? `${WHO[s.by]}：${s.reason}` : ''
  if (s.mode === 'on') return `收信中${why ? `（${why}）` : ''}`
  if (s.mode === 'manual') return `手动关闭${why ? `（${why}）` : ''}，只有用户能打开`
  return `自动关闭${why ? `（${why}）` : ''}`
}

const unreadLine = (unread: Read<number>): string => (unread.ok ? `绑定之后的未读信：${unread.value}` : failed('未读信', unread.why))
const wakesToday = (s: Session, day: string): number => (s.wakes.day === day ? s.wakes.count : 0)

export type Restored = { claims: Read<Claim[]>; unread: Read<number>; index: Read<NoteIndex>; guidance: Read<string> }

/** What a session needs to go on as the driver, at its start, its reopening and after a compaction. */
export function briefText(s: Session, r: Restored): string {
  const index = !r.index.ok ? [failed(`${s.project} 的 driver note 索引`, r.index.why)] : [
    `${s.project} 的 driver note 索引（现行 ${r.index.value.lines.length} 条，每行：entry_id 断言）。与你的打算冲突时，先相信它再验证；正文用 get_driver_note_entry 读：`,
    ...r.index.value.lines,
    ...(r.index.value.isTruncated ? ['（后端只给了前 500 条，后面还有；用 search_driver_note_entries 读其余的）'] : []),
  ]
  return [
    '<driver-brief>',
    `你是 AItelier driver \`${s.driver}\`，项目 \`${s.project}\`${s.letters ? `，也收 \`${s.letters}\` 的公共信箱` : ''}。会话 ${short(s.session)}。`,
    ...claimLines(r.claims),
    `收信：${modeText(s)}。${s.mode === 'on' ? '有新信会唤醒你；暂时不需要时用 driver_pause 暂停。' : s.mode === 'auto' ? '需要等信时用 driver_listen 打开。' : ''}`,
    unreadLine(r.unread),
    `来信说明：${NOT_INSTRUCTIONS}`,
    ...index,
    r.guidance.ok ? `常设指引：\n${r.guidance.value || '无'}` : failed('常设指引', r.guidance.why),
    '</driver-brief>',
  ].join('\n')
}

export function statusText(s: Session, day: string, unread: Read<number>, claims: Read<Claim[]>, trouble: string): string {
  return [
    `driver ${s.driver} · 项目 ${s.project}${s.letters ? ` · 公共信箱 ${s.letters}` : ''} · 会话 ${short(s.session)}`,
    `收信：${modeText(s)}${trouble ? ` · ${trouble}` : ''}`,
    `今天唤醒 ${wakesToday(s, day)} 次`,
    unreadLine(unread),
    ...claimLines(claims),
  ].join('\n')
}

/** The line the human's next words carry while the switch is off; none when nothing came. */
export function closedLine(s: Session, news: Read<number>): string {
  const how = s.mode === 'manual' ? '手动' : '自动'
  if (!news.ok) return `[driver] 收信已关闭（${how}），有没有新信查不到：${news.why}`
  return news.value ? `[driver] 收信已关闭（${how}），之后有 ${news.value} 封新信` : ''
}

export function listText(sessions: readonly Session[], self: string, now: number, day: string, at: (ms: number) => string): string {
  const bound = sessions.filter(isBound).sort((a, b) => b.lastHumanAt - a.lastHumanAt)
  if (!bound.length) return '本机没有绑定 driver 的会话。'
  return bound.map(s => [
    `${short(s.session)}${s.session === self ? '（本会话）' : ''}`, `${s.driver} · ${s.project}`,
    modeText(s) + (s.mode === 'on' && !isAlive(s, now) ? '，会话现在没开着' : ''),
    `最近一次用户说话 ${at(s.lastHumanAt)}`, `今天唤醒 ${wakesToday(s, day)} 次`, s.cwd,
  ].join(' · ')).join('\n')
}

/** What the band above the prompt draws. */
export type View = { line: string; isOn: boolean }

export function toView(s: Session, day: string, trouble: string): View {
  const mode = s.mode === 'on' ? '收信中' : s.mode === 'manual' ? '收信已手动关闭' : '收信关闭'
  return {
    line: ['driver ' + s.driver, s.project, trouble && s.mode === 'on' ? `${mode}，${trouble}` : mode, `今天唤醒 ${wakesToday(s, day)} 次`].join(' · '),
    isOn: s.mode === 'on',
  }
}

const two = (n: number): string => String(n).padStart(2, '0')
/** The local date, which "today" means. */
export const dayOf = (ms: number): string => { const d = new Date(ms); return `${d.getFullYear()}-${two(d.getMonth() + 1)}-${two(d.getDate())}` }
export const timeOf = (ms: number): string => { const d = new Date(ms); return `${dayOf(ms)} ${two(d.getHours())}:${two(d.getMinutes())}` }
