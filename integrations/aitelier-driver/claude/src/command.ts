// GENERATED from core/command.ts by scripts/sync-core.mjs. Do not edit: edit core/command.ts and run npm run sync.
// What was typed after /driver.
export type Command =
  | { verb: 'status' } | { verb: 'list' } | { verb: 'stop' }
  | { verb: 'bind'; driver: string; project: string; letters: string }
  | { verb: 'listen'; isTake: boolean }
  | { verb: 'pause'; target: string }
  | { verb: 'usage'; why: string }

/** An id that is also safe as a file name: a driver names its token file, a session its state file. */
export const ID = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/

export const USAGE = [
  '/driver                                             状态',
  '/driver bind <driver> <project> [--letters <project>]  绑定身份',
  '/driver listen [--take]                             打开收信；--take 从另一个会话接手',
  '/driver pause [会话|all]                            关闭收信（手动，之后只有你能打开）',
  '/driver stop                                        关闭收信并解除绑定',
  '/driver list                                        本机所有绑定的会话',
].join('\n')

export function parseCommand(args: string): Command {
  const [verb = 'status', ...rest] = args.trim().split(/\s+/).filter(Boolean)
  const usage = (why: string): Command => ({ verb: 'usage', why })
  switch (verb) {
    case 'status': case 'list': case 'stop':
      return rest.length ? usage(`${verb} 不带参数`) : { verb }
    case 'listen':
      return rest.length === 0 ? { verb, isTake: false } : rest.length === 1 && rest[0] === '--take' ? { verb, isTake: true } : usage('listen 只接受 --take')
    case 'pause':
      return rest.length > 1 ? usage('pause 只接受一个会话或 all') : { verb, target: rest[0] ?? '' }
    case 'bind': {
      const at = rest.indexOf('--letters')
      const letters = at >= 0 ? rest.splice(at, 2)[1] : ''
      const [driver, project, extra] = rest
      if (!driver || !project || extra || letters === undefined) return usage('bind 需要 driver 和 project')
      if (![driver, project, ...(letters ? [letters] : [])].every(id => ID.test(id))) return usage('driver 和 project 只能用字母、数字、点、横线和下划线')
      return { verb, driver, project, letters }
    }
    default:
      return usage(`没有 ${verb} 这个命令`)
  }
}
