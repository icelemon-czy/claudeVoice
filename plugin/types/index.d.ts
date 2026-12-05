export type CallState = {
  live: boolean
  phase: string
  pending: number
  heard: number
  relays: number
  relay: string
  model: string
  voice: string
  orphaned: boolean
}

declare module 'claude-code' {
  interface PluginState {
    'claudevoice': { call: Shaped<CallState | null> }
  }
}