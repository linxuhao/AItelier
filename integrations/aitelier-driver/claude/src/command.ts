// GENERATED from core/command.ts by scripts/sync-core.mjs. Do not edit: edit core/command.ts and run npm run sync.
// What was typed after /driver.
import { names } from './host'

export type Command =
  | { verb: 'status' } | { verb: 'list' } | { verb: 'stop' }
  | { verb: 'bind'; driver: string; project: string; letters: string }
  | { verb: 'listen'; isTake: boolean }
  | { verb: 'pause'; target: string }
  | { verb: 'usage'; why: string }

/** An id that is also safe as a file name: a driver names its token file, a session its state file. */
export const ID = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/

export const usage = (): string => [
  `${names.command}                                                status, or what is still missing`,
  `${names.command} bind <driver> <project> [--letters <project>]  bind; --letters also reads that project's mailbox`,
  `${names.command} listen [--take]                                receive letters; --take takes over from another session`,
  `${names.command} pause [session|all]                            close by hand; only you can open again`,
  `${names.command} stop                                           close by hand and unbind`,
  `${names.command} list                                           every bound session on this machine`,
].join('\n')

export function parseCommand(args: string): Command {
  const [verb = 'status', ...rest] = args.trim().split(/\s+/).filter(Boolean)
  const wrong = (why: string): Command => ({ verb: 'usage', why })
  switch (verb) {
    case 'status': case 'list': case 'stop':
      return rest.length ? wrong(`${verb} takes no arguments`) : { verb }
    case 'listen':
      return rest.length === 0 ? { verb, isTake: false } : rest.length === 1 && rest[0] === '--take' ? { verb, isTake: true } : wrong('listen takes only --take')
    case 'pause':
      return rest.length > 1 ? wrong('pause takes one session or all') : { verb, target: rest[0] ?? '' }
    case 'bind': {
      const at = rest.indexOf('--letters')
      const letters = at >= 0 ? rest.splice(at, 2)[1] : ''
      const [driver, project, extra] = rest
      if (!driver || !project || extra || letters === undefined) return wrong('bind needs a driver and a project')
      if (![driver, project, ...(letters ? [letters] : [])].every(id => ID.test(id))) return wrong('a driver or project id has only letters, digits, dots, hyphens and underscores')
      return { verb, driver, project, letters }
    }
    default:
      return wrong(`there is no command ${verb}`)
  }
}
