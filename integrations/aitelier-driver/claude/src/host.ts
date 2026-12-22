// GENERATED from core/host.ts by scripts/sync-core.mjs. Do not edit: edit core/host.ts and run npm run sync.
// What the plugin needs from the harness it runs in. The names are those of Claude Code's own interface.
import type { Session } from './switch'

export interface Host {
  /** The user's home folder; empty when the environment names none. */
  home(): Promise<string>
  clock: { now(): Promise<number>; sleep(ms: number): Promise<void>; after(ms: number, run: () => void): unknown }
  fs: {
    exists(path: string): Promise<boolean>
    list(path: string): Promise<readonly { name: string }[]>
    read(path: string): Promise<string>
    /** `version` changes with every write; 0 stands for no file. */
    stat(path: string): Promise<{ version?: number }>
    /** Writes only if the file still has that version. */
    write(path: string, text: string, options: { ifVersion: number }): Promise<{ isSet: boolean }>
  }
  http: {
    fetch(url: string, init: { method?: string; headers?: Record<string, string>; body?: string; timeoutMs: number; redirect: 'manual' }): Promise<{ ok: boolean; status: number; text: string }>
  }
  /** The session this is about, or an empty id once it is gone. */
  session: { id(): Promise<string>; cwd(): Promise<string> }
}

/** One harness, and what only it can do. */
export interface Harness {
  io: Host
  /** Brings a wake into the session as a turn of its own; throws if it did not enter. */
  deliver(text: string): Promise<void>
  /** Whether a wake would start now, and not wait behind other work. */
  isIdle(): Promise<boolean>
  /** Whether the wait loop runs in this process. Elsewhere, a process of the session's own finds the open switch and runs it. */
  isLoopHere: boolean
  /** Draws the state, where there is a place for it. */
  show(s: Session | undefined, trouble: string): Promise<void>
  /** Offers the model driver_listen and driver_pause, where that is done for a bound session only. */
  offerTools(session: string): Promise<void>
  /** The session whose conversation holds the brief. */
  briefed: { get(): Promise<string>; set(session: string): Promise<void> }
  /** Whether the model has AItelier's State DAG tools; undefined where the harness does not tell. */
  hasStateTools(): Promise<boolean | undefined>
}

/** The words that differ between harnesses. An adapter sets them as it loads. */
export const names = {
  /** What the human types. */
  command: '/driver',
  /** Where the backend's address is set. */
  setting: '',
  /** How the model gets AItelier's MCP server as that driver. */
  connect: (_url: string, _driver: string): string => '',
}
