import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { CallState } from '../types'

const call = atom({ plugin: 'claudevoice', key: 'call' } as const, null as CallState | null)

const RELEASE = 'git+https://github.com/icelemon-czy/claudeVoice@v0.1.0'
const uvx = (...args: string[]) => ['uvx', '--from', RELEASE, 'claudevoice', ...args]

// Liveness is owned by the spawned child's lifecycle (robust even if the status file
// can't be read); the poll only refines phase/pending and recovers state after a reload.
let callActive = false

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const home = await $.env.get('HOME')
    const sid = await $.session.id()
    const statusPath = `${home}/.local/state/claudevoice/${sid}/status.json`

    const poll = async () => {
      const now = await $.clock.now()
      let phase = callActive ? 'starting' : 'absent'
      let pending = 0
      let fileLive = false
      try {
        const d = JSON.parse(await $.fs.read(statusPath))
        const age = now / 1000 - (d.at ?? 0)
        fileLive = (d.phase === 'running' || d.phase === 'connecting')
          && !d.ended && age >= -5 && age < 30
        if (fileLive) { phase = d.phase; pending = d.pending ?? 0 }
      } catch { /* absent */ }
      const live = callActive || fileLive
      await update($, call, () => ({ live, phase: live ? phase : 'absent', pending }))
    }
    await poll()
    $.clock.every(1500, poll)
    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const state = await read($, call)
    const { Box, Button, Text } = $.ui.resolve(e)

    if (state && state.live) {
      const starting = state.phase === 'starting' || state.phase === 'connecting'
      return (
        <Box>
          <Text color="green" bold>{starting ? '◐ 接通中' : '● 通话中'}</Text>
          {!starting && <Text dimColor>  ·  待办 {state.pending}</Text>}
          <Text dimColor>  </Text>
          <Button
            key="hangup"
            label="⏹ 挂断"
            onPress={async () => {
              callActive = false
              await update($, call, () => ({ live: false, phase: 'absent', pending: 0 }))
              try {
                await $.process.run(uvx('stop'))
              } catch (err) {
                $.ui.toast(`挂断失败: ${String(err)}`)
              }
            }}
          />
        </Box>
      )
    }

    return (
      <Box>
        <Button
          key="call"
          label="🎙 语音通话"
          onPress={async () => {
            callActive = true
            await update($, call, () => ({ live: true, phase: 'starting', pending: 0 }))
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
                  await update($, call, () => ({ live: false, phase: 'absent', pending: 0 }))
                }
              })()
            } catch (err) {
              callActive = false
              $.ui.toast(`语音启动失败: ${String(err)}`)
              await update($, call, () => ({ live: false, phase: 'absent', pending: 0 }))
            }
          }}
        />
      </Box>
    )
  })
}