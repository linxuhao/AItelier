export type DriverView = { line: string; isOn: boolean }

declare module 'claude-code' {
  interface PluginState {
    'aitelier-driver': {
      view: Shaped<DriverView | null>
      /** The session whose conversation holds the brief: it outlives a reload of the mod, not a new process. */
      briefed: string
    }
  }
}
