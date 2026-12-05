export type CallState = { live: boolean; phase: string; pending: number }

declare module 'claude-code' {
  interface PluginState {
    'claudevoice': { call: CallState | null }
  }
}