import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { CallState } from '../types'

const call = atom({ plugin: 'claudevoice', key: 'call' } as const, null as CallState | null, {
  shape: 'call-3',
})

const PANE = 'claudevoice-monitor'
const RELEASE = 'git+https://github.com/icelemon-czy/claudeVoice@v0.1.0'
const uvx = (...args: string[]) => ['uvx', '--from', RELEASE, 'claudevoice', ...args]

let callActive = false
let activeDir = ''        // session dir of the running daemon found by the poll
let currentSid = ''

const EMPTY: CallState = {
  live: false, phase: 'absent', pending: 0, heard: 0, relays: 0, relay: '', model: '', voice: '',
  orphaned: false,
}

const startCall = async ($: any) => {
  callActive = true
  await update($, call, s => ({ ...(s ?? EMPTY), live: true, phase: 'starting' }))
  try {
    const env: Record<string, string> = { ...(await $.process.hookEnv()) }
    const sock = await $.env.get('CLAUDE_CODE_MESSAGING_SOCKET')
    const tok = await $.env.get('CLAUDE_CODE_MESSAGING_TOKEN')
    if (sock) env.CLAUDE_CODE_MESSAGING_SOCKET = sock
    if (tok) env.CLAUDE_CODE_MESSAGING_TOKEN = tok
    const stream = $.process.spawn({ argv: uvx('start'), env })
    void (async () => {
      try {
        for await (const piece of stream) {
          if (piece.stream === 'stderr' && /error|failed|missing|refused|traceback/i.test(piece.text)) {
            $.ui.toast(`语音: ${piece.text.slice(0, 120)}`)
          }
        }
      } catch (err) {
        $.ui.toast(`语音启动失败: ${String(err)}`)
      } finally {
        callActive = false
        await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
      }
    })()
  } catch (err) {
    callActive = false
    $.ui.toast(`语音启动失败: ${String(err)}`)
    await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
  }
}

const stopCall = async ($: any) => {
  callActive = false
  await update($, call, s => ({ ...(s ?? EMPTY), live: false, phase: 'absent' }))
  try {
    if (activeDir) {
      // stop the daemon we actually found (may belong to a previous session)
      const at = (await $.clock.now()) / 1000
      await $.fs.write(`${activeDir}/control.json`,
        JSON.stringify({ command: 'stop', at, reason: 'ui' }))
    } else {
      await $.process.run(uvx('stop'))
    }
  } catch (err) {
    $.ui.toast(`挂断失败: ${String(err)}`)
  }
}

const openMonitor = async ($: any) => {
  await $.ui.open({ id: PANE, title: '🎙 claudeVoice 监控' })
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'voice-monitor', description: 'Open the claudeVoice call monitor pane' })
    const home = await $.env.get('HOME')
    currentSid = await $.session.id()
    const stateRoot = `${home}/.local/state/claudevoice`

    const poll = async () => {
      const now = await $.clock.now()
      let s: CallState = { ...EMPTY }
      let fileLive = false
      let foundDir = ''
      try {
        // Scan across sessions: a daemon outlives a Claude restart, but the new session
        // has a new id — find the running call wherever its status lives.
        const entries = await $.fs.list(stateRoot)
        for (const ent of entries) {
          if (ent.kind !== 'dir') continue
          try {
            const d = JSON.parse(await $.fs.read(`${stateRoot}/${ent.name}/status.json`))
            const age = now / 1000 - (d.at ?? 0)
            const live = (d.phase === 'running' || d.phase === 'connecting')
              && !d.ended && age >= -5 && age < 30
            if (live) {
              s = {
                live: true, phase: d.phase, pending: d.pending ?? 0,
                heard: d.heard_count ?? 0, relays: d.relay_count ?? 0,
                relay: d.relay ?? '', model: d.model ?? '', voice: d.voice ?? '',
                orphaned: ent.name !== currentSid,
              }
              foundDir = `${stateRoot}/${ent.name}`
              fileLive = true
              break
            }
          } catch { /* no status in this dir */ }
        }
      } catch { /* state root absent */ }
      activeDir = foundDir
      const live = callActive || fileLive
      s.live = live
      s.phase = !live ? 'absent' : (fileLive ? s.phase : 'starting')
      await update($, call, () => s)
    }
    await poll()
    $.clock.every(1500, poll)
    return next(e)
  })

  on('command.run', { command: 'voice-monitor' }, async $ => {
    await openMonitor($)
    return { text: 'claudeVoice monitor pane opened.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const s = (await read($, call)) ?? EMPTY
    const stateLabel = !s.live ? '○ 空闲' : (s.phase === 'running' ? '● 通话中' : '◐ 接通中')
    return (
      <Box flexDirection="column">
        <Text bold>🎙 claudeVoice 监控</Text>
        <Text color={s.live ? 'green' : undefined}>状态: {stateLabel}</Text>
        <Text dimColor>模型: {s.model || '—'}</Text>
        <Text dimColor>音色: {s.voice || '—'}</Text>
        <Text dimColor>relay: {s.relay || '—'}</Text>
        <Text>已听 {s.heard} 句  ·  派活 {s.relays} 次  ·  待办 {s.pending}</Text>
        {s.orphaned && <Text color="yellow">⚠ 旧会话的通话，relay 可能已断——建议挂断后重开</Text>}
        {s.live
          ? <Button key="pane-hangup" label="⏹ 挂断" onPress={() => stopCall($)} />
          : <Button key="pane-call" label="🎙 开始通话" onPress={() => startCall($)} />}
      </Box>
    )
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const state = await read($, call)
    const { Box, Button, Text } = $.ui.resolve(e)
    const monitor = <Button key="monitor" label="📊" onPress={() => openMonitor($)} />

    if (state && state.live) {
      const starting = state.phase === 'starting' || state.phase === 'connecting'
      return (
        <Box>
          <Text color="green" bold>{starting ? '◐ 接通中' : '● 通话中'}</Text>
          {!starting && <Text dimColor>  ·  待办 {state.pending}</Text>}
          {state.orphaned && <Text color="yellow">  ⚠旧会话</Text>}
          <Text dimColor>  </Text>
          <Button key="hangup" label="⏹ 挂断" onPress={() => stopCall($)} />
          {monitor}
        </Box>
      )
    }

    return (
      <Box>
        <Button key="call" label="🎙 语音通话" onPress={() => startCall($)} />
        {monitor}
      </Box>
    )
  })
}